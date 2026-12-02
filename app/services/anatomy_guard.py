"""画面解剖护栏：防止「一双手脱离身体」这类硬伤。

真实事故：30 秒修仙短片的 S03 镜头任务是「特写久跪后粗糙的少年双手……」，
只写手、不写手腕与前臂和身体的连接，出图直接给了一双悬在画面里的手。

这里用确定性文本补强，不靠模型自觉：
- 提示词里出现手部主体时，追加一句身体锚点（手腕/前臂/袖口/躯干可见）；
- 负向词合并解剖排除项，且对图像路径也显式给出，而不是只塞一句「避免：…」。

单一事实来源：出图、出片、镜头规划三处都调用本模块。
"""
from __future__ import annotations

# 出现这些词，说明画面里会画到手；必须交代手与身体的连接
HAND_HINTS = (
    "手", "掌", "指", "握", "捧", "摊开", "托着", "袖口", "手腕",
)

# 身体锚点：明确手不是孤立的
BODY_ANCHOR = "手腕与前臂自然连到手臂和身体，袖口完整包住手腕，人物躯干在画面内可见"

# 解剖类负向词：图像模型对负向文本不敏感，所以出图时还要单独强调
ANATOMY_NEGATIVES = (
    "多余的手指",
    "六指",
    "手指粘连融合",
    "断裂的手腕",
    "脱离身体的手",
    "悬浮的手",
    "画面边缘截断的手",
)


def needs_body_anchor(text: str) -> bool:
    """画面里是否会画到手；会画就必须补身体锚点。"""
    return any(hint in str(text or "") for hint in HAND_HINTS)


def anchor_prompt(prompt: str) -> str:
    """给涉及手部的提示词补一句身体锚点；已写过就不重复。"""
    text = str(prompt or "").strip()
    if not text or not needs_body_anchor(text) or BODY_ANCHOR in text:
        return text
    return f"{text}，{BODY_ANCHOR}"


def merge_negatives(negative: str) -> str:
    """负向词补齐解剖排除项，已包含的跳过，避免提示词无限增长。"""
    text = str(negative or "").strip()
    present = text.replace("、", ",").replace("，", ",")
    missing = [term for term in ANATOMY_NEGATIVES if term not in present]
    if not missing:
        return text
    additions = "、".join(missing)
    return f"{text}、{additions}" if text else additions


def guard_prompt(prompt: str) -> str:
    """出图/出片共用的提示词补强入口：只补身体锚点，不改写原有内容。"""
    return anchor_prompt(prompt)
