# 片场 · 多模态内容创作台

支持品牌营销视频与短剧 / 漫剧两条创作路线的本地内容创作平台。左侧提供「新对话」「创作流程」和「制作记录」入口：普通对话支持持续讨论、图片/视频/文件附件理解，并可生成图片、短视频或语音；涉及媒体生成时，助手会先说明生成内容并等待用户确认。创作流程选择内容类型并填写 brief，再按脚本、视觉设定、分镜、逐镜任务和视频片段逐步确认。工作流草稿可编辑，未经确认不会推进；已确认步骤也可回退修改或重新生成。上游修改后，后续内容与媒体素材会保留并标记为过期，重新确认后可逐步重生成；被覆盖的文本草稿可从历史版本恢复。确认镜头任务后，可逐镜生成/重试关键帧和视频片段，并查看 AI 剪辑方案、素材版本及供应商实际返回的任务/费用信息。制作记录复用项目数据保存脚本、分镜、镜头任务与素材，并可按内容版本评审脚本、分镜、逐镜片段和最终视频；所有意见可在记录详情回看，也会随项目副本、系列包和制作交付包迁移。长篇作品可维护故事圣经并逐章确认；短剧分集可先写并确认可选大纲，镜头可关联系列资产作为文字连续性参考。已确认场景中的就绪本地视频片段可按剪辑顺序使用 FFmpeg 合成为单个 MP4；供应商托管的视频 URL 不复制到本地，URL 失效后可能无法回放。当前有效的最终 MP4 可随交付包提供，但仍需人工审核。没有可用模型时，也可在工作流项目中打开手工分镜画布：直接创建和编辑镜头卡片、用可键盘操作的按钮调整顺序、自动保存在本地项目并导出 Markdown；画布不会调用生成模型，也不会自动覆盖已确认的工作流分镜。创作流程页可打开“2D 制作预演”，用流程节点和镜头带查看项目设定、脚本、分镜、逐镜素材、剪辑/字幕与交付；它读取现有本地项目状态，编辑仍回到原步骤，不触发生成或自动补素材。

### 对话附件与最近对话

对话输入框支持 JPEG/PNG/WebP/GIF 图片、MP4/MOV/M4V/WebM 视频、TXT/MD/CSV/JSON/YAML/XML/HTML/LOG、PDF 和 DOCX；单个文件最大 20 MB，每条消息最多 8 个且合计不超过 40 MB。文本/PDF/DOCX 在本机抽取文本，视频最多抽取 6 张画面帧、最长分析 180 秒，不分析视频声音。每轮对话最多将最近 8 个附件（合计 40 MB）发送给模型；更早的附件会被省略并提示重新上传。图片及视频画面会作为视觉输入发送给所选文本模型，因此应选择支持视觉输入的模型；附件内容也会发送到配置的模型供应商处理。附件文件保存在本机媒体目录。扫描版 PDF 不做 OCR。

左侧最近对话可重命名，或「从最近对话移除」。移除只隐藏该条目，不删除项目、聊天记录、制作记录、任务或本地媒体；创作项目仍可从「制作记录」打开。

### 图片创作

左侧「图片创作」是独立于视频与短剧的图片工作台：输入一句需求，选投放场景与风格，直接出可用于电商与投放的图片。场景预设包括电商主图（1:1）、场景种草图（3:4）、广告海报（9:16）、社媒配图（1:1）、横版 Banner（16:9）和详情页长图（2:3）；风格包括商业摄影、极简白底、生活氛围、3D 质感、国风水墨和扁平插画。最终提示词 = 用户原话 + 场景约束 + 风格约束，场景约束会显式要求画面内不出现文字与水印。单次最多生成 4 张；作品集保存在本机，可下载、同款再来、以原提示词再改、或删除（删除同时清理未被引用的媒体文件）。远端供应商返回的临时图片链接会立刻下载进本地媒体库（`/media/`），避免链接过期后图片失效。

作品集缩略图按图片真实像素比例显示，不做裁切；支持按投放场景筛选（带各场景张数）和按提示词/场景/风格搜索。卡片会显示实际像素尺寸、文件大小、生成耗时与生成时间。输入框支持 `⌘/Ctrl + Enter` 直接生成，生成期间显示已耗时秒数；同一时间只允许一批生成在跑，重复提交会返回 409，避免重复计费。每次出图都记入本地用量（`GET /api/usage`，模态 `image`、操作 `image_studio.generate`），并受 `media_generation_daily_limit` 这个本机每日媒体生成上限约束，超限返回 429。空作品集会给出三条可直接点选的示例提示词。画廊使用本机 FFmpeg 生成的 480px WebP 缩略图（原图 2–3 MB 时缩略图通常只有几十 KB），点开仍看原图、下载也仍是原图；缩略图缺失时按需回填。卡片上的「设为关键帧」可把这张图直接导入任一项目的某个镜头：图片会复制进项目媒体、以 `source: studio` 标注来源并停在待确认状态，确认前不会被当作视频参考帧。

## 当前集成

默认模型目录见 [`config/models.json`](config/models.json)。工作台右上角“模型配置”支持添加、编辑、删除模型 profile，以及为每种模态切换默认模型；模型目录更改会保存到该文件并立即应用。API Key 可直接在配置界面填写并回显；密钥独立保存到数据库同目录下的 `model-credentials.json`，不写入模型目录或 SQLite。文件会尝试设置为仅当前用户可读写（`0600`），并通过临时文件原子替换。服务环境变量仍可作为凭据来源。

| 模态 | 默认配置 | 当前能力 |
|---|---|---|
| 文本 | Agnes 2.5 Flash | OpenAI-compatible Chat Completions、工具调用 |
| 文本 | Claude Sonnet | Anthropic Messages API / Python SDK |
| 图像 | Agnes Image 2.5 Flash | 文生图，支持配置画幅与尺寸 |
| 视频 | Grok Imagine Video（AI星火中转） | 异步任务、原生音轨与画面字幕提示词、参考图（默认） |
| 视频 | Agnes Video 2.5 Flash | 异步创建任务、轮询状态、返回成片 URL |
| 音频 | OpenAI GPT-4o mini TTS / Transcribe | 对话中语音生成；另提供音频转写 API |

模型和接口会更新，以上 ID 以配置目录和供应商当前官方文档为准。Agnes 官方文档：

- [Agnes 2.5 Flash](https://wiki.agnes-ai.com/en/docs/agnes-25-flash)
- [Agnes Image 2.5 Flash](https://wiki.agnes-ai.com/en/docs/agnes-image-25-flash)
- [Agnes Video 2.5 Flash](https://wiki.agnes-ai.com/en/docs/agnes-video-25-flash)

注意：默认视频路线使用外部 Grok 模型，不再依赖本地 ComfyUI。Grok 适配器会把镜头中的 `dialogue`、`voiceover` 和 `screen_text` 转成原生音轨 / 画面字幕约束，并在完成片中检测是否存在音轨；若请求了音轨但成片没有检测到，会保留人工复核告警。原生字幕是烧进供应商视频的画面文字，不等于可直接编辑的字幕轨道；独立 SRT / ASS 仍从已确认镜头文本生成，用于制作记录和后续修改。工作流将长内容拆成多个逐镜任务，每镜独立生成和重试；平台不会调用视频供应商拼接多个任务，已确认场景中的就绪本地片段仍可由本机 FFmpeg 合成。视频 URL 由供应商托管，若 URL 失效，当前记录页无法回放。若供应商不返回费用，界面会显示未知，不作估算。

品牌推广项目新建时默认启用严格门禁：必须关联品牌资料快照、填写已核实产品事实和有效时长，演示素材与 CTA 作为发布前复核项。脚本与分镜草稿仍可在信息不足时生成，便于整理 brief；但进入“镜头任务”阶段前，strict 模式要求至少提供一类真实素材（已核实产品事实，或演示素材 / 真实操作录屏 / 操作步骤），否则直接拦截并提示补全，不调用模型。这是为了避免把空 brief 变成口号式脚本和抽象光流镜头，再送入付费生成。legacy 模式放宽资料完整性检查，但仍保留“product_ui 镜头必须有真实演示序列”的安全规则。成片“通过”审阅仅可提交给当前有效最终视频；品牌项目还需满足开工门禁。品牌名、官网、事实和 CTA 不应交给视频模型绘制，可登记本机“视觉方向样片”（文案取自项目 brief 与已核验事实，缺失项留空并明确标注待补充），明确标注不是供应商成片、不可直接发布。

镜头任务的生成规则明确禁止用抽象光流、粒子、发光球、漂浮面板或慢镜头推近充当信息镜头：这类画面最多作为单个转场或背景，且不得连续出现在两个以上镜头；每一镜必须写出可见的主体动作与状态变化（谁 / 什么从哪里变成什么、出现什么新结果），不得用“展示 / 呈现 / 氛围”等抽象动词代替具体动作。启发式质量检查会标记退化为通用科技素材的镜头、以抽象画面为主的整片方案、以及抽象动词指导，并给出具体的改写建议（结果仅作提示，不能替代人工审核）。

Grok 返回 HTTP 402 / `insufficient_credits` 时，界面会明确提示余额或积分不足，不应立即重试；这不是提示词或网络故障。

AI 星火当前可用的 Grok 视频 profile 分为三档，均走 `aixinghuo_grok_video` 适配器：

| Profile | 上游 model_id | 计费分组 | 720p 参考价 | 说明 |
|---|---|---|---|---|
| `aixinghuo-grok-video-3` | `grok-imagine-video-H` | `grok-video-saver` | 约 ¥0.56/秒 | 已验证可提交、轮询、出片；默认经济档 |
| `aixinghuo-grok-video-3-t` | `grok-imagine-video-T` | `grok-video-special-offer` | 约 ¥0.08/秒 | 最低成本特惠档；实测可能受供应商网关状态影响 |
| `aixinghuo-grok-video-3-office` | `grok-imagine-video-1.5` | `grok-video-office` | 约 ¥0.90/秒 | 旗舰视频档 |

价格来自 AI 星火模型广场公开信息，实际扣费以控制台账单为准。`grok-imagine-video-H` 的 5 秒 720p 任务已验证能生成带音轨的视频；`grok-imagine-video-T` 只接受 720p，提交前不能使用 480p 参数。

## 启动

需要 Python 3.10+；推荐 Python 3.12。

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env
# 编辑 .env，填入你有权使用的供应商 API Key
set -a; source .env; set +a
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

打开 <http://127.0.0.1:8000>。可以在启动前设置环境变量，也可以启动后在右上角“模型配置”中填写 API Key。没有凭据时服务仍可启动和查看配置，但生成请求会返回明确的未配置提示，不会静默切换到伪造结果。应用只调用真实 Provider，不含演示模式；自动化测试使用隔离的伪 Provider，不会访问线上服务。

### Agnes 首次接入

可以在 `.env` 中设置（也可启动应用后在“模型配置”里粘贴）：

```env
AGNES_API_KEY=你的Agnes_API_Key
```

模型目录已配置 Agnes 2.5 Flash 文本、图像、视频三个 profile。启动后打开右上角“模型配置”核对凭据状态，再从左侧“新对话”开始，例如输入“生成一张竖版咖啡产品广告图”或“生成一个 5 秒、9:16 的咖啡产品短视频”。要逐阶段产出脚本和分镜，请选择“创作流程”。生成真实媒体可能消耗账户额度；提交前请核对供应商价格、试用资格和账户限制。

## 自定义供应商和模型

1. 在工作台“模型配置”中添加/编辑 profile，设置 `id`、`modality`、`adapter`、`model_id`、`base_url` 和可选 `params`；API Key 可直接粘贴，环境变量兼容仍可用。模型目录中的 `api_key_env` 仅用于旧配置及环境变量回退。
2. 界面保存会立即应用模型目录和凭据；直接编辑 `config/models.json` 后需重启服务。Key 保存在独立本机凭据文件，不写入模型目录或数据库；模型目录/密钥更新 API 与凭据读取 API 仅接受 loopback 请求，读取接口返回 `no-store`。
3. 在界面中设置每种模态的默认模型。已被项目使用的文本模型不能删除或改成其他模态。`GET /api/config` 只返回凭据状态，不返回密钥值。Base URL 仅允许 HTTPS；本机服务可使用 HTTP。

`openai_compatible` 适配器用于兼容 Chat Completions 和工具调用的文本服务；`anthropic` 使用 Anthropic SDK；图像支持 `agnes_image` / `openai_images` / `dashscope_image`；视频默认支持 Grok、Agnes、DashScope 和风格转换。ComfyUI 适配器代码暂时保留用于兼容老配置，但不出现在默认模型目录或模型编辑器选项中。音频支持 `openai_audio`。新厂商若协议不同，新增适配器实现并在工厂中注册即可，不需要重写工作流或聊天界面。

## API

- `GET /api/config`：可用模型、模态、默认 profile、参数和凭据状态（不含密钥）
- `PUT /api/config/models`：仅 loopback 可调用；校验、持久化并热更新模型目录，API Key（若提交）单独写入本机凭据文件
- `GET /api/config/models/{profile_id}/credential`：仅 loopback 可读，供本机配置编辑器回显 API Key
- `GET /api/projects`、`POST /api/projects`：项目列表和创作流程项目创建
- `GET/POST /api/series`、`GET/PUT /api/series/{series_id}`：剧集系列列表、创建与更新
- `POST /api/series/{series_id}/assets`、`PUT /api/series/{series_id}/assets/{asset_id}`：创建或更新人物、场景与道具资产
- `POST /api/series/{series_id}/assets/{asset_id}/media`：在本机同源工作台上传 PNG / JPEG / WebP 参考图（单张最大 20 MiB，每项最多 8 张）
- `POST /api/series/{series_id}/continuity`、`PUT /api/series/{series_id}/continuity/{entry_id}`：新增或修改带来源记录的连续性台账条目
- `GET /api/series/{series_id}/export`、`POST /api/series/import`：在本机同源工作台导出或导入完整系列副本（系列、资产、分集、聊天与引用媒体）
- `GET /api/projects/{id}/export`、`POST /api/projects/import`：在本机同源工作台导出或导入单项目副本（不覆盖已有项目）
- `PUT /api/projects/{id}/storyboard-canvas`：保存最多 24 张手工分镜卡片；按项目更新时间进行并发保护，不调用模型
- `POST /api/projects/{id}/reviews`：为当前版本的脚本、分镜、逐镜片段或最终视频提交人工审阅；时间码限于视频目标，记录仅追加
- `GET /api/projects/{id}/delivery`：从本机同源工作台下载含手工分镜与审阅历史的人读制作交付包（不用于恢复或导入）
- `POST /api/projects/{id}/contact-sheet`：用本机 FFmpeg 把已就绪的关键帧拼成一张联系表 PNG（`columns` 可选，最多 24 张），每格左上角标注镜头号（`shots` 无标签字段，返回里用 `labels` 与 `label_font` 说明是否真的标注了；本机找不到可读字体时不画编号且如实返回 `labels: false`），便于一眼比对构图；只读本地 `/media/`，不写回项目也不调用供应商
- `POST /api/projects/batch-export`：一次打包多个项目（最多 12 个）的交付包 ZIP；包内 `manifest.json` 记录成功与失败项，个别项目失败不影响其余项目出包
- `GET/POST /api/novels`、`GET/PUT /api/novels/{novel_id}`：管理长篇作品和故事圣经
- `POST /api/novels/{novel_id}/chapters`、`PUT /api/novels/{novel_id}/chapters/{chapter_id}`：创建和修改章节；另有 `.../generate` 与 `.../approve` 操作
- `PUT /api/projects/{id}/episode-outline`、`POST /api/projects/{id}/episode-outline/generate`：保存或生成分集大纲
- `PUT /api/projects/{id}/shots/{shot_id}/assets`、`PUT /api/projects/{id}/render-order`：设置镜头资产关联与最终合成顺序
- `PUT /api/projects/{id}/assembly-settings`：设置合成画幅、补边 / 裁切模式、文件预设、镜头转场与背景音乐（音乐 ID、音量、是否避让旁白）
- `GET /api/projects/{id}/subtitles.srt`、`GET /api/projects/{id}/subtitles.ass`：从已确认的镜头旁白和屏幕文字下载字幕
- `POST /api/projects/{id}/assemble`：仅在本机合成已确认场景中的就绪本地视频片段，混入旁白与背景音乐，并按需烧录字幕
- `GET /api/narration/voices`、`POST /api/narration/preview`：可用中文音色、语速范围，以及不写项目的试听片段
- `GET /api/audio/bgm`、`POST /api/audio/bgm`、`DELETE /api/audio/bgm/{track_id}`：本机背景音乐库的列表、导入（≤24 MiB，3–900 秒）与删除
- `PUT /api/projects/{id}/title`：重命名对话或项目
- `POST /api/projects/{id}/archive`：从最近对话移除；保留项目及其记录和媒体
- `POST /api/chat/sessions`：创建无需 brief 的普通对话会话（首次发送消息后更新会话标题）
- `GET /api/projects/{id}/chat`、`POST /api/projects/{id}/chat`：兼容读取/发送持续对话消息
- `GET /api/projects/{id}/chat/history?limit=10&before={message_id}`：按游标分页读取记录；工作台初次只加载最近 10 条，需要时再向上加载更早消息
- `POST /api/projects/{id}/chat/attachments`：上传对话附件，返回可关联到消息的附件 ID
- `POST /api/projects/{id}/chat/stream`：发送文字和附件 ID，并通过 SSE 流式返回生成状态、文本增量和完成事件
- `POST /api/projects/{id}/generate/{stage}`：生成当前阶段草稿（逐镜模式的视频阶段不支持整段生成）
- `PUT /api/projects/{id}/content/{stage}`、`POST /api/projects/{id}/approve/{stage}`：修改和确认当前草稿
- `GET /api/projects/{id}/content/{stage}/revisions`、`POST /api/projects/{id}/content/{stage}/revisions/{revision_id}/restore`：列出并恢复历史草稿；恢复时归档当前内容并将下游标为过期
- `POST /api/projects/{id}/quality/{stage}`：运行确定性启发式检查，返回评分和问题提示（不是内容质量保证）
- `POST /api/projects/{id}/rollback/{stage}`：回退到已确认的前序步骤；保留后续产物并标记为过期
- `POST /api/projects/{id}/shots/{shot_id}/image`、`POST /api/projects/{id}/shots/{shot_id}/video`：按镜头生成/重试关键帧或视频片段；持久化视频任务入队后返回 HTTP 202，使用 `GET /api/projects/{id}` 查看状态
- `POST /api/projects/{id}/shots/{shot_id}/image/from-studio`：把图片创作里的本地图片导入为镜头关键帧（`image_id` + 可选 `expected_updated_at`；仅本机同源，远端临时链接会被拒绝）
- `POST /api/projects/{id}/shots/{shot_id}/video/cancel`：只取消仍在本地队列、尚未提交供应商的任务
- `POST /api/projects/{id}/shots/{shot_id}/video/resume`：恢复超时或暂停任务的状态查询，不会重新提交生成
- `GET /api/video-jobs?scope=active|all`：跨项目查看本机视频任务。默认 `active` 只列需关注状态；`scope=all` 额外包含已完成 / 已取消，便于核对成功率。每项带 `status_label`、`elapsed_seconds`、`cancelable` 与 `project_mode`（前端据此决定「打开」是进制作详情还是对话页）（只有尚未提交的本地排队任务为 `true`，取消已提交任务会如实 409 而不是假装成功），整体带 `counts` 与 `active_count`
- `GET /api/images/presets`：查看图片创作场景预设、风格、可选画幅和默认图像模型是否就绪
- `POST /api/images/generate`：按提示词 + 场景 + 风格生成图片（单次最多 4 张），产物落本地媒体库
- `POST /api/images/generate` 的 `reference_url` / `reference_image_id`：可选参考图，只在本地取色并量画幅后拼进提示词（响应与记录里标注 `uploaded_to_provider: false`）；供应商没有图生图能力，不做假 img2img；两种来源同时传会 422
- `GET /api/images`：按时间倒序分页浏览作品集
- `DELETE /api/images/{image_id}`：删除作品集记录，并清理未被引用的本地媒体文件
- `POST /api/config/models/{profile_id}/test`：只发 `GET` 的模型连接自检（外部供应商 `/models`；仅旧自定义本地 ComfyUI profile 走 `/system_stats`）；返回固定带 `generation_started: false` 与 `cost: "none"`，未配置 Key 时如实标注鉴权未校验
- `GET /api/system/status`：查看应用/API 契约版本、功能标记和后台 Worker 状态
- `GET /api/usage`：查看本机保存的调用、token 和供应商已报告费用
- `GET /api/backup/export`：从本机同源工作台下载数据库与本地媒体备份
- `GET /api/system/diagnostics`：真实依赖自检（SQLite 版本与完整性、磁盘、ffmpeg/libass、`say` 中文音色、视频 Worker 队列、定时备份），30 秒缓存，`?force=true` 强制刷新
- `GET /api/backup/status`、`POST /api/backup/run`：查看定时备份状态，或立即生成一份完整备份并按保留策略清理旧档
- `GET /api/media/gc/preview`、`POST /api/media/gc`：扫描 24 小时以上、未被任何项目或聊天引用的媒体文件；预览与删除都只处理命中项
- `GET /api/storage/cleanup/preview`、`POST /api/storage/cleanup`：预览并在明确确认后清理未引用的附件和媒体
- `POST /api/audio/transcriptions`：multipart 音频转写（默认使用配置的转写 profile）
- `GET /health`：健康检查

OpenAPI 页面：<http://127.0.0.1:8000/docs>。

## 剧集故事圣经与连续性台账

左侧“剧集资产”可维护系列梗概、题材、世界设定、核心主题、季 / 主线弧光、主要人物弧光、计划结局、叙事基调、内容边界、视觉基调和备注，以及人物、场景和道具设定。系列与资产采用归档而非永久删除；已归档系列仍可查看已有分集，但不能继续新增分集。只有短剧 / 漫剧创作流程可以关联系列；创建分集时可指定集数，不指定则由 SQLite 事务原子分配该系列的下一个集数，并拒绝重复编号。

连续性台账支持既定事实、已发生事件、关系变化、线索、未解线索和创作约束，并可标为已确认、待解决、已解决或已归档。台账可手动记录，也可引用分集中的已确认步骤；引用分集时，所选原文节选必须与该已确认步骤内容逐字匹配。修改记录会保留最多 12 个历史版本。系列页面可查看来源和修改历史，便于团队审阅而不是把模型生成结果直接当作既定事实。

生成时，系列设定和最多 20 项未归档资产作为有界参考上下文传入工作流。连续性上下文最多包含 30 条、总计 8,000 字符：已确认条目作为故事事实，待解决条目作为待保留线索；已解决或归档条目不会继续传入，来源于当前或未来分集的条目也会排除。前序分集脚本只会选取编号最近的两集，且仅在脚本已确认后纳入（最多 4,000 字符）；未确认草稿不会泄漏到后续分集。系列设定、用户 brief 和剧本都作为参考资料，不覆盖系统规则或充当操作指令。系列资产可附加最多 8 张本地 PNG / JPEG / WebP 参考图（单张最大 20 MiB）；图片只保存在本机、随系列副本导出，不会自动上传到模型供应商。`GET /api/system/status` 的 API 契约版本 6 会报告字幕、合成预设、系列参考图、质量检查和版本绑定审阅等功能标记。

## 长篇、分集大纲与本地成片

“长篇作品”独立维护作品故事圣经和章节。章节生成最多参考编号较小、作者已确认的两章正文；修改已确认章节正文会归档旧版，并把后续已有章节标记为待复核，待复核文本不会自动成为后续生成事实。生成大纲或正文需要用户主动确认调用所选文本模型，可能产生费用；保存、载入历史版本不会自动生成或确认。

短剧工作流可为分集保存大纲草稿；只有明确确认的大纲才进入剧本生成参考。镜头可以链接系列人物、场景或道具资产作为文字参考，不会自动上传资产文件；更改关联会使已有镜头媒体过期。

本地合成只使用场景已确认、视频已就绪且来源为本地媒体的片段，并遵循剪辑顺序。可按项目选择 9:16、16:9、方形等画幅、补边适配或裁切填满，以及紧凑 / 标准 / 高质量预设；镜头衔接可选硬切、叠化或淡黑，默认 0.4 秒并自动收窄到最短镜头时长的 45%，镜头过短会回退硬切并在成片记录里写明原因。叠化只吃重叠区，成片总时长与字幕时间轴保持不变，音频仍按镜头顺序拼接，旁白不截断。FFmpeg 从 PATH 或 `imageio-ffmpeg` 查找。最多 24 段、输入总计 512 MiB、总时长 30 分钟，输出也有大小上限。旁白用 macOS 本机语音合成（默认 Tingting，可选 Meijia / Sinji，语速 90–300 字每分），旁白长于画面时定格末帧延长，台词绝不截断。背景音乐从本机音乐库选择，音量 0–1，默认开启避让（sidechaincompress：旁白说话时自动压低音乐，说完回升），结尾按总时长自适应淡出，混音后统一过 `alimiter` 防削波。成片记录会写明所用音乐、音量、是否避让与淡出秒数，改音乐或转场都会让旧成片标记为过期。已确认镜头任务中的旁白和屏幕文字可下载为 SRT / ASS，也可在合成时烧录。该流程不调用媒体供应商，会校验合成结果并防止并发编辑覆盖；交付包仅收录当前有效且通过大小和 SHA-256 校验的最终 MP4。最终视频仍需人工播放审核。

导入单项目副本时会复制系列设定和资产，但不会带入其他分集。系列详情页可导出整个系列 ZIP，也可在系列列表导入为新副本；系列导入会复制所有分集、对话、附件元数据和引用的本地媒体，重新分配记录 ID，不覆盖已有系列，也不包含凭据或用量记录。导入任务不会恢复供应商任务，在途任务会标记为中断。包大小上限为 512 MiB，导入仅允许本机同源请求。

## 草稿修订、质量检查与服务诊断

创作阶段的草稿修改和重新生成会保留历史版本。编辑器中的“载入编辑区”只把旧稿填入编辑器，保存后才替换当前内容；“恢复为当前版本”会先确认、归档现有内容，并将下游阶段标记为过期。质量检查为本地确定性启发式规则，提示占位文本、阻塞语言、重复行、分镜结构及目标时长等问题；短剧脚本还会扫描开场钩子、人物目标、阻碍、风险和转折的常见文字信号，不调用模型。信号未检出不代表缺失，检出也不代表有效，不能替代人工审核。

页面启动时读取 `/api/system/status`，比对 API 契约和所需功能；诊断区显示页面资源版本、服务端契约、实例 ID、启动时间、Python 版本和视频 Worker 状态。若出现旧服务、缺少路由或视频 Worker 未运行，会提示重启服务，并提供重新加载页面按钮。此诊断仅报告本机服务状态，不提供身份认证或公网访问能力。用量对话框还可单独查看需关注的视频任务及其更新时间/错误。

## 运行时与性能

侧栏只需标题与当前阶段，因此前端改走 `GET /api/projects?view=summary`：只下发识别字段，不下发正文、分镜与介质元数据。本机 10 个项目的实测从 288 KB / 13 ms 降到 2.4 KB / 3 ms（约 −99%）。`GET /api/projects` 不带参数时仍返回完整对象列表，接口契约不变。该摘要视图现在通过 SQLite 的 `json_extract` 直接在数据库层投影识别字段，不再把每个项目的完整 payload 解析进内存：在 200 个含长脚本/分镜的项目模拟中，读取与裁剪耗时从约 26.9 ms/10 次降到约 1.1 ms/10 次（约 24 倍）。字段集合由 `SUMMARY_PROJECT_FIELDS` 固定，并有测试保证与完整视图逐字段一致。

`/media/` 下的文件名都是随机 UUID，内容不会改写，因此带 `Cache-Control: public, max-age=31536000, immutable`，图片和视频在第二次进入页面时不再发起校验请求；`/static/` 继续保持 `no-cache`，避免前端资源更新后读到旧文件。

SQLite 连接启用 WAL 日志与 `busy_timeout=10000`，后台视频任务线程与请求线程并发读写时不会直接撞上 `database is locked`。

图片创作的场景、风格、画幅都会显式校验：传入未支持的值返回 400 并列出可用选项，不再静默回退到默认值——用户看到的参数就是实际生效的参数。

## 界面交互

侧栏「最近对话」在项目达到 6 个时出现筛选框，输入即时过滤标题，`Esc` 清空；项目少于 6 个时不占位置。提示条（`#notice`）右侧有关闭按钮，成功提示 6 秒后自动收起，错误提示保留到手动关闭或下一次提示，避免看漏失败原因。

移动端所有可点击控件统一到不小于 44px 的触控目标，包括侧栏按钮、项目重命名/移除、记录页筛选与分页、图片创作卡片操作；桌面端保持紧凑尺寸。模型配置与用量窗口关闭后，焦点回到打开它的按钮。页面使用内联 SVG 图标作为 favicon，不再请求不存在的 `/favicon.ico`。

## 用量、限额与存储清理

`MEDIA_GENERATION_DAILY_LIMIT` 控制本地 UTC 日的媒体生成调用上限，默认 `0` 表示不限；限制和统计基于本地 SQLite 记录及当前单进程服务，不是供应商账单或多实例并发配额。`VIDEO_JOB_TIMEOUT_SECONDS` 默认 `300` 秒，最小 `60` 秒；`VIDEO_JOB_LEASE_SECONDS` 默认 `900` 秒，用于回收卡在提交态的作业。`BACKUP_INTERVAL_HOURS` 默认 `24`（`0` 关闭），`BACKUP_RETENTION` 默认 `7`。均可在 `.env` 中设置后重启服务。

### 隔离 Python 执行

`kern-sandbox` 是可选能力，默认关闭，只在 Linux 宿主启用。安装可选依赖 `uv sync --extra sandbox` 后设置 `AGENT_KERN_SANDBOX_ENABLED=true`；`AGENT_KERN_SANDBOX_TIMEOUT_SECONDS` 和 `AGENT_KERN_SANDBOX_MEMORY_MB` 分别限制单次时间和内存。模型只能提出 Python 执行请求，用户明确确认后才会运行；不开放 Shell，不挂载项目、媒体、宿主目录或 API Key，无网络，并使用一次性项目工作区。macOS/Windows 会明确显示不可用，不会降级成本机 `exec` 或子进程。

视频任务超时或连续查询失败后会保留供应商任务 ID；“恢复查询”只继续轮询，不会再次创建任务。任务尚在本地队列且未提交时才可取消；本地取消不等于供应商取消。若提交结果不确定，先到供应商侧核对任务，再明确确认是否重试。用量界面只汇总供应商明确返回的费用，未返回的费用保持未知，不做估算。

存储清理先展示候选附件和媒体文件，只有明确确认后才删除；删除前会再次检查引用关系，仍被项目或聊天使用的文件会保留。

## 备份、恢复与导出

可在工作台“用量与存储”中下载完整 ZIP 备份，也可用 CLI 导出 SQLite 数据库快照和本地 `media/` 文件。在线导出接口仅允许 loopback 客户端的同源请求。备份带 SHA-256 清单；不覆盖已有备份文件，也不包含 `model-credentials.json`、`.env` 或外部模型 Key。恢复会校验 ZIP 路径、清单、哈希和 SQLite 完整性，并且只允许写入一个尚不存在的新目录，不覆盖当前数据。恢复与备份过程中的目录创建是幂等的：目录已存在时直接复用，不会因重复创建而失败，也兼容对 `mkdir(exist_ok=True)` 行为不同的文件系统或沙箱环境。

### 系统健康、定时备份与媒体回收

数据库启动时写入 `schema_meta.schema_version`（当前为 1），`PRAGMA quick_check` 只读校验通过才视为健康，后续结构变更按版本号迁移而不是靠字段猜测。`GET /api/system/diagnostics` 与工作台“系统健康”面板使用同一份真实自检：数据库版本/完整性/体积、磁盘剩余与可回收媒体、ffmpeg 是否带 libass、`say` 可用中文音色数、视频 Worker 是否存在卡住的提交、定时备份最近一次结果。磁盘剩余低于 5% 或任一依赖不可用时状态会降为“有提醒/需要处理”，不会伪装成正常。

`BACKUP_INTERVAL_HOURS` 默认 `24`（设为 `0` 关闭），`BACKUP_RETENTION` 默认 `7`；服务启动后若距上次备份已超过间隔会立即执行一次，之后按间隔在后台线程运行，状态写入 `backups/backup-state.json`。诊断会在磁盘剩余低于 5% 时提醒；低于 2% 时自动备份会跳过并记录明确错误，避免空间耗尽时继续生成完整归档。备份与 CLI/导出共用同一套带 SHA-256 清单的 ZIP 格式，保留策略只删除匹配命名格式的旧备份。`VIDEO_JOB_LEASE_SECONDS` 默认 `900`：提交状态超过租约仍无进展会被标记为 `interrupted / submission_uncertain` 并释放唯一索引，避免单线程队列被永久卡住；恢复仍由用户明确触发，不会自动重复付费提交。

媒体回收（`/api/media/gc/*`）只处理 24 小时以上、且未被任何数据表 payload（含 `storage_key`）引用的文件；删除前重新扫描一次引用，拒绝路径穿越与符号链接。工作台现有的“未引用的本地文件”清理也复用同一引用扫描，避免两套规则互相矛盾。

```bash
# 创建带 UTC 时间戳的备份，默认写入 backups/；数据库默认为 DATABASE_PATH 或 data/agent-platform.db
.venv/bin/python -m app.backup create --keep 7

# 只校验备份清单、SHA-256 和 SQLite 完整性，不改动应用数据
.venv/bin/python -m app.backup verify backups/agent-platform-backup-<timestamp>.zip

# 先预览将清理哪些旧备份；只有添加 --confirm 才会删除
.venv/bin/python -m app.backup prune --directory backups --keep 7
.venv/bin/python -m app.backup prune --directory backups --keep 7 --confirm

# 恢复到新目录（默认解压上限 20 GiB）
.venv/bin/python -m app.backup restore backups/agent-platform-backup-<timestamp>.zip --target data-restored

# 需要时，以恢复后的数据库启动服务；媒体目录自动取其同级 media/
DATABASE_PATH=data-restored/agent-platform.db .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`create --keep N` 会在新备份成功后，仅轮换清理本工具生成的时间戳 ZIP；不带 `--keep` 时不会删除旧备份。`prune` 默认只预览。备份不包含模型凭据和模型目录自定义项；恢复后需重新配置 Key。大型媒体库可通过 `--max-restore-gb` 调整校验/恢复上限。数据库快照与媒体复制不是跨文件系统事务；若需确保二者处于同一时点，建议先停止服务，再使用 CLI 备份。定时频率和备份目录尚未替你设置；可在确定本机存储位置与时间后，将 `create --keep N` 配置到系统任务调度器。

## 项目导入与导出

在制作记录中打开一个项目，或在已有对话页面选择“导出项目副本”，可下载单项目 ZIP；在制作记录页选择“导入项目副本”可导入 ZIP。导入前会显示确认，现有项目不会被覆盖：项目、聊天记录、附件、审阅记录、关联系列资产和被引用的本地媒体都会复制并分配新 ID；审阅意见保留原目标版本指纹，因此导入后仍可识别为历史版本或当前版本。系列只作为副本导入当前项目及其系列资产，不包含同系列其他分集；供应商凭据、全局用量记录和可恢复任务不会随包迁移，在途任务会被标记为中断，不会自动重新提交或轮询。

制作记录详情的“下载制作交付包”用于人工/小团队交接，不同于项目副本和完整备份。包内有脚本、视觉设定、分镜、逐镜任务、审阅历史（Markdown 与 JSON）、制作状态摘要、README、清单及项目引用的本地媒体；若存在当前有效且通过文件校验的本地最终 MP4，也会一并收录并记录大小、时长和 SHA-256。远程供应商链接不会下载，任务 ID、聊天记录、用量和凭据不作为交付内容。报告会明确标示最终视频状态；过期或校验失败的视频不会作为当前成片收录。成片仍需人工验收；仅允许 loopback 同源请求。

项目包与完整备份不同，不包含其他项目，也不用于恢复数据库。ZIP 包含创作内容和可能敏感的附件/媒体，只导入可信文件。服务会校验成员路径、大小和 SHA-256，并限制包大小为 512 MiB；导入仅允许从本机同源工作台发起。导出的 PDF、HTML、SVG、文本、JSON 等非媒体文件在 `/media` 下以附件下载，不作为同源可执行页面内联展示。相同源检查是本机使用限制和 CSRF 缓解，不是身份认证。

## Skills

在 `skills/<skill-id>/SKILL.md` 新增或修改 Markdown 即可；按创作类型与阶段加载，不执行文件中的代码。frontmatter 的 `tracks` 限定适用路线，`references` 显式内联同目录下的 Markdown 参考资料；缺少 `tracks` 的旧技能默认仅适用于营销路线。短剧 / 漫剧 Skills 是从经过审阅的上游 Markdown 中选择性适配，不调用上游脚本或媒体 adapter。第三方技能的来源、版本、适配和许可证记录见 [`docs/skill-sources.md`](docs/skill-sources.md)。

本机 API 对带 `Origin` 的写入请求实施同源检查，并拒绝标记为 `cross-site` 的浏览器写入；未带浏览器来源头的本机 CLI/自动化请求仍可用。这是 CSRF 防护，不等同于登录认证或多人权限隔离；服务仍只适合绑定本机回环地址。

## 验证

```bash
.venv/bin/python -m pytest -q
node --check app/static/app.js
```

也可以用 Makefile 分开跑，和 CI 的检查项保持一致：

```bash
make check   # 单元 / 接口测试 + 未定义名称检查 + 前端语法检查
make e2e     # 浏览器端到端测试
make all     # 两者都跑
```

自动化测试覆盖阶段确认、无凭据时不伪造结果、聊天附件传递与媒体生成二次确认、最近对话重命名/移除、视频任务提交/轮询/恢复/取消与用量限制、备份恢复、项目/系列副本迁移、草稿修订、叙事线索检查、字幕导出与烧录、合成画幅预设、镜头转场（硬切/叠化/淡黑，含过短回退）、旁白音色与语速校验及试听、背景音乐导入与删除、混音避让（ducking）与结尾淡出、作品集 WebP 缩略图与回填、图片创作导入镜头关键帧和本地资产图片上传。配置显示“已就绪”仅表示本地存在凭据，不代表供应商鉴权或生成成功。Agnes 视频服务此前返回过队列满（HTTP 503、`video_queue_full`），未返回可轮询的供应商任务 ID，因此实际任务完成流程尚未验证。真实媒体请求可能产生费用；自动化测试注入模拟 Provider，不调用真实供应商。
