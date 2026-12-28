"""AI 星火一键品牌片服务测试：门禁、切片、提示词边界、缓存拼接、CTA 落版。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.providers.media import AssetStore, VideoSubmissionUncertainError
from app.services.brand_video import BrandVideoError, BrandVideoService
from app.store import ProjectStore


class StubProvider:
    ready = True

    def __init__(self, *, media_dir=None, fail=False, uncertain=False, fail_message=None):
        self.calls: list[dict] = []
        self.fail = fail
        self.fail_message = fail_message
        self.uncertain = uncertain
        self.media_dir = Path(media_dir) if media_dir else Path("/tmp")
        self.profile = type("P", (), {
            "model_id": "grok-imagine-video-H",
            "id": "aixinghuo-grok-video-3",
            "adapter": "aixinghuo_grok_video",
            "name": "AI 星火 Grok",
        })()

    def generate_video(self, *, project):
        self.calls.append(project)
        if self.uncertain:
            raise VideoSubmissionUncertainError("创建视频任务时供应商返回服务端错误（HTTP 502）")
        if self.fail:
            raise RuntimeError(self.fail_message or "upstream 400")
        # 返回一个本地绝对路径，_materialize 会直接拷过来（不触发 _download）。
        target = self.media_dir / f"brand-{len(self.calls)}.mp4"
        target.write_bytes(b"BRAND_MP4" * 200)
        return {"asset_url": str(target)}


def _fake_runner(cmd, **kwargs):
    out = str(cmd[-1])
    if "ffprobe" in str(cmd[0]):
        return subprocess.CompletedProcess(cmd, 0, stdout="8.0\n", stderr="")
    if out.endswith(".mp4"):
        Path(out).write_bytes(b"BRAND_MP4" * 200)
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _project(store: ProjectStore, *, approved=True, with_demo=True, with_snapshot=True, cta="立即预约试用"):
    shots = [
        {
            "shot_id": "S01",
            "asset_kind": "generated_broll",
            "aspect_ratio": "9:16",
            "duration_seconds": 5,
            "voiceover": "很多团队用 AI 写文案，却总停在第一步。",
            "screen_text": "真实痛点",
            "video_prompt": "团队在办公桌前讨论",
        },
        {
            "shot_id": "S02",
            "asset_kind": "generated_broll",
            "aspect_ratio": "9:16",
            "duration_seconds": 5,
            "voiceover": "先说清背景和目标，再让模型拆成可执行步骤。",
            "screen_text": "背景 + 目标",
            "video_prompt": "产品使用场景",
        },
    ]
    workflow = {
        "scenes": {"status": "approved" if approved else "draft"},
        "video": {"shots": shots},
    }
    if with_demo:
        workflow["product_demo"] = {"source_url": "/media/demo.mp4", "steps": []}
    project = {
        "id": "brand-1",
        "title": "品牌片演示",
        "mode": "workflow",
        "track": "marketing",
        "brief": {
            "product": "会员运营工具",
            "business": "为咖啡馆做会员运营",
            "audience": "小型咖啡馆老板",
            "product_facts": "已服务 200 家门店",
            "cta": cta,
            "duration_seconds": 30,
        },
        "workflow": workflow,
        "brand_kit_snapshot": (
            {"name": "AI 星火", "version": 1, "visual_guidelines": "简洁现代", "facts": []}
            if with_snapshot else None
        ),
        "created_at": "2026-12-04T00:00:00+00:00",
        "updated_at": "2026-12-04T00:00:00+00:00",
        "archived": False,
    }
    return store.save(project)


def _service(tmp_path, provider=None, **kwargs):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    assets.directory.mkdir(parents=True, exist_ok=True)
    provider = provider or StubProvider(media_dir=assets.directory)
    kwargs.setdefault("runner", _fake_runner)
    service = BrandVideoService(store, assets, provider, **kwargs)
    return service, store, assets, provider


# ---------- 门禁 ----------

def test_gate_passes_with_brand_inputs(tmp_path):
    service, store, *_ = _service(tmp_path)
    gate = BrandVideoService.gate(_project(store))
    assert gate["ready"] is True
    assert gate["blocking"] == []


def test_gate_blocks_missing_brand_kit_and_facts(tmp_path):
    service, store, *_ = _service(tmp_path)
    project = _project(store, with_snapshot=False)
    project["brief"]["product_facts"] = ""
    store.save(project)
    gate = BrandVideoService.gate(project)
    assert gate["ready"] is False
    assert "missing_brand_kit" in gate["blocking"]
    assert "missing_facts" in gate["blocking"]


def test_gate_blocks_product_ui_without_real_demo(tmp_path):
    service, store, *_ = _service(tmp_path)
    project = _project(store, with_demo=False)
    project["workflow"]["video"]["shots"][0]["asset_kind"] = "product_ui"
    store.save(project)
    gate = BrandVideoService.gate(project)
    assert gate["ready"] is False
    assert "product_ui_missing_demo" in gate["blocking"]


def test_gate_blocks_unapproved_scenes(tmp_path):
    service, store, *_ = _service(tmp_path)
    gate = BrandVideoService.gate(_project(store, approved=False))
    assert gate["ready"] is False
    assert "scenes_not_approved" in gate["blocking"]


def test_render_refuses_when_gate_not_ready(tmp_path):
    service, store, assets, provider = _service(tmp_path)
    project = _project(store, approved=False)
    with pytest.raises(BrandVideoError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 409
    assert provider.calls == []


# ---------- 切片与提示词 ----------

def test_slice_shot_keeps_pauses_and_bounded():
    text = "第一句话很短。第二句话也是。第三句是要把很长的内容在限度内切开避免超出模型单次时长。"
    slices = BrandVideoService._slice_shot({"voiceover": text})
    assert slices
    assert "".join(slices) == text
    assert all(len(item) <= 12 * 4.5 for item in slices)
    assert BrandVideoService._slice_shot({"voiceover": "   "}) == []


def test_prompt_uses_brand_anchor_and_forbids_fabrication():
    project = {
        "brief": {"product": "产品 A", "product_facts": "已核实事实 X"},
        "brand_kit_snapshot": {"name": "品牌 X", "visual_guidelines": "蓝白极简", "positioning": "高效工具"},
    }
    prompt = BrandVideoService._prompt_for_shot(project, {"video_prompt": "产品特写"})
    assert "品牌 X" in prompt
    assert "蓝白极简" in prompt
    assert "已核实事实 X" in prompt
    assert "不要臆造产品 UI" in prompt
    assert "不要出现任何文字" in prompt


# ---------- 编排 ----------

def test_render_generates_each_shot_and_places_single_cta(tmp_path):
    service, store, assets, provider = _service(tmp_path)
    project = _project(store)
    service._download = lambda url, target: target.write_bytes(b"BRAND_MP4" * 200)
    result = service.render(project["id"])

    assert result["mode"] == "brand_video"
    assert result["provider"] == "aixinghuo_grok_video"
    assert result["segment_count"] == 2
    assert result["shot_count"] == 2
    assert result["simulated"] is False
    assert result["cta"] == "立即预约试用"
    assert result["asset_url"].endswith(".mp4")
    assert len(provider.calls) == 2
    for call in provider.calls:
        assert call["native_audio"] is True
        assert call["native_subtitles"] is False
        assert call["dialogue"]
        assert "不要臆造产品 UI" in call["video_prompt"]
    # 单一 CTA 只落在最后一镜的最后切片
    assert "立即预约试用" not in provider.calls[0]["screen_text"]
    assert "立即预约试用" in provider.calls[-1]["screen_text"]
    saved = store.get(project["id"])
    assert saved["workflow"]["video"]["brand_video"]["segment_count"] == 2


def test_render_reuses_cache_without_resubmitting(tmp_path):
    provider = StubProvider()
    service, store, assets, provider = _service(tmp_path, provider=provider)
    project = _project(store)
    service._download = lambda url, target: target.write_bytes(b"BRAND_MP4" * 200)

    first = service.render(project["id"])
    assert first["cached_segments"] == 0
    assert len(provider.calls) == 2

    failing = StubProvider(fail=True)
    retry = BrandVideoService(store, assets, failing, runner=_fake_runner)
    retry._download = lambda url, target: target.write_bytes(b"BRAND_MP4" * 200)
    second = retry.render(project["id"])
    assert second["cached_segments"] == 2
    assert failing.calls == []


def test_render_uncertain_submission_does_not_retry(tmp_path):
    provider = StubProvider(uncertain=True)
    service, store, assets, provider = _service(tmp_path, provider=provider)
    project = _project(store)
    with pytest.raises(BrandVideoError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 502
    assert "不自动重试" in str(exc.value)
    assert len(provider.calls) == 1


def test_render_requires_provider_key(tmp_path):
    provider = StubProvider()
    provider.ready = False
    service, store, *_ = _service(tmp_path, provider=provider)
    project = _project(store)
    with pytest.raises(BrandVideoError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 503
    assert provider.calls == []


# ---------- 加强：事实溯源、成本预估、CTA 边界、缓存指纹 ----------

def test_gate_blocks_absolute_claim_and_unregistered_url(tmp_path):
    service, store, *_ = _service(tmp_path)
    project = _project(store)
    project["workflow"]["video"]["shots"][0]["voiceover"] = (
        "我们是行业第一，官网 www.fake-vendor.example。"
    )
    store.save(project)
    gate = BrandVideoService.gate(project)
    assert gate["ready"] is False
    assert "absolute_claim" in gate["blocking"]
    assert "unverified_url" in gate["blocking"]
    codes = {item["code"] for item in gate["fact_risks"]}
    assert {"absolute_claim", "unverified_url"} <= codes


def test_gate_warns_unverified_number_without_blocking(tmp_path):
    service, store, *_ = _service(tmp_path)
    project = _project(store)
    project["workflow"]["video"]["shots"][0]["voiceover"] = "效率提升 300%，欢迎体验。"
    store.save(project)
    gate = BrandVideoService.gate(project)
    assert gate["ready"] is True
    assert any("unverified_number" in item for item in gate["warning"])
    assert any(item["code"] == "unverified_number" for item in gate["fact_risks"])


def test_gate_estimate_matches_slice_plan(tmp_path):
    service, store, *_ = _service(tmp_path)
    project = _project(store)
    gate = BrandVideoService.gate(project)
    expected = sum(
        len(BrandVideoService._slice_shot(shot))
        for shot in project["workflow"]["video"]["shots"]
    )
    assert gate["estimate"]["segment_count"] == expected
    assert gate["estimate"]["estimated_seconds"] > 0
    assert "参考价" in gate["estimate"]["price_note"]


def test_render_places_cta_on_last_generated_slice_when_final_shot_has_no_dialogue(tmp_path):
    service, store, assets, provider = _service(tmp_path)
    project = _project(store)
    project["workflow"]["video"]["shots"].append({
        "shot_id": "S03",
        "asset_kind": "generated_broll",
        "aspect_ratio": "9:16",
        "duration_seconds": 5,
        "voiceover": "",
        "screen_text": "片尾",
        "video_prompt": "品牌落版",
    })
    store.save(project)
    service._download = lambda url, target: target.write_bytes(b"BRAND_MP4" * 200)
    result = service.render(project["id"])
    assert result["shot_count"] == 2
    assert result["segment_count"] == 2
    assert "立即预约试用" not in provider.calls[0]["screen_text"]
    assert "立即预约试用" in provider.calls[-1]["screen_text"]


def test_cache_key_includes_aspect_ratio_and_provider_base():
    args = ("anchor", "prompt", "台词", "要点", 5, "grok-imagine-video-H")
    first = BrandVideoService._cache_key(*args, "9:16", "https://a.example")
    different_ratio = BrandVideoService._cache_key(*args, "16:9", "https://a.example")
    different_provider = BrandVideoService._cache_key(*args, "9:16", "https://b.example")
    assert len({first, different_ratio, different_provider}) == 3


def test_render_409_error_points_to_readonly_diagnostic(tmp_path):
    provider = StubProvider(
        fail=True, fail_message="HTTP 409 Unable to reserve video balance"
    )
    service, store, assets, provider = _service(tmp_path, provider=provider)
    project = _project(store)
    with pytest.raises(BrandVideoError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 502
    assert "检查供应商状态" in str(exc.value)
    assert "不要重复提交付费任务" in str(exc.value)
    assert len(provider.calls) == 1


def test_cached_raw_clip_is_reburned_with_subtitles(tmp_path):
    vf_commands: list[list[str]] = []

    def counting_runner(cmd, **kwargs):
        if "-vf" in cmd:
            vf_commands.append(cmd)
        return _fake_runner(cmd, **kwargs)

    service, store, assets, provider = _service(tmp_path, runner=counting_runner)
    project = _project(store)
    service.render(project["id"])
    first_burns = len(vf_commands)
    assert first_burns >= 2
    assert len(provider.calls) == 2
    service.render(project["id"])
    assert len(provider.calls) == 2  # 第二次完全走缓存，不重复提交供应商
    assert len(vf_commands) == first_burns * 2  # 缓存原始片段每次仍烧字幕


def test_render_supports_explicit_agnes_profile_and_free_estimate(tmp_path):
    agnes = StubProvider(media_dir=tmp_path / "media")
    agnes.profile = type("P", (), {
        "model_id": "agnes-video-2.5-flash",
        "id": "agnes-agent-video-flash",
        "adapter": "agnes_video",
        "name": "Agnes Agent Video 2.5 Flash（限免）",
        "params": {"unit_price_cny_per_second": 0},
    })()
    resolved: list[str] = []
    service, store, assets, _ = _service(
        tmp_path,
        provider_resolver=lambda profile_id: (resolved.append(str(profile_id)), agnes)[1],
    )
    project = _project(store)
    gate = BrandVideoService.gate(project, provider=agnes)
    assert gate["estimate"]["estimated_cost_cny"] == 0
    assert "限免" in gate["estimate"]["price_note"]

    result = service.render(project["id"], "agnes-agent-video-flash")
    assert resolved == ["agnes-agent-video-flash"]
    assert result["provider"] == "agnes_video"
    assert result["provider_label"] == "Agnes Agent Video 2.5 Flash（限免）"
    assert result["profile_id"] == "agnes-agent-video-flash"
    assert "不保证中文台词唇形同步" in result["quality_note"]
    assert len(agnes.calls) == 2
