# 项目架构与实现

## 整体架构

本项目是一个 **FastAPI Web 应用 + 内嵌 Worker** 的单进程架构，所有后台处理都在同一个进程里完成。

```
┌─────────────────────────────────────────────────────────┐
│                    FastAPI Web 应用                       │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐  │
│  │   HTTP API   │  │  静态资源    │  │  Jinja2 模板  │  │
│  └──────────────┘  └──────────────┘  └──────────────┘  │
└─────────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────┐
│                   DurableWorker                          │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐  │
│  │  任务队列轮询 │  │  定时任务    │  │  租约恢复    │  │
│  └──────────────┘  └──────────────┘  └──────────────┘  │
└─────────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────┐
│                  ReplayPipeline                          │
│  解析回放 → 拉弹幕 → 提取音频 → ASR → 总结 → 清理        │
└─────────────────────────────────────────────────────────┘
```

## 核心组件

### 1. Web 层

**文件**: `app.py`, `routes.py`

- **FastAPI 应用**: HTTP 服务入口，挂载路由、静态资源、模板
- **路由**: 60+ 个端点，覆盖任务管理、结果查看、剪辑导出、AI 封面等
- **中间件**: `TrustedHostMiddleware` 限制访问主机
- **异常处理**: 统一捕获 `AppError`，返回结构化错误响应

### 2. Worker 层

**文件**: `worker.py`

**DurableWorker** 是一个 asyncio 协程，每 2 秒轮询一次：

```python
while not stopping:
    1. 定时任务检查（每 60 秒）
       - 自动追更（REPLAY_WATCH_MEMBER_ID）
       - 成员目录同步
       - 热词表刷新
    
    2. 领取任务（优先级从高到低）
       - 普通回放处理任务
       - 房间上麦处理任务
       - 房间留言抓取任务
       - 字幕翻译任务
    
    3. 处理任务
       - 调用 pipeline.run() 或对应处理函数
       - 失败时标记 error_retryable，自动重试
```

**关键特性**:
- **租约机制**: 任务领取后设置 `lease_expires_at`，防止重复处理
- **断点续传**: 每个阶段检查前置条件，重启后从失败点继续
- **自动重试**: 失败 5/15/60 分钟后重试，最多 3 次

### 3. Pipeline 层

**文件**: `pipeline.py`

**ReplayPipeline.run()** 处理一个回放直播的完整链路：

| 阶段 | 进度 | 操作 |
|---|---|---|
| RESOLVING | 5% | 调用 Pocket48 API 获取直播元数据 |
| FETCHING_DANMAKU | 12% | 下载 LRC 弹幕，解析结构化 |
| EXTRACTING_AUDIO | 20-28% | FFmpeg 从 HLS 提取 16kHz 单声道 MP3 |
| UPLOADING_AUDIO | 38% | 上传临时音频到私有 OSS |
| TRANSCRIBING | 45-50% | 提交 DashScope ASR 任务，轮询结果 |
| NORMALIZING_TRANSCRIPT | 68% | 生成时间戳字幕 |
| SUMMARIZING_CHUNKS | 75% | 分段调用 LLM 生成总结 |
| SUMMARIZING_FINAL | 90% | 合并分块，生成最终 Markdown |
| CLEANING_UP | 96% | 删除 OSS 临时音频和本地文件 |
| COMPLETED | 100% | 标记完成 |

**断点续传**: 每个阶段都检查 `if not job.xxx`，已完成的阶段不会重复执行。

### 4. 媒体处理层

**文件**: `media/` 目录

#### FFmpeg 封装 (`media/ffmpeg.py`)

- **音频提取**: `extract_audio()` 从 HLS 流提取音频，不落盘整段视频
- **视频剪辑**: `clip_video()` 按时间区间截取 + 烧录字幕/弹幕
- **封面提取**: `extract_cover_frame()` 提取指定时间点的帧
- **滤镜支持**: 需要 libass（`ass` 滤镜）才能烧录字幕

**关键命令结构**:
```bash
ffmpeg -ss <start> -i <HLS manifest> -t <duration>
       -vf "ass=filename='xxx.ass'"
       -c:v libx264 -preset veryfast -crf 20
       -c:a aac -b:a 128k
```

#### 字幕叠加 (`media/overlays.py`)

- **ASS 文档生成**: 将字幕、弹幕编译成 ASS 格式
- **竖屏布局**: 原视频尺寸，底部字幕 + 右侧弹幕卡片
- **横屏布局**: 1920×1080 画布，中间竖屏视频 + 左右米白画布
- **彩色 emoji**: 用 Pillow 渲染 PNG 图集，FFmpeg overlay 叠加

#### 视频剪辑 (`media/clips.py`)

**VideoClipService** 管理剪辑导出：

- **参数**: `kept_ranges`（保留区间列表）、字幕模式、弹幕开关、布局
- **幂等**: 用 `request_id` 防止重复提交
- **异步**: 创建导出记录后起 asyncio 任务，HTTP 立即返回
- **并发控制**: `CLIP_CONCURRENCY` 信号量限制并发数

**核心设计**: 不"编辑"视频，而是按时间区间重新从 HLS 截取。删除片段 = 不导出该区间。

### 5. 客户端层

**文件**: `clients/` 目录

| 客户端 | 职责 |
|---|---|
| `pocket48.py` | 调用 Pocket48 API 获取直播信息、弹幕 |
| `dashscope.py` | 提交 DashScope ASR 任务，轮询结果 |
| `llm.py` | 调用 OpenAI-compatible API 生成总结 |
| `oss_store.py` | 阿里云 OSS 上传/下载/签名 URL |
| `member_catalog.py` | 同步官方成员目录 |
| `seedream.py` | 调用火山方舟 Seedream 生成 AI 封面 |

### 6. 数据层

**文件**: `db.py`, `repository.py`, `models.py`

#### SQLite 数据库

**主要表**:
- `jobs`: 任务状态、元数据、进度
- `transcript_segments`: 时间戳字幕
- `danmaku`: 弹幕条目
- `summary_chunks`: 分段总结结果
- `video_clip_exports`: 剪辑导出记录
- `ai_cover_generations`: AI 封面生成记录

**关键特性**:
- **WAL 模式**: 支持并发读写
- **迁移机制**: `migrations/` 目录下的 SQL 文件按版本号执行
- **备份 API**: `Database.backup()` 在线备份

#### Repository 模式

**JobRepository** 封装所有数据库操作：
- 任务 CRUD
- 状态转换（`mark_completed`, `mark_failed`）
- 租约管理（`claim_next_job`, `release_owned_job`）
- 字幕/弹幕/总结的读写

## 关键流程

### 1. 用户提交任务

```
用户粘贴分享链接
  → POST /api/jobs
  → 创建 job 记录（status=queued）
  → Worker 下次轮询时领取
  → Pipeline 处理
  → 前端轮询 /api/jobs/{id}/status 显示进度
```

### 2. 视频剪辑导出

```
用户选择时间区间、字幕模式、弹幕开关
  → POST /api/jobs/{id}/clip-exports
  → 创建导出记录（独立 clip_id）
  → 异步任务：
      1. 加载字幕/弹幕
      2. 编译 ASS 文档（每个保留区间一份）
      3. FFmpeg 逐段截取 + 烧录
      4. 多段拼接
      5. 上传到永久 OSS 前缀
  → 返回签名下载 URL
```

### 3. AI 封面生成

```
管理员选择 MARK 画面
  → POST /api/jobs/{id}/ai-covers
  → 提取参考帧，上传临时 OSS
  → 调用 Seedream 生成 16:9 和 4:3 两种封面
  → 持久化结果，删除临时帧
  → 可在剪辑导出时选用
```

## 并发与性能

### 并发控制

| 组件 | 机制 | 配置 |
|---|---|---|
| Web 进程 | uvicorn 单进程多协程 | - |
| Worker | 单协程串行处理 | - |
| 剪辑导出 | asyncio.Semaphore | `CLIP_CONCURRENCY`（默认 2） |
| AI 封面 | asyncio.Semaphore | `AI_COVER_CONCURRENCY`（默认 1） |
| HLS 下载 | 并行分片 | `HLS_CONCURRENT_FRAGMENTS`（默认 16） |

### 内存消耗

| 状态 | RSS | 说明 |
|---|---|---|
| 空闲 | ~26 MB | Python + FastAPI 基线 |
| 处理任务 | 100-200 MB | 加载字幕/弹幕到内存 |
| 高并发剪辑 | 200-300 MB | 多个导出任务同时加载数据 |

**瓶颈**: 字幕/弹幕全量加载（`get_all_transcript()`, `get_all_danmaku()`）

### 推荐配置

- **最低**: 1C2G（只跑 Web，不处理任务）
- **推荐**: 2C4G（Web + Worker，处理普通直播）
- **长直播**: 4C8G（3 小时+ 直播，高并发剪辑）

## 部署架构

### 本地开发

```bash
.venv/bin/pocket48-summarizer    # Web + Worker 单进程
```

### 生产部署（ECS）

```
┌─────────────────────────────────────────┐
│           Caddy (HTTPS 终止)             │
└─────────────────────────────────────────┘
                    │
        ┌───────────┴───────────┐
        ▼                       ▼
┌──────────────┐        ┌──────────────┐
│  Web 进程    │        │  Worker 进程 │
│  (独立部署)  │        │  (独立部署)  │
└──────────────┘        └──────────────┘
        │                       │
        └───────────┬───────────┘
                    ▼
            ┌──────────────┐
            │   SQLite     │
            │  (共享存储)  │
            └──────────────┘
                    │
                    ▼
            ┌──────────────┐
            │  阿里云 OSS  │
            └──────────────┘
```

**蓝绿部署**: 两个 Web 槽位（8000/8001），Caddy 原子切流量。

## 关键技术点

### 1. FFmpeg 依赖

- **必须**: libass（`ass` 滤镜）才能烧录字幕
- **推荐**: ffmpeg-full（Homebrew）或 Ubuntu `ffmpeg` 包
- **检查**: `ffmpeg -hide_banner -filters | grep ass`

### 2. 字体要求

- **CJK**: Noto Sans CJK SC（默认）或 LXGW WenKai
- **Emoji**: Noto Color Emoji CBDT 版（非 COLRv1）
- **检查**: `fc-match "Noto Sans CJK SC"`

### 3. OSS 配置

- **ENDPOINT**: 区域地址（如 `https://oss-cn-beijing.aliyuncs.com`）
- **PUBLIC_ENDPOINT**: 公网地址（供 DashScope 拉取）
- **BUCKET**: 单独配置，不要混在 ENDPOINT 里
- **生命周期**: 临时前缀 `pocket48-summarizer/` 设 1 天过期

### 4. LLM 配置

- **兼容模式**: OpenAI-compatible API
- **推荐**: DashScope `qwen3.7-plus` + `json_schema` 格式
- **超时**: 长直播总结可能需要 10 分钟+

## 扩展点

### 新增处理阶段

1. 在 `JobStage` 枚举添加新阶段
2. 在 `ReplayPipeline.run()` 对应位置添加逻辑
3. 检查前置条件实现断点续传
4. 更新 `progress_percent` 和 `progress_message`

### 新增客户端

1. 在 `clients/` 创建新文件
2. 实现异步方法（`async def`）
3. 在 `ApplicationServices` 注册
4. 在 `build_services()` 初始化

### 新增 API 端点

1. 在 `routes.py` 添加路由
2. 使用 `require_auth()` 或 `require_admin()` 鉴权
3. 抛出 `AppError` 统一错误处理
4. 更新前端调用（`static/app.js`）

## 常见问题

### Q: 为什么剪辑导出失败报 `clip_overlay_unavailable`？

A: FFmpeg 不支持 `ass` 滤镜。需要安装带 libass 的版本（如 `ffmpeg-full`）。

### Q: 为什么 DashScope 报 `FILE_DOWNLOAD_FAILED`？

A: OSS 签名 URL 生成错误。检查 `ALIYUN_OSS_PUBLIC_ENDPOINT` 是否填了区域地址（不是 bucket 域名）。

### Q: 为什么任务一直 `queued` 没被领取？

A: Worker 可能没启动。检查日志是否有 `Application startup complete`。或者任务 `error_retryable=0` 不能自动重试，需要手动点"重试"。

### Q: 内存占用越来越高？

A: 字幕/弹幕全量加载到内存。长直播（3 小时+）可能几百 MB。考虑降低 `CLIP_CONCURRENCY` 或升级内存。

## 总结

本项目是一个**单进程、单 Worker、串行处理**的架构，适合个人或小团队使用。核心设计：

- **断点续传**: 每个阶段检查前置条件，重启后从失败点继续
- **幂等导出**: 剪辑用 `request_id` 防止重复
- **异步处理**: HTTP 立即返回，后台 asyncio 任务处理
- **远程 API**: ASR/LLM/OSS 都走远程服务，本地只做编排

生产部署时可以拆分 Web 和 Worker 为独立进程，用 SQLite 共享状态。
