"""付费预检：镜头计划 × 模型最低生成秒数，提前暴露会被裁掉的生成时间。"""

from app.services.workflow import WorkflowService


def test_preflight_counts_floor_waste():
    result = WorkflowService._preflight_from_shots([{"duration_seconds": 2}] * 3, 5)
    assert result == {
        "floor_seconds": 5,
        "shots": 3,
        "planned_seconds": 6.0,
        "billed_seconds": 15.0,
        "waste_seconds": 9.0,
        "waste_ratio": 0.6,
    }


def test_preflight_is_clean_when_shots_already_above_floor():
    result = WorkflowService._preflight_from_shots(
        [{"duration_seconds": 8}, {"duration_seconds": 10.5}], 5
    )
    assert result["waste_seconds"] == 0.0
    assert result["waste_ratio"] == 0.0


def test_preflight_ignores_invalid_or_missing_durations():
    result = WorkflowService._preflight_from_shots(
        [{"duration_seconds": "2"}, {}, {"duration_seconds": 0}, "bad"], 5
    )
    assert result["shots"] == 0
    assert result["billed_seconds"] == 0.0
    assert result["waste_ratio"] == 0.0
