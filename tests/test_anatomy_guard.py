"""画面解剖护栏的单元测试。

真实事故：30 秒修仙短片里 S03 的镜头任务是「特写……少年双手」，
只写手、不写手臂与身体的连接，出图给了一双悬在画面里的手。
护栏必须确定性生效，不依赖模型自觉。
"""
from app.services import anatomy_guard


def test_hand_prompt_gets_body_anchor():
    guarded = anatomy_guard.guard_prompt("特写久跪后粗糙的少年双手，手背可见红痕")
    assert anatomy_guard.BODY_ANCHOR in guarded
    assert guarded.startswith("特写久跪后粗糙的少年双手，手背可见红痕")


def test_landscape_prompt_is_untouched():
    prompt = "夜深薄雾笼罩的山门远景，剪影般的山峰轮廓隐现在夜空中"
    assert anatomy_guard.guard_prompt(prompt) == prompt


def test_anchor_is_idempotent():
    once = anatomy_guard.guard_prompt("少年摊开手掌凝视玉简")
    assert anatomy_guard.guard_prompt(once) == once


def test_empty_prompt_stays_empty():
    assert anatomy_guard.guard_prompt("") == ""
    assert anatomy_guard.guard_prompt(None) == ""


def test_negatives_gain_anatomy_terms():
    merged = anatomy_guard.merge_negatives("玉简发光、画面过亮")
    assert merged.startswith("玉简发光、画面过亮")
    for term in anatomy_guard.ANATOMY_NEGATIVES:
        assert term in merged


def test_negatives_are_not_duplicated():
    once = anatomy_guard.merge_negatives("画面过亮")
    twice = anatomy_guard.merge_negatives(once)
    assert twice == once
    assert once.count("多余的手指") == 1


def test_existing_negative_terms_are_respected():
    merged = anatomy_guard.merge_negatives("手部畸形、多余的手指")
    assert merged.count("多余的手指") == 1
    assert "脱离身体的手" in merged


def test_hand_hints_cover_scene_vocabulary():
    for phrase in ("双手", "掌心", "指尖", "握紧", "捧起", "摊开", "袖口滑开", "手腕"):
        assert anatomy_guard.needs_body_anchor(phrase), phrase
