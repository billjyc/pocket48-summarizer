# RELEASE-03-FINAL-FIX 验收报告

分支：`fix/release-03-final-ops-install`
测试文件：`tests/test_ops_install_security.py`（新增，17 passed / 2 skipped）

两级验证明确区分：

- **隔离映射根测试**：`--root <tmp>` + 有状态 fake `systemctl`，验证计划、模式位、幂等、事务回滚、CLI 参数与输出结构；可在任意开发机运行。
- **真实权限测试**：需要 `root` 且存在 `pocket48` 账户（Linux 容器/生产机），验证真实 UID/GID。本机为 macOS 非 root，Docker daemon 不可用，故这两项**未执行**，标记为未验证。

## 1. 验收矩阵

| 编号 | 场景 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| T01 | systemd 文件 root:root，服务账户不可修改 | 部分通过 | `test_t01_t02_...`：dry-run 计划 owner 为 `root:root`、实际 mode 0644、无 group/other 写位；真实 UID/GID 断言 `test_t01_real_root_ownership_is_enforced` 本机跳过（需 Linux root） |
| T02 | 运维脚本及父目录不可被服务账户修改 | 部分通过 | 脚本 0755、`/usr/local/lib/pocket48-mobile` 0755 且无 group/other 写位；拒绝服务账户拥有的脚本目录测试 `test_t02_service_owned_script_directory_is_refused` 本机跳过 |
| T03 | 配置权限安全，服务账户可读取 | 通过 | `ops-monitor.env` 生成 0640、无 other 位、模板 token 为空；已存在 0644 配置被修复为 0640 且内容逐字节保留 |
| T04 | 状态目录可写 | 通过（映射根） | 安装器创建 `/var/lib/pocket48-mobile/ops-monitor` 0750、无 other 写位；真实所有者属 T01 根测试 |
| T05 | 已有生产配置不被覆盖 | 通过 | 自定义 `ops-monitor.env` 内容、`app.env` 哈希均保持不变 |
| T06 | Dry-run 无系统副作用 | 通过 | 文件树 mtime/mode 完全一致、未创建状态/备份/脚本目录、systemctl 日志无 enable/start/disable/stop/daemon-reload、fake 状态为空 |
| T07 | 首次安装成功 | 通过 | 8 个单元/脚本 + env 全部安装，`status=installed` |
| T08 | 重复安装幂等 | 通过 | `status=unchanged`、文件 mtime 不变、无新备份目录 |
| T09 | 无文件变化时仍执行 --enable | 通过 | 第二次以 `--enable` 运行触发 3 个 Timer 的 enable+start，第三次不再重复 |
| T10 | 失败恢复内容、UID、GID、mode | 部分通过 | 内容与 mode（0600）恢复、创建文件删除；UID/GID 恢复需 root 环境，本机未执行 |
| T11 | 失败恢复目录原始权限 | 通过（映射根） | 本次创建的目录被清理且断言已删除；既有目录从不被 chmod，因此无“恢复”需求 |
| T12 | Timer 部分启用失败后的状态恢复 | 通过 | 原本 enabled+active 保持；原本 enabled+inactive 回滚为停用；原本 disabled 回滚为 disabled |
| T13 | 回滚失败明确报告 | 通过 | 删除备份后 `--rollback` 返回 1，`status=rollback_failed` 且含 `manual_recovery` |
| T14 | 不安全符号链接/目标路径被拒绝 | 通过 | 最终文件软链、父目录软链均拒绝，外部文件未被写入 |
| T15 | 真实 CLI 参数正确传递 | 通过 | 子进程运行 `check_mobile_deploy.py`，`--expected-release/--venv-dir/--app-env/--health-url/--json` 均体现在输出与错误 `release_version_mismatch` |
| T16 | 错误 Release 与 venv 正确失败 | 通过 | 缺失 venv → `production_venv_missing`；错误 SHA → `release_version_mismatch`；退出码 1 |
| T17 | 独立 Release 虚拟环境兼容 | 通过 | 默认解析 `<release>/.venv` 并渲染到 ExecStart；显式 `--venv-dir` 原样使用 |
| T18 | systemd unit 配置语法/契约检查 | 通过（静态） | 解析三个 service + 三个 timer：oneshot/User/Group/NoNewPrivileges/ProtectSystem/UMask/EnvironmentFile/ReadWritePaths/OnCalendar/RandomizedDelaySec 均符合；`systemd-analyze verify` 未执行（非 systemd 主机） |
| T19 | 隔离环境首次备份、监控、Deadman | 通过 | `backup-sqlite.sh` 生成备份并通过 SHA-256/完整性断言；deadman 输出 stale 且 `not_configured_pending_authorization`；monitor 单次运行成功并写入 `state.json` |
| T20 | 无密钥泄露、无付费调用、无生产库修改 | 通过 | stdout/stderr/manifest 均不含测试 token；备份目录 0700、manifest 0600；SQLite 哈希不变；安装器与检查脚本 AST 扫描无网络模块 |

## 2. 实际执行的命令与结果

本机：macOS，Python 3.14.5（仓库 `.venv`）。

```sh
.venv/bin/python -m pytest -q tests/test_ops_install_security.py
# 17 passed, 2 skipped

.venv/bin/python -m pytest -q
# 873 passed, 2 skipped, 2 warnings in 141.96s

.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/release-03-drill.json
# 退出码 0；review_fix_01.release_rollback 全部 True（install_installed / install_idempotent /
# application_rollback / database_unchanged / safety_gate_unchanged）

.venv/bin/python -m compileall -q src scripts
.venv/bin/python scripts/check_deployment_config.py
.venv/bin/python -m py_compile scripts/install_mobile_ops.py scripts/check_mobile_deploy.py \
  scripts/mobile_prod_preflight.py src/pocket48_summarizer/ops_preflight.py
bash -n scripts/backup-sqlite.sh
# 全部通过
```

跳过的两项：

```text
tests/test_ops_install_security.py::test_t01_real_root_ownership_is_enforced
tests/test_ops_install_security.py::test_t02_service_owned_script_directory_is_refused
```

跳过原因：本机非 root、Docker daemon 不可用（`docker info` 连接失败）。在 Linux 容器中以 root 运行时它们会自动执行，不会静默通过。

## 3. GitHub CI

- Workflow：`CI`（PR 触发，smoke 模式）
- Run：https://github.com/billjyc/pocket48-summarizer/actions/runs/51096819705
- 提交：`acf3b35b1426449d527ac8d5ecdf32dec9bb2251`
- 结论：**success**（57s），“Running 22 Backend smoke test selections” → `23 passed, 1 warning in 8.30s`，其余步骤（compileall、drill、node --check、bash -n、py_compile、部署文件存在性）全部通过。
- 新增用例已加入 `.github/ci/smoke-tests.txt`（T06/T09/T10-T11/T12/T14/T15/T16/T20），保证 PR 阶段实际执行安装器安全回归，而不是只在 full 模式运行。

## 4. 未验证项

1. **真实 UID/GID/owner 校验**（T01/T02/T10 的 root 部分）：需在 Linux + root + `pocket48` 账户下执行。命令：

   ```sh
   # 在装有 Docker 的机器上（需 daemon 可用）
   docker run --rm --user 0 -v "$PWD":/repo -w /repo python:3.12-slim bash -lc '
     apt-get update -qq && apt-get install -y -qq git >/dev/null &&
     groupadd -r pocket48 && useradd -r -g pocket48 pocket48 &&
     pip install -q --disable-pip-version-check -r requirements.lock pytest &&
     python -m pytest -q tests/test_ops_install_security.py -k "t01 or t02"'
   ```

2. `systemd-analyze verify` / 真实 `systemctl --root` 加载：非 systemd 主机无法执行，仅做静态契约校验。
3. 生产环境实际安装、Timer 启用、真实告警投递、外部 Watchdog：按任务边界未执行（需所有者授权）。
4. `pocket48` 账户在真实 root 安装下的可写/不可写行为：依赖第 1 项。

## 5. 无回归声明

- 完整 `pytest`（定向复审修复后）：875 passed / 3 skipped，无失败。
- `ops_readiness_drill`：退出码 0，原有断言全部保持。
- 既有 `tests/test_review_fix_mobile_ops.py`（安装/预检/回滚/数据库）全部通过。

## 6. 定向复审修复（FIX-01 / FIX-02）

### 6.1 FIX-01：祖先目录链路 fail-closed

- `_component_unsafe()` 统一判定：非叶子祖先目录只要满足「世界可写」「服务账户拥有且可写」「服务组可写」任一条件即拒绝；叶子仍按目标策略判定。
- `_verify_directory_chain()` 在任何 systemd 查询或写入之前，对 `ENV_DIR`、`SYSTEMD_DIR`、`LIB_DIR`、`STATE_DIR` 逐级校验（含 `/usr`、`/usr/local`、`/usr/local/lib` 等祖先）。
- 唯一允许服务账户拥有的祖先仅限 `STATE_DIR` 的父目录 `/var/lib/pocket48-mobile`（业务数据目录），其上层 `/var`、`/var/lib` 仍必须安全。
- 不自动修改任何系统目录权限，保留符号链接防护与 dry-run 零副作用。

新增测试：

| 测试 | 结果 |
| --- | --- |
| `test_fix01_group_writable_ancestor_chain_is_refused` | 通过（模拟 root 服务身份 + 当前组，`/usr/local/lib` 0775 被拒绝；systemctl 日志为空、目标文件与状态目录未变化；改回 0755 后安装成功） |
| `test_fix01_real_root_group_writable_ancestor_is_refused` | 跳过（需 Linux + root + `pocket48`） |

### 6.2 FIX-02：Timer 双维度回滚

- `_restore_timers()` 先查询实际 `enabled`/`active`，再按四个组合分别停止、启用/禁用、启动，不再假定两者一致；`systemctl` 不可用时记录错误而非抛出。
- 回滚顺序调整为「先恢复 Timer 状态，再删除本次创建的单元文件」，避免单元文件先消失导致 stop/disable 失败。
- 新增 `test_fix02_rollback_restores_disabled_but_active_timer`：初始 `enabled=false, active=true` 的 Timer 在注入启动失败并自动回滚后仍为 `false/true`，其余 Timer 状态与安装前完全一致，通过。

### 6.3 本轮校验结果

```sh
.venv/bin/python -m pytest -q tests/test_ops_install_security.py   # 19 passed, 3 skipped
.venv/bin/python -m pytest -q                                      # 875 passed, 3 skipped
ruff check <5 个改动文件>                                          # All checks passed!
ruff format --check <5 个改动文件>                                 # 5 files already formatted
.venv/bin/python -m compileall -q src scripts                      # 通过
scripts/ops_readiness_drill.py                                     # 退出码 0
```

- Ruff 0.17.8；仓库此前无 Ruff 配置，本轮仅对改动文件执行 check/format，格式化为纯排版调整，无逻辑变更。
- CI（PR smoke）：https://github.com/billjyc/pocket48-summarizer/actions/runs/51105578905 — success，24 个 smoke 选择 → `25 passed`。
- 真实 root 权限测试仍为未执行（本机非 root、Docker daemon 不可用）；新增 root 变体同样跳过，未以普通用户结果冒充。

## 7. FIX-06：事务备份目录安全检查（最终定向复审）

| 场景 | 测试 | 结果 |
| --- | --- | --- |
| `/var/backups` 为服务组可写 | `test_fix06_var_backups_group_writable_is_refused` | 通过（拒绝；systemctl 日志为空、目标单元未变、无 `ops-install-*`、无状态目录） |
| `/var/backups/pocket48-mobile` 为服务组可写 | `test_fix06_backup_root_group_writable_is_refused` | 通过（同上） |
| 备份根目录为符号链接 | `test_fix06_backup_root_symlink_is_refused` | 通过（拒绝；外部目录未被写入） |
| 备份祖先 `/var/backups` 为符号链接 | `test_fix06_backup_ancestor_symlink_is_refused` | 通过（同上） |
| 备份目录不存在 | `test_fix06_backup_root_created_when_missing` | 通过（创建 0700，事务子目录 0700，manifest 0600） |
| 备份目录权限正常 | `test_fix06_existing_safe_backup_root_installs` | 通过（正常安装，根目录保持 0700） |
| Dry-run | `test_fix06_dry_run_does_not_create_backup_paths` | 通过（计划含 `/var/backups/pocket48-mobile` 的 create/0700，未创建任何目录） |
| 真实 root 下的备份根目录属主 | `test_fix06_real_root_backup_root_owned_by_root` | 跳过（需 Linux + root + `pocket48`） |

本轮回归（定向）：

```sh
.venv/bin/python -m pytest -q tests/test_review_fix_mobile_ops.py tests/test_ops_install_security.py
# 31 passed, 4 skipped
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/drill-fix06.json
# 退出码 0
ruff check scripts/install_mobile_ops.py tests/test_ops_install_security.py    # All checks passed!
ruff format --check <同上>                                                     # 2 files already formatted
.venv/bin/python -m compileall -q src scripts                                  # 通过
```

- 安全测试文件累计 26 passed / 4 skipped；此前全量基线 875 passed / 3 skipped 未因本轮改动重跑全量（按任务要求只做定向回归）。
- 拒绝场景使用的是**模拟服务身份**（root + 当前组，或真实 `pocket48` 组），不等同于真实 Linux root 权限验收；真实 root 断言仍为未执行项。
- 未验证：真实 root UID/GID、生产备份根目录实际属主、`systemd-analyze verify`、生产安装与 Timer 启用。

## 8. FIX-07：事务备份与日常 SQLite 备份目录拆分

| 场景 | 测试 | 结果 |
| --- | --- | --- |
| 日常备份目录可写 + 创建/rename 备份文件 | `test_fix07_daily_backup_dir_is_service_writable_and_separate` | 通过（映射根、当前进程代替服务账户） |
| 事务备份与日常备份目录分离且在 dry-run 计划中区分 | `test_fix07_dry_run_plan_separates_backup_directories` | 通过（事务 `root:root 0700`、日常 `pocket48:pocket48 0750`，未创建目录） |
| 服务账户写日常备份 / 不可篡改事务备份与 manifest | `test_fix07_real_root_service_writes_backups_but_not_transactions` | 跳过（需 Linux + root + `pocket48` + `runuser`/`su`） |
| 重复安装保留日常备份目录 | `test_t08_reinstall_is_idempotent`（扩展） | 通过（`unchanged`，日常目录保持 0750） |
| 安装失败回滚清理本次创建的日常目录 | `test_t10_t11_failure_restores_files_modes_and_created_paths`（扩展） | 通过 |
| 事务目录符号链接拒绝 | `test_fix06_backup_root_symlink_is_refused`（路径已改为事务根） | 通过 |

本轮定向回归：

```sh
.venv/bin/python -m pytest -q tests/test_review_fix_mobile_ops.py tests/test_ops_install_security.py
# 33 passed, 5 skipped
ruff check scripts/install_mobile_ops.py tests/test_ops_install_security.py   # All checks passed!
.venv/bin/python -m compileall -q src scripts                                 # 通过
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/drill-fix07.json # 退出码 0
```

**模拟与真实权限的区分**：上述“服务账户可写/不可篡改”在普通开发机上属于**映射根 + 模拟身份**验证（当前进程代替 `pocket48`，仅校验 mode/owner 与文件操作可行性）；真实 Linux DAC 拒绝（`pocket48` 写入 `root:root 0700` 事务目录失败）只在 root-only 测试中执行，本机未执行，不得视为已通过。

- 未验证：真实 root UID/GID、真实服务账户 DAC 拒绝、`systemd-analyze verify`、生产安装与 Timer 启用。
- systemd 模板核对结果：`User/Group=pocket48`、`POCKET48_BACKUP_DIR=/var/backups/pocket48-mobile`、`ReadWritePaths` 含该目录，无需修改，未改为 root 运行。

### FIX-07 CI 结果

- Commit `a7de0c4`：https://github.com/billjyc/pocket48-summarizer/actions/runs/51207056071 — success
- Smoke：28 个选择 → `29 passed, 1 warning in 13.51s`（含新增 `test_fix07_daily_backup_dir_is_service_writable_and_separate`、`test_fix07_dry_run_plan_separates_backup_directories`）

## 9. FIX-08：备份父目录权限模型

| 场景 | 测试 | 结果 |
| --- | --- | --- |
| `/var/backups` 完全不存在 | `test_fix08_missing_ancestors_use_their_own_policy` | 通过（创建 0755，无 group/other 写位） |
| 日常备份目录创建 | 同上 | 通过（0750；映射根下可创建/rename，模拟服务身份） |
| 事务备份目录创建 | 同上 | 通过（0700，无 group/other 位） |
| pocket48 进入日常目录 / 修改事务 manifest | `test_fix08_real_root_backup_permission_matrix` | 跳过（需 Linux + root + `pocket48`） |
| `/var/backups` 已有不安全权限 | `test_fix06_var_backups_group_writable_is_refused` | 通过（fail closed） |
| `/var/backups` 是符号链接 | `test_fix06_backup_ancestor_symlink_is_refused` | 通过（拒绝） |
| Dry-run 零副作用 | `test_fix06_dry_run_does_not_create_backup_paths`、`test_fix07_dry_run_plan_separates_backup_directories` | 通过（未创建 `/var` 及任何备份目录） |
| 安装失败回滚 | `test_t10_t11_failure_restores_files_modes_and_created_paths`（扩展） | 通过（清理本次创建的日常目录；事务恢复记录保留在 root-only 事务根） |
| 重复安装幂等 | `test_t08_reinstall_is_idempotent` | 通过 |

定向回归：

```sh
.venv/bin/python -m pytest -q tests/test_review_fix_mobile_ops.py tests/test_ops_install_security.py
# 34 passed, 6 skipped
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/drill-fix08.json   # 退出码 0
ruff check scripts/install_mobile_ops.py tests/test_ops_install_security.py     # All checks passed!
ruff format --check <同上>                                                      # 2 files already formatted
.venv/bin/python -m compileall -q src scripts                                   # 通过
```

**模拟与真实权限的区分**：`test_fix08_missing_ancestors_use_their_own_policy` 在映射根中运行，mode/owner 断言真实有效，但“服务账户能否进入/写入”由当前进程代替，属于模拟验证；真实 Linux DAC（`runuser -u pocket48` 进入/写入/读取拒绝）只在 `test_fix08_real_root_backup_permission_matrix` 中执行，本机未执行，不得视为已通过。

未验证：真实 root UID/GID 与 DAC 行为、`systemd-analyze verify`、生产目录实际权限、生产安装与 Timer 启用。

### FIX-08 CI 结果

- Commit `bfecd30`：https://github.com/billjyc/pocket48-summarizer/actions/runs/51210476842 — success
- Smoke：29 个选择 → `30 passed, 1 warning in 11.61s`（含 `test_fix08_missing_ancestors_use_their_own_policy`）

## 10. 权限模型完整收敛（本轮一次性审查）

### 10.1 测试矩阵与结果

| 类别 | 场景 | 测试 | 结果 |
| --- | --- | --- | --- |
| 祖先/leaf | 所有目录正常 | `test_t07_first_install_succeeds` 等 | 通过 |
| 祖先/leaf | 多级父目录缺失 | `test_fix08_missing_ancestors_use_their_own_policy` | 通过（逐级 0755/0700/0750） |
| 祖先/leaf | 祖先 group-writable | `test_fix01_group_writable_ancestor_chain_is_refused`、`test_fix06_var_backups_group_writable_is_refused` | 通过（拒绝） |
| 祖先/leaf | 祖先 world-writable | `test_permission_model_rejects_world_writable_script_parent` | 通过（拒绝） |
| 祖先/leaf | 祖先不可 traverse | `test_permission_model_rejects_non_traversable_backup_parent` | 通过（拒绝） |
| 祖先/leaf | 祖先/leaf 符号链接 | `test_fix06_backup_root_symlink_is_refused`、`test_fix06_backup_ancestor_symlink_is_refused`、`test_t14_*` | 通过（拒绝） |
| 祖先/leaf | 目录被文件替代 | `test_t14_unsafe_symlink_and_target_paths_are_refused` | 通过（拒绝） |
| 服务可写 | 日常目录不可写 | `test_permission_model_rejects_readonly_daily_backup_dir` | 通过（拒绝） |
| 服务可写 | 日常目录创建/写入/rename | `test_fix07_daily_backup_dir_is_service_writable_and_separate` | 通过（映射根模拟） |
| 备份隔离 | 服务不可进入事务目录 / 不可读写 manifest | `test_fix08_real_root_backup_permission_matrix` | 跳过（需 Linux + root + `pocket48`） |
| 事务 | 首次/重复安装、Dry-run | T06–T08 | 通过 |
| 事务 | 中途失败回滚（文件/UID/GID/mode/目录/Timer） | T10–T13 | 通过 |
| 事务 | 原 Timer 四种 enabled/active 组合 | T12、`test_fix02_*` | 通过 |
| systemd | unit 静态契约（User/Group、EnvironmentFile、ReadWritePaths、沙箱） | `test_t18_systemd_units_static_contract` | 通过 |
| systemd | 首次 Backup / Monitor / Deadman 实际执行 | T19（隔离环境，假 systemctl + 真实脚本） | 通过 |
| 安全 | 无密钥泄露、无付费调用、无生产库修改 | T20 | 通过 |

### 10.2 定向与完整回归

```sh
.venv/bin/python -m pytest -q tests/test_ops_install_security.py
# 32 passed, 7 skipped
.venv/bin/python -m pytest -q tests/test_review_fix_mobile_ops.py tests/test_ops_install_security.py
# 37 passed, 7 skipped
.venv/bin/python -m pytest -q
# 888 passed, 7 skipped, 2 warnings in 271.84s
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/drill-perm.json   # 退出码 0
ruff check scripts/install_mobile_ops.py tests/test_ops_install_security.py     # All checks passed!
ruff format --check <同上>                                                      # 2 files already formatted
.venv/bin/python -m compileall -q src scripts                                   # 通过
```

### 10.3 模拟 vs 真实 DAC

- **Level 1（映射根，已在 macOS 本地执行）**：权限策略、mode/owner 断言、fail-closed 分支、幂等、Dry-run、事务回滚、Timer 状态恢复。服务账户访问能力由当前进程代替，属于模拟验证。
- **Level 2（真实 Linux root + `pocket48` + `runuser`）**：`test_fix08_real_root_backup_permission_matrix`、`test_fix07_real_root_service_writes_backups_but_not_transactions`、T01/T02/T10 的 root 部分。**本机未执行（skipped）**，不得视为已通过。
- 未验证：真实 UID/GID 与 DAC 拒绝、`namei -l`/`stat` 实测、生产目录现状、`systemd-analyze verify`（本机无该命令，仅静态契约测试 T18）、生产服务实际启动。

### 10.4 本轮 CI 结果

- Commit `2e789fc`：https://github.com/billjyc/pocket48-summarizer/actions/runs/51214218119 — success
- Smoke：32 个选择 → `33 passed, 1 warning in 15.09s`
- 完整 pytest（本地）：`888 passed, 7 skipped, 2 warnings in 271.84s`

## 11. ENV_DIR 权限策略修正（生产 Dry-run 阻塞）

| 场景 | 测试 | 结果 |
| --- | --- | --- |
| `root:pocket48 0750` 配置目录通过检查 | `test_env_dir_root_service_policy_accepts_and_restricts_service` | 跳过（需 Linux + root + `pocket48`） |
| pocket48 可 traverse 配置目录 | 同上（`test -x`） | 跳过（同上） |
| pocket48 可读 `root:pocket48 0640` 配置 | 同上（`test -r` / `cat app.env`） | 跳过（同上） |
| pocket48 不可修改配置文件/目录 | 同上（`touch`、`printf >>` 均失败） | 跳过（同上） |
| `/etc/pocket48-mobile` 为 root:root 0750 被拒绝 | `test_env_dir_root_root_mode_is_rejected` | 跳过（同上） |
| 错误权限不自动 chmod/chown | `test_env_dir_requires_service_traverse` | 通过（拒绝后 mode 保持 0600） |
| Dry-run 零副作用 + 计划策略 | `test_env_dir_plan_uses_root_service_policy` | 通过（owner=root:pocket48、0750、`writable_by_service=false`；env 文件 0640） |
| 事务回滚 | 既有 T10–T13 | 通过（未改动事务逻辑） |

定向回归（本轮）：

```sh
.venv/bin/python -m pytest -q tests/test_ops_install_security.py tests/test_review_fix_mobile_ops.py
# 39 passed, 9 skipped
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/drill-env.json   # 退出码 0
ruff check scripts/install_mobile_ops.py tests/test_ops_install_security.py     # All checks passed!
ruff format --check <同上>                                                      # 2 files already formatted
.venv/bin/python -m compileall -q src scripts                                   # 通过
```

- 未验证：真实 `runuser -u pocket48` DAC 行为（root-only 用例本机 skipped）、`systemd-analyze verify`、生产实际安装。
- 生产权限对照：`/etc/pocket48-mobile` = `root:pocket48 0750`、`/etc/pocket48-mobile/app.env` = `root:pocket48 0640`、`/etc/pocket48-mobile/ops-monitor.env` = `root:pocket48 0640`，与修正后的策略一致；无需修改生产目录权限。
- CI（PR #12）：`4fcb109` — https://github.com/billjyc/pocket48-summarizer/actions/runs/51222983307 — success
- Smoke：34 个选择 → `35 passed, 1 warning in 10.23s`
