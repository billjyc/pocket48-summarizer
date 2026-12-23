# RELEASE-03-FINAL-FIX 实施报告

分支：`fix/release-03-final-ops-install`
基线：`main` @ `e41617bbb94b277c51d46e14433be738d9025600`（生产当前版本）

## 1. 范围

本次仅修复运维安装脚本的所有权/权限安全、安装事务与回滚完整性、幂等启用逻辑、部署检查 CLI 参数传递，以及与当前腾讯云生产环境不一致的部署文档。未改动业务代码、渲染/编码链路、监控阈值、调度策略、付费门禁或数据库结构。

## 2. 问题根因

| 编号 | 根因 | 证据位置（修复前） |
| --- | --- | --- |
| FIX-01 | 安装器对所有文件统一 `chown pocket48:pocket48`；`/etc/pocket48-mobile/ops-monitor.env` 也归服务账户所有，`pocket48` 可改写告警/metrics 配置；systemd 单元与 `/usr/local/lib/pocket48-mobile/*` 同属服务账户；仅按计划值设置权限，未校验实际 UID/GID/mode；未拒绝符号链接目标与父目录 | `scripts/install_mobile_ops.py` 旧版 `_atomic_write`/`_resolve_owner` |
| FIX-02 | 安装前只记录被修改文件的内容与 mode（且在写入后才落 manifest），未记录 UID/GID；未记录目录创建/原始权限；未记录 Timer 的 enabled/active；回滚只恢复内容，不恢复所有权；失败时新建文件/目录可能残留；Timer 启用失败时不恢复原始 Timer 状态；回滚失败仍报成功 | 旧版 `_rollback_manifest`、`_install` 异常分支 |
| FIX-03 | `if not changes: return summary` 在 `--enable` 处理之前提前返回，导致“文件未变化时执行 `--enable`”被跳过；Timer 以单条 `enable --now a b c` 执行，无法区分部分失败；dry-run 计划不含预期 UID/GID/mode 与 Timer 计划 | 旧版 `_install` 第 227–233 行与 enable 分支 |
| FIX-04 | `check_mobile_deploy.py` 的 `main(argv=None)` 在 CLI 调用时不使用 `sys.argv[1:]`，把 `--expected-release`、`--venv-dir`、`--profile`、`--app-env`、`--health-url`、`--json` 全部丢弃，只执行默认严格检查 | `scripts/check_mobile_deploy.py` 旧版 `main` |
| FIX-05 | 文档把 `/opt/pocket48-mobile/.venv` 当作生产虚拟环境（实际为 `<release>/.venv`）；存在 `sudo python3 .../.venv/bin/python` 这类错误命令；对配置备份目录使用 `chmod -R 600`（目录不可进入）；首次执行未走 systemd service，未加载 `EnvironmentFile` | `deploy/production-mobile/README.md`、`deploy/OPERATIONS-RUNBOOK.md` |

## 3. 权限模型（FIX-01）

| 路径 | 所有者 | 权限 | 安装器行为 |
| --- | --- | --- | --- |
| `/etc/systemd/system/pocket48-ops-*`、`pocket48-mobile-backup.*` | `root:root` | 0644 | 新建/重写后校验实际 uid/gid/mode |
| `/usr/local/lib/pocket48-mobile/*` | `root:root` | 0755 | 目录 0755，父目录仅校验不递归 chmod |
| `/etc/pocket48-mobile/ops-monitor.env` | `root:pocket48` | 0640 | 已存在时**内容逐字节保留**，仅修复所有者/权限 |
| `/etc/pocket48-mobile/app.env` | 保持原状 | 保持原状 | 只读，从不写入 |
| `/var/lib/pocket48-mobile/ops-monitor` | `pocket48:pocket48` | 0750 | 缺失时创建；已存在时校验服务账户可写 |
| `/var/backups/pocket48-ops-installer` | `root:root` | 0700 | 安装事务备份根；内部事务目录 0700，备份文件与 manifest 0600 |
| `/var/backups/pocket48-mobile` | `pocket48:pocket48` | 0750 | 日常 SQLite 备份目录；服务账户可写，安装器不得设为 root-only |

安全约束：

- 目标路径白名单（8 个单元/脚本路径 + `ops-monitor.env`），其余一律拒绝；回滚可清理的目录仅限受管目录及其空父目录。
- 路径中任一组件为符号链接即拒绝（含“最终文件被替换为软链”和“父目录被软链”两种场景）。
- 目录只做“检查 + 缺失创建”，不做递归 `chmod`/`chown`；`/etc`、`/opt`、`/var/lib` 的既有权限不变。
- 服务账户拥有且可写系统级目录、或目录被服务组可写时，安装拒绝并给出明确修复提示。
- 安装结束以实际 `lstat` 结果校验 UID/GID/mode，与计划不一致即回滚并报错。
- root 运行时若解析不到 `pocket48` 服务账户，安装直接失败（可用 `--service-user/--service-group` 覆盖），避免“跳过 chown 静默降级”。

## 4. 安装事务与回滚（FIX-02）

事务对象与记录顺序：

1. 计算文件动作（`created` / `modified` / `repaired` / `unchanged`），`repaired` 表示内容一致但所有权或权限不符合策略。
2. 建立 `/var/backups/pocket48-ops-installer/ops-install-<UTC>-<id>/`（0700），把 `modified` 文件内容复制到 `files/<绝对路径>`（0600），记录原始 mode/uid/gid。
3. manifest（version 2）在任何写入前落盘：发布版本、venv、文件条目（动作/原 mode/原 uid/gid/备份引用）、目录条目（是否本次创建、原 mode/uid/gid）、Timer 计划（unit + 原始 enabled/active + 是否需要变更）。manifest 不含任何文件内容或密钥。
4. 创建/校验目录 → 写/修复文件 → `daemon-reload`（仅在需要时）→ 逐 Timer `enable`/`start`（不再合并为一条命令）。
5. 任一阶段失败：`_restore_manifest` 逆序清理——删除本次创建文件、恢复被修改文件内容 + 原 mode + 原 uid/gid、恢复 `repaired` 文件元数据、删除本次创建的空目录、按原始 enabled/active 恢复 Timer（原未启用则 `disable`+`stop`，原启用但未运行则 `stop`）、必要时 `daemon-reload`。
6. 回滚不完整时输出 `rollback_failed` 与 `manual_recovery`（人工需恢复的路径 + 备份位置），退出码非零；绝不报告成功。
7. 业务数据库、`app.env`、Nginx 配置不在任何事务条目中，回滚不会触碰。

外部状态说明：systemd 的 Timer 状态与 `daemon-reload` 结果属于外部状态，失败时会显式报告；`--rollback` 只能恢复 manifest 中记录的单元与 Timer，若人工在此期间另行改动单元内容，需要人工确认。

## 5. 幂等与启用（FIX-03）

- 文件内容、mode、owner 全部一致时 `status=unchanged`，不重写文件、不产生新备份目录（仅做只读校验）。
- `--enable` 独立于文件变更：逐个 Timer 查询 `is-enabled`/`is-active`，分别执行 `enable`+`start` 或仅 `start`；已启用且运行中的 Timer 记为 `already_enabled`，重复执行不再触发。
- `daemon-reload` 仅在单元文件有变更或目标 Timer 尚未 `LoadState=loaded` 时执行，且在启用 Timer 之前。
- `--dry-run` 不创建目录、不写文件、不 chmod/chown、不 `daemon-reload`、不改变 Timer；JSON 计划包含每个文件的 `logical/kind/action/owner/uid/gid/mode`、目录 `create|exists` 与 `planned_mode`、Timer 的 `enabled/active/action`、`daemon_reload`。
- `--root` 模式下 `--enable` 必须显式给出 `--systemctl-bin` 路径，避免测试/演练误触宿主机 systemd。
- 输出结构固定：`status`、`release_dir`、`release_version`、`venv_dir`、`actions`、`enabled`、`backup_dir`、`verified`、`plan`；失败时 stderr 输出 `FAIL: ...`，`--json` 时 stdout 输出 `failed_rolled_back` / `rollback_failed` payload。

## 6. 部署检查 CLI（FIX-04）

- `main(argv=None)` 改为 `sys.argv[1:] if argv is None else argv`，再前置 `--mode post-deploy --strict`。
- 保留严格语义（`--strict` 下 warnings 也返回非零），不放宽任何检查。
- `ops_preflight.run_checks` 的 `venv_dir` 默认值改为 `None`：未显式指定时按 API unit `ExecStart` → `<release>/.venv` → `/opt/pocket48-mobile/.venv` 解析真实虚拟环境，并在结果中新增 `release.venv_source`；显式 `--venv-dir` 始终按原样使用，不回退，保证错误路径仍然失败。

## 7. 文档（FIX-05）

- `deploy/production-mobile/README.md`：改用 `<release>/.venv/bin/python` 与 Release 内脚本；补充 Dry-run → 安装 → 首次 systemd service 执行 → Timer 启用顺序、权限模型、回滚语义。
- `deploy/OPERATIONS-RUNBOOK.md`：统一 `R=/opt/pocket48-mobile/releases/<sha>`；修正 `sudo python3 .../.venv/bin/python` 与 `chmod -R 600`；备份/监控/Deadman 首次执行改为 `systemctl start <unit>.service`；补充 Metrics Token 安全生成与保存方式；强调 legacy Caddy 流程不适用于当前腾讯云环境。

## 8. 兼容性

- 生产现有 `<release>/.venv` 路径、`/opt/pocket48-mobile/.venv` 旧路径（若存在）都能被解析；显式 `--venv-dir` 优先。
- 旧版安装器产生的 `pocket48` 所有文件会在首次以 root 运行新安装器时被识别为 `repaired` 并纠正所有权/权限，内容不变；`ops-monitor.env` 内容不被覆盖。
- manifest 版本升级到 2，旧事务目录需用旧版本安装器回滚（脚本会明确拒绝不支持的版本，而不是误操作）。
- `ops_readiness_drill.py` 仅把演练目录创建改为 `exist_ok=True`（安装器现在负责创建状态目录），演练断言不变。

## 9. 未做事项

- 未修改调度策略（备份 03:30 Asia/Shanghai + 随机延迟 ≤20 分钟、Monitor 每分钟、Deadman 每 2 分钟、备份保留 14 天）。
- 未修改监控阈值、告警分级、付费门禁、Systemd 沙箱强度。
- 未在生产执行安装、未启用 Timer、未配置真实告警渠道或外部 Watchdog。

## 10. FIX-06：事务备份目录安全检查（最终定向复审）

### 根因

安装事务备份目录与 `/var`、`/var/backups` 未纳入 `_verify_directory_chain()` 的受信任路径检查，事务备份目录通过 `mkdir(parents=True)` 直接创建。若任一层级对 `pocket48` 用户或组可写，服务账户可替换/篡改 root 管理的事务备份与回滚文件。

### 修复

- `ALLOWED_DIRS` 增加 `BACKUP_ROOT`，回滚清理仍受白名单与「仅空目录」限制。
- 新增 `TRANSACTION_DIRECTORY = (BACKUP_ROOT, 0o700, root:root, service_writable=False)` 与 `ALL_MANAGED_DIRECTORIES`；安装前置的只读链路校验和 dry-run 计划都覆盖 `/var`、`/var/backups` 与事务备份根。
- 每个层级按既有 `_component_unsafe()` 检查：符号链接、world-writable、服务账户拥有且可写、服务组可写；命中即 fail closed，不递归 chmod/chown，报错保留人工修复提示。
- 备份根目录缺失时由 `_ensure_directory()` 以 0700、root:root 创建；事务子目录仍为 0700，备份文件与 manifest 保持 0600。
- 事务备份目录的创建移入 `try` 事务块，失败时按 manifest 回滚；`_abort()` 汇总目录记录，避免残留本次创建的目录。
- manifest 版本与字段未改变（仅目录条目新增事务备份根与日常备份目录记录）。

### 与日常备份目录的冲突（已在 FIX-07 解决）

最初把日常 SQLite 备份目录与事务备份目录合并为 `root:root 0700`，会导致 `pocket48` 无法写入日常备份。FIX-07 已将两者拆分为独立目录（见第 11 节），本节的 fail-closed 检查仅作用于事务备份根。

### 测试

`tests/test_ops_install_security.py` 新增：`test_fix06_var_backups_group_writable_is_refused`、`test_fix06_backup_root_group_writable_is_refused`、`test_fix06_backup_root_symlink_is_refused`、`test_fix06_backup_ancestor_symlink_is_refused`、`test_fix06_backup_root_created_when_missing`、`test_fix06_existing_safe_backup_root_installs`、`test_fix06_dry_run_does_not_create_backup_paths`、`test_fix06_real_root_backup_root_owned_by_root`（root-only，本机跳过）。拒绝场景均断言无 systemctl 调用、无状态副作用、无 `ops-install-*` 目录、既有目标文件未修改。


## 11. FIX-07：事务备份与日常 SQLite 备份目录拆分

### 根因

FIX-06 将 `/var/backups/pocket48-mobile` 设为 `root:root 0700`，而 `pocket48-mobile-backup.service` 以 `pocket48` 运行并设置 `POCKET48_BACKUP_DIR=/var/backups/pocket48-mobile`；Linux DAC 使服务账户无法创建/写入/rename 日常备份，`ReadWritePaths` 不能绕过 DAC。

### 修复

- `BACKUP_ROOT` 改为事务专用 `/var/backups/pocket48-ops-installer`（`root:root 0700`），事务子目录、备份文件与 manifest 权限不变（0700/0600）。
- 新增 `SQLITE_BACKUP_DIR = /var/backups/pocket48-mobile`，作为受管的**服务可写**目录（`pocket48:pocket48 0750`，缺失时创建；已存在时校验服务账户可写，不再被设为 root-only）。
- 事务与日常目录都走同一套祖先链路检查（符号链接、world-writable、服务账户/服务组可写）；事务根仍 fail closed，日常目录按服务可写策略校验。
- `ALLOWED_DIRS` 同时包含两者，回滚仍只清理本次创建的空目录。
- systemd 模板核对：`User/Group=pocket48`、`POCKET48_BACKUP_DIR=/var/backups/pocket48-mobile`、`ReadWritePaths` 含该目录，均无需修改，未把 service 改为 root。
- manifest 格式不变；安装事务、幂等、自动回滚、Dry-run 零副作用均保持。

### 测试

`tests/test_ops_install_security.py` 新增：`test_fix07_daily_backup_dir_is_service_writable_and_separate`、`test_fix07_dry_run_plan_separates_backup_directories`、`test_fix07_real_root_service_writes_backups_but_not_transactions`（root-only，本机跳过）；并扩展 T08（重复安装保留日常目录）、T10（失败回滚清理本次创建的日常目录）。

### 生产含义

首次安装会在缺失时创建 `pocket48:pocket48 0750` 的日常备份目录；如已存在且被设为 root-only（旧版本产物），安装 fail closed，需人工 `chown pocket48:pocket48` + `chmod 0750`（需所有者批准，本轮未在生产执行）。
## 12. FIX-08：备份父目录权限模型

### 根因

`_ensure_directory()` 在创建缺失路径时，把 leaf 的 mode/owner 应用到所有缺失祖先。当 `/var/backups` 不存在时，创建事务根 `/var/backups/pocket48-ops-installer` 会把 `/var/backups` 一并变成 `root:root 0700`，服务账户无法穿过父目录，日常 SQLite 备份仍然失败。

### 修复

- 引入 `ANCESTOR_DIRECTORY_POLICIES` 与 `COMPONENT_POLICIES`：每一级目录（含 `/etc`、`/etc/systemd`、`/usr`、`/usr/local`、`/usr/local/lib`、`/var`、`/var/lib`、`/var/lib/pocket48-mobile`、`/var/backups`）都有显式 mode/owner，创建时按组件查表，不再继承 leaf 策略。
- `_ensure_directory()` 移除 `mode`/`role` 参数：缺失组件若无显式策略则 fail closed（报错并拒绝创建），避免再次出现“拍脑袋继承”。
- 目录权限矩阵：

| 路径 | Owner | Mode | 服务账户权限 |
| --- | --- | --- | --- |
| `/var/backups` | `root:root` | 0755 | 可 traverse，不可写 |
| `/var/backups/pocket48-ops-installer` | `root:root` | 0700 | 不可进入 |
| `/var/backups/pocket48-mobile` | `pocket48:pocket48` | 0750 | 可进入、可写 |
| `/var/lib/pocket48-mobile` | `pocket48:pocket48` | 0750 | 可写（数据目录） |

- 已存在的不安全目录仍 fail closed，不递归 chmod/chown；符号链接检查覆盖所有组件。
- 事务备份、manifest、自动回滚、幂等与 Dry-run 逻辑均未改变。

### 测试

新增 `test_fix08_missing_ancestors_use_their_own_policy`（映射根：`/var`、`/var/backups`、`/usr*` 均为 0755 且无 group/other 写位；事务 0700；日常 0750 且可创建/rename）与 `test_fix08_real_root_backup_permission_matrix`（root-only，本机跳过）。真实 DAC 验收未执行。

## 13. 权限模型完整收敛（一次性审查）

此前逐项修补导致相邻边界反复暴露。本节对安装器涉及的**全部路径**做一次完整审查，并以策略表驱动校验与创建。

### 13.1 完整路径清单

| 路径 | 类型 | 创建者 | 用途 |
| --- | --- | --- | --- |
| `/etc/systemd/system/pocket48-mobile-backup.{service,timer}` | 文件 | root（安装器） | 日常备份单元 |
| `/etc/systemd/system/pocket48-ops-monitor-mobile.{service,timer}` | 文件 | root（安装器） | 监控单元 |
| `/etc/systemd/system/pocket48-ops-deadman-mobile.{service,timer}` | 文件 | root（安装器） | Deadman 单元 |
| `/usr/local/lib/pocket48-mobile/{backup-sqlite.sh,ops_monitor_mobile.py,ops_deadman.py}` | 文件 | root（安装器） | 受信任运维脚本 |
| `/etc/pocket48-mobile/ops-monitor.env` | 文件 | root（安装器） | 运维 EnvironmentFile |
| `/etc`、`/etc/systemd`、`/etc/systemd/system`、`/etc/pocket48-mobile` | 目录 | 系统 / 安装器 | 单元与配置 |
| `/usr`、`/usr/local`、`/usr/local/lib`、`/usr/local/lib/pocket48-mobile` | 目录 | 系统 / 安装器 | 受信任脚本 |
| `/var`、`/var/lib`、`/var/lib/pocket48-mobile` | 目录 | 系统 / 应用 | 数据目录链 |
| `/var/lib/pocket48-mobile/ops-monitor` | 目录 | 安装器 | 监控状态（服务可写） |
| `/var/backups` | 目录 | 系统 / 安装器 | 备份共享父目录 |
| `/var/backups/pocket48-mobile` | 目录 | 安装器 | 日常 SQLite 备份（服务可写） |
| `/var/backups/pocket48-ops-installer` | 目录 | 安装器 | 安装事务备份（root-only） |
| `/run/pocket48-mobile` | 目录 | systemd `RuntimeDirectory` | 运行期文件（0750，非安装器管理） |

安装器不创建 `/tmp`、日志目录或业务数据库路径；服务日志走 journald，临时文件由 `PrivateTmp` 隔离。

### 13.2 统一权限矩阵

| 路径 | Owner | Mode | 服务 traverse | 服务写 | 已存在时 |
| --- | --- | --- | --- | --- | --- |
| `/etc` | root:root | 0755 | 否 | 否 | 校验，违规拒绝 |
| `/etc/systemd`、`/etc/systemd/system` | root:root | 0755 | 否 | 否 | 校验，违规拒绝 |
| `/etc/pocket48-mobile` | root:pocket48 | 0750 | 是（读取配置） | 否 | 校验，违规拒绝 |
| `/usr`、`/usr/local`、`/usr/local/lib` | root:root | 0755 | 是 | 否 | 校验，违规拒绝 |
| `/usr/local/lib/pocket48-mobile` | root:root | 0755 | 是 | 否 | 校验，违规拒绝 |
| `/var`、`/var/lib` | root:root | 0755 | 是 | 否 | 校验，违规拒绝 |
| `/var/lib/pocket48-mobile` | pocket48:pocket48 | 0750 | 是 | 是 | 校验可写，违规拒绝 |
| `/var/lib/pocket48-mobile/ops-monitor` | pocket48:pocket48 | 0750 | 是 | 是 | 校验可写，违规拒绝 |
| `/var/backups` | root:root | 0755 | 是 | 否 | 校验，违规拒绝 |
| `/var/backups/pocket48-mobile` | pocket48:pocket48 | 0750 | 是 | 是 | 校验可写，违规拒绝 |
| `/var/backups/pocket48-ops-installer` | root:root | 0700 | 否 | 否 | 校验，违规拒绝 |
| 6 个 systemd 单元 | root:root | 0644 | — | — | 内容/元数据可恢复 |
| 3 个运维脚本 | root:root | 0755 | 读+执行（经父目录） | 否 | 内容/元数据可恢复 |
| `ops-monitor.env` | root:pocket48 | 0640 | 否 | 否 | 保留既有内容，不覆盖 |

### 13.3 校验规则（已存在目录）

对每条受管理路径从 `/` 逐级校验，任一命中即 fail closed，且不自动 chmod/chown：

1. 任一组件为符号链接 → 拒绝。
2. world-writable（`0002`）→ 拒绝。
3. 服务账户（UID 或任一附属组）可写，且该路径不属于服务可写集合 → 拒绝。
4. 服务可写集合（`/var/lib/pocket48-mobile`、`ops-monitor`、`/var/backups/pocket48-mobile`）必须对服务账户可写，否则拒绝。
5. root 运行且服务账户可解析时：实际 UID/GID 必须与策略一致；mode 不得比策略更宽松（服务身份自身可用的位除外）。
6. 服务依赖路径（`/var`、`/var/lib`、`/var/backups`、`/usr*`、脚本目录、状态与备份目录）必须对服务账户可 traverse，否则拒绝。
7. 错误信息包含实际 `uid:gid mode`、预期 `owner mode` 与需人工修复的具体路径。

### 13.4 创建规则（目录缺失）

- 每一级组件使用自己的 `COMPONENT_POLICIES`（mode + owner 角色），不再继承 leaf。
- 没有显式策略的组件直接拒绝创建，避免出现新的“未定义边界”。
- 创建顺序按路径由浅到深；失败进入既有事务回滚，删除本次创建的空目录。
- 事务 manifest、0600 文件权限与既有回滚格式不变。

### 13.5 systemd 沙箱与实际账户核对

| 单元 | User/Group | EnvironmentFile | ReadWritePaths | 其他 |
| --- | --- | --- | --- | --- |
| backup | pocket48:pocket48 | `app.env`（root 读取） | `/var/lib/pocket48-mobile`、`/var/backups/pocket48-mobile`、`/run/pocket48-mobile` | `UMask=0077`、`ProtectSystem=strict`、`PrivateTmp`、`RuntimeDirectoryMode=0750` |
| ops-monitor | pocket48:pocket48 | `app.env` + `ops-monitor.env` | `/var/lib/pocket48-mobile`、`/run/pocket48-mobile` | 同上 |
| ops-deadman | pocket48:pocket48 | 同上 | `/var/lib/pocket48-mobile/ops-monitor` | 同上 |

结论：`EnvironmentFile` 由 systemd（root）读取，`0640 root:pocket48` 可用；事务目录不在任何 `ReadWritePaths` 中且为 `0700 root:root`，`ProtectSystem=strict` 下服务无法写入；日常备份与状态目录均在 `ReadWritePaths` 且由服务拥有。未把任何服务改为 root。


## 14. ENV_DIR 权限策略修正（生产 Dry-run 阻塞）

### 根因

`MANAGED_DIRECTORIES` 把 `/etc/pocket48-mobile` 定义为 `ROLE_ROOT_ROOT`，而 `_build_assets()` 对 `ops-monitor.env` 使用 `ROLE_ROOT_SERVICE`。生产实际为 `root:pocket48 0750` 目录 + `root:pocket48 0640` 文件，安装器 Dry-run 因此报 `owned by gid 985, policy requires gid 0` 阻塞部署（生产权限本身符合安全需求，不改生产）。

### 修复

- `ENV_DIR` owner role 改为 `ROLE_ROOT_SERVICE`（`root:pocket48`），mode 仍为 0750。
- `ENV_DIR` 纳入 `SERVICE_TRAVERSE_DIRS`：服务账户必须可 traverse、可读配置，但不可写。
- `_component_unsafe()` 的预期属主改用 `identities.owner_for(role)`，修正 `ROLE_ROOT_SERVICE` 被错误映射为 `service_uid` 的问题（现在正确为 `0:service_gid`）。
- `ops-monitor.env` 与既有 `app.env` 保持 `root:pocket48 0640`；不放宽目录权限，不允许服务写配置目录。
- 其他受管路径策略未变。

### 测试

新增 `test_env_dir_requires_service_traverse`（配置目录无 traverse 权限 → 拒绝，错误含预期 `root:* 0750`）、`test_env_dir_plan_uses_root_service_policy`（Dry-run 计划 owner=root:pocket48、0750、writable_by_service=false；env 文件 0640）；root-only：`test_env_dir_root_service_policy_accepts_and_restricts_service`（真实 `root:pocket48 0750` 通过；pocket48 可 traverse/读、不可写目录与 env 文件）、`test_env_dir_root_root_mode_is_rejected`。本机未执行 root-only 用例。
