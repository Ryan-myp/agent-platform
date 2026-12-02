from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import Settings
from app.providers.catalog import ModelCatalog
from app.services.production import (
    MIN_SHOT_SECONDS,
    _rescale_durations,
    normalize_scene_plan,
)
from app.services.workflow import WorkflowError, WorkflowService
from app.skills.loader import SkillLoader
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def _shot(index: int, duration: int) -> dict:
    return {
        "shot_id": f"S{index:02d}",
        "duration_seconds": duration,
        "aspect_ratio": "9:16",
        "purpose": "推进剧情",
        "image_prompt": "东方水墨风格，山道石阶，少年背剑独行",
        "video_prompt": "镜头缓慢前推，少年沿石阶向上走",
    }


def _plan(durations: list[int]) -> str:
    return json.dumps(
        {"shots": [_shot(i + 1, d) for i, d in enumerate(durations)], "edit_plan": {}},
        ensure_ascii=False,
    )


def test_over_budget_plan_is_compressed_to_the_brief():
    """brief 要 30 秒、模型给 51 秒时必须收敛——每多一秒都是一次付费生成。"""
    plan = normalize_scene_plan(_plan([10, 8, 7, 6, 9, 11]), max_shot_seconds=12, target_total_seconds=30)

    durations = [shot["duration_seconds"] for shot in plan["shots"]]
    assert sum(durations) == 30
    assert all(value >= MIN_SHOT_SECONDS for value in durations)
    assert plan["duration_note"]
    assert "51" in plan["duration_note"] and "30" in plan["duration_note"]
    # 派生字段必须跟着重算，否则生成时长会与计划时长脱节
    for shot in plan["shots"]:
        assert shot["generation_seconds"] + shot["fill_seconds"] == pytest.approx(
            shot["duration_seconds"], abs=0.01
        )


def test_product_ui_evidence_is_not_merged_away_by_duration_budget():
    """Brand evidence shots are creative obligations, not padding."""
    payload = {
        "shots": [
            {"shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
             "asset_kind": "generated_broll", "purpose": "开场问题",
             "image_prompt": "桌面", "video_prompt": "手部"},
            {"shot_id": "S02", "duration_seconds": 5, "aspect_ratio": "9:16",
             "asset_kind": "product_ui", "purpose": "模型矩阵证据",
             "source_note": "真实官网录屏", "image_prompt": "真实官网截图",
             "video_prompt": "真实官网录屏"},
            {"shot_id": "S03", "duration_seconds": 5, "aspect_ratio": "9:16",
             "asset_kind": "product_ui", "purpose": "OpenAI 兼容证据",
             "source_note": "真实官网录屏", "image_prompt": "真实官网截图",
             "video_prompt": "真实官网录屏"},
            {"shot_id": "S04", "duration_seconds": 5, "aspect_ratio": "9:16",
             "asset_kind": "product_ui", "purpose": "零留存与计费证据",
             "source_note": "真实官网录屏", "image_prompt": "真实官网截图",
             "video_prompt": "真实官网录屏"},
            {"shot_id": "S05", "duration_seconds": 5, "aspect_ratio": "9:16",
             "asset_kind": "brand_card", "purpose": "CTA",
             "image_prompt": "品牌卡", "video_prompt": "品牌卡"},
        ],
        "edit_plan": {"sequence": [f"S{i:02d}" for i in range(1, 6)]},
    }

    plan = normalize_scene_plan(
        json.dumps(payload, ensure_ascii=False),
        target_total_seconds=8,
        min_shot_seconds=5,
    )

    assert [shot["shot_id"] for shot in plan["shots"]] == ["S01", "S02", "S03", "S04", "S05"]
    assert [shot["asset_kind"] for shot in plan["shots"]][1:4] == ["product_ui", "product_ui", "product_ui"]


def test_three_second_budget_collapses_to_two_short_shots():
    """短档验证用的 3 秒计划：不允许多余镜头把成本放大。"""
    plan = normalize_scene_plan(_plan([10, 11]), max_shot_seconds=12, target_total_seconds=3)

    durations = [shot["duration_seconds"] for shot in plan["shots"]]
    assert sum(durations) == 3
    assert len(durations) == 2


def test_plan_within_tolerance_is_left_alone():
    """容差范围内不做压缩，也绝不写误导性的说明。"""
    plan = normalize_scene_plan(_plan([8, 8, 8]), max_shot_seconds=12, target_total_seconds=30)

    assert [shot["duration_seconds"] for shot in plan["shots"]] == [8, 8, 8]
    assert "duration_note" not in plan


def test_undershoot_is_flagged_not_padded():
    """明显短于目标时如实提示，不偷偷拉长（拉长会多花钱）。"""
    plan = normalize_scene_plan(_plan([3, 3]), max_shot_seconds=12, target_total_seconds=30)

    assert [shot["duration_seconds"] for shot in plan["shots"]] == [3, 3]
    assert "明显短于目标" in plan["duration_note"]


def test_rescale_never_produces_a_zero_second_shot():
    """极端预算下每镜仍至少 1 秒，不允许出现 0 秒空镜。"""
    rescaled = _rescale_durations([12] * 8, 4)

    assert all(value >= MIN_SHOT_SECONDS for value in rescaled)
    assert sum(rescaled) == 8


def test_plan_keeps_author_duration_even_below_model_minimum():
    """计划层不抬时长：本地运镜可以出 2 秒，模型最短 5 秒的限制只在真调模型时生效。"""
    plan = normalize_scene_plan(_plan([2, 2]), max_shot_seconds=12, target_total_seconds=3)

    assert [shot["duration_seconds"] for shot in plan["shots"]] == [2, 2]
    assert plan.get("duration_note") is None


def test_rescale_respects_a_model_minimum_when_one_is_supplied():
    """压缩时若传入模型下限，任何镜头都不得被压到下限以下。"""
    rescaled = _rescale_durations([10, 8, 7, 6, 9, 11], 30, min_shot_seconds=5)

    assert all(value >= 5 for value in rescaled)
    assert sum(rescaled) <= 30


def _service(tmp_path: Path, video: str = "agnes-video") -> WorkflowService:
    catalog = ModelCatalog.load(CATALOG_PATH)
    defaults = dict(catalog.defaults)
    defaults.update({"text": "agnes-text", "image": "agnes-image", "video": video})
    catalog = ModelCatalog(list(catalog.profiles.values()), defaults)
    settings = Settings(
        database_path=tmp_path / "budget.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={"AGNES_API_KEY": "test-key"},
    )
    return WorkflowService(
        store=ProjectStore(settings.database_path),
        settings=settings,
        skills=SkillLoader(ROOT / "skills"),
    )


def _project(service: WorkflowService, **overrides) -> dict:
    payload = {
        "track": "drama",
        "business": "古风武侠短剧",
        "product": "长安问道",
        "audience": "喜欢水墨风的短剧观众",
        "duration_seconds": 30,
        **overrides,
    }
    return service.create_project(payload)


def test_cost_estimate_reports_paid_calls_without_inventing_a_price(tmp_path: Path):
    service = _service(tmp_path)
    project = _project(service, duration_seconds=3)

    estimate = service.estimate_cost(project["id"])

    assert estimate["shot_count"] == 1
    assert estimate["shot_count_is_estimate"] is True
    # agnes-image / agnes-video 都是云端：每镜各一次付费调用
    assert estimate["image_calls"] == 1
    assert estimate["video_calls"] == 1
    assert estimate["total_paid_calls"] == 2
    assert estimate["unit_price"] is None
    assert "单价未知" in estimate["billing_note"]


def test_cost_estimate_uses_confirmed_shot_count(tmp_path: Path):
    service = _service(tmp_path)
    project = _project(service)
    stored = service.get_project(project["id"])
    stored["workflow"]["scenes"]["shots"] = json.loads(_plan([8, 8, 8]))["shots"]
    service.store.save(stored)

    estimate = service.estimate_cost(project["id"])

    assert estimate["shot_count"] == 3
    assert estimate["shot_count_is_estimate"] is False
    assert estimate["planned_seconds"] == 24
    assert estimate["total_paid_calls"] == 6


def test_continuity_mode_defaults_to_cut_and_can_switch_to_chain(tmp_path: Path):
    service = _service(tmp_path)
    project = _project(service)
    assert project["continuity_mode"] == "cut"

    updated = service.set_continuity(project["id"], "chain")
    assert updated["continuity_mode"] == "chain"


def test_unknown_continuity_mode_is_rejected(tmp_path: Path):
    service = _service(tmp_path)
    project = _project(service)

    with pytest.raises(WorkflowError) as excinfo:
        service.set_continuity(project["id"], "teleport")

    assert excinfo.value.status_code == 422


def test_queued_video_request_applies_chain_and_model_minimum(tmp_path: Path, monkeypatch):
    """Grok 走持久任务队列：链式承接与模型最短秒数必须在这条路径上也生效。

    修之前 _video_job_request 只看本镜关键帧、且把 2 秒原样发给上游，
    结果 chain 静默失效、上游 400（seconds must be an integer from 5 to 15）。
    """
    service = _service(tmp_path, video="aixinghuo-grok-video-3-t")
    project = _project(service, duration_seconds=10, continuity_mode="chain")
    stored = service.get_project(project["id"])
    stored["workflow"]["scenes"]["shots"] = json.loads(_plan([2, 2]))["shots"]
    stored["workflow"]["scenes"]["status"] = "ready"
    service.store.save(stored)

    monkeypatch.setattr(
        service,
        "_previous_shot_last_frame",
        lambda project, shot: "/media/previous-last-frame.png" if shot["shot_id"] == "S02" else None,
    )

    updated = service.get_project(project["id"])
    second = updated["workflow"]["scenes"]["shots"][1]
    request = service._video_job_request(updated, second)

    # 模型最短 5 秒：2 秒计划必须抬到 5 秒并留痕
    assert request["brief"]["duration_seconds"] == 5
    assert "最短只能生成 5 秒" in request["generation_note"]
    # 链式承接：以 S01 末帧为首帧，不是本镜关键帧
    assert request["reference_source"] == "previous_shot_last_frame"
    assert request["reference_images"] == ["/media/previous-last-frame.png"]
    # 入队与完成回填必须算出同一签名，否则轮询会把任务判成不一致
    assert service._video_request_signature(request) == service._video_request_signature(
        service._video_job_request(updated, second)
    )


def test_queued_video_request_falls_back_to_keyframe_when_chain_has_no_previous_frame(
    tmp_path: Path, monkeypatch
):
    service = _service(tmp_path, video="aixinghuo-grok-video-3-t")
    project = _project(service, duration_seconds=10, continuity_mode="chain")
    stored = service.get_project(project["id"])
    scenes = json.loads(_plan([5, 5]))
    scenes["shots"][0]["image"] = {"status": "ready", "asset_url": "/media/keyframe-s01.png"}
    stored["workflow"]["scenes"]["shots"] = scenes["shots"]
    stored["workflow"]["scenes"]["status"] = "ready"
    service.store.save(stored)
    monkeypatch.setattr(service, "_previous_shot_last_frame", lambda project, shot: None)

    updated = service.get_project(project["id"])
    first = updated["workflow"]["scenes"]["shots"][0]
    request = service._video_job_request(updated, first)

    assert request["reference_source"] == "shot_keyframe"
    # 没人工确认的关键帧不得送进付费模型
    assert request["reference_images"] == []
    assert "generation_note" not in request
