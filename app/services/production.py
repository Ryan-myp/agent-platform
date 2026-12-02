from __future__ import annotations

import json
import re
from typing import Any


ALLOWED_ASPECT_RATIOS = frozenset({"9:16", "16:9", "1:1", "4:3", "3:4", "2:3", "3:2", "21:9"})
MAX_SHOTS = 24
MAX_SHOT_SFX = 4
MAX_TEXT_LENGTH = 6000
MIN_SHOT_SECONDS = 1
MAX_SHOT_SECONDS = 12
# 模型常给出远超 brief 的镜头总时长（brief 30 秒能写成 51 秒，每多一秒就是一次付费调用）。
# 超出「目标 × 宽容量 + 余量」时按比例收敛，并显式记录，绝不静默接受。
TOTAL_SECONDS_TOLERANCE = 1.25
TOTAL_SECONDS_SLACK = 2.0
# 派生字段：由计划时长与模型上限算出，变化不代表创作意图变更，不应使已生成素材失效
DERIVED_SHOT_KEYS = frozenset({"generation_seconds", "fill_seconds"})
# 中文台词语速估算：本机 say 默认 180 wpm 时约 4.5 字/秒。
# 只用于「台词是否装得进这个镜头」的预警，不改变任何时长。
NARRATION_CHARS_PER_SECOND = 4.5
NARRATION_BASE_RATE = 180


def _merge_dropped_shot(target: dict[str, Any], dropped: dict[str, Any]) -> None:
    """把被合并掉镜头的创作内容并入保留下来的镜头，避免信息静默丢失。"""

    def join(key: str, separator: str) -> None:
        left = str(target.get(key) or "").strip()
        right = str(dropped.get(key) or "").strip()
        if not right or right in left:
            return
        target[key] = f"{left}{separator}{right}" if left else right

    join("purpose", " → ")
    join("visual_description", "；")
    join("action", "；")
    join("video_prompt", "；")
    join("dialogue", " ")
    join("voiceover", " ")
    join("screen_text", " / ")
    join("continuity", "；")


def _fit_shots_to_generation_floor(
    shots: list[dict[str, Any]],
    target_total_seconds: float | None,
    floor_seconds: int,
) -> tuple[list[dict[str, Any]], str | None]:
    """把镜头计划收敛到「每镜不低于模型最低生成秒数」，避免付费秒数被裁掉。

    模型最低 5 秒时，计划 2 秒的镜头照样按 5 秒计费。这里按目标总时长反推
    能保留几个镜头，装不下的镜头其内容并入最后一个镜头，总时长尽量不变。
    """
    planned_total = sum(int(shot["duration_seconds"]) for shot in shots)
    target = float(target_total_seconds or 0) or float(planned_total)
    if any(
        str(shot.get("asset_kind") or "") in {"product_ui", "brand_card"}
        for shot in shots
    ):
        # Product evidence and the end card are creative obligations.
        # Never merge them away just to satisfy a duration budget.
        lifted = 0
        for shot in shots:
            if int(shot["duration_seconds"]) < floor_seconds:
                shot["duration_seconds"] = floor_seconds
                lifted += 1
        return shots, (
            f"品牌能力证据与 CTA 镜头保留，不自动合并；{lifted} 个短镜头抬到模型下限。"
            if lifted else None
        )
    keep = max(1, min(len(shots), int(target // floor_seconds) or 1))
    if keep == len(shots):
        lifted = 0
        for shot in shots:
            if int(shot["duration_seconds"]) < floor_seconds:
                shot["duration_seconds"] = floor_seconds
                lifted += 1
        if not lifted:
            return shots, None
        return shots, (
            f"视频模型单次最少生成 {floor_seconds} 秒："
            f"{lifted} 个短镜头已抬到 {floor_seconds} 秒。"
        )

    total = max(int(round(target)), keep * floor_seconds)
    base, extra = divmod(total, keep)
    kept = shots[:keep]
    for index, shot in enumerate(kept):
        shot["duration_seconds"] = base + (1 if index < extra else 0)
    for dropped in shots[keep:]:
        _merge_dropped_shot(kept[-1], dropped)
    note = (
        f"视频模型单次最少生成 {floor_seconds} 秒：原计划 {len(shots)} 个镜头共 {planned_total} 秒，"
        f"已合并为 {keep} 个镜头共 {total} 秒，避免多生成的秒数被裁掉。"
    )
    return kept, note


def _rescale_durations(
    durations: list[int], target_total: float, min_shot_seconds: int = MIN_SHOT_SECONDS
) -> list[int]:
    """按比例把镜头时长压进目标总时长，每镜不低于模型能生成的最短时长。

    用最大余数法分配整数秒，保证压缩后总和恰好不超过预算，且没有镜头被压到不可生成。
    """
    floor = max(MIN_SHOT_SECONDS, int(min_shot_seconds))
    budget = max(len(durations) * floor, int(target_total))
    total = sum(durations)
    if total <= budget or total <= 0:
        return list(durations)
    raw = [duration * budget / total for duration in durations]
    scaled = [max(floor, int(value)) for value in raw]
    remainder = budget - sum(scaled)
    if remainder > 0:
        order = sorted(range(len(raw)), key=lambda index: raw[index] - int(raw[index]), reverse=True)
        for offset in range(remainder):
            scaled[order[offset % len(order)]] += 1
    elif remainder < 0:
        # 下限把总和顶到了预算之上：从高于下限的镜头里削，保证不超预算
        while remainder < 0:
            adjustable = [index for index, value in enumerate(scaled) if value > floor]
            if not adjustable:
                break
            largest = max(adjustable, key=lambda index: scaled[index])
            scaled[largest] -= 1
            remainder += 1
    return scaled


def _split_generation_seconds(
    duration: int, max_shot_seconds: float | None
) -> tuple[float, float]:
    """把计划时长拆成「模型单次生成」和「需补足」两段。

    duration 是镜头在成片里的时长；max_shot_seconds 是当前视频模型单次能生成的上限。
    已知上限且计划更长时，差额要显式记账，不能让成片默默变短。
    """
    planned = float(duration)
    if max_shot_seconds is None or max_shot_seconds <= 0:
        return planned, 0.0
    generation = min(planned, max(0.0, float(max_shot_seconds)))
    generation = round(generation, 2)
    return generation, round(max(0.0, planned - generation), 2)


class ScenePlanError(ValueError):
    pass


def _reject_json_constant(value: str) -> None:
    raise ScenePlanError(f"分镜任务 JSON 包含无效数值：{value}")


_BARE_CJK_QUOTE = re.compile(f"(?<=[\u3400-\u9fff]){chr(34)}(?=[\u3400-\u9fff])")


def _escape_cjk_quotes(source: str) -> tuple[str, int]:
    """模型常在中文串里裸写 ASCII 双引号（揭示"空剑带"锚点），JSON 因此非法。

    只补“前后都是中日韩字符”的引号：这个位置不可能是结构分隔符，补上转义后
    解析出的文字与作者原文逐字一致，不增删任何字符。返回（新文本, 补了几个）。
    """
    return _BARE_CJK_QUOTE.subn("\\" + chr(34), source)


def _decode_json(content: str) -> dict[str, Any]:
    source = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", source, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        source = fenced.group(1).strip()
    try:
        value = json.loads(source, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ScenePlanError) as original_error:
        decoder = json.JSONDecoder(parse_constant=_reject_json_constant)
        value = None
        repaired, escapes = _escape_cjk_quotes(source)
        if escapes:
            try:
                value = json.loads(repaired, parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, ScenePlanError):
                value = None
            if value is None:
                source = repaired
        for match in re.finditer(r"\{", source):
            try:
                candidate, _ = decoder.raw_decode(source, match.start())
            except (json.JSONDecodeError, ScenePlanError):
                continue
            if isinstance(candidate, dict) and "shots" in candidate:
                value = candidate
                break
        if value is None:
            shots_match = re.search(r'"shots"\s*:\s*', source)
            if shots_match:
                array_start = source.find("[", shots_match.end())
                if array_start >= 0:
                    try:
                        shots, _ = decoder.raw_decode(source, array_start)
                    except (json.JSONDecodeError, ScenePlanError):
                        shots = None
                    if isinstance(shots, list):
                        value = {"shots": shots}
                        edit_plan_match = re.search(r'"edit_plan"\s*:\s*', source)
                        if edit_plan_match:
                            try:
                                edit_plan, _ = decoder.raw_decode(source, edit_plan_match.end())
                            except (json.JSONDecodeError, ScenePlanError):
                                edit_plan = None
                            if isinstance(edit_plan, dict):
                                value["edit_plan"] = edit_plan
        if value is None:
            raise ScenePlanError("场景任务必须是有效 JSON。请检查完整性和格式；原始输出已保留供编辑。") from original_error
    if not isinstance(value, dict):
        raise ScenePlanError("场景任务 JSON 顶层必须是对象。")
    return value


def _text(value: Any, field: str, *, required: bool = False, limit: int = MAX_TEXT_LENGTH) -> str:
    if value is None:
        result = ""
    elif isinstance(value, str):
        result = value.strip()
    else:
        raise ScenePlanError(f"字段 {field} 必须是文本。")
    if required and not result:
        raise ScenePlanError(f"每个镜头都需要填写 {field}。")
    if len(result) > limit:
        raise ScenePlanError(f"字段 {field} 不能超过 {limit} 个字符。")
    return result


def _volume(value: Any, field: str) -> float | None:
    """镜头级音效音量：缺省为 None（由合成端用默认值），显式给值则限制在 0–1。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScenePlanError(f"字段 {field} 必须是 0–1 之间的数字。")
    if not 0.0 <= float(value) <= 1.0:
        raise ScenePlanError(f"字段 {field} 必须在 0–1 之间。")
    return round(float(value), 3)


def _sfx_items(value: Any, default_volume: float | None) -> list[dict[str, Any]]:
    """镜头音效：允许一个标签，也允许一组带独立音量的 {label, volume}。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        label = value.strip()
        return [{"label": label, "volume": default_volume}] if label else []
    if not isinstance(value, list):
        raise ScenePlanError("字段 sfx 必须是文本或 {label, volume} 列表。")
    items: list[dict[str, Any]] = []
    for entry in value:
        if isinstance(entry, str):
            label = entry.strip()
            if label:
                items.append({"label": label, "volume": default_volume})
        elif isinstance(entry, dict):
            label = _text(entry.get("label") or entry.get("sfx"), "sfx.label", limit=80)
            if not label:
                continue
            volume = _volume(entry.get("volume"), "sfx.volume")
            items.append({"label": label, "volume": volume if volume is not None else default_volume})
        else:
            raise ScenePlanError("sfx 列表里的每一项必须是文本或 {label, volume} 对象。")
    if len(items) > MAX_SHOT_SFX:
        raise ScenePlanError(f"一个镜头最多 {MAX_SHOT_SFX} 个音效。")
    return items


def normalize_scene_plan(
    content: str,
    *,
    max_shot_seconds: float | None = None,
    target_total_seconds: float | None = None,
    min_shot_seconds: int = MIN_SHOT_SECONDS,
) -> dict[str, Any]:
    """Parse and validate model-authored per-shot prompts and the AI edit plan.

    target_total_seconds 是 brief 里作者要的成片时长。模型经常给出远超目标的镜头计划，
    每多一秒都是一次真实付费生成，所以这里按目标收敛并记录，不做静默接受。

    min_shot_seconds 是付费视频模型单次生成的最短秒数（Grok 为 5）。低于下限的镜头
    照样按 5 秒计费，多出的秒数只能裁掉，所以这里直接把计划收敛到下限：短镜头抬到
    下限；目标时长装不下这么多镜头时，合并多余镜头并保留其内容。
    """
    payload = _decode_json(content)
    raw_shots = payload.get("shots")
    if not isinstance(raw_shots, list) or not raw_shots:
        raise ScenePlanError(
            "模型未返回可用镜头任务（shots 为空）。请检查已确认的脚本、视觉设定和分镜；"
            "若其中有“待确认/待补充/信息不足”等阻塞项，请回退补齐信息后再生成。"
        )
    if len(raw_shots) > MAX_SHOTS:
        raise ScenePlanError(f"一次最多支持 {MAX_SHOTS} 个镜头任务。")

    shots: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_shots, start=1):
        if not isinstance(item, dict):
            raise ScenePlanError(f"第 {index} 个镜头必须是对象。")
        shot_id = _text(item.get("shot_id") or f"S{index:02d}", "shot_id", required=True, limit=40)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", shot_id):
            raise ScenePlanError(f"镜头编号 {shot_id!r} 只能包含英文字母、数字、下划线和短横线。")
        if shot_id in seen_ids:
            raise ScenePlanError(f"镜头编号 {shot_id} 重复。")
        seen_ids.add(shot_id)

        duration = item.get("duration_seconds", 5)
        if isinstance(duration, bool) or not isinstance(duration, int):
            raise ScenePlanError(f"镜头 {shot_id} 的 duration_seconds 必须是整数。")
        if not MIN_SHOT_SECONDS <= duration <= MAX_SHOT_SECONDS:
            raise ScenePlanError(
                f"镜头 {shot_id} 时长必须是 {MIN_SHOT_SECONDS}–{MAX_SHOT_SECONDS} 秒整数；"
                "更长内容请拆成多个镜头。"
            )
        generation_seconds, fill_seconds = _split_generation_seconds(duration, max_shot_seconds)

        ratio = _text(item.get("aspect_ratio") or "9:16", "aspect_ratio", required=True, limit=8)
        if ratio not in ALLOWED_ASPECT_RATIOS:
            raise ScenePlanError(f"镜头 {shot_id} 的画幅 {ratio!r} 不受支持。")

        sfx_volume = _volume(item.get("sfx_volume"), "sfx_volume")
        sfx_items = _sfx_items(item.get("sfx"), sfx_volume)
        shots.append({
            "shot_id": shot_id,
            "asset_kind": _text(item.get("asset_kind") or "generated_broll", "asset_kind", limit=40),
            "source_note": _text(item.get("source_note"), "source_note", limit=500),
            "duration_seconds": int(duration),
            "generation_seconds": generation_seconds,
            "fill_seconds": fill_seconds,
            "aspect_ratio": ratio,
            "purpose": _text(item.get("purpose"), "purpose", limit=500),
            "visual_description": _text(item.get("visual_description"), "visual_description", limit=2000),
            "voiceover": _text(item.get("voiceover"), "voiceover", limit=1200),
            "screen_text": _text(item.get("screen_text"), "screen_text", limit=500),
            "transition": _text(item.get("transition"), "transition", limit=300),
            "continuity": _text(item.get("continuity"), "continuity", limit=1200),
            # 故事/动作承接的结构化字段：手写计划缺省为空，不阻塞既有流程
            "action": _text(item.get("action"), "action", limit=300),
            "entry_state": _text(item.get("entry_state"), "entry_state", limit=300),
            "exit_state": _text(item.get("exit_state"), "exit_state", limit=300),
            "handoff": _text(item.get("handoff"), "handoff", limit=300),
            "dialogue": _text(item.get("dialogue"), "dialogue", limit=1200),
            "speaker": _text(item.get("speaker"), "speaker", limit=40),
            # 镜头级音效：一个标签或一组带音量的音效，合成时按镜头起点铺入
            "sfx": "、".join(entry["label"] for entry in sfx_items),
            "sfx_volume": sfx_volume,
            "sfx_items": sfx_items,
            "image_prompt": _text(item.get("image_prompt"), "image_prompt", required=True),
            "video_prompt": _text(item.get("video_prompt"), "video_prompt", required=True),
            "negative_prompt": _text(item.get("negative_prompt"), "negative_prompt", limit=1200),
        })

    floor = max(MIN_SHOT_SECONDS, min(int(min_shot_seconds or MIN_SHOT_SECONDS), MAX_SHOT_SECONDS))
    floor_note: str | None = None
    if floor > MIN_SHOT_SECONDS and shots:
        shots, floor_note = _fit_shots_to_generation_floor(shots, target_total_seconds, floor)
        for shot in shots:
            generation_seconds, fill_seconds = _split_generation_seconds(
                int(shot["duration_seconds"]), max_shot_seconds
            )
            shot["generation_seconds"] = generation_seconds
            shot["fill_seconds"] = fill_seconds

    duration_note: str | None = floor_note
    if target_total_seconds is not None and target_total_seconds > 0 and shots:
        planned_total = sum(int(shot["duration_seconds"]) for shot in shots)
        limit = target_total_seconds * TOTAL_SECONDS_TOLERANCE + TOTAL_SECONDS_SLACK
        if planned_total > limit:
            original = [int(shot["duration_seconds"]) for shot in shots]
            rescaled = _rescale_durations(
                original,
                target_total_seconds,
                min_shot_seconds=floor,
            )
            for shot, duration in zip(shots, rescaled):
                generation_seconds, fill_seconds = _split_generation_seconds(duration, max_shot_seconds)
                shot["duration_seconds"] = int(duration)
                shot["generation_seconds"] = generation_seconds
                shot["fill_seconds"] = fill_seconds
            if rescaled != original:
                note = (
                    f"镜头计划原为 {planned_total} 秒（{len(shots)} 个镜头），"
                    f"超过目标 {target_total_seconds:g} 秒的容差上限 {limit:g} 秒；"
                    f"已按比例压缩为 {sum(rescaled)} 秒，每镜不低于 {MIN_SHOT_SECONDS} 秒。"
                )
                duration_note = f"{duration_note} {note}".strip() if duration_note else note
        elif planned_total < target_total_seconds * 0.6:
            note = (
                f"镜头计划共 {planned_total} 秒（{len(shots)} 个镜头），"
                f"明显短于目标 {target_total_seconds:g} 秒；成片会偏短，请确认是否补镜头。"
            )
            duration_note = f"{duration_note} {note}".strip() if duration_note else note

    raw_edit_plan = payload.get("edit_plan") or {}
    if not isinstance(raw_edit_plan, dict):
        raise ScenePlanError("edit_plan 必须是对象。")
    raw_sequence = raw_edit_plan.get("sequence")
    available_ids = {shot["shot_id"] for shot in shots}
    sequence = [shot["shot_id"] for shot in shots]
    if isinstance(raw_sequence, list):
        requested = [str(value) for value in raw_sequence if str(value) in available_ids]
        sequence = list(dict.fromkeys(requested + sequence))
    edit_plan = {
        "sequence": sequence,
        "pacing": _text(raw_edit_plan.get("pacing"), "edit_plan.pacing", limit=1200),
        "transitions": _text(raw_edit_plan.get("transitions"), "edit_plan.transitions", limit=1200),
        "music_direction": _text(raw_edit_plan.get("music_direction"), "edit_plan.music_direction", limit=1200),
        "sound_design": _text(raw_edit_plan.get("sound_design"), "edit_plan.sound_design", limit=1200),
        "subtitle_direction": _text(raw_edit_plan.get("subtitle_direction"), "edit_plan.subtitle_direction", limit=1200),
        "notes": _text(raw_edit_plan.get("notes"), "edit_plan.notes", limit=2000),
        "product_demo_placement": _product_demo_placement(
            raw_edit_plan.get("product_demo_placement"),
            available_ids,
        ),
    }
    plan: dict[str, Any] = {"shots": shots, "edit_plan": edit_plan}
    if duration_note:
        plan["duration_note"] = duration_note
    return plan


def _product_demo_placement(value: Any, shot_ids: set[str]) -> str:
    """Where real product evidence enters the cut.

    ``auto`` belongs to the editor, not the model. It avoids the common
    mistake of opening with a screen recording before the problem is visible.
    """
    placement = str(value or "auto").strip()
    if placement in {"auto", "start"}:
        return placement
    match = re.fullmatch(r"(before|after):([A-Za-z0-9_-]{1,40})", placement)
    if not match or match.group(2) not in shot_ids:
        raise ScenePlanError(
            "edit_plan.product_demo_placement 必须是 auto、start、before:<镜头ID> 或 after:<镜头ID>。"
        )
    return placement


def serialize_scene_plan(plan: dict[str, Any]) -> str:
    return json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False)


_SPEECH_STOPWORDS = frozenset({
    "镜头", "画面", "人物", "继续", "然后", "开始", "结束", "自己", "这个", "那个",
    "一个", "一些", "什么", "没有", "已经", "还是", "就是", "可以", "同时", "之后", "因为",
})


def _state_tokens(text: str) -> set[str]:
    """把一句状态描述切成可比对的中文二字片 + 英文数字词，用于判断镜间是否真的接上。"""
    value = str(text or "")
    tokens: set[str] = set()
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", value):
        for index in range(len(chunk) - 1):
            grams = chunk[index:index + 2]
            if grams not in _SPEECH_STOPWORDS:
                tokens.add(grams)
    for word in re.findall(r"[A-Za-z0-9_]{2,}", value):
        tokens.add(word.lower())
    return tokens


def estimate_speech_seconds(text: str, rate: int | None = None) -> float:
    """按语速粗估一段台词需要多少秒。只做预警，绝不据此裁剪文本。"""
    spoken = re.sub(r"\s+", "", str(text or ""))
    if not spoken:
        return 0.0
    per_second = NARRATION_CHARS_PER_SECOND * (float(rate or NARRATION_BASE_RATE) / NARRATION_BASE_RATE)
    if per_second <= 0:
        per_second = NARRATION_CHARS_PER_SECOND
    return round(len(spoken) / per_second, 2)


def build_continuity_report(shots: list[dict[str, Any]], *, rate: int | None = None) -> dict[str, Any]:
    """检查镜间故事与动作是否真的接上，返回可展示的问题清单（不阻断生成）。

    这里只做「有据可查」的判定：状态字段缺失、上一镜离开状态与本镜进入状态无共同关键词、
    动作没写进视频提示词、相邻两镜重复同一动作、台词按语速装不进镜头时长。
    """
    issues: list[dict[str, Any]] = []
    linked = 0
    ordered = [shot for shot in shots if isinstance(shot, dict)]
    for index, shot in enumerate(ordered):
        shot_id = str(shot.get("shot_id") or f"S{index + 1:02d}")
        entry = str(shot.get("entry_state") or "").strip()
        exit_state = str(shot.get("exit_state") or "").strip()
        handoff = str(shot.get("handoff") or "").strip()
        action = str(shot.get("action") or "").strip()
        prompt = str(shot.get("video_prompt") or "")

        if index > 0 and not entry:
            issues.append({
                "shot_id": shot_id, "kind": "missing_entry_state",
                "detail": "缺少本镜起始状态，下一镜无法判断从哪里接上。",
            })
        if index < len(ordered) - 1 and not exit_state:
            issues.append({
                "shot_id": shot_id, "kind": "missing_exit_state",
                "detail": "缺少本镜结束状态，下一镜没有可承接的画面依据。",
            })
        if index < len(ordered) - 1 and not handoff:
            issues.append({
                "shot_id": shot_id, "kind": "missing_handoff",
                "detail": "缺少交给下一镜的动作交接，连续动作容易断。",
            })
        if entry and exit_state:
            linked += 1
        if index > 0:
            previous = ordered[index - 1]
            previous_exit = str(previous.get("exit_state") or "").strip()
            if previous_exit and entry:
                shared = _state_tokens(previous_exit) & _state_tokens(entry)
                if not shared:
                    issues.append({
                        "shot_id": shot_id, "kind": "state_mismatch",
                        "detail": (
                            f"上一镜结束状态「{previous_exit[:40]}」与本镜起始状态「{entry[:40]}」"
                            "没有共同的人/物/位置，可能接不上。"
                        ),
                    })
            previous_action = str(previous.get("action") or "").strip()
            if previous_action and action and previous_action == action:
                issues.append({
                    "shot_id": shot_id, "kind": "repeated_action",
                    "detail": f"与前一个镜头动作完全相同（{action[:30]}），可能是重演已完成动作。",
                })
        if action and prompt and action not in prompt:
            issues.append({
                "shot_id": shot_id, "kind": "action_missing_in_prompt",
                "detail": f"动作「{action[:30]}」没有写进视频提示词，模型不会照着做。",
            })
        speech = str(shot.get("dialogue") or "") or str(shot.get("voiceover") or "")
        seconds = shot.get("duration_seconds")
        if speech and isinstance(seconds, (int, float)) and seconds > 0:
            needed = estimate_speech_seconds(speech, rate)
            if needed > float(seconds) + 0.2:
                issues.append({
                    "shot_id": shot_id, "kind": "dialogue_overflow",
                    "detail": (
                        f"台词约需 {needed:.1f} 秒，镜头只有 {float(seconds):g} 秒；"
                        "合成时会延长画面而不是截断台词，请考虑拆镜。"
                    ),
                    "required_seconds": needed,
                })
    return {
        "status": "warn" if issues else "ok",
        "shot_count": len(ordered),
        "linked_shots": linked,
        "issues": issues,
    }


def new_shot_record(shot: dict[str, Any]) -> dict[str, Any]:
    empty_asset = {
        "status": "pending",
        "asset_url": None,
        "model": None,
        "requested_at": None,
        "completed_at": None,
        "task_id": None,
        "cost": None,
        "error": None,
        "versions": [],
    }
    return {
        **shot,
        "asset_ids": [],
        "image": dict(empty_asset),
        "video": dict(empty_asset),
    }
