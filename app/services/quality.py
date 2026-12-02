from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from app.services.production import ScenePlanError, normalize_scene_plan
from app.stages import STAGES
from app.store import ProjectStore

_PLACEHOLDERS = re.compile(r"\b(?:TODO|TBD|FIXME)\b|待补充|待填写|待确认|[（(]待定[）)]", re.IGNORECASE)
_BLOCKING = re.compile(r"无法(?:直接|继续)?(?:撰写|生成)|信息不足.{0,20}无法|必须补充.{0,20}才能继续")
_STORY_SIGNALS = {
    "hook": re.compile(r"突(然|发)|没想到|竟然|就在.{0,16}(?!$)|发现.{0,18}(尸体|秘密|录音|线索|真相|失踪|异常)|收到.{0,16}(信|消息|电话|录音)|失踪|死亡|被困|被抓|必须.{0,16}(离开|逃|找|救|阻止)", re.IGNORECASE),
    "goal": re.compile(r"(?:想要|想|决定|必须|目标是|计划|试图|发誓|承诺|为了|要去|寻找|追查|救出|阻止).{0,36}", re.IGNORECASE),
    "obstacle": re.compile(r"但是|然而|却|阻止|拒绝|阻碍|无法|不允许|受阻|代价|威胁|失败|被迫|陷入|否则", re.IGNORECASE),
    "stakes": re.compile(r"如果.{0,40}(?:就|将|会|否则)|否则.{0,40}(?:就|将|会)|一旦.{0,40}(?:就|将|会)|失去|危及|代价|性命|生命|崩溃|暴露|毁掉|毁灭", re.IGNORECASE),
    "turn": re.compile(r"突然|没想到|原来|真相|反转|揭开|揭露|暴露|背叛|竟然|却发现|身份.{0,12}(?:是|竟)|计划.{0,12}(?:失败|被识破)", re.IGNORECASE),
}
_STORY_LABELS = {
    "hook": "开场钩子",
    "goal": "人物目标",
    "obstacle": "阻碍",
    "stakes": "风险 / 代价",
    "turn": "转折",
}
_MARKETING_INFO = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:本拍新增信息|新增信息|信息增量)\s*[：:]\s*(?:\*\*)?(.+?)\s*(?:\*\*)?$"
)
_MARKETING_VISUAL = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:画面|演示|主体动作|镜头动作)\s*[：:]\s*(.+?)\s*$"
)
_MARKETING_BEATS = ("开场钩子", "问题", "证据", "产品", "CTA")
_MARKETING_EVIDENCE_WORDS = ("证据", "演示", "功能", "模型广场", "官网", "接入步骤", "计费")
_BROLL_WORDS = ("桌面", "键盘", "手部", "手指", "氛围", "背景", "b-roll", "broll", "环境")
_STATE_CHANGE_WORDS = (
    "打开", "进入", "选择", "点击", "输入", "复制", "修改", "提交", "发送", "切换",
    "生成", "出现", "成功", "完成", "返回", "展开", "收起", "看到", "变为", "显示",
)
# Generic "tech" filler that video models fall back to when a prompt has no
# concrete subject or action. A single shot may use it as transition/background,
# but a run of such shots carries no information and reads as stock footage.
_ABSTRACT_VISUAL_WORDS = (
    "光流", "光效", "粒子", "发光球", "漂浮", "抽象", "科技背景", "数据流",
    "缓慢推近", "缓缓旋转", "光带", "能量流", "汇聚",
)
_CONCRETE_SUBJECT_WORDS = (
    "录屏", "界面", "按钮", "输入框", "官网", "页面", "键盘", "鼠标", "手指",
    "产品", "设备", "手机", "屏幕", "点击", "选择", "复制", "输入", "修改",
    "提交", "发起", "打开", "出现", "成功", "响应", "结果",
)
_VAGUE_ACTION_WORDS = ("展示", "呈现", "体现", "氛围", "表现", "描绘")


def _normalized_copy(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").casefold())


def _has_near_duplicates(values: list[str], threshold: float = 0.88) -> bool:
    normalized = [_normalized_copy(value) for value in values if _normalized_copy(value)]
    return any(
        SequenceMatcher(None, left, right).ratio() >= threshold
        for index, left in enumerate(normalized)
        for right in normalized[index + 1:]
        if min(len(left), len(right)) >= 8
    )


class QualityService:
    """Deterministic editorial checks; these are review aids, not a quality guarantee."""

    def __init__(self, store: ProjectStore):
        self.store = store

    def check(self, project_id: str, stage: str) -> dict[str, Any]:
        project = self.store.get(project_id)
        if project is None:
            raise KeyError("找不到这个创作项目。")
        if stage not in {item["id"] for item in STAGES}:
            raise ValueError("未知的创作步骤。")
        item = project.get("workflow", {}).get(stage, {})
        content = str(item.get("content") or "")
        findings: list[dict[str, str]] = []
        creative_review: dict[str, Any] | None = None

        def add(code: str, severity: str, title: str, message: str) -> None:
            findings.append({"code": code, "severity": severity, "title": title, "message": message})

        if not content.strip():
            add("empty_content", "error", "没有可检查的内容", "先生成或填写本步骤内容，再运行检查。")
        else:
            if len(content.strip()) < 40:
                add("very_short", "warning", "内容较短", "当前文本不足 40 个字符；请确认已覆盖本步骤需要的信息。")
            if _PLACEHOLDERS.search(content):
                add("placeholder", "warning", "发现待补充占位内容", "检查待确认、待填写或 TODO 标记，避免将占位文本带入后续制作。")
            if _BLOCKING.search(content):
                add("blocking_language", "warning", "可能包含阻塞说明", "文本包含信息不足或无法继续等表述；请核实是否需要补充真实信息。")
            lines = [line.strip() for line in content.splitlines() if line.strip()]
            duplicates = [line for line, count in Counter(lines).items() if count > 1 and len(line) >= 12]
            if duplicates:
                add("repeated_lines", "warning", "存在重复行", f"发现 {len(duplicates)} 条重复的非空文本行，请检查是否为有意重复。")

            if stage == "scenes":
                try:
                    plan = normalize_scene_plan(content)
                    shots = plan["shots"]
                    edit_plan = plan.get("edit_plan") or {}
                    target = int((project.get("brief") or {}).get("duration_seconds") or 0)
                    total = sum(shot["duration_seconds"] for shot in shots)
                    difference = total - target
                    if target and abs(difference) > max(5, target * 0.2):
                        direction = "多" if difference > 0 else "少"
                        delta = f"{direction} {abs(difference)} 秒（{difference / target:+.0%}）"
                        add("duration_mismatch", "warning", "镜头总时长与目标时长差异较大", f"镜头合计 {total} 秒，目标 {target} 秒，实际比目标{delta}；可调整镜头时长或目标。")
                    if any(not shot.get("purpose") for shot in shots):
                        add("missing_shot_purpose", "info", "部分镜头没有明确目的", "为镜头补充叙事或传播目的，有助于后续审阅。")
                    generated_text_risk = [
                        str(shot.get("shot_id") or "镜头")
                        for shot in shots
                        if re.search(
                            r"(?i)aixinghuo\.net|品牌名|中文字幕|logo|烧录字幕|可读文字|终端.*文字|screen.?text",
                            " ".join(
                                str(shot.get(field) or "")
                                for field in ("image_prompt", "video_prompt")
                            ),
                        )
                    ]
                    if generated_text_risk:
                        add(
                            "model_generated_text_risk",
                            "warning",
                            "画面文字交给模型生成，存在乱码风险",
                            f"{', '.join(generated_text_risk)} 的生成提示词包含品牌文字或终端文字；品牌名、域名、事实和 CTA 应由本机后期确定性排版，视频模型只生成无文字底片。",
                        )
                    if project.get("track") == "marketing" and _has_near_duplicates([
                        f"{shot.get('purpose', '')} {shot.get('visual_description', '')}" for shot in shots
                    ]):
                        add("repeated_shot_content", "warning", "镜头信息或画面可能重复", "有多个镜头的目的 / 画面描述高度相似；请确认每镜是否提供了新的功能信息、演示步骤或视觉变化。")
                    if project.get("track") == "marketing":
                        static_shots = [
                            str(shot.get("shot_id") or "镜头")
                            for shot in shots
                            if not any(
                                word in " ".join(
                                    str(shot.get(field) or "")
                                    for field in (
                                        "purpose", "visual_description", "action",
                                        "entry_state", "exit_state", "video_prompt",
                                    )
                                )
                                for word in _STATE_CHANGE_WORDS
                            )
                        ]
                        if static_shots:
                            add(
                                "marketing_shot_without_state_change",
                                "warning",
                                "部分品牌镜头缺少可见状态变化",
                                f"{', '.join(static_shots)} 的描述更像静态展示或氛围画面；"
                                "请为每镜写出动作、前后状态或可辨认的新增信息，避免整片只是缓慢推拉。",
                            )
                        abstract_shots: list[str] = []
                        for shot in shots:
                            visual_text = " ".join(
                                str(shot.get(field) or "")
                                for field in ("visual_description", "image_prompt", "video_prompt")
                            )
                            concrete_text = " ".join(
                                str(shot.get(field) or "")
                                for field in (
                                    "purpose", "visual_description", "action",
                                    "entry_state", "exit_state", "video_prompt", "image_prompt",
                                )
                            )
                            has_concrete = any(word in concrete_text for word in _CONCRETE_SUBJECT_WORDS)
                            has_abstract = any(word in visual_text for word in _ABSTRACT_VISUAL_WORDS)
                            if has_abstract and not has_concrete:
                                abstract_shots.append(str(shot.get("shot_id") or "镜头"))
                        if abstract_shots:
                            add(
                                "marketing_abstract_filler_shots",
                                "warning",
                                "部分镜头可能退化为通用科技素材",
                                f"{', '.join(abstract_shots)} 只有抽象光效 / 背景描述，没有具体主体动作或状态变化；"
                                "视频模型容易生成空洞的通用画面。请改写为真实产品操作、实物动作或可辨认的信息变化，"
                                "抽象光效最多作为单个转场或背景。",
                            )
                            if len(abstract_shots) >= max(2, len(shots) - 1):
                                add(
                                    "marketing_mostly_abstract_plan",
                                    "warning",
                                    "整支片以抽象画面为主",
                                    "绝大多数镜头缺少真实主体与信息增量，成片会像通用素材拼接；"
                                    "建议先补齐产品事实或演示素材，再重做分镜与镜头任务。",
                                )
                        vague_shots = [
                            str(shot.get("shot_id") or "镜头")
                            for shot in shots
                            if not any(
                                word in " ".join(
                                    str(shot.get(field) or "")
                                    for field in ("visual_description", "image_prompt", "video_prompt", "action")
                                )
                                for word in _STATE_CHANGE_WORDS
                            )
                            and any(
                                word in str(shot.get("purpose") or "") + str(shot.get("visual_description") or "")
                                for word in _VAGUE_ACTION_WORDS
                            )
                        ]
                        if vague_shots:
                            add(
                                "marketing_vague_visual_actions",
                                "info",
                                "画面指导使用了抽象动词",
                                f"{', '.join(vague_shots)} 用「展示 / 呈现 / 氛围」等词代替具体动作；"
                                "请把每镜改写为可拍摄的起点动作与可见结果。",
                            )
                        demo = (project.get("workflow") or {}).get("product_demo") or {}
                        rendered = demo.get("rendered_timeline") if isinstance(demo, dict) else None
                        product_ui_shots = [
                            shot for shot in shots if shot.get("asset_kind") == "product_ui"
                        ]
                        if product_ui_shots and not (
                            isinstance(rendered, dict) and rendered.get("asset_url")
                        ):
                            add(
                                "marketing_product_demo_not_rendered",
                                "warning",
                                "真实产品证据尚未生成片段",
                                "当前镜头计划包含 product_ui，但还没有从真实录屏生成可进入成片的操作片段；"
                                "请在产品演示时间线中生成证据片段后再进入最终合成。",
                            )
                        placement = str(
                            edit_plan.get("product_demo_placement") or "auto"
                        )
                        if placement == "start" and shots:
                            first_shot = shots[0]
                            first_text = " ".join(
                                str(first_shot.get(field) or "")
                                for field in ("purpose", "visual_description", "action")
                            )
                            if re.search(r"开场钩子|问题|痛点|困境", first_text):
                                add(
                                    "marketing_product_demo_too_early",
                                    "warning",
                                    "产品证据可能抢在问题之前",
                                    "首个镜头承担开场钩子/问题，却把真实产品录屏放在片头；"
                                    "除非录屏本身就是强结果钩子，否则建议改为 auto 或放在问题镜头之后。",
                                )
                        anchor = re.fullmatch(r"(?:before|after):([A-Za-z0-9_-]+)", placement)
                        if anchor and anchor.group(1) in {shot["shot_id"] for shot in shots}:
                            anchor_shot = next(
                                shot for shot in shots if shot["shot_id"] == anchor.group(1)
                            )
                            anchor_text = " ".join(
                                str(anchor_shot.get(field) or "")
                                for field in ("purpose", "visual_description")
                            )
                            if re.search(r"CTA|片尾|行动|落版", anchor_text, re.IGNORECASE) and placement.startswith("after:"):
                                add(
                                    "marketing_product_demo_after_cta",
                                    "warning",
                                    "真实产品证据位于 CTA 之后",
                                    "证据应在 CTA 前完成承诺兑现；把产品操作放到片尾 CTA 之后，观众可能已经离开。",
                                )
                    add("scene_plan_valid", "info", "镜头任务结构有效", f"已检查 {len(shots)} 个镜头的结构、时长与提示词必填项。")
                    if project.get("track") == "marketing":
                        beat_text = " ".join(
                            str(shot.get(field) or "")
                            for shot in shots
                            for field in ("purpose", "visual_description")
                        )
                        missing_beats = [
                            label for label in _MARKETING_BEATS
                            if label not in beat_text
                        ]
                        if len(missing_beats) >= 2:
                            add(
                                "marketing_beats_unclear",
                                "warning",
                                "推广结构信息职能不完整",
                                "镜头计划没有清楚覆盖开场钩子、问题、证据、产品或 CTA；请把每镜的职责写进 purpose，避免所有镜头都只是氛围展示。",
                            )
                        evidence_shots = [
                            shot for shot in shots
                            if (
                                shot.get("asset_kind") == "product_ui"
                                or any(word in str(shot.get("purpose") or "") for word in _MARKETING_EVIDENCE_WORDS)
                            )
                        ]
                        if evidence_shots:
                            broll_only = []
                            for shot in evidence_shots:
                                visual = " ".join(
                                    str(shot.get(field) or "")
                                    for field in ("purpose", "visual_description", "image_prompt", "video_prompt")
                                ).casefold()
                                has_real_product_source = any(
                                    marker in visual
                                    for marker in ("录屏", "截图", "真实页面", "官网画面", "产品页面", "操作步骤", "真实界面")
                                )
                                if shot.get("asset_kind") == "product_ui" and not has_real_product_source:
                                    broll_only.append(str(shot.get("shot_id") or "镜头"))
                                elif any(word in visual for word in _BROLL_WORDS) and not has_real_product_source:
                                    broll_only.append(str(shot.get("shot_id") or "镜头"))
                            if broll_only:
                                add(
                                    "marketing_evidence_needs_product_asset",
                                    "warning",
                                    "证据镜头不能只生成桌面 B-roll",
                                    f"{', '.join(broll_only)} 被描述为产品证据，但画面只有桌面/键盘/手部。请使用真实官网录屏、真实界面截图或真实产品操作素材；生成视频只用于氛围补镜。",
                                )
                        storyboard_text = str(
                            (project.get("workflow", {}).get("storyboard") or {}).get("content") or ""
                        )
                        if storyboard_text and not any(
                            word in storyboard_text for word in ("证据", "演示", "事实", "产品")
                        ):
                            add(
                                "marketing_storyboard_proof_missing",
                                "warning",
                                "分镜没有清楚安排证据镜头",
                                "品牌推广片应在分镜里明确哪一镜展示真实产品、操作或来源事实；只有氛围 B-roll 不足以支撑卖点。",
                            )
                        brief = project.get("brief") or {}
                        audio_mode = str(brief.get("audio_mode") or "voiceover_music")
                        has_voiceover = any(str(shot.get("voiceover") or "").strip() for shot in shots)
                        has_screen_text = any(str(shot.get("screen_text") or "").strip() for shot in shots)
                        video_shots = project.get("workflow", {}).get("video", {}).get("shots", [])
                        native_audio = any(
                            isinstance(item, dict)
                            and item.get("native_audio_requested") is True
                            for item in video_shots
                        )
                        if audio_mode != "silent" and has_voiceover and native_audio:
                            add(
                                "native_audio_duplicate_risk",
                                "info",
                                "原生视频可能已包含人声",
                                "若当前视频模型原生生成音轨，请避免再叠一层本机 TTS；成片后先试听，再决定是否生成旁白。",
                            )
                        native_subtitles = any(
                            isinstance(item, dict)
                            and item.get("native_subtitles_requested") is True
                            for item in video_shots
                        )
                        if has_screen_text:
                            add(
                                "native_subtitle_duplicate_risk",
                                "info",
                                "字幕可能重复烧录",
                                (
                                    "当前模型已请求画面原生字幕；合成时不要再开“烧录字幕”，可保留 SRT / ASS 供后续修改。"
                                    if native_subtitles
                                    else "屏幕文字会作为视频生成约束；若供应商已把字幕写进画面，合成时不要再开“烧录字幕”，可保留 SRT / ASS 供后续修改。"
                                ),
                            )
                        visible_copy = " ".join(
                            str(shot.get(field) or "")
                            for shot in shots
                            for field in ("purpose", "visual_description", "screen_text", "voiceover")
                        )
                        product_name = str(brief.get("product") or "").strip()
                        if product_name and _normalized_copy(product_name) not in _normalized_copy(visible_copy):
                            add(
                                "marketing_brand_identity_not_detected", "warning", "镜头计划未检出产品名称",
                                "规则只检查了镜头计划文字；请确认成片中有清楚、真实且持续一致的品牌 / 产品识别，不要只在片尾出现网址。",
                            )

                        last_shot = shots[-1]
                        closing_copy = " ".join(
                            str(last_shot.get(field) or "")
                            for field in ("purpose", "visual_description", "screen_text", "voiceover")
                        )
                        requested_cta = str(brief.get("cta") or "").strip()
                        cta_detected = (
                            _normalized_copy(requested_cta) in _normalized_copy(closing_copy)
                            if requested_cta else bool(re.search(r"访问|点击|扫码|购买|注册|预约|领取|了解|查看|立即|关注|下载|试用|联系", closing_copy))
                        )
                        if not cta_detected:
                            add(
                                "marketing_cta_not_detected", "warning", "片尾未检出明确 CTA",
                                "请确认最后一个镜头给出一个可执行的下一步，并在画面或旁白中清楚呈现。",
                            )

                        if not str(brief.get("demo_material") or "").strip():
                            add(
                                "marketing_product_proof_missing", "warning", "缺少可核实的演示素材",
                                "请提供真实界面、操作步骤或产品实物；没有证据时不要用仿制 UI、代码画面或抽象特效替代产品证明。",
                            )

                        has_music_plan = bool(str(edit_plan.get("music_direction") or "").strip())
                        if audio_mode == "voiceover_music":
                            if not has_voiceover:
                                add(
                                    "marketing_voiceover_missing", "warning", "缺少品牌旁白",
                                    "当前声音方案为“旁白 + 配乐”，但镜头计划里没有可朗读的旁白；请补写，或明确改选纯配乐 / 静音。",
                                )
                            if not has_music_plan:
                                add(
                                    "marketing_music_plan_missing", "warning", "缺少配乐方向",
                                    "当前声音方案包含配乐，但剪辑方案未说明音乐情绪、节奏或进出点；请补全并在合成时选择实际音轨。",
                                )
                        elif audio_mode == "music_only":
                            if has_voiceover:
                                add(
                                    "marketing_audio_mode_mismatch", "warning", "声音方案与旁白不一致",
                                    "项目选择了纯配乐，但镜头计划包含旁白；请移除旁白或调整项目声音方案。",
                                )
                            if not has_music_plan:
                                add(
                                    "marketing_music_plan_missing", "warning", "缺少配乐方向",
                                    "项目选择了纯配乐，但剪辑方案未说明音乐情绪、节奏或进出点。",
                                )
                        elif audio_mode == "silent" and (
                            has_voiceover or brief.get("bgm_id") or brief.get("sfx_id")
                        ):
                            add(
                                "marketing_audio_mode_mismatch", "warning", "静音方案与音轨设置不一致",
                                "项目选择了明确静音，但镜头计划包含旁白或合成设置仍选有音乐 / 环境声；请清除对应音轨或调整声音方案。",
                            )

                        dense_text = [
                            shot.get("shot_id", "镜头")
                            for shot in shots
                            if len(_normalized_copy(str(shot.get("screen_text") or ""))) > 28
                        ]
                        if dense_text:
                            add(
                                "marketing_mobile_text_dense", "warning", "屏幕文字可能不适合手机阅读",
                                f"{', '.join(dense_text)} 的屏幕文字较长；请在手机全屏预览中确认字号、停留时间与安全区。",
                            )

                        creative_review = {
                            "heuristic_only": True,
                            "status": "manual_review_required",
                            "note": "规则只扫描镜头计划文字和 brief；不会识别真实视频画面、剪辑节奏、品牌记忆或广告说服力。",
                            "items": [
                                {"key": "hook", "label": "开场钩子", "instruction": "首个镜头前几秒是否直接进入目标用户的问题或产品动作，而不是空泛片头？"},
                                {"key": "proof", "label": "产品证据", "instruction": "是否展示真实产品 / 操作 / 可核实依据；是否避免伪造界面或未证实承诺？"},
                                {"key": "brand", "label": "品牌识别", "instruction": "品牌名、标识和视觉风格是否清楚一致，并在观看中留下记忆点？"},
                                {"key": "mobile", "label": "手机可读性", "instruction": "手机全屏观看时，关键界面、字幕和 CTA 是否足够大、清楚且停留足够久？"},
                                {"key": "pacing", "label": "镜头节奏", "instruction": "各镜是否带来新信息或动作变化；是否避免重复画面、静态网页和无意义特效？"},
                                {"key": "audio_cta", "label": "声音与 CTA", "instruction": f"是否符合声音方案“{audio_mode}”，且结尾只保留一个明确、可执行的下一步？"},
                            ],
                        }
                except ScenePlanError as error:
                    add("scene_plan_invalid", "error", "镜头任务结构无效", str(error))
            elif stage == "script":
                if len(lines) < 3:
                    add("script_structure", "info", "脚本分段较少", "确认脚本是否包含清晰的场景、动作或对白层次。")
                if not re.search(r"[：:]|对白|旁白|镜头|场景", content):
                    add("script_readability", "info", "缺少明显的脚本结构标记", "可考虑标注场景、对白、旁白或动作，便于后续拆镜。")
                if project.get("track") == "marketing":
                    brief = project.get("brief") or {}
                    if not str(brief.get("product_facts") or "").strip():
                        add("marketing_facts_missing", "warning", "缺少已核实的产品事实", "脚本只能依据名称和业务描述展开，容易停留在泛化口号；建议补充具体功能、来源与适用限制。")
                    if not str(brief.get("demo_material") or "").strip():
                        add("marketing_demo_missing", "info", "缺少可展示的产品演示材料", "确认分镜是否有真实页面、操作步骤或实物动作可拍；不得为填充画面伪造产品界面。")
                    information_points = [value.strip() for value in _MARKETING_INFO.findall(content) if value.strip()]
                    if len(information_points) < 2:
                        add("marketing_information_map_missing", "info", "脚本未显式标注每拍新增信息", "用“本拍新增信息”区分各拍的功能、演示或价值点，便于检查是否重复表达同一卖点。")
                    elif _has_near_duplicates(information_points, threshold=0.74):
                        add("marketing_repeated_information", "warning", "不同拍的信息点可能重复", "多个“本拍新增信息”描述高度相似；请改为提供新的功能细节、实际演示或有依据的差异点。")
            elif stage == "storyboard":
                visuals = [value.strip() for value in _MARKETING_VISUAL.findall(content) if value.strip()]
                if project.get("track") == "marketing" and _has_near_duplicates(visuals):
                    add("repeated_storyboard_visuals", "warning", "分镜画面可能重复", "多个镜头使用了相似的画面 / 演示描述；请检查是否只更换背景而没有新增信息或动作。")
            elif stage == "prompt" and not re.search(r"光线|色彩|风格|质感|构图|画面|视觉", content, re.IGNORECASE):
                add("visual_specificity", "info", "视觉描述可能较笼统", "可补充色彩、光线、构图或材质等可执行的视觉信息。")

        deductions = sum({"error": 35, "warning": 12, "info": 2}.get(item["severity"], 0) for item in findings)
        score = max(0, 100 - deductions) if content.strip() else 0
        narrative_review = None
        if stage == "script" and project.get("track") == "drama" and content.strip():
            dimensions = []
            for key, pattern in _STORY_SIGNALS.items():
                search_text = content[:800] if key == "hook" else content
                match = pattern.search(search_text)
                excerpt = ""
                if match:
                    start = max(0, match.start() - 32)
                    end = min(len(search_text), match.end() + 48)
                    excerpt = re.sub(r"\s+", " ", search_text[start:end]).strip()[:120]
                dimensions.append({
                    "key": key,
                    "label": _STORY_LABELS[key],
                    "status": "signal_found" if match else "not_detected",
                    "evidence": excerpt,
                })
            narrative_review = {
                "heuristic_only": True,
                "note": "仅扫描常见叙事信号；未检出不代表缺失，检出也不代表有效，需人工判断因果、人物动机与情绪力度。",
                "dimensions": dimensions,
            }
        return {
            "project_id": project_id,
            "stage": stage,
            "stage_label": next((item["label"] for item in STAGES if item["id"] == stage), stage),
            "score": score,
            "grade": "需修订" if any(item["severity"] == "error" for item in findings) else "建议复核" if any(item["severity"] == "warning" for item in findings) else "未发现明显问题",
            "heuristic_only": True,
            "findings": findings,
            "narrative_review": narrative_review,
            "creative_review": creative_review,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
