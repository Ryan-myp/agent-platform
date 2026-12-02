# 口播智能体（Talking Head Agent）设计

> 目标：克隆操盘人自己的声音，用本人出镜形象，把一段口播稿生成「真人讲解」短视频，
> 并支持批量持续产出（AI 科普涨粉场景）。

## 一、为什么新增一条轨，而不是复用营销/短剧

营销轨产出的是 B-roll 混剪（场景片段 + 字幕），短剧轨产出的是分镜叙事。
口播视频的本质是「**固定出镜人把一段声音讲出来**」：画面主体是固定的出镜人，
驱动信号是**克隆音色的配音音频**，而不是文本画面提示词。二者输入结构不同，
因此新增 `talking_head` 轨，但**复用现有五阶段管线骨架**：

| 阶段 | marketin/drama | talking_head（口播） |
|---|---|---|
| script | 分拍脚本 | **口播稿**（连贯讲解词，按语义分段） |
| prompt | 视觉设定 | **出镜人设 + 场景**（形象、机位、背景、字幕风格） |
| storyboard | 分镜 | **口播分段**（每段一句/几句，含预计时长） |
| scenes | 镜头任务（图/视频提示词） | **逐段口播任务**（该段台词 + 出镜关键帧） |
| video | 文生/图生视频 | **出镜讲解视频**（半身手势底片 + 克隆配音 → 唇形对齐成片） |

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
3. 逐段按四级优先级出镜：
   - OmniHuman：人像 + 克隆音频 → 数字人成片（半身、手势、唇形齐全）；
   - **视频底片 + 本地 Wav2Lip**：默认视频模型按参考人像生成半身手势底片，
     再逐帧跟踪人脸、只替换嘴部，保留身体动作与镜头运动；
   - 静态人像 + 本地 Wav2Lip：底片模型不可用时，嘴动但身体基本不动；
   - 静态人像推近：仅链路验收，明确标记 `simulated=true`。
4. 片段按序拼接 + 烧入每段顶部屏幕文字
5. 输出成片 `asset_url`，并用 `omnihuman_segments` / `performance_segments` /
   `lipsync_segments` / `simulated` 如实标注质量档

### 4. 本地唇形与半身动作
- `tools/lipsync/wav2lip_cli.py` 运行在独立 `.venv-lipsync`，重依赖不进入 API 主进程。
- 无 `--video` 时走静态人像；有 `--video` 时按目标 fps 采样底片，每隔若干帧复检人脸，
  中间帧复用并平滑检测框，只把下半脸替换为模型结果。
- 视频底片比音频短时重复最后一帧，比音频长时截取，保证克隆配音完整。
- Wav2Lip 权重为**非商用研究许可**；当前本地方案用于效果验证，客户商用交付前需换授权模型。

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
- 真实链路验收：Grok 生成两段半身手势底片，本地 Wav2Lip 逐帧对齐配音，
  返回 `performance_segments=2`、`lip_sync=true`、`simulated=false`；
  成片为 1080×1920 / 25fps / 12.7s，抽帧确认手势、身体动作与嘴型开合均存在。
