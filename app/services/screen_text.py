"""屏幕文字（screen_text）清洗：把「要显示的字面文本」和「导演说明」分开。

真实事故：镜头任务里 screen_text 写成了「字幕淡入（后期叠加）：「周六的下午」居中偏下，
0.5s起淡入，2.5s保持可见。」，合成时原样烧进了画面。这里用确定性规则取出字面文本，
取不出来就整条跳过，并在成片记录/阶段记录里留下说明（只提示、不阻塞）。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# 强信号：出现就基本能确定是写给制作看的说明，而不是画面上要显示的字
STRONG_HINTS = (
    "淡入", "淡出", "居中", "偏下", "偏上", "偏左", "偏右",
    "画面底部", "底部居中", "保持可见", "秒起", "秒时", "字号", "白字", "暖灰底", "预留",
)
# 弱信号：单独出现可能只是正常文案（例如「字幕级翻译体验」），需要叠加判断
WEAK_HINTS = ("字幕", "叠加", "后期", "箭头", "空白区", "标识", "CTA")
DIRECTION_HINTS = STRONG_HINTS + WEAK_HINTS  # 兼容旧引用
_PAREN_NOTE = re.compile(r"[（(][^）)]{2,40}[）)]")
# 多行 / 斜杠分隔的屏幕文字：逐条判断，避免合并后的多条字面文案因整体过长被误判为说明
_SEGMENT_SPLIT = re.compile(r"\s*(?:\n|[/／])\s*")

_QUOTED = re.compile(r"[「『“\"'【]([^」』”\"'】]{1,60})[」』”\"'】]")
_FIELD_PREFIX = re.compile(r"^[\u4e00-\u9fffA-Za-z][^：:\n]{0,7}[：:]\s*")
_TEXT_CORE = re.compile(r"[\W_]+", re.UNICODE)
_TRIM = " ：:，,。.；;、!！?？"


def text_core(text: Any) -> str:
    """去掉标点、空白与表情后的纯文本，用来判断两条字幕是不是同一句话。"""
    return _TEXT_CORE.sub("", str(text or ""))


def _clean_segments(raw: Any) -> list[str]:
    """把屏幕文字拆成逐条文案：换行或斜杠分隔时分别清洗、分别判断。"""
    parts = _SEGMENT_SPLIT.split(str(raw or "").replace("\x00", ""))
    cleaned = [re.sub(r"\s+", " ", part).strip() for part in parts]
    return [part for part in cleaned if part]


def _looks_like_direction_line(text: str) -> bool:
    """单条屏幕文字的判断规则（原分级逻辑）。"""
    if any(hint in text for hint in STRONG_HINTS):
        return True
    hints = [hint for hint in DIRECTION_HINTS if hint in text]
    if _PAREN_NOTE.search(text) and hints:
        return True
    if len(hints) >= 2:
        return True
    if len(text) > 32:
        return True
    return len(text) > 24 and bool(hints)


def looks_like_direction(raw: Any) -> bool:
    """这段话像不像写给制作看的说明（而不是画面上要显示的字）。

    刻意分级判断，避免误伤正常文案：只有单个弱信号（如「字幕级翻译体验」）时保留，
    出现位置/时间等强信号、括号说明、两个以上弱信号或明显过长的句子才判为说明。
    多条文案（换行 / 斜杠分隔）逐条判断，任一条像说明才整条按说明处理——否则合并后的
    多条字面文案会因总长度超标被整条丢掉。
    """
    segments = _clean_segments(raw)
    if not segments:
        return False
    if len(segments) > 1:
        return any(_looks_like_direction_line(part) for part in segments)
    return _looks_like_direction_line(segments[0])


def display_text(raw: Any) -> tuple[str, str]:
    """清洗屏幕文字，返回 (要烧录的文字, 跳过原因)；跳过时文字为空。"""
    segments = _clean_segments(raw)
    if not segments:
        return "", ""
    text = " / ".join(segments) if len(segments) > 1 else segments[0]
    # 「画面文字：周六的下午」这类前缀写法：去掉字段名后若是干净短句就直接用
    if _FIELD_PREFIX.match(text):
        simplified = _FIELD_PREFIX.sub("", text, count=1).strip().strip(_TRIM)
        if simplified and not looks_like_direction(simplified):
            return simplified, ""
        text = simplified or text
    # 整句本身就是可读文案时整句保留：不能把「评论区留言「手冲」预约」只取成「手冲」
    if not looks_like_direction(text):
        # 多条文案按行烧录（ASS/SRT 都支持换行），不会因合并变长而丢字
        return ("\n".join(segments) if len(segments) > 1 else text), ""
    quoted = _QUOTED.search(text)
    if quoted:
        literal = quoted.group(1).strip().strip(_TRIM)
        if literal:
            return literal, ""
        return "", "引号里没有可显示的文字"
    return "", "看起来是制作说明，不是要显示在画面上的文字"


def warnings_for_shots(shots: Iterable[dict[str, Any]] | None) -> list[str]:
    """镜头任务生成后的上游提示：哪几镜的屏幕文字写成了制作说明。"""
    warnings: list[str] = []
    for shot in shots or []:
        raw = shot.get("screen_text")
        if not looks_like_direction(raw):
            continue
        shot_id = str(shot.get("shot_id") or "镜头")
        literal, reason = display_text(raw)
        if literal:
            warnings.append(
                f"{shot_id} 的屏幕文字写着制作说明，合成时只会取「{literal}」；"
                "建议直接改成画面上要显示的字面文本。"
            )
        else:
            warnings.append(
                f"{shot_id} 的屏幕文字看起来是制作说明（{reason}），合成时会被跳过；"
                "建议改成画面上要显示的字面文本。"
            )
    return warnings
