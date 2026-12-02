from __future__ import annotations

STAGES: tuple[dict[str, str], ...] = (
    {"id": "script", "label": "脚本", "purpose": "把创作目标转成可审阅、可制作的脚本"},
    {"id": "prompt", "label": "视觉设定", "purpose": "确认品牌、角色、场景与整体视觉锚点"},
    {"id": "storyboard", "label": "分镜", "purpose": "把脚本拆成有节奏且保持连续性的镜头"},
    {"id": "scenes", "label": "镜头任务", "purpose": "逐镜审阅图片提示词、视频提示词与 AI 剪辑方案"},
    {"id": "video", "label": "视频片段", "purpose": "按镜头调用模型生成关键帧和视频片段，不在本地拼接"},
)

STAGE_IDS = tuple(stage["id"] for stage in STAGES)

TRACK_LABELS = {
    "marketing": "品牌营销视频",
    "drama": "短剧 / 漫剧",
}

TRACK_INSTRUCTIONS = {
    "marketing": "遵守品牌和营销内容创作要求。",
    "drama": (
        "按短剧 / 漫剧路线创作：优先让人物目标、阻力、选择、可见行动和后果推动情节；"
        "不得把脚本改写成产品广告，不强加品牌卖点或 CTA。保持人物、造型、场景、道具和状态连续。"
    ),
}

INSTRUCTIONS = {
    "script": "写一份中文短视频脚本。先确定一条清晰的内容主线，再按时间分拍；每拍标注【信息任务】【本拍新增信息】【可执行画面 / 演示】【口播】【屏幕文字】【时长】。3 秒内开场，结尾兑现开场并给出明确 CTA。每拍都必须增加不同的信息、演示或情绪变化；不得用同义句重复一个卖点或用空泛口号填时长。优先使用 brief 提供的产品事实、来源、限制和演示材料；没有真实界面素材时，不得伪造产品 UI，可用明确标注的文字卡片、实际步骤或实物动作表达。CTA 如 brief 提供则照用，否则给出一个克制、可执行的下一步。不要编造产品功效、数据、用户证言或 brief 未确认的功能。",
    "prompt": "整理可复用的项目视觉设定（visual bible），包括产品外观与不可变事实、角色/服装、场景、道具、色彩与光线、镜头质感、画幅及禁止项。描述可被逐镜提示词引用的连续性锚点；不确定的外观细节需标记待确认，不得臆造品牌标识、产品功能或真实证据。",
    "storyboard": "将已确认脚本拆成逐镜分镜。每镜给出稳定镜头编号、1–12 秒整数计划时长（常规叙事取 4–12 秒，单次动作拍可短到 1 秒）、信息任务 / 本镜新增信息、景别 / 机位、可拍摄的主体动作、口播、屏幕文字、转场、视觉连续性约束。分镜要覆盖脚本不同信息点；相邻镜头必须在信息、动作、景别或演示阶段上有可见变化，不能只换抽象背景或重复产品口号。brief 提供实际界面 / 流程 / 素材时优先展示；没有素材则不得捏造 UI。镜头数量和时长要接近 brief 目标；超过视频模型单次上限的部分要显式拆成多个镜头任务，不要假设会自动拼接。",
    "scenes": "根据已确认分镜和视觉设定，为每镜生成可独立调用图像/视频模型的任务，并生成 AI 剪辑方案。只输出一个 JSON 对象，不要 Markdown 代码围栏或额外说明。结构：{\"shots\":[{\"shot_id\":\"S01\",\"duration_seconds\":5,\"aspect_ratio\":\"9:16\",\"purpose\":\"\",\"asset_kind\":\"generated_broll|product_ui|brand_card\",\"source_note\":\"\",\"visual_description\":\"\",\"action\":\"\",\"entry_state\":\"\",\"exit_state\":\"\",\"handoff\":\"\",\"voiceover\":\"\",\"screen_text\":\"\",\"transition\":\"\",\"continuity\":\"\",\"image_prompt\":\"中文图片提示词\",\"video_prompt\":\"中文视频动作提示词\",\"negative_prompt\":\"中文排除项\"}],\"edit_plan\":{\"sequence\":[\"S01\"],\"pacing\":\"\",\"transitions\":\"\",\"music_direction\":\"\",\"sound_design\":\"\",\"subtitle_direction\":\"\",\"notes\":\"\"}}。品牌推广镜头按职责分三层：product_ui 必须使用 brief 提供的真实官网/界面/操作录屏，不得用生成画面冒充；generated_broll 只负责氛围、人物或设备补镜，不能承担产品证据；brand_card 用于品牌名、Logo 与 CTA。每个镜头 duration_seconds 必须为 1–12 的整数计划时长；image_prompt、video_prompt 和 negative_prompt 均使用中文并具体可执行，可保留必要的专名、型号、数值与画幅符号；screen_text 只能写画面上真要显示的字面文本（例如「限时 8 折」），不要写淡入/淡出、位置、时长、字号、颜色等制作说明；没有屏幕文字就留空字符串。edit_plan 仅描述镜头顺序、字幕、声音与节奏，不声称已经完成拼接或生成素材。"
}

DRAMA_INSTRUCTIONS = {
    "script": (
        "写一份可表演的中文短剧 / 漫剧脚本。围绕人物目标、阻力、选择、可见行动和后果组织场景；"
        "建立开场钩子与清楚的因果转折，写出必要对白、动作、声音和场景退出状态。"
        "不要虚构用户未提供的事实，不强加产品卖点、广告口播或 CTA。"
    ),
    "prompt": (
        "根据已确认剧本整理可复用的短剧 / 漫剧视觉设定：人物身份与造型变体、地点锚点、道具和状态、"
        "色彩 / 光线 / 媒介风格，以及有生效范围的跨镜连续性锁。镜头瞬态留给分镜；不确定的视觉事实标为待确认。"
    ),
    "storyboard": (
        "将已确认脚本拆成逐镜分镜，沿用稳定 S01、S02…编号。每镜说明剧情职责、来源、1–12 秒整数计划时长、"
        "景别 / 机位、主体动作、起点和终点、声音及连续性。每镜聚焦一个主要状态变化，时长合计尽量接近 brief；"
        "超过视频模型单次上限的部分拆成独立镜头任务，不假设会自动拼接。"
    ),
    "scenes": INSTRUCTIONS["scenes"],
}

TRACK_STAGE_INSTRUCTIONS = {
    "marketing": INSTRUCTIONS,
    "drama": DRAMA_INSTRUCTIONS,
}
