# 口播智能体（Talking Head Agent）设计

> 目标：克隆操盘人自己的声音，用本人出镜形象，把一段口播稿生成「真人讲解」短视频，
> 并支持批量持续产出（AI 科普涨粉场景）。

## 一、为什么新增一条轨，而不是复用营销/短剧

营销轨产出的是 B-roll 混剪（场景片段 + 字幕），短剧轨产出的是分镜叙事。
口播视频的本质是「**一张脸把一段声音讲出来**」：画面主体是固定的出镜人，
驱动信号是**克隆音色的配音音频**，而不是文本画面提示词。二者输入结构不同，
因此新增 `talking_head` 轨，但**复用现有五阶段管线骨架**：

| 阶段 | marketin/drama | talking_head（口播） |
|---|---|---|
| script | 分拍脚本 | **口播稿**（连贯讲解词，按语义分段） |
| prompt | 视觉设定 | **出镜人设 + 场景**（形象、机位、背景、字幕风格） |
| storyboard | 分镜 | **口播分段**（每段一句/几句，含预计时长） |
| scenes | 镜头任务（图/视频提示词） | **逐段口播任务**（该段台词 + 出镜关键帧） |
| video | 文生/图生视频 | **数字人出镜**（关键帧 + 克隆配音 → 说话视频） |

## 二、核心新增模块

### 1. 声音克隆 `app/providers/voice_clone.py`
- `VoiceCloneProvider` 协议：
  - `clone_voice(sample: bytes, name: str) -> voice_id`
  - `synthesize(text: str, voice_id: str) -> bytes`（wav/mp3）
- 适配器：
  - `VolcengineVoiceCloneProvider`（火山引擎声音克隆 + 语音合成）
  - `LocalVoiceCloneProvider`：无 Key 时的兜底，用本机 `say` 合成（**不克隆**，仅保证管线可跑通），语音查询接口会显式标注 `simulated=true`。
- 音色档案持久化：`data/voice-profiles/<voice_id>.json`（不含原始音频外泄）。

### 2. OmniHuman 出镜视频 `app/providers/media.py`
- `OmniHumanVideoProvider`：
  - `submit_video(project)`：携带 `reference_images=[人像关键帧]` + `audio_url=[克隆配音]` → 提交异步任务
  - `poll_video(task_id)`：轮询 → 成片 URL
- 采用聚合服务通用异步任务形状：`POST {base_url}/tasks`、`GET {base_url}/tasks/{id}`，
  可对接 hiapi.ai / apimodels.app 等 OmniHuman 聚合端点，也可指向火山自建网关。

### 3. 口播编排 `app/services/talking_head.py`
串起完整链路（不依赖前端逐镜点击，支持一次调用批量出片）：
1. 读取已确认 scenes 的逐段台词
2. 逐段：克隆音色 TTS → 音频
3. 逐段：出镜关键帧 + 音频 → OmniHuman 出镜片段
4. 片段按序拼接（复用 `VideoAssemblyService` 的 ffmpeg 管线）+ 烧字幕
5. 输出成片 `asset_url` + 每段用时/成本记录

### 4. 本地兜底渲染
无火山 Key 时，`LocalTalkingHeadRenderer` 用「静态人像 + 配音 + 字幕」生成一条**可播放的视频**
（人像轻微推近 + 口播字幕），让链路在没有第三方账号时也能跑通并被肉眼验收；
真正唇形同步仍需 OmniHuman Key。

## 三、安全与成本边界（沿用现有约定）

- API Key 独立存 `model-credentials.json`，不进数据库/日志。
- 声音克隆样本只存本机媒体目录，档案只记 voice_id 与元信息。
- 视频任务**提交结果不确定时不自动重试**，避免重复扣费。
- 无凭据时明确提示「未配置」，不伪造生成结果；`simulated` 标记不可用于对外发布。

## 四、验收

- 假 provider 单测覆盖：声音克隆调用、TTS、OmniHuman 提交/轮询、口播编排、兜底渲染、
  凭据缺失的清晰报错。
- 全量 pytest 不回归。
- 端到端：用假 provider 跑通「口播稿 → 分段 → 配音 → 出镜 → 拼接」得到一条 mp4。
