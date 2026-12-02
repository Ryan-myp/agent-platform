"""按模型最低生成秒数规划镜头：短镜头抬到下限，装不下时合并但保留内容。"""

import json

from app.services.production import normalize_scene_plan


def _shot(index: int, seconds: int, **extra) -> dict:
    payload = {
        "shot_id": f"S{index:02d}",
        "duration_seconds": seconds,
        "aspect_ratio": "9:16",
        "image_prompt": f"画面 {index}",
        "video_prompt": f"运镜 {index}",
        "visual_description": f"描述 {index}",
        "voiceover": f"旁白 {index}",
        "screen_text": f"文字 {index}",
    }
    payload.update(extra)
    return payload


def _plan(shots: list[dict], target: float, floor: int = 5, max_shot: float = 12) -> dict:
    payload = {
        "shots": shots,
        "edit_plan": {"sequence": [shot["shot_id"] for shot in shots]},
    }
    return normalize_scene_plan(
        json.dumps(payload, ensure_ascii=False),
        max_shot_seconds=max_shot,
        target_total_seconds=target,
        min_shot_seconds=floor,
    )


def test_short_plan_is_merged_to_floor_and_keeps_target_total():
    plan = _plan([_shot(1, 2), _shot(2, 2), _shot(3, 2)], target=6)
    assert len(plan["shots"]) == 1
    shot = plan["shots"][0]
    assert shot["shot_id"] == "S01"
    assert shot["duration_seconds"] == 6
    assert plan["edit_plan"]["sequence"] == ["S01"]
    for index in (1, 2, 3):
        assert f"描述 {index}" in shot["visual_description"]
        assert f"旁白 {index}" in shot["voiceover"]
        assert f"文字 {index}" in shot["screen_text"]
    assert "合并为 1 个镜头" in plan["duration_note"]


def test_plan_keeps_as_many_shots_as_floor_allows():
    plan = _plan([_shot(1, 3), _shot(2, 3), _shot(3, 4)], target=10)
    assert [shot["duration_seconds"] for shot in plan["shots"]] == [5, 5]
    assert sum(shot["duration_seconds"] for shot in plan["shots"]) == 10


def test_low_shots_are_lifted_without_losing_shots():
    plan = _plan([_shot(1, 4), _shot(2, 4)], target=30)
    assert [shot["duration_seconds"] for shot in plan["shots"]] == [5, 5]
    assert "抬到 5 秒" in plan["duration_note"]


def test_target_shorter_than_floor_becomes_one_floor_length_shot():
    plan = _plan([_shot(1, 2), _shot(2, 1)], target=3)
    assert [shot["duration_seconds"] for shot in plan["shots"]] == [5]


def test_generation_seconds_follow_merged_duration():
    plan = _plan([_shot(1, 2), _shot(2, 2), _shot(3, 2)], target=6)
    shot = plan["shots"][0]
    assert shot["generation_seconds"] == 6.0
    assert shot["fill_seconds"] == 0.0


def test_floor_fitting_is_off_by_default():
    plan = _plan([_shot(1, 2), _shot(2, 2)], target=6, floor=1)
    assert [shot["duration_seconds"] for shot in plan["shots"]] == [2, 2]
    assert "duration_note" not in plan


def test_merged_screen_text_stays_literal_for_burning():
    from app.services import screen_text

    plan = _plan([_shot(1, 2), _shot(2, 2), _shot(3, 2)], target=6)
    merged = plan["shots"][0]["screen_text"]
    assert screen_text.looks_like_direction(merged) is False
    assert screen_text.display_text(merged)[0].count("\n") == 2
