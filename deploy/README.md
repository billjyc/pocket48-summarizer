# 阿里云香港 ECS 蓝绿部署（legacy 兼容）

> **当前正式生产架构不是本文件描述的 Caddy 蓝绿方案**。现行腾讯云轻量服务器使用
> Mobile API + Nginx + 独立 Worker + 版本化 Release 目录 + systemd drop-in，
> 运维模板与步骤见 [deploy/production-mobile/README.md](production-mobile/README.md)。
> 本文件仅作为历史 Caddy 蓝绿部署（`OPS_DEPLOY_PROFILE=legacy`）兼容说明，
> 不要对当前生产执行 `scripts/install-server.sh` 或迁移到本方案的槽位结构。

目标架构：香港地域 ECS、私有 OSS、Caddy HTTPS、蓝绿 Web 槽位、独立单 Worker、SQLite 每日备份。已完成的直播结果、同步中英文字幕、弹幕、剪辑和 AI 封面下载公开可见；提交任务、新建剪辑和为历史直播触发英文翻译需要邀请账号，Seedream 封面生成、改字、换版和用于成片仅允许管理员。生产模板把剪辑与 AI 封面限制为单并发、每段最长 10 分钟，临时 HLS、FFmpeg 或 OSS 错误自动重试 3 次。

## 1. 云资源

1. 在中国香港创建 Ubuntu 24.04 ECS，建议至少 2 vCPU / 2 GiB、40 GiB ESSD、按量付费和按使用流量公网带宽。2 GiB 规格应额外配置 2 GiB Swap。
2. 安全组仅开放：
   - TCP 22：限制为管理员当前公网 IP。
   - TCP 80、443：`0.0.0.0/0` 和 `::/0`。
   - 不开放 8000；应用只监听 `127.0.0.1`。
3. 在香港地域创建私有 OSS Bucket，并保持“阻止公共访问”开启。
4. 只给临时音频前缀 `pocket48-summarizer/` 设置 1 天生命周期规则。不要让该规则覆盖永久剪辑和 AI 封面前缀 `pocket48-clips/`。
5. 创建专用 RAM 用户，仅授予上述两个 Bucket 前缀的 `oss:PutObject`、`oss:GetObject` 和 `oss:DeleteObject`。不要使用主账号 AccessKey。

香港 ECS 不要求 ICP 备案。Cloudflare 记录使用 DNS only，由 Caddy 直接终止 TLS。

## 2. 安装

在 ECS 上：

```bash
sudo git clone https://github.com/RuokeZhang/pocket48-summarizer.git \
  /opt/pocket48-summarizer
sudo /opt/pocket48-summarizer/scripts/install-server.sh
sudoedit /etc/pocket48-summarizer/app.env
```

安装脚本会安装 FFmpeg/ffprobe、`fonts-noto-cjk`、
`fonts-lxgw-wenkai` 和 Ubuntu 24.04 官方
`fonts-noto-color-emoji=2.042-1`。包含 emoji 的字幕、弹幕卡片和手动
封面标题会由 Pillow 渲染为透明 RGBA 图集，再按事件时间交给 FFmpeg
合成；部署会实际检查普通 emoji、ZWJ 家庭、国旗、键帽和肤色序列。
填写 OSS、DashScope 和 LLM 凭证。要启用管理员
AI 封面，再填写 Ark 的 `ARK_API_KEY` 和控制台显示的实际
`ARK_SEEDREAM_MODEL`；不要猜测或把它们提交到仓库。未配置时普通总结和
剪辑继续可用，封面面板会明确显示 Seedream 尚未启用。
`ALIYUN_OSS_ENDPOINT` 使用香港内网 Endpoint 上传；
`ALIYUN_OSS_PUBLIC_ENDPOINT` 必须使用公网 Endpoint，供 DashScope
和浏览器读取短期签名 URL。剪辑上传到独立的
`ALIYUN_OSS_CLIP_PREFIX`，不要为该前缀配置自动过期。

房间上麦监控使用一个独立的 `pocket48-voice-monitor.service`，在同一
进程内并发运行杨晔 primary 任务以及王睿琦、杨冰怡命名任务；任一目标的
长时间录音不会阻塞其他目标继续每 60 秒轮询。附加目标只提交 member ID，
服务会使用生产凭证动态解析当前 channel/server，不猜测 server ID。三个
目标都空闲时总 API 负载约为每分钟 3 次请求。目标 ID 和
单次 4 小时/2 GiB、历史总量 20 GiB 和磁盘预留 5 GiB 的安全上限
来自仓库内不含秘密且由 release 管理的
`deploy/room-voice-target.env`；token 和动态 `pa` 种子只写入
`/var/lib/pocket48-summarizer/private/` 的 `0600` 文件。首次部署后
服务会以 `waiting_credentials` 保持就绪。`/room-voice` 对所有访客公开，
展示三个目标的脱敏状态和最近安全完成的本地 MP3 分段，并允许浏览器播放或
下载；录音结束后 Worker 还会抓取同期公开文字留言，与字幕按连续播放时间
同步展示。数据库只保存公开昵称、文字、发送时间和相对录音时间，不保存粉丝
用户 ID 或账号画像字段。旧 `/admin/room-voice` 地址只重定向到该页面。只有站点用户名大小写
折叠后精确等于 `ruoke` 的已登录用户可看到并提交短信/验证码维护表单，其他
用户（包括其他管理员）由服务端拒绝。成功后 monitor 会热加载凭证，无需
SSH 或重启服务。该登录会让同一账号的官方手机 App 退出，手机 App 再登录
也会使 monitor 凭证失效。

发布仍只切换一个 systemd 服务，但 readiness gate 会解析仓库 target
文件并检查 primary 以及每个命名目标的独立状态文件；任一状态报告
`configuration_error` 都会失败。回滚到未声明额外目标的旧 release 时
只要求 primary readiness。

首个真实上麦流出现前无法预先知道 CDN 主机，因此生产 target 文件显式
允许仅解析到全局公网地址、且端口为 1935/443 的 RTMP/RTMPS 主机；
FFmpeg 同时只启用 `tcp,tls,rtmp,rtmps` 协议。首次采集后应把脱敏状态
中显示的主机加入 `POCKET48_VOICE_STREAM_HOSTS`，再在后续 release 中
关闭公网主机回退。

AI 封面会把 MARK 原始帧临时写入该私有前缀，并向 Ark 提供短期签名
HTTPS URL；生成结束后应用删除临时帧，长期保留两种比例的无文字背景和
最终叠字 PNG。Ark Key、签名 URL 和 OSS 对象 Key 不会发送到浏览器。
首版固定使用 `AI_COVER_CONCURRENCY=1`，推荐保持默认的
1440×2560 与 2560×1440 尺寸。

首次发布带烧录字幕的剪辑功能前，确认生产依赖：

```bash
sudo apt-get update
sudo apt-get install -y fontconfig fonts-lxgw-wenkai fonts-noto-cjk \
  fonts-noto-color-emoji=2.042-1
ffprobe -version
ffmpeg -hide_banner -filters | grep -E '(^|[[:space:]])ass([[:space:]]|$)'
fc-match 'Noto Sans CJK SC'
fc-match 'Noto Serif CJK SC'
fc-match 'LXGW WenKai'
fc-match 'Noto Color Emoji'
```

`MAX_REPLAY_HOURS=0` 表示不设置回放小时上限。若已有服务器配置仍为 `3`，部署新版本前需要在 `/etc/pocket48-summarizer/app.env` 中改为 `0`。

环境文件权限默认为 `root:pocket48 0640`。不要把它复制进 Git 仓库或粘贴到日志。

## 3. 迁移本机已有结果

先停止本机正在写数据库的应用，再用 SQLite 在线备份生成单文件快照：

```bash
cd /Users/roxzhang/Desktop/pocket48-summarizer
sqlite3 data/pocket48.sqlite3 \
  ".backup '/tmp/pocket48-production.sqlite3'"
scp /tmp/pocket48-production.sqlite3 root@<ECS_IP>:/tmp/
```

在 ECS 上安装快照：

```bash
sudo systemctl stop pocket48-worker 'pocket48-web@*'
sudo install -m 0600 -o pocket48 -g pocket48 \
  /tmp/pocket48-production.sqlite3 \
  /var/lib/pocket48-summarizer/pocket48.sqlite3
sudo rm -f /tmp/pocket48-production.sqlite3
```

不要直接复制活动数据库旁的 `-wal` / `-shm` 文件。历史 `completed` 任务在新服务启动后会自动成为公开结果。已有剪辑如需保留，可另外同步 `data/clips/` 到 `/var/lib/pocket48-summarizer/clips/`；服务启动后会把这些旧剪辑上传到私有 OSS，写入数据库记录并删除 ECS 本地副本。

## 4. 创建邀请账号

命令会从安全终端读取密码，不把密码放进 shell 参数：

```bash
sudo -u pocket48 bash -c '
  set -a
  source /etc/pocket48-summarizer/app.env
  set +a
  active=$(cat /var/lib/pocket48-summarizer/deploy/active-slot)
  exec /opt/pocket48-summarizer-slots/$active/.venv/bin/pocket48-users \
    create --username admin --admin
'
```

普通邀请账号去掉 `--admin`。所有有效邀请账号都能提交任务和剪辑公开结果；管理员还可查看所有未完成任务。管理命令还支持 `list`、`reset-password`、`enable` 和 `disable`。

## 5. DNS、启动与验证

生产公网域名统一来自仓库内 `deploy/domain.env` 的 `PUBLIC_DOMAIN`（当前为
`api.snh48stats.top`），`PUBLIC_BASE_URL` 为对应的 HTTPS 地址。
`deploy/app.env.example` 的 `TRUSTED_HOSTS`、`deploy/Caddyfile` 的站点块、
部署/回滚健康检查以及 `deploy-production.yml` 的默认 URL 必须与它保持一致，
可用 `python3 scripts/check_deployment_config.py` 校验。把该域名的 DNS only
A 记录指向 ECS 公网 IP。确认解析生效后，从管理 checkout 创建第一个 release：

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable --now pocket48-summarizer-backup.timer
sudo systemctl enable --now caddy
sudo /opt/pocket48-summarizer/scripts/deploy-release.sh HEAD
curl --fail --proto '=https' --tlsv1.2 https://api.snh48stats.top/healthz
```

历史域名 `p48.ruokezhang.com` 已不再由当前部署、健康检查和监控使用；仅在
需要兼容旧链接时才由所有者显式决定是否增加 DNS/`TRUSTED_HOSTS` 兼容入口。
`scripts/check_deployment_config.py` 会拒绝把旧域名重新写回现行部署配置。

浏览器未登录时应看到最近公开结果和已有剪辑下载，并能打开剪辑编辑器体验设置但不能提交导出；普通账号可提交剪辑，但 AI 封面操作保持禁用。管理员应能在保留片段内 MARK 一个画面，填写封面文字并按需修改提示词，生成独立的 16:9 和 4:3 横屏 PNG；文字由模型直接绘制，改字或改提示词都会发起一次新的付费生成。16:9 可用于横屏成片第 0 帧，4:3 仅供下载。

## 6. 蓝绿发布与回滚

发布脚本把指定 Git ref 安装到独立 release/venv，启动备用 Web 槽并检查健康，然后通过 Caddy reload 原子切流量。发布期间已有页面和下载保持可用；新剪辑、边界分析和 AI 封面写操作会短暂返回维护提示。脚本先取得剪辑操作锁，再同时排空旧 `video_clips`、新 `video_clip_exports` 的运行任务，以及 `ai_cover_generations` 的排队/运行任务，避免在 FFmpeg、静音分析、付费 Seedream 请求或本地叠字期间切槽。独立 Worker 会在当前直播任务、上麦录音 ASR/总结任务、同期公开留言任务或字幕翻译任务结束后切换，新任务可继续排队。Worker 每次启动都会回收租约已过期的卡死任务、上麦处理任务、留言任务和翻译任务并重新排队；任务已持久化的 DashScope ID、ASR 结果、总结分块、公开留言和英文字幕片段会继续复用，不会从头重复提交。独立房间上麦 monitor 也会切换到同一 release；若发布时正在录音，SIGINT 会先保留已完成分段，新进程随后可以继续采集仍在进行的同一条流。

推荐使用手动触发的 GitHub Actions 工作流。一次性初始化会生成独立部署密钥；该密钥在服务器端绑定强制命令，只能部署已经进入 `origin/main` 的完整提交 SHA，不能打开任意 root shell，也不会把现有管理员 SSH 私钥上传到 GitHub：

```bash
cd /Users/roxzhang/Desktop/pocket48-summarizer
./scripts/bootstrap-github-actions-deploy.sh
```

该命令会完成初始化、触发第一次发布，并在终端等待 GitHub Actions 结束。只初始化而不立即发布时可设置 `SKIP_INITIAL_DEPLOY=true`。

之后可在 GitHub 的 **Actions → Deploy production → Run workflow** 点击发布，或运行：

```bash
gh workflow run deploy-production.yml \
  --repo RuokeZhang/pocket48-summarizer \
  --ref main
gh run watch --repo RuokeZhang/pocket48-summarizer
```

工作流会先执行完整离线测试、`scripts/check_deployment_config.py` 与域名一致性检查，再通过受限密钥部署同一个提交，最后检查生产健康状态、迁移表和旧剪辑回填。仓库 `production` Environment 可按需增加 required reviewers，部署并发固定为一个且不会取消正在执行的发布。Environment URL 默认使用 `https://api.snh48stats.top`，如需变更由仓库变量 `PRODUCTION_URL`（必须 HTTPS）覆盖，并与 `deploy/domain.env`、`TRUSTED_HOSTS` 同步。

```bash
cd /opt/pocket48-summarizer
sudo git fetch origin
sudo git pull --ff-only
sudo ./scripts/deploy-release.sh origin/main
```

健康检查失败时脚本不会切流量。需要回到上一 Web release：

```bash
sudo /opt/pocket48-summarizer/scripts/rollback-release.sh
```

Migration 必须采用 expand/contract：发布时只新增兼容字段或表，不能在旧 Web/Worker 仍运行时删除或改名。Release 目录位于 `/opt/pocket48-summarizer-releases/`，不要删除 blue、green 或 Worker symlink 当前引用的目录。

## 7. 运维

在 `/etc/pocket48-summarizer/app.env` 设置 `REPLAY_WATCH_MEMBER_ID=407126`
并发布后，独立 Worker 会每 24 小时检查一次杨晔的公开回放。首次启用时间
作为开播时间下限，不批量补跑旧历史；停机后的第一次到期检查会补查这一
时间下限之后的回放。直播 ID 沿用全局去重，尚未就绪的回放次日再查。
新任务自动执行原有 ASR、总结和英文翻译，会使用已配置的付费 API。
检查在 Worker 任务间隙执行，长任务可能推迟检查；网络失败会记录错误码，
下一次每日检查重试，不影响原有任务队列。`replay_watch_state` 保存启用、
最近尝试、最近成功时间（UTC 毫秒）及错误码。取消环境变量可关闭自动检查。

```bash
sudo systemctl status 'pocket48-web@*' pocket48-worker \
  pocket48-voice-monitor caddy
sudo journalctl -u pocket48-worker -n 200 --no-pager
sudo journalctl -u pocket48-voice-monitor -n 200 --no-pager
sudo systemctl list-timers pocket48-summarizer-backup.timer
sudo ls -lh /var/backups/pocket48-summarizer
```

备份保留 14 天；成功备份会在备份目录写入 `last-success.json`（含 integrity/size/sha256）供监控校验。`active-slot` 和 `previous-slot` 位于 `/var/lib/pocket48-summarizer/deploy/`；Caddy 当前上游位于 `/etc/caddy/pocket48-upstream.caddy`。

监控告警、备份恢复与回滚的完整步骤、阈值（默认值待所有者确认）、负责人占位和演练命令见 [OPERATIONS-RUNBOOK.md](OPERATIONS-RUNBOOK.md)。`install-server.sh` 会安装 `pocket48-ops-monitor.service`/`timer` 与 `/etc/pocket48-summarizer/ops-monitor.env`（不自动启用 timer，需所有者配置 webhook、owner、metrics token 后手动启用）。

## 8. 移动 Worker 部署与运行

`pocket48-worker` 默认 `WORKER_MODE=all`，保持生产原有行为：运行 Web `DurableWorker`、已启用的年报/翻牌 Worker，并在 `MOBILE_API_ENABLED=true` 且移动 OSS/适配器配置完整时同一进程启动 `MobileWorker`。可通过环境变量选择角色：

| `WORKER_MODE` | 行为 | 配置要求 |
|---|---|---|
| `all`（默认） | Web `DurableWorker` + 已启用 Web 辅助 Worker + 已配置的 `MobileWorker` | 完整 Web 处理配置 |
| `web` | 仅 Web `DurableWorker` 与辅助 Worker，不启动 `MobileWorker` | 完整 Web 处理配置 |
| `mobile` | 仅 `MobileWorker`，不创建/不启动旧 Web `DurableWorker` | `MOBILE_API_ENABLED=true`、`AUTH_REQUIRED=true`、`MOBILE_OSS_VERIFIED=true` 及经校验的移动 OSS 配置；启用分析时另需有效的 DashScope/LLM 配置 |

专用入口：`pocket48-mobile-worker`（或 `python -m pocket48_summarizer.worker_cli` 配合 `WORKER_MODE=mobile`）始终以移动独立模式启动。隔离联调配置 `deploy/mobile-integration.env.example` 已设置 `WORKER_MODE=mobile`。Worker 必须与 API 使用同一份 `.env`（相同 `DATA_DIR`/`DATABASE_NAME`/`MAINTENANCE_DIR`），两者都通过同一 `Settings` 与 `create_mobile_service` 装配，共享同一个 SQLite 数据库与预算账本。

API 进程 `pocket48-summarizer` 永远不会启动 `MobileWorker`；即使 `ENABLE_WORKER=true`，API 也只启动旧 Web `DurableWorker`，移动分析只能由独立 Worker 进程执行，避免第二个处理实例。移动 Worker 缺少 OSS/分析配置、账本完整性校验失败或锁被占用时会启动失败、记录错误并以非零退出码结束，不会写入 ready 标记。

生命周期与单实例约束：

- 启动：初始化数据库迁移、装配移动服务、`budget.recover_after_restart` 冻结上次中断遗留的 `calling` 调用（已有 `remote_id` 的 ASR 提交仅继续轮询同一任务，不重新提交），随后启动清理循环与（启用分析时）任务循环。
- 单实例：`MobileWorker.start()` 对 `MAINTENANCE_DIR/mobile-worker-instance.lock` 获取非阻塞排他 `flock`；同配置第二个实例立即失败（`Another MobileWorker instance is already running`，退出码 1），且不会覆盖/删除正在运行的 ready 标记。数据库 `mobile_slots` 租约继续保证同一时刻只有一个任务被领取。
- Ready：仅在锁获取和 `worker.start()` 成功后原子写入 `MAINTENANCE_DIR/mobile-worker-ready`（内容为 release 工作目录），SIGINT/SIGTERM 正常退出、启动失败或后台任务意外退出时由本进程清理（仅删除内容匹配的标记）。Web Worker 继续使用 `worker-ready`。
- 信号：SIGINT/SIGTERM 触发 `stop_event`，取消并等待后台任务、释放锁、清理 ready 后以 0 退出；后台循环任务意外结束由 `MobileWorker.wait()` 抛出错误，主进程清理后以 1 退出，适合 systemd `Restart=on-failure`。
- 重启不重放：已写入 `mobile_budget_calls`/节点/块调用记录的付费请求不会再发；`calling` 预算调用在重启时转为 `unknown` 冻结，不自动释放或重新提交。

## 9. HTTPS 反向代理安全配置

- 默认 `APP_HOST=127.0.0.1`；非回环绑定必须同时设置 `ALLOW_REMOTE_BIND=true`。Client 不得直接公网访问 API 端口，生产只开放 Caddy 的 80/443。Worker 不监听任何端口。
- API 入口以 `proxy_headers=False` 启动 uvicorn，关闭 uvicorn 对 `X-Forwarded-Proto`/`X-Forwarded-For` 的隐式信任；由 `TrustedProxyMiddleware` 按显式 `TRUSTED_PROXY_IPS` 白名单处理转发头。该配置为逗号分隔的 IP 或 CIDR（不带通配符；含 `/0` 或非法值会在配置校验阶段拒绝）。空值（默认）表示不信任任何转发头。
- 只有连接对端地址命中 `TRUSTED_PROXY_IPS` 时：单个 `X-Forwarded-Proto: http|https` 才改变 ASGI 协议；重复 `X-Forwarded-Proto` 头、逗号拼接值或其他值一律忽略并保持连接本身协议。单个 `X-Forwarded-For` 头的最右有效 IP 会成为 `request.client`（用于移动登录限流）；非法值、重复头忽略。标准 `Forwarded` 头不被信任。
- 移动 API 要求有效 HTTPS（`https_required`）。明文直连即使伪造 `X-Forwarded-Proto: https`，因对端不在白名单仍返回 `403 https_required`；可信代理缺失转发头时明文请求也返回 `403`。
- 生产部署迁移：当前 Caddy 与本机 API 同机，`deploy/app.env.example` 已设置 `TRUSTED_PROXY_IPS=127.0.0.1`。升级到本版本前，必须先在 `/etc/pocket48-summarizer/app.env` 显式加入该值与 `WORKER_MODE=all`（或显式 `web`），否则真实客户端 IP 恢复与移动 HTTPS 判定会按未信任处理。禁止使用 `*` 或 `0.0.0.0/0`。
- Host 校验：`TRUSTED_HOSTS` 为显式主机白名单，配置中出现 `*` 会被拒绝并导致启动失败；`Host: evil.example` 在任何代理头处理前返回 400。生产模板保留 `api.snh48stats.top,127.0.0.1,localhost`，公网主机必须与 `deploy/domain.env` 的 `PUBLIC_DOMAIN` 一致。
- Cookie：`AUTH_REQUIRED=true` 且 `APP_HOST` 非回环时必须设置 `SESSION_COOKIE_SECURE=true`，否则配置校验失败。Web 登录的 session/CSRF Cookie 按 `SESSION_COOKIE_SECURE` 设置 `Secure`（session 另含 `HttpOnly`、`SameSite=Lax`）；本地回环开发可显式使用非 Secure。移动端使用 Bearer Token，不使用 Cookie。
- TLS 证书校验：应用不提供关闭证书校验的开关；HTTPS 由生产 Caddy 或可信反代终止，必须使用有效证书。`/tmp` 本地自签测试证书仅用于隔离测试，不得用于生产。
- 安全假设与残余风险：IP 白名单信任“来自该地址的本机进程”。API 端口必须只绑定回环并由本机可信反代访问；若同机存在不可信进程能直连 API 并伪造 `X-Forwarded-Proto`，需要改用独立代理源地址/网络命名空间或防火墙隔离。

## 10. Mobile Preflight 与 WAL 一致性

`scripts/mobile-preflight.sh` 是只读安全门禁（不重启、不改配置）；现由同目录 `scripts/mobile_preflight.py` 执行 SQLite 检查（优先使用 release `.venv/bin/python`，否则 `python3`，可用 `MOBILE_PREFLIGHT_PYTHON` 指定）。退出码：0 安全；2 存在活动任务、租约、未决付费调用或账本 fail_closed；3 数据库缺失/不可读/被锁/损坏/不是 Pocket48 数据库/预算账本不一致；64 参数错误；69 缺少 `python3`。

WAL 与并发行为：

- 使用 SQLite URI `mode=ro` 只读连接、`PRAGMA query_only=ON` 与 `BEGIN` 建立单一读快照，通过 SQLite 读取已提交的 WAL 帧，包含主库未 checkpoint 的数据；不删除 `-wal`/`-shm`，不强制 checkpoint，不把读取失败或数据库锁定当作 0。
- 未提交事务中的活动任务不会出现在快照中（符合隔离语义）；已提交的活动任务在并发写入期间仍会被检测为不安全。`busy_timeout=2000ms`，锁超时或任何 SQLite 错误均按退出码 3 fail closed。
- 在干净关闭的 WAL 数据库上只读打开可能在可写目录生成空的 `-shm/-wal` 侧文件（SQLite WAL 读取机制）；主数据库文件字节保持不变。`Database.initialize()` 已显式关闭迁移连接，使正常运行结束时可完成 checkpoint。
- 检查范围：`schema_migrations` 必须已包含 043 迁移记录；缺少 043 的旧数据库（含仅迁移到 042）一律 exit 3 fail closed，不能用缺少预算表推断预算为零，且 Preflight 不执行自动迁移。`mobile_jobs` 活动状态与未过期租约；`mobile_stages` 的 `submitting/submitted/unknown`；`mobile_summary_nodes` 与 `mobile_highlight_calls` 的 `calling/unknown`；`mobile_budget_calls` 的 `calling/unknown`。038–041 的可选表不存在（早于对应迁移但已具备 043 的异常库）仍输出 `=absent` 而不计为活动。
- 预算账本一致性：043 已应用时 `mobile_budget`/`mobile_budget_calls` 必须同时存在，否则 exit 3；存在账本行时校验 `CNY`、正整数限额、非负计数及 `calling.reserved=ledger.reserved`、`unknown.reserved=ledger.unknown`、`settled.actual=ledger.spent`；不一致返回 3，`guard_state='ok'` 以外返回 2。迁移 043 后尚未初始化的空账本表（无账本行且无调用）允许通过（应用启动会创建并校验账本）；有调用但缺账本行返回 3。
- 实例路径防误判：要求 `schema_migrations` 有记录且存在 `users` 核心表，否则按“不是初始化的 Pocket48 数据库/错误路径”返回 3。`--first-deploy` 仅接受缺失文件、空文件或未初始化空库，不会隐藏已有活动工作。
- API 与 Worker 共享同一 WAL 数据库；连接先设置 `busy_timeout=10000` 再设置其他 PRAGMA，写入使用 `BEGIN IMMEDIATE`。部署/切换槽位前仍需保证服务空闲或按脚本退出码等待排空。

## 11. 移动 AI 按任务计费

常规模式下，登录用户可直接提交分析，无需管理员发放授权批次。API 和独立 Worker 使用相同版本和配置。

```ini
MOBILE_SINGLE_JOB_GATE_ENABLED=false
MOBILE_BUDGET_CNY=5
```

每个新任务独立获得 ¥5 额度。转写、摘要、高光、重试和同一任务内的重新扫描共用额度。已结算、调用中和结果未知的费用均计入该任务。历史累计消费仅用于审计，不会扣减新任务额度。单次调用的保守报价超过任务剩余额度时，服务会在发起请求前拒绝调用。

不限制任务总数、每日消费总额或每账号提交次数。所有已登录且能访问移动 AI 的用户都能产生费用。保留账号隔离、幂等、文件与模型输入校验、故障恢复和异常费用告警。

从旧版升级时，先排空任务并备份配置与数据库，再部署包含按任务计费逻辑的版本。将上述配置写入 API 和 Worker 共用的环境文件，可删除旧的 `MOBILE_AUTHORIZATION_POLICY`。重启两个服务，核对进程环境及 Worker 心跳，等健康检查通过。无需修改历史授权或账本。旧版本直接关闭授权开关会使用累计预算，不能实现此行为。回滚前先停止新任务并排空队列，避免旧版要求新任务具有历史授权。

### 旧版授权模式兼容说明

仅显式配置 `MOBILE_SINGLE_JOB_GATE_ENABLED=true` 的旧部署继续使用下述流程。常规模式跳过本节。

`MOBILE_AUTHORIZATION_POLICY` 选择授权来源（默认 `g4b-one-job-v1` 保持历史行为）：

- `g4b-one-job-v1`：沿用 Migration 044 的单行表 `mobile_g4b_authorization`，实现与下方历史说明完全一致。
- `g4b-multi-grant-v2`：使用 Migration 046 的可审计多批次表 `mobile_authorization_grants`，每个批次（generation 单调递增）只允许消费一个任务；历史 044 表及已消费记录原样保留，不得删除或重置。管理员只能通过 `scripts/mobile_authorize.py`（dry-run 默认、`--confirm` 生效、身份/依据/预算上限/有效期/幂等键校验）发放或撤销批次，没有无条件重置的 HTTP API。迁移未完成、授权缺失/损坏/过期/已消费/已撤销、范围不匹配、恢复安全门禁生效、预算账本异常或存在未知冻结费用时，创建任务一律 fail closed。

多批次模型的完整审计、迁移、威胁分析、生产升级/回滚与单次 ¥5 授权操作手册见 `docs/management/g4b-multi-batch-authorization/IMPLEMENTATION-AND-OPERATIONS.md`。

- **授权记录**：`mobile_g4b_authorization` 单行表（`id=1`、`policy='g4b-one-job-v1'`、`state` 为 `available`/`consumed`、`job_id`/`owner_id`/`claimed_ms`）。Migration 044 建表并种入唯一的 `available` 记录；该状态与 `mobile_jobs` 生命周期彻底分离，不依赖 active job 数量。
- **创建流程**：`POST /api/mobile/v1/analysis-jobs` 在同一 `BEGIN IMMEDIATE` 事务内先做幂等键重放判定；新请求通过上传/参数校验后执行 `UPDATE ... WHERE id=1 AND state='available'` 原子消费授权并写入 `job_id`，再插入 Job。仅一个并发请求能成功；其余得到 `409 one_job_limit_reached`（拒绝请求的幂等记录/上传绑定随事务回滚）。
- **重放**：同一 `Idempotency-Key` 同 payload 重放仍返回原 Job（并校验授权记录确为同一 Job）；同键不同 payload 仍为 `409 idempotency_conflict`。
- **不可绕过**：不同幂等键、新上传、Job 完成/失败/取消/unknown 后的新请求均被拒绝；删除或改写 Job ID、删除幂等记录不会恢复授权（授权行保持 `consumed`）。API/Worker 重启仅从 SQLite 重新读取，不会清除授权。
- **FAIL CLOSED**：授权表/行缺失、列结构损坏、policy/state 非法、`available` 却已有历史 Job、`consumed` 指向不存在或 owner 不匹配的 Job，均返回 `503 authorization_gate_unavailable` 并拒绝创建（不自动修复/重置）。创建请求返回 `409 one_job_limit_reached` 表示授权已被合法消费。
- **预算不变**：账本仍为 `mobile_budget` 单行（CNY 5.00 / 5,000,000 micros，`MOBILE_BUDGET_CNY` 硬上限仍为 ¥5）与 `mobile_budget_calls`；授权门禁不修改、清理或重置历史支出、预占或未知费用。多批次模式下每个授权批次是**单次任务上限**（`max_budget_micros <= 5,000,000`），任务预留/结算按该批次上限校验而非按历史累计支出；创建/发放前仍校验账本完整性、`guard_state='ok'` 且 `unknown_micros=0`。
- **启用前检查**：迁移 044 后的新隔离库初始为 `available` 且 `mobile_jobs=0`；若启用门禁的库中已有 Job（非全新隔离库），首次创建会按状态不一致 fail closed，需重新建立全新隔离数据库。
