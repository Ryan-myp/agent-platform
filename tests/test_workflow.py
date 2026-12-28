from __future__ import annotations

import hashlib
import json
import re
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import LOCAL_VIDEO_ADAPTERS, ModelCatalog, ModelProfile
from app.providers.media import (
    AgnesVideoProvider,
    AssetStore,
    AudioSubmissionUncertainError,
    ComfyUILTXVideoProvider,
    ComfyUIWanVideoProvider,
    ImageSubmissionUncertainError,
    MediaProviderError,
    OpenAICompatibleAudioProvider,
    OpenAICompatibleImageProvider,
    VideoSubmissionUncertainError,
)
from app.providers.text import ChatResult, OpenAICompatibleTextProvider
from app.services.chat import ChatService
from app.services.workflow import WorkflowService

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def make_settings(tmp_path: Path, *, api_keys: dict[str, str] | None = None) -> Settings:
    test_keys = {
        "AGNES_API_KEY": "test-key",
        "ANTHROPIC_API_KEY": "test-key",
        "OPENAI_API_KEY": "test-key",
    }
    test_catalog = ModelCatalog.load(CATALOG_PATH)
    test_defaults = dict(test_catalog.defaults)
    # 测试固定用可离线桩替代的档位；出厂默认换成线上模型不应让这批测试变红。
    test_defaults.update({"video": "agnes-video", "text": "agnes-text", "image": "agnes-image"})
    test_catalog = ModelCatalog(list(test_catalog.profiles.values()), test_defaults)
    # Write into an isolated copy: tests that PUT /api/config/models must never
    # rewrite the repository's real catalog file.
    isolated_catalog_path = tmp_path / "models.json"
    isolated_catalog_path.write_text(
        json.dumps(test_catalog.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=isolated_catalog_path,
        model_catalog=test_catalog,
        api_keys=test_keys if api_keys is None else api_keys,
    )


def make_client(tmp_path, *, api_keys: dict[str, str] | None = None):
    return TestClient(
        create_app(settings=make_settings(tmp_path, api_keys=api_keys)),
        client=("127.0.0.1", 54321),
    )


def editable_model_catalog(config: dict) -> dict:
    fields = ("id", "name", "modality", "adapter", "model_id", "base_url", "params")
    return {
        "defaults": dict(config["defaults"]),
        "models": [{key: deepcopy(profile[key]) for key in fields} for profile in config["model_profiles"]],
    }


def app_with_temporary_catalog(tmp_path: Path) -> tuple[TestClient, Path]:
    catalog_path = tmp_path / "models-real.json"
    catalog_path.write_text(CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    settings = replace(make_settings(tmp_path), model_catalog_path=catalog_path)
    return TestClient(create_app(settings=settings), client=("127.0.0.1", 54321)), catalog_path


@pytest.fixture(autouse=True)
def isolate_workflow_text_provider(monkeypatch):
    class FakeTextProvider:
        def generate(self, *, system, user):
            if "当前步骤：scenes" in system:
                shots = [{
                    "shot_id": f"S{index:02d}", "duration_seconds": 10, "aspect_ratio": "9:16",
                    "purpose": f"展示产品 {index}", "visual_description": "咖啡杯置于桌面",
                    "voiceover": "", "screen_text": "手作咖啡", "transition": "淡入",
                    "continuity": "保持杯身颜色一致", "image_prompt": "暖色木桌上的咖啡杯，杯身颜色与视觉设定一致，柔和自然光，竖屏构图",
                    "video_prompt": "镜头缓慢推近咖啡杯，杯身保持稳定，背景不变",
                    "negative_prompt": "避免标识变形、额外文字和多余物体",
                } for index in range(1, 4)]
                return json.dumps({
                    "shots": shots,
                    "edit_plan": {"sequence": ["S01", "S02", "S03"], "pacing": "舒缓", "transitions": "淡入"},
                }, ensure_ascii=False)
            return "测试用的阶段草稿"

        def chat(self, *, messages, tools=None):
            return ChatResult(text="测试助手回复")

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: FakeTextProvider(),
    )


def new_project(client, model=None):
    return client.post(
        "/api/projects",
        json={
            "track": "marketing",
            "business": "帮助小型咖啡馆经营会员",
            "product": "咖啡馆会员工具",
            "audience": "希望提高复购的小型咖啡馆经营者",
            "platform": "抖音",
            "style": "真实、温暖",
            "duration_seconds": 30,
            "model": model or "agnes-text",
            "marketing_gate_mode": "legacy",
        },
    )


def test_home_page_avoids_stale_markup_and_loads_versioned_assets(tmp_path):
    client = make_client(tmp_path)
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, no-cache, must-revalidate"
    assert 'id="open-records"' in response.text
    assert 'id="confirm-dialog"' in response.text
    app_match = re.search(r'/static/app\.js\?v=(\d+)', response.text)
    css_match = re.search(r'/static/style\.css\?v=(\d+)', response.text)
    assert app_match and css_match, "静态资源必须带版本号，避免浏览器用旧缓存"

    stylesheet = client.get(f"/static/style.css?v={css_match.group(1)}")
    assert stylesheet.status_code == 200
    assert "fonts.googleapis.com" not in stylesheet.text
    assert stylesheet.headers["cache-control"] == "no-cache"


def test_create_generate_edit_and_approve_advances_one_stage(tmp_path):
    client = make_client(tmp_path)
    created = new_project(client)
    assert created.status_code == 201
    project = created.json()
    assert project["mode"] == "workflow"
    assert project["active_stage"] == "script"

    generated = client.post(
        f"/api/projects/{project['id']}/generate/script",
        json={"model": "claude-sonnet"},
    )
    assert generated.status_code == 200
    assert generated.json()["workflow"]["script"]["status"] == "ready"
    assert generated.json()["model"] == "claude-sonnet"

    edited = client.put(
        f"/api/projects/{project['id']}/content/script",
        json={"content": "已人工修改并审阅的脚本"},
    )
    assert edited.status_code == 200
    assert edited.json()["workflow"]["script"]["content"] == "已人工修改并审阅的脚本"

    approved = client.post(f"/api/projects/{project['id']}/approve/script")
    assert approved.status_code == 200
    assert approved.json()["workflow"]["script"]["status"] == "approved"
    assert approved.json()["active_stage"] == "prompt"


def test_project_track_persists_and_invalid_tracks_are_rejected(tmp_path):
    client = make_client(tmp_path)
    payload = {
        "track": "drama",
        "business": "被忽视的长女回乡争取旧宅产权",
        "product": "旧宅回声 EP001",
        "audience": "都市家庭悬疑观众",
        "platform": "竖屏短剧",
        "style": "真人短剧，克制写实",
        "duration_seconds": 60,
        "model": "agnes-text",
    }

    created = client.post("/api/projects", json=payload)

    assert created.status_code == 201
    assert created.json()["track"] == "drama"
    assert created.json()["brief"]["product"] == "旧宅回声 EP001"
    payload["track"] = "unknown"
    assert client.post("/api/projects", json=payload).status_code == 422


def test_marketing_script_prompt_uses_brief_facts_and_distinct_information_beats(tmp_path, monkeypatch):
    received = {}

    class CaptureProvider:
        def generate(self, *, system, user):
            received["system"] = system
            received["user"] = user
            return "测试营销脚本草稿"

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: CaptureProvider(),
    )
    client = make_client(tmp_path)
    facts = "官网自述：只需更改 Base URL 和 API Key；尚未独立核验。"
    demo = "录屏展示现有 SDK 配置中修改 endpoint 和 key，再发起一次调用。"
    project = client.post("/api/projects", json={
        "track": "marketing",
        "business": "为开发者提供模型 API 接入服务",
        "product": "模型 API 服务",
        "audience": "需要接入模型 API 的开发者",
        "product_facts": facts,
        "demo_material": demo,
        "cta": "访问官网查看接入文档",
        "platform": "竖屏短视频",
        "style": "清楚、可信",
        "duration_seconds": 15,
        "model": "agnes-text",
        "marketing_gate_mode": "strict",
    }).json()

    generated = client.post(f"/api/projects/{project['id']}/generate/script", json={})

    assert generated.status_code == 200
    brief = generated.json()["brief"]
    assert brief["product_facts"] == facts
    assert brief["demo_material"] == demo
    assert brief["cta"] == "访问官网查看接入文档"
    assert facts in received["user"]
    assert demo in received["user"]
    assert "访问官网查看接入文档" in received["user"]
    assert brief["audio_mode"] == "voiceover_music"
    assert "本拍新增信息" in received["system"]
    assert "不得用同义句重复一个卖点" in received["system"]
    assert "不得伪造产品 UI" in received["system"]
    assert "品牌营销创意标准" in received["system"]
    assert "声音方案（必须遵守）" in received["system"]
    assert "旁白 + 配乐" in received["system"]


def test_marketing_demo_steps_are_carried_into_scene_prompt(tmp_path, monkeypatch):
    received = {}

    class CaptureProvider:
        def generate(self, *, system, user):
            received["system"] = system
            received["user"] = user
            return "阶段草稿"

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: CaptureProvider(),
    )
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "API 网关", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
        "product_demo_steps": "打开模型广场\n选择 Claude\n复制 API Key\n修改 base URL\n发起请求",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["active_stage"] = "scenes"
    for stage in ("script", "prompt", "storyboard"):
        stored["workflow"][stage].update({"status": "approved", "content": "已确认"})
    workflow.store.save(stored)

    response = client.post(f"/api/projects/{project['id']}/generate/scenes", json={})
    assert response.status_code == 200
    assert "打开模型广场" in received["user"]
    assert "product_demo_steps" in received["user"]
    assert "选择模型、修改 base URL" in received["system"]


def test_marketing_project_exposes_campaign_readiness_and_blocks_incomplete_launch(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing",
        "business": "为开发者提供模型 API 接入",
        "product": "AI 星火",
        "audience": "需要多模型接入的开发者与企业",
        "platform": "抖音 / Reels / Shorts",
        "style": "真实、克制、清晰",
        "duration_seconds": 15,
        "model": "agnes-text",
        "marketing_gate_mode": "strict",
    }).json()

    detail = client.get(f"/api/projects/{project['id']}").json()
    readiness = detail["marketing_readiness"]
    assert readiness["ready"] is False
    assert "missing_brand_kit" in readiness["blocking"]
    assert "missing_facts" in readiness["blocking"]
    assert "missing_demo" in readiness["warning"]
    assert "missing_cta" in readiness["warning"]

    blocked = client.post(
        f"/api/projects/{project['id']}/shots/S01/video",
        headers={"Origin": "http://testserver"},
    )
    assert blocked.status_code in {404, 409}


def test_marketing_readiness_clears_after_brand_evidence_is_linked(tmp_path):
    client = make_client(tmp_path)
    kit = client.post("/api/brand-kits", json={
        "name": "AI 星火",
        "website_url": "https://aixinghuo.net/",
        "positioning": "统一接入多家大模型的 API 网关",
        "voice_style": "清晰、克制",
        "visual_guidelines": "真实开发者桌面、官网页面和克制的电影感光影。",
        "facts": [{
            "claim": "一个 API Key 调用 50+ 上游、100+ 模型。",
            "source_url": "https://aixinghuo.net/",
            "confirmed_by_user": True,
        }],
    }, headers={"Origin": "http://testserver"})
    assert kit.status_code == 201
    kit = kit.json()
    project = client.post("/api/projects", json={
        "track": "marketing",
        "brand_kit_id": kit["id"],
        "business": "为开发者提供模型 API 接入",
        "product": "AI 星火",
        "audience": "需要多模型接入的开发者与企业",
        "product_facts": "官网：一个 API Key 调用 50+ 上游、100+ 模型。",
        "demo_material": "真实官网首页与 API 接入步骤录屏。",
        "cta": "访问 aixinghuo.net 查看接入方式",
        "platform": "抖音 / Reels / Shorts",
        "style": "真实、克制、电影感",
        "duration_seconds": 15,
        "model": "agnes-text",
        "marketing_gate_mode": "strict",
    }, headers={"Origin": "http://testserver"}).json()

    detail = client.get(f"/api/projects/{project['id']}").json()
    readiness = detail["marketing_readiness"]
    assert readiness["ready"] is True
    assert readiness["blocking"] == []
    assert "brand_kit" in readiness["passes"]
    assert "facts" in readiness["passes"]
    assert detail["marketing_audit"]["ready_for_generation"] is True


def test_marketing_publish_review_accepts_complete_brand_ready_project(tmp_path):
    client = make_client(tmp_path)
    kit = client.post("/api/brand-kits", json={
        "name": "AI 星火",
        "website_url": "https://aixinghuo.net/",
        "positioning": "统一接入多家大模型",
        "voice_style": "清晰、克制",
        "visual_guidelines": "真实产品页面和开发者桌面。",
        "facts": [{
            "claim": "官网描述统一接入 OpenAI / Claude / Gemini 等主流大模型。",
            "source_url": "https://aixinghuo.net/",
            "confirmed_by_user": True,
        }],
    }, headers={"Origin": "http://testserver"}).json()
    project = client.post("/api/projects", json={
        "track": "marketing", "brand_kit_id": kit["id"], "business": "模型网关",
        "product": "AI 星火", "audience": "开发者",
        "product_facts": "官网描述统一接入主流大模型。",
        "demo_material": "真实官网页面。",
        "cta": "访问 aixinghuo.net",
        "platform": "短视频", "style": "克制", "duration_seconds": 15,
        "model": "agnes-text",
        "marketing_gate_mode": "strict",
    }, headers={"Origin": "http://testserver"}).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["workflow"]["scenes"].update({
        "status": "approved",
        "content": json.dumps({"shots": [{"shot_id": "S01"}], "edit_plan": {"sequence": ["S01"]}}),
    })
    stored["workflow"]["video"]["shots"] = [{
        "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
        "purpose": "开场钩子与产品", "visual_description": "真实开发者桌面",
        "video_prompt": "真实桌面", "image_prompt": "真实桌面",
        "video": {"status": "ready", "asset_url": "/media/s01.mp4"},
    }]
    stored["workflow"]["video"]["final_video"] = {
        "status": "ready", "asset_url": "/media/final.mp4",
        "sha256": "a" * 64, "duration_seconds": 5,
        "rendered_at": "2026-01-01T00:00:00+00:00",
    }
    stored["workflow"]["video"]["final_video"]["source_signature"] = (
        __import__("app.services.video_assembly", fromlist=["VideoAssemblyService"])
        .VideoAssemblyService._signature(stored)
    )
    workflow.store.save(stored)

    detail = client.get(f"/api/projects/{project['id']}").json()
    revision = detail["review_targets"]["final_video"]["revision"]
    approved = client.post(
        f"/api/projects/{project['id']}/reviews",
        json={
            "target_type": "final_video", "target_revision": revision,
            "decision": "approved", "category": "general", "note": "",
        },
        headers={"Origin": "http://testserver"},
    )
    assert approved.status_code == 201
    record = approved.json()["review_records"][0]
    assert record["publish_checklist"]


def test_marketing_publish_review_requires_complete_final_video_and_version(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供模型网关", "product": "AI 星火",
        "audience": "开发者", "platform": "短视频", "style": "克制", "duration_seconds": 15,
        "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    video = stored["workflow"]["video"]
    stored["workflow"]["scenes"].update({
        "status": "approved",
        "content": json.dumps({"shots": [{"shot_id": "S01"}], "edit_plan": {"sequence": ["S01"]}}),
    })
    video["shots"] = [{
        "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
        "purpose": "品牌开场", "visual_description": "开发者桌面",
        "video_prompt": "真实桌面", "image_prompt": "真实桌面",
        "video": {"status": "ready", "asset_url": "/media/s01.mp4"},
    }]
    video["final_video"] = {
        "status": "ready",
        "asset_url": "/media/final.mp4",
        "sha256": "a" * 64,
        "duration_seconds": 5,
        "rendered_at": "2026-01-01T00:00:00+00:00",
    }
    video["final_video"]["source_signature"] = __import__(
        "app.services.video_assembly", fromlist=["VideoAssemblyService"]
    ).VideoAssemblyService._signature(stored)
    workflow.store.save(stored)

    detail = client.get(f"/api/projects/{project['id']}").json()
    revision = detail["review_targets"]["final_video"]["revision"]
    incomplete = client.post(
        f"/api/projects/{project['id']}/reviews",
        json={
            "target_type": "final_video", "target_revision": revision,
            "decision": "approved", "category": "general", "note": "",
        },
        headers={"Origin": "http://testserver"},
    )
    assert incomplete.status_code == 409
    assert "品牌" in incomplete.json()["detail"]


def test_marketing_silent_audio_mode_is_preserved_in_project_and_generation_prompt(tmp_path, monkeypatch):
    received = {}

    class CaptureProvider:
        def generate(self, *, system, user):
            received["system"] = system
            return "短视频脚本草稿。"

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: CaptureProvider(),
    )
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供开发者工具", "product": "星火 API",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
        "audio_mode": "silent",
    }).json()

    generated = client.post(f"/api/projects/{project['id']}/generate/script", json={})

    assert generated.status_code == 200
    assert generated.json()["brief"]["audio_mode"] == "silent"
    assert "用户明确选择静音" in received["system"]
    assert "不写旁白、配乐或音效" in received["system"]


def test_assembly_settings_can_update_marketing_audio_mode(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供开发者工具", "product": "星火 API",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()

    response = client.put(
        f"/api/projects/{project['id']}/assembly-settings",
        headers={"Origin": "http://testserver"},
        json={
            "output_aspect_ratio": "9:16", "output_frame_mode": "pad", "output_preset": "standard",
            "audio_mode": "silent",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["brief"]["audio_mode"] == "silent"


def test_marketing_quality_flags_missing_facts_and_repetitive_shots_without_blocking(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing",
        "business": "为开发者提供 API 接入服务",
        "product": "模型 API 服务",
        "audience": "需要接入模型 API 的开发者",
        "duration_seconds": 15,
        "model": "agnes-text",
    }).json()
    project_id = project["id"]
    script = """第 1 拍
本拍新增信息：只需更换 Base URL 和 API Key，即可沿用现有 SDK。
画面：开发者修改配置后发起一次 API 调用。

第 2 拍
本拍新增信息：只要换 Base URL 与 API Key，就能继续使用现有 SDK。
画面：开发者再次修改配置后发起一次 API 调用。"""
    workflow = client.app.state.workflow
    saved = workflow.get_project(project_id)
    saved["workflow"]["script"].update({"status": "ready", "content": script})
    workflow.store.save(saved)

    report = client.post(f"/api/projects/{project_id}/quality/script").json()
    codes = {finding["code"] for finding in report["findings"]}

    assert "marketing_facts_missing" in codes
    assert "marketing_repeated_information" in codes
    assert "marketing_demo_missing" in codes
    approved = client.post(f"/api/projects/{project_id}/approve/script")
    assert approved.status_code == 200, approved.text
    assert approved.json()["active_stage"] == "prompt"

    plan = {
        "shots": [{
            "shot_id": f"S{index:02d}", "duration_seconds": 5, "aspect_ratio": "9:16",
            "purpose": "展示开发者修改 API 配置",
            "visual_description": "开发者在同一界面更换 Base URL 和 API Key，再提交请求",
            "image_prompt": "开发者操作 API 配置界面，清楚展示真实配置步骤",
            "video_prompt": "镜头跟随开发者修改配置并提交请求",
        } for index in (1, 2)],
        "edit_plan": {"sequence": ["S01", "S02"]},
    }
    saved = workflow.get_project(project_id)
    saved["workflow"]["scenes"].update({"status": "ready", "content": json.dumps(plan, ensure_ascii=False)})
    workflow.store.save(saved)
    scene_report = client.post(f"/api/projects/{project_id}/quality/scenes").json()
    assert any(finding["code"] == "repeated_shot_content" for finding in scene_report["findings"])
    assert scene_report["creative_review"]["status"] == "manual_review_required"
    assert scene_report["creative_review"]["heuristic_only"] is True
    scene_codes = {finding["code"] for finding in scene_report["findings"]}
    assert {"marketing_brand_identity_not_detected", "marketing_cta_not_detected", "marketing_voiceover_missing"}.issubset(scene_codes)


    saved = workflow.get_project(project_id)
    saved["workflow"]["storyboard"].update({
        "status": "ready",
        "content": "S01\n演示：开发者修改 Base URL 后发起调用。\nS02\n演示：开发者修改 Base URL 后发起调用。",
    })
    workflow.store.save(saved)
    storyboard_report = client.post(f"/api/projects/{project_id}/quality/storyboard").json()
    assert any(finding["code"] == "repeated_storyboard_visuals" for finding in storyboard_report["findings"])


def test_marketing_scenes_warn_when_generated_text_is_inside_video_prompt(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["workflow"]["scenes"].update({
        "status": "ready",
        "content": json.dumps({
            "shots": [{
                "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
                "purpose": "产品证据", "visual_description": "开发者桌面",
                "image_prompt": "终端里显示 aixinghuo.net 和中文品牌名",
                "video_prompt": "画面中烧录中文字幕和 Logo",
            }],
            "edit_plan": {"sequence": ["S01"]},
        }),
    })
    workflow.store.save(stored)

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    assert any(item["code"] == "model_generated_text_risk" for item in report["findings"])


def test_marketing_scenes_reject_evidence_shots_that_are_only_generated_broll(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["workflow"]["scenes"].update({
        "status": "ready",
        "content": json.dumps({
            "shots": [{
                "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
                "purpose": "真实证据：展示 API Key 统一接入与模型广场",
                "asset_kind": "product_ui",
                "visual_description": "开发者桌面",
                "image_prompt": "真实开发者桌面",
                "video_prompt": "手指敲击键盘",
            }],
            "edit_plan": {"sequence": ["S01"]},
        }),
    })
    workflow.store.save(stored)

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    assert any(item["code"] == "marketing_evidence_needs_product_asset" for item in report["findings"])
    codes = {item["code"] for item in report["findings"]}
    assert "marketing_product_demo_not_rendered" in codes


def test_marketing_scene_quality_flags_static_broll_without_state_change(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["workflow"]["scenes"].update({
        "status": "ready",
        "content": json.dumps({
            "shots": [{
                "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
                "asset_kind": "generated_broll",
                "purpose": "品牌氛围",
                "visual_description": "桌面与键盘的静态特写",
                "image_prompt": "阳光下的桌面键盘",
                "video_prompt": "镜头缓慢推近桌面键盘",
            }],
            "edit_plan": {"sequence": ["S01"]},
        }),
    })
    workflow.store.save(stored)

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    assert any(
        item["code"] == "marketing_shot_without_state_change"
        for item in report["findings"]
    )


def test_marketing_scene_quality_flags_evidence_before_problem(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["workflow"]["scenes"].update({
        "status": "ready",
        "content": json.dumps({
            "shots": [{
                "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
                "asset_kind": "generated_broll", "purpose": "开场钩子：多套配置造成混乱",
                "visual_description": "开发者看到多套配置并皱眉",
                "image_prompt": "开发者面对多套 API 配置",
                "video_prompt": "镜头推近屏幕上的多套配置",
            }],
            "edit_plan": {
                "sequence": ["S01"],
                "product_demo_placement": "start",
            },
        }),
    })
    workflow.store.save(stored)
    stored = workflow.get_project(project["id"])
    stored["workflow"]["product_demo"] = {
        "steps": [{"label": "打开模型广场", "start_seconds": 0, "end_seconds": 2}],
        "rendered_timeline": {"asset_url": "/media/demo.mp4"},
    }
    workflow.store.save(stored)

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    assert any(item["code"] == "marketing_product_demo_too_early" for item in report["findings"])


def test_scene_duration_warning_shows_actual_delta_and_percentage(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "介绍服务", "product": "示例服务",
        "audience": "开发者", "duration_seconds": 30, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    saved = workflow.get_project(project["id"])
    plan = {
        "shots": [{
            "shot_id": f"S{index:02d}", "duration_seconds": 5, "aspect_ratio": "9:16",
            "purpose": f"信息点 {index}", "visual_description": f"不同的演示动作 {index}",
            "image_prompt": f"演示画面 {index}", "video_prompt": f"镜头动作 {index}",
        } for index in range(1, 9)],
        "edit_plan": {"sequence": [f"S{index:02d}" for index in range(1, 9)]},
    }
    saved["workflow"]["scenes"].update({"status": "ready", "content": json.dumps(plan, ensure_ascii=False)})
    workflow.store.save(saved)

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    duration_warning = next(finding for finding in report["findings"] if finding["code"] == "duration_mismatch")

    assert "合计 40 秒" in duration_warning["message"]
    assert "目标 30 秒" in duration_warning["message"]
    assert "多 10 秒（+33%）" in duration_warning["message"]


def test_marketing_storyboard_prompt_requires_distinct_visual_information(tmp_path, monkeypatch):
    received = {}

    class CaptureProvider:
        def generate(self, *, system, user):
            received["system"] = system
            received["user"] = user
            return "S01：展示真实配置步骤，说明如何接入。"

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: CaptureProvider(),
    )
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing",
        "business": "为开发者提供模型 API 接入服务",
        "product": "模型 API 服务",
        "audience": "需要接入模型 API 的开发者",
        "product_facts": "官网自述兼容 OpenAI SDK，尚未独立核验。",
        "demo_material": "录屏展示修改 endpoint 并实际发起 API 调用。",
        "duration_seconds": 15,
        "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    saved = workflow.get_project(project["id"])
    saved["workflow"]["script"].update({"status": "approved", "content": "已确认脚本：展示接入方式和实际调用。"})
    saved["workflow"]["prompt"].update({"status": "approved", "content": "已确认视觉设定。"})
    saved["active_stage"] = "storyboard"
    workflow.store.save(saved)

    generated = client.post(f"/api/projects/{project['id']}/generate/storyboard", json={})

    assert generated.status_code == 200, generated.text
    assert "相邻镜头必须在信息、动作、景别或演示阶段上有可见变化" in received["system"]
    assert "没有素材则不得捏造 UI" in received["system"]
    assert "录屏展示修改 endpoint 并实际发起 API 调用。" in received["user"]


def test_drama_track_uses_only_drama_stage_guidance(tmp_path, monkeypatch):
    received = {}

    class CaptureProvider:
        def generate(self, *, system, user):
            received["system"] = system
            received["user"] = user
            return "测试短剧脚本草稿"

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: CaptureProvider(),
    )
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "drama",
        "business": "长女回乡争取旧宅",
        "product": "旧宅回声",
        "audience": "都市家庭悬疑观众",
        "platform": "竖屏短剧",
        "style": "真人短剧，克制写实",
        "duration_seconds": 60,
        "model": "agnes-text",
    }).json()

    generated = client.post(f"/api/projects/{project['id']}/generate/script", json={})

    assert generated.status_code == 200
    assert generated.json()["workflow"]["script"]["content"] == "测试短剧脚本草稿"
    assert "短剧 / 漫剧" in received["system"]
    assert "短剧 / 漫剧脚本" in received["system"]
    assert "竖屏短视频脚本" not in received["system"]
    assert "核心卖点" not in received["system"]
    assert "明确 CTA" not in received["system"]
    assert "故事背景 / 核心设定" in received["user"]
    assert "短剧 / 漫剧创作 brief" in received["user"]


def test_drama_chat_context_uses_story_labels_and_no_marketing_assumptions():
    context = ChatService._context({
        "mode": "workflow",
        "track": "drama",
        "brief": {
            "business": "长女回乡争取旧宅",
            "product": "旧宅回声",
            "audience": "都市悬疑观众",
            "platform": "竖屏短剧",
            "duration_seconds": 60,
            "style": "真人写实",
        },
        "workflow": {},
    })

    assert "这是短剧 / 漫剧创作项目" in context
    assert "故事背景 / 核心设定" in context
    assert "长女回乡争取旧宅" in context
    assert "品牌营销视频项目" not in context
    assert "不强加品牌卖点" in context


def test_cannot_skip_unconfirmed_stage_or_approve_empty_stage(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    project_id = project["id"]

    skipped = client.post(f"/api/projects/{project_id}/generate/storyboard", json={})
    assert skipped.status_code == 409
    empty_approval = client.post(f"/api/projects/{project_id}/approve/script")
    assert empty_approval.status_code == 409

    client.post(f"/api/projects/{project_id}/generate/script", json={})
    still_locked = client.post(f"/api/projects/{project_id}/generate/prompt", json={})
    assert still_locked.status_code == 409


def test_scene_tasks_are_validated_before_save_and_approval(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    project_id = project["id"]
    for stage in ("script", "prompt", "storyboard"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    generated = client.post(f"/api/projects/{project_id}/generate/scenes", json={})
    assert generated.status_code == 200
    plan = json.loads(generated.json()["workflow"]["scenes"]["content"])
    assert len(plan["shots"]) == 3
    assert all(4 <= shot["duration_seconds"] <= 12 for shot in plan["shots"])
    assert all("暖色木桌" in shot["image_prompt"] for shot in plan["shots"])

    plan["shots"][0]["duration_seconds"] = 13
    invalid_edit = client.put(
        f"/api/projects/{project_id}/content/scenes",
        json={"content": json.dumps(plan, ensure_ascii=False)},
    )
    assert invalid_edit.status_code == 422
    assert invalid_edit.json()["detail"].find("1–12 秒") >= 0

    approved = client.post(f"/api/projects/{project_id}/approve/scenes")
    assert approved.status_code == 200
    assert approved.json()["active_stage"] == "video"
    shots = approved.json()["workflow"]["video"]["shots"]
    assert len(shots) == 3
    assert all(shot["image"]["status"] == "pending" and shot["video"]["status"] == "pending" for shot in shots)


def test_scene_plan_parser_extracts_json_from_model_wrappers():
    from app.services.production import normalize_scene_plan

    payload = {
        "shots": [{
            "shot_id": "S01", "duration_seconds": 5,
            "image_prompt": "A student in a rainy courtyard", "video_prompt": "Slow push in",
        }],
        "edit_plan": {},
    }
    wrapped = f"生成结果如下：\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```\n完毕。"

    plan = normalize_scene_plan(wrapped)

    assert [shot["shot_id"] for shot in plan["shots"]] == ["S01"]
    assert plan["edit_plan"]["sequence"] == ["S01"]


def test_scene_plan_parser_salvages_complete_shots_when_edit_plan_is_truncated():
    from app.services.production import normalize_scene_plan

    shots = [{
        "shot_id": "S01", "duration_seconds": 5,
        "image_prompt": "A student in a rainy courtyard", "video_prompt": "Slow push in",
    }]
    truncated = (
        '```json\n{"shots":'
        + json.dumps(shots, ensure_ascii=False)
        + ',"edit_plan":{"sequence":["S01"],"transitions":"'
    )

    plan = normalize_scene_plan(truncated)

    assert [shot["shot_id"] for shot in plan["shots"]] == ["S01"]
    assert plan["edit_plan"]["sequence"] == ["S01"]
    assert plan["edit_plan"]["transitions"] == ""


def test_scene_plan_validates_product_demo_placement_anchor():
    from app.services.production import ScenePlanError, normalize_scene_plan

    payload = {
        "shots": [{
            "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
            "purpose": "开场问题", "visual_description": "开发者面对多套配置",
            "image_prompt": "开发者在多套 API 配置前皱眉",
            "video_prompt": "镜头缓慢推近屏幕上的多套配置",
        }],
        "edit_plan": {
            "sequence": ["S01"],
            "product_demo_placement": "before:S99",
        },
    }

    with pytest.raises(ScenePlanError, match="product_demo_placement"):
        normalize_scene_plan(json.dumps(payload, ensure_ascii=False))


def test_invalid_scene_model_output_is_preserved_for_editing(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    project_id = new_project(client).json()["id"]
    for stage in ("script", "prompt", "storyboard"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    raw_output = '{"shots": ['
    created_profiles = []

    class InvalidSceneProvider:
        def generate(self, *, system, user):
            assert "只输出一个完整 JSON 对象" in system
            assert "image_prompt、video_prompt 各不超过 260 个汉字" in system
            assert "不输出整段英文或中英对照" in system
            return raw_output

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: (created_profiles.append(profile) or InvalidSceneProvider()),
    )
    generated = client.post(f"/api/projects/{project_id}/generate/scenes", json={})

    assert generated.status_code == 200
    item = generated.json()["workflow"]["scenes"]
    assert item["status"] == "ready"
    assert item["content"] == raw_output
    assert created_profiles[0].params["max_tokens"] == 8000
    assert item["validation_error"]
    assert client.post(f"/api/projects/{project_id}/approve/scenes").status_code == 422

    valid_plan = {
        "shots": [{
            "shot_id": f"S{index:02d}", "duration_seconds": 5,
            "image_prompt": "A student in a rainy courtyard, warm golden hairpin light",
            "video_prompt": "Slow push in toward the student",
        } for index in range(1, 7)],
        "edit_plan": {},
    }
    saved = client.put(
        f"/api/projects/{project_id}/content/scenes",
        json={"content": json.dumps(valid_plan, ensure_ascii=False)},
    )
    assert saved.status_code == 200
    assert "validation_error" not in saved.json()["workflow"]["scenes"]
    approved = client.post(f"/api/projects/{project_id}/approve/scenes")
    assert approved.status_code == 200
    assert len(approved.json()["workflow"]["video"]["shots"]) == 6


def test_approval_rejects_stage_content_with_explicit_blockers(tmp_path):
    client = make_client(tmp_path)
    project_id = new_project(client).json()["id"]
    assert client.post(f"/api/projects/{project_id}/generate/script", json={}).status_code == 200

    blocked_content = "根据 brief，关键信息缺失或模糊，无法直接撰写有效脚本。请补充产品与受众信息后再继续。"
    edited = client.put(
        f"/api/projects/{project_id}/content/script",
        json={"content": blocked_content},
    )
    assert edited.status_code == 200

    response = client.post(f"/api/projects/{project_id}/approve/script")

    assert response.status_code == 409
    assert "不能确认" in response.json()["detail"]
    project = client.get(f"/api/projects/{project_id}").json()
    assert project["active_stage"] == "script"
    assert project["workflow"]["script"]["status"] == "ready"


def test_generation_stops_before_model_call_for_blocked_upstream_content(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    project = new_project(client).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    blocked_content = "当前关键信息缺失或模糊，必须补充后才能生成有效内容。"
    for stage in ("script", "prompt", "storyboard"):
        stored["workflow"][stage].update({"status": "approved", "content": blocked_content})
    stored["active_stage"] = "scenes"
    workflow.store.save(stored)

    provider_created = []
    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: provider_created.append(profile.id),
    )
    response = client.post(f"/api/projects/{project['id']}/generate/scenes", json={})

    assert response.status_code == 409
    assert "脚本、视觉设定、分镜" in response.json()["detail"]
    assert "本次未调用模型" in response.json()["detail"]
    assert provider_created == []


def test_empty_scene_plan_error_suggests_reviewing_blocked_upstream_content(tmp_path, monkeypatch):
    class EmptySceneProvider:
        def generate(self, *, system, user):
            return json.dumps({"shots": [], "edit_plan": {}})

    client = make_client(tmp_path)
    project_id = new_project(client).json()["id"]
    for stage in ("script", "prompt", "storyboard"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: EmptySceneProvider(),
    )
    response = client.post(f"/api/projects/{project_id}/generate/scenes", json={})

    assert response.status_code == 200
    item = response.json()["workflow"]["scenes"]
    assert item["status"] == "ready"
    assert "shots 为空" in item["validation_error"]
    assert "回退补齐信息" in item["validation_error"]
    project = client.get(f"/api/projects/{project_id}").json()
    assert project["active_stage"] == "scenes"
    assert project["workflow"]["scenes"]["status"] == "ready"
    assert project["workflow"]["scenes"]["content"] == json.dumps({"shots": [], "edit_plan": {}})
    assert project["workflow"]["scenes"]["validation_error"] == item["validation_error"]


def test_rollback_reopens_confirmed_stage_and_preserves_stale_asset_history(tmp_path):
    class FakeImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio):
            self.calls += 1
            return {"asset_url": f"https://media.example/frame-{self.calls}.png"}

    class FakeVideoProvider:
        ready = True

        def __init__(self):
            self.calls = 0
            self.received_projects = []

        def generate_video(self, *, project):
            self.calls += 1
            self.received_projects.append(project)
            return {"asset_url": f"https://media.example/clip-{self.calls}.mp4"}

    image_provider = FakeImageProvider()
    video_provider = FakeVideoProvider()
    client = TestClient(
        create_app(
            settings=make_settings(tmp_path),
            image_provider=image_provider,
            video_provider=video_provider,
        ),
        client=("127.0.0.1", 54321),
    )
    project_id = new_project(client).json()["id"]
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    assert client.post(f"/api/projects/{project_id}/shots/S01/image").status_code == 200
    assert client.post(f"/api/projects/{project_id}/shots/S01/video").status_code == 200
    first = client.get(f"/api/projects/{project_id}").json()
    old_scene_content = first["workflow"]["scenes"]["content"]
    assert first["workflow"]["video"]["shots"][0]["video"]["asset_url"].endswith("clip-1.mp4")

    rolled_back = client.post(f"/api/projects/{project_id}/rollback/scenes")
    assert rolled_back.status_code == 200
    assert rolled_back.json()["active_stage"] == "scenes"
    assert rolled_back.json()["workflow"]["scenes"]["status"] == "ready"
    stale_shot = rolled_back.json()["workflow"]["video"]["shots"][0]
    assert stale_shot["image"]["status"] == "stale"
    assert stale_shot["video"]["status"] == "stale"
    assert stale_shot["video"]["asset_url"].endswith("clip-1.mp4")

    scene_plan = json.loads(old_scene_content)
    scene_plan["shots"][0]["video_prompt"] = "A newly revised camera move"
    edited = client.put(
        f"/api/projects/{project_id}/content/scenes",
        json={"content": json.dumps(scene_plan, ensure_ascii=False)},
    )
    assert edited.status_code == 200
    assert edited.json()["workflow"]["scenes"]["status"] == "ready"
    assert edited.json()["workflow"]["scenes"]["revisions"][0]["content"] == old_scene_content

    reapproved = client.post(f"/api/projects/{project_id}/approve/scenes")
    assert reapproved.status_code == 200
    revised_shot = reapproved.json()["workflow"]["video"]["shots"][0]
    assert revised_shot["video"]["status"] == "stale"
    assert revised_shot["video"]["asset_url"].endswith("clip-1.mp4")
    regenerated = client.post(f"/api/projects/{project_id}/shots/S01/video")
    assert regenerated.status_code == 200
    revised_video = regenerated.json()["workflow"]["video"]["shots"][0]["video"]
    assert revised_video["asset_url"].endswith("clip-2.mp4")
    assert len(revised_video["versions"]) == 2
    assert video_provider.received_projects[-1]["reference_images"] == []

    script_rollback = client.post(f"/api/projects/{project_id}/rollback/script")
    assert script_rollback.status_code == 200
    assert script_rollback.json()["active_stage"] == "script"
    assert script_rollback.json()["workflow"]["prompt"]["status"] == "stale"
    edited_script = client.put(
        f"/api/projects/{project_id}/content/script",
        json={"content": "回退后修改的脚本"},
    )
    assert edited_script.status_code == 200
    assert edited_script.json()["workflow"]["script"]["revisions"][-1]["content"] == "测试用的阶段草稿"
    assert client.post(f"/api/projects/{project_id}/approve/script").status_code == 200
    assert client.post(f"/api/projects/{project_id}/approve/prompt").status_code == 409
    regenerated_prompt = client.post(f"/api/projects/{project_id}/generate/prompt", json={})
    assert regenerated_prompt.status_code == 200
    assert regenerated_prompt.json()["workflow"]["prompt"]["status"] == "ready"


def test_video_provider_adapter_can_be_injected(tmp_path):
    class FakeVideoProvider:
        ready = True

        def generate_video(self, *, project):
            return {"asset_url": "https://media.example/video.mp4", "summary": "测试成片"}

    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=FakeVideoProvider()),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()

    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200

    legacy_generation = client.post(f"/api/projects/{project['id']}/generate/video", json={})
    assert legacy_generation.status_code == 409
    result = client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert result.status_code == 200
    assert result.json()["workflow"]["video"]["shots"][0]["video"]["asset_url"] == "https://media.example/video.mp4"
    assert client.get("/api/config").json()["media_provider_ready"] is True


def test_legacy_video_generation_requires_ack_after_uncertain_submission(tmp_path):
    class FlakyVideoProvider:
        ready = True
        calls = 0

        def generate_video(self, *, project):
            self.calls += 1
            if self.calls == 1:
                raise VideoSubmissionUncertainError(
                    "供应商轮询超时", provider_task_id="uncertain-task"
                )
            return {
                "asset_url": "https://media.example/retried.mp4",
                "task_id": "retried-task",
            }

    provider = FlakyVideoProvider()
    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200
    workflow = client.app.state.workflow
    record = workflow.store.get(project["id"])
    record["workflow"]["video"]["shots"] = []
    workflow.store.save(record)

    first = client.post(f"/api/projects/{project['id']}/generate/video", json={})
    assert first.status_code == 502
    assert provider.calls == 1
    video = workflow.store.get(project["id"])["workflow"]["video"]
    assert video["status"] == "interrupted"
    assert video["error_category"] == "submission_uncertain"
    assert video["provider_task_id"] == "uncertain-task"

    blocked = client.post(f"/api/projects/{project['id']}/generate/video", json={})
    assert blocked.status_code == 409
    assert provider.calls == 1
    invalid = client.post(
        f"/api/projects/{project['id']}/generate/video",
        json={"confirm_uncertain": "yes"},
    )
    assert invalid.status_code == 422
    assert provider.calls == 1

    retried = client.post(
        f"/api/projects/{project['id']}/generate/video",
        json={"confirm_uncertain": True},
    )
    assert retried.status_code == 200, retried.text
    assert provider.calls == 2
    video = retried.json()["workflow"]["video"]
    assert video["status"] == "ready"
    assert video["asset_url"] == "https://media.example/retried.mp4"
    assert video["uncertain_history"][-1]["resolution"] == "explicit_retry"
    assert video["uncertain_history"][-1]["provider_task_id"] == "uncertain-task"
    usage = client.get("/api/usage").json()
    video_usage = next(row for row in usage["totals"] if row["modality"] == "video")
    assert video_usage["uncertain"] == 1
    assert video_usage["succeeded"] == 1
    assert video_usage["failed"] == 0


def test_shot_assets_support_failure_retry_versions_and_per_shot_video_context(tmp_path):
    class FlakyImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio):
            self.calls += 1
            if self.calls == 1:
                raise MediaProviderError("temporary image failure")
            return {"asset_url": f"https://media.example/frame-{self.calls}.png"}

    class FakeVideoProvider:
        ready = True
        received_project = None

        def generate_video(self, *, project):
            self.received_project = project
            return {"asset_url": "https://media.example/shot.mp4", "task_id": "task-123", "cost": 0.04}

    image_provider = FlakyImageProvider()
    video_provider = FakeVideoProvider()
    client = TestClient(
        create_app(
            settings=make_settings(tmp_path),
            image_provider=image_provider,
            video_provider=video_provider,
        ),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200

    failed = client.post(f"/api/projects/{project['id']}/shots/S01/image")
    assert failed.status_code == 502
    shot = client.get(f"/api/projects/{project['id']}").json()["workflow"]["video"]["shots"][0]
    assert shot["image"]["status"] == "failed"
    assert "temporary image failure" in shot["image"]["error"]

    first_retry = client.post(f"/api/projects/{project['id']}/shots/S01/image")
    assert first_retry.status_code == 200
    second_version = client.post(f"/api/projects/{project['id']}/shots/S01/image")
    assert second_version.status_code == 200
    shot = second_version.json()["workflow"]["video"]["shots"][0]
    assert [version["asset_url"] for version in shot["image"]["versions"]] == [
        "https://media.example/frame-2.png", "https://media.example/frame-3.png"
    ]

    generated = client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert generated.status_code == 200
    assert video_provider.received_project["video_prompt"] == "镜头缓慢推近咖啡杯，杯身保持稳定，背景不变"
    assert video_provider.received_project["brief"]["duration_seconds"] == 10
    assert video_provider.received_project["reference_images"] == ["https://media.example/frame-3.png"]
    video_asset = generated.json()["workflow"]["video"]["shots"][0]["video"]
    assert video_asset["versions"][0]["task_id"] == "task-123"
    assert video_asset["versions"][0]["cost"] == 0.04


def test_regenerating_keyframe_marks_existing_clip_stale(tmp_path):
    """换关键帧后旧片段必须标过期：否则新图配旧片会静默出货（手部硬伤就是这么漏过去的）。"""

    class FakeImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio):
            self.calls += 1
            return {"asset_url": f"https://media.example/frame-{self.calls}.png"}

    class FakeVideoProvider:
        ready = True

        def generate_video(self, *, project):
            return {"asset_url": "https://media.example/shot.mp4"}

    client = TestClient(
        create_app(
            settings=make_settings(tmp_path),
            image_provider=FakeImageProvider(),
            video_provider=FakeVideoProvider(),
        ),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    project_id = project["id"]
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200
    assert client.post(f"/api/projects/{project_id}/shots/S01/image").status_code == 200
    assert client.post(f"/api/projects/{project_id}/shots/S01/video").status_code == 200

    regenerated = client.post(f"/api/projects/{project_id}/shots/S01/image")
    assert regenerated.status_code == 200
    project_payload = regenerated.json()
    shot = project_payload["workflow"]["video"]["shots"][0]
    assert shot["video"]["status"] == "stale"
    assert "关键帧已更新" in shot["video"]["stale_reason"]
    # 旧片段保留可追溯，不被删除
    assert shot["video"]["asset_url"] == "https://media.example/shot.mp4"
    assert shot["stale"] is True
    assert project_payload["workflow"]["video"]["status"] == "stale"


def test_importing_replacement_keyframe_marks_existing_clip_stale(tmp_path):
    class FakeImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio):
            self.calls += 1
            return {"asset_url": f"https://media.example/frame-{self.calls}.png"}

    class FakeVideoProvider:
        ready = True

        def generate_video(self, *, project):
            return {"asset_url": "https://media.example/shot.mp4"}

    client = TestClient(
        create_app(
            settings=make_settings(tmp_path),
            image_provider=FakeImageProvider(),
            video_provider=FakeVideoProvider(),
        ),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    project_id = project["id"]
    for stage in ("script", "prompt", "storyboard", "scenes"):
        project = client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).json()
        project = client.post(f"/api/projects/{project_id}/approve/{stage}").json()
    assert client.post(f"/api/projects/{project_id}/shots/S01/image").status_code == 200
    assert client.post(f"/api/projects/{project_id}/shots/S01/video").status_code == 200

    imported = client.post(
        f"/api/projects/{project_id}/shots/S01/image/import",
        data={"expected_updated_at": client.get(f"/api/projects/{project_id}").json()["updated_at"]},
        files={"file": ("replacement.png", b"\x89PNG\r\n\x1a\nreplacement", "image/png")},
        headers={"Origin": "http://testserver"},
    )
    assert imported.status_code == 200
    payload = imported.json()
    shot = payload["workflow"]["video"]["shots"][0]
    assert shot["image"]["status"] == "review"
    assert shot["video"]["status"] == "stale"
    assert "关键帧已更换" in shot["video"]["stale_reason"]
    assert shot["stale"] is True
    assert payload["workflow"]["video"]["status"] == "stale"


def test_production_records_preserve_script_storyboard_and_final_video(tmp_path):
    class FakeVideoProvider:
        ready = True

        def generate_video(self, *, project):
            return {"asset_url": "https://media.example/final.mp4", "summary": "测试成片"}

    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=FakeVideoProvider()),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    project_id = project["id"]

    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200
    generated_video = client.post(f"/api/projects/{project_id}/shots/S01/video")
    assert generated_video.status_code == 200

    reopened = TestClient(create_app(settings=make_settings(tmp_path)), client=("127.0.0.1", 54321))
    records = reopened.get("/api/projects").json()
    record = next(item for item in records if item["id"] == project_id)
    assert record["mode"] == "workflow"
    assert record["workflow"]["script"]["content"] == "测试用的阶段草稿"
    assert record["workflow"]["script"]["status"] == "approved"
    assert record["workflow"]["storyboard"]["content"] == "测试用的阶段草稿"
    assert record["workflow"]["video"]["shots"][0]["video"]["asset_url"] == "https://media.example/final.mp4"
    assert record["workflow"]["video"]["shots"][0]["video"]["versions"][0]["task_id"] is None


def test_models_skills_and_chat_are_discoverable(tmp_path):
    client = make_client(tmp_path, api_keys={})
    homepage = client.get("/")
    assert homepage.status_code == 200
    assert "新对话" in homepage.text
    assert 'id="new-workflow"' in homepage.text
    assert 'id="view-toggle"' in homepage.text
    assert 'id="chat-dialog"' not in homepage.text
    assert client.get("/static/app.js").status_code == 200

    config = client.get("/api/config").json()
    assert config["provider_mode"] == "unconfigured"
    assert "agnes-text" in config["models"]
    assert config["defaults"]["image"] == "agnes-image"
    assert config["media_provider_ready"] is False
    assert all("api_key" not in profile for profile in config["model_profiles"])

    skills = client.get("/api/skills").json()
    names = {skill["name"] for skill in skills}
    assert {
        "brand-brief", "short-form-video", "storyboard", "scene-image-prompts",
        "model-first-video", "video", "drama-script", "drama-visual",
        "drama-storyboard", "drama-scene-prompts",
    } <= names

    project = new_project(client).json()
    history = client.get(f"/api/projects/{project['id']}/chat")
    assert history.status_code == 200


def test_plain_chat_session_needs_no_brief_and_titles_from_first_message(tmp_path, monkeypatch):
    from app.providers.text import ChatResult

    captured = {}

    class FakeTextProvider:
        def chat(self, *, messages, tools=None):
            captured["context"] = messages[0]["content"]
            return ChatResult(text="普通对话回复")

    monkeypatch.setattr(
        "app.services.chat.create_text_provider",
        lambda profile, api_key: FakeTextProvider(),
    )
    client = make_client(tmp_path)
    created = client.post("/api/chat/sessions", json={})
    assert created.status_code == 201
    project = created.json()
    assert project["mode"] == "chat"
    assert project["title"] == "新对话"
    assert project["brief"] == {}
    assert client.get(f"/api/projects/{project['id']}/chat").json() == []

    message = "帮我写一个咖啡店短视频开场"
    reply = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": message},
    )
    assert reply.status_code == 200
    assert reply.json()[-1]["content"] == "普通对话回复"
    updated = client.get(f"/api/projects/{project['id']}").json()
    assert updated["title"] == message
    assert "普通对话" in captured["context"]
    assert "项目 brief：" not in captured["context"]


def test_chat_history_pages_from_latest_to_older_without_duplicates(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    store = client.app.state.chat.store
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(7):
        store.append_chat_message(project["id"], {
            "id": f"message-{index}",
            "created_at": base.replace(microsecond=index).isoformat(),
            "role": "user",
            "content": f"消息 {index}",
        })

    first = client.get(f"/api/projects/{project['id']}/chat/history?limit=3").json()
    second = client.get(
        f"/api/projects/{project['id']}/chat/history?limit=3&before={first['next_cursor']}"
    ).json()
    third = client.get(
        f"/api/projects/{project['id']}/chat/history?limit=3&before={second['next_cursor']}"
    ).json()

    assert [item["id"] for item in first["messages"]] == ["message-4", "message-5", "message-6"]
    assert [item["id"] for item in second["messages"]] == ["message-1", "message-2", "message-3"]
    assert [item["id"] for item in third["messages"]] == ["message-0"]
    assert first["has_more"] is True
    assert second["has_more"] is True
    assert third["has_more"] is False
    assert third["next_cursor"] is None


def test_unconfigured_real_provider_fails_without_faking_content(tmp_path):
    client = make_client(tmp_path, api_keys={})
    project = new_project(client).json()
    result = client.post(f"/api/projects/{project['id']}/generate/script", json={})
    assert result.status_code == 503
    assert "API Key" in result.json()["detail"]


def test_openai_compatible_text_adapter_calls_configured_endpoint():
    captured = {}

    def handler(request: httpx.Request):
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "文本已生成"}}]})

    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = catalog.resolve("agnes-text", "text")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleTextProvider(profile, "test-key", client=client)
    result = provider.generate(system="系统约束", user="写一句开场")

    assert result == "文本已生成"
    assert captured["url"] == "https://apihub.agnes-ai.com/v1/chat/completions"
    assert captured["body"]["model"] == "agnes-2.5-flash"
    assert captured["body"]["messages"][1]["content"] == "写一句开场"


def test_agnes_image_provider_localizes_remote_url_into_media_dir(tmp_path):
    captured = {}
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    def handler(request: httpx.Request):
        if request.method == "GET":
            captured["download"] = str(request.url)
            return httpx.Response(200, content=png, headers={"content-type": "image/png"})
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"url": "https://media.example/image.png"}]})

    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = catalog.resolve("agnes-image", "image")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleImageProvider(
        profile,
        "test-key",
        AssetStore(tmp_path / "media"),
        client=client,
    )
    result = provider.generate_image(prompt="A coffee product photo", aspect_ratio="9:16")

    # 远端临时链接必须立刻落进本机媒体库，不能原样存进项目
    assert result["asset_url"].startswith("/media/")
    assert result["asset_url"].endswith(".png")
    assert result["remote_url"] == "https://media.example/image.png"
    assert captured["download"] == "https://media.example/image.png"
    assert (tmp_path / "media" / Path(result["asset_url"]).name).exists()
    assert captured["url"] == "https://apihub.agnes-ai.com/v1/images/generations"
    assert captured["body"]["model"] == "agnes-image-2.5-flash"
    assert captured["body"]["ratio"] == "9:16"
    assert captured["body"]["extra_body"]["response_format"] == "url"


def test_agnes_video_queue_full_is_actionable_and_does_not_poll(tmp_path):
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        return httpx.Response(503, json={
            "code": "video_queue_full",
            "message": "video queue is full, please retry later (request id: req-test-123)",
            "data": None,
        })

    profile = ModelCatalog.load(CATALOG_PATH).resolve("agnes-video", "video")
    provider = AgnesVideoProvider(
        profile,
        "test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200

    response = client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert response.status_code == 202
    assert response.json()["workflow"]["video"]["shots"][0]["video"]["status"] == "queued"
    assert requests == []

    worker = client.app.state.video_job_worker
    assert worker.process_once() is True
    shot = client.get(f"/api/projects/{project['id']}").json()["workflow"]["video"]["shots"][0]
    assert shot["video"]["status"] == "failed"
    assert "Agnes 视频生成队列已满" in shot["video"]["error"]
    assert "请稍后手动重试" in shot["video"]["error"]
    assert "req-test-123" in shot["video"]["error"]
    assert len(requests) == 1
    assert requests[0].method == "POST"


def test_durable_video_jobs_resume_polling_and_guard_uncertain_submission(tmp_path):
    class AsyncVideoProvider:
        ready = True

        def __init__(self, poll_result=None, submit_error=None):
            self.poll_result = poll_result
            self.submit_error = submit_error
            self.submissions = 0
            self.polls = []

        def submit_video(self, *, project):
            self.submissions += 1
            if self.submit_error:
                raise self.submit_error
            return {"provider_task_id": f"provider-video-{self.submissions}", "task_id": f"task-{self.submissions}"}

        def poll_video(self, *, provider_task_id):
            self.polls.append(provider_task_id)
            return self.poll_result or {"status": "queued", "provider_status": "queued"}

        def generate_video(self, *, project):
            raise AssertionError("durable providers must use submit_video/poll_video")

    first_provider = AsyncVideoProvider()
    first_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=first_provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(first_client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert first_client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert first_client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200

    queued = first_client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert queued.status_code == 202
    job_id = queued.json()["workflow"]["video"]["shots"][0]["video"]["job_id"]
    assert first_provider.submissions == 0
    assert first_client.app.state.video_job_worker.process_once() is True
    job = first_client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "polling"
    assert job["provider_task_id"] == "provider-video-1"
    assert job["task_id"] == "task-1"

    resumed_provider = AsyncVideoProvider({
        "status": "completed",
        "provider_status": "completed",
        "asset_url": "https://media.example/resumed.mp4",
    })
    resumed_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=resumed_provider),
        client=("127.0.0.1", 54321),
    )
    resumed_store = resumed_client.app.state.workflow.store
    resumed_store.update_video_job(
        job_id,
        {"next_poll_at": datetime.now(timezone.utc).isoformat()},
    )
    with resumed_client:
        deadline = time.monotonic() + 5
        resumed_project = resumed_client.get(f"/api/projects/{project['id']}").json()
        while time.monotonic() < deadline:
            video_asset = resumed_project["workflow"]["video"]["shots"][0]["video"]
            if video_asset["status"] == "ready":
                break
            time.sleep(0.05)
            resumed_project = resumed_client.get(f"/api/projects/{project['id']}").json()
        video_asset = resumed_project["workflow"]["video"]["shots"][0]["video"]
        assert video_asset["status"] == "ready"
        assert video_asset["asset_url"] == "https://media.example/resumed.mp4"
    assert resumed_provider.polls == ["provider-video-1"]
    assert resumed_store.get_video_job(job_id)["status"] == "completed"

    stale_queued = first_client.post(f"/api/projects/{project['id']}/shots/S03/video")
    assert stale_queued.status_code == 202
    stale_store = first_client.app.state.workflow.store
    stale_job_id = stale_queued.json()["workflow"]["video"]["shots"][2]["video"]["job_id"]
    assert first_client.app.state.video_job_worker.process_once() is True
    changed_project = stale_store.get(project["id"])
    changed_project["workflow"]["video"]["shots"][2]["video_prompt"] += " Camera moves left."
    stale_store.save(changed_project)
    stale_store.update_video_job(
        stale_job_id,
        {"next_poll_at": datetime.now(timezone.utc).isoformat()},
    )
    stale_provider = AsyncVideoProvider({
        "status": "completed",
        "provider_status": "completed",
        "asset_url": "https://media.example/stale.mp4",
    })
    stale_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=stale_provider),
        client=("127.0.0.1", 54321),
    )
    with stale_client:
        deadline = time.monotonic() + 5
        stale_project = stale_client.get(f"/api/projects/{project['id']}").json()
        while time.monotonic() < deadline:
            stale_asset = stale_project["workflow"]["video"]["shots"][2]["video"]
            if stale_asset["status"] == "stale":
                break
            time.sleep(0.05)
            stale_project = stale_client.get(f"/api/projects/{project['id']}").json()
        stale_asset = stale_project["workflow"]["video"]["shots"][2]["video"]
        assert stale_asset["status"] == "stale"
        assert stale_asset["asset_url"] == "https://media.example/stale.mp4"
        assert stale_asset["versions"][-1]["stale"] is True
    assert stale_store.get_video_job(stale_job_id)["status"] == "completed"

    uncertain_provider = AsyncVideoProvider(submit_error=VideoSubmissionUncertainError("响应丢失"))
    uncertain_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=uncertain_provider),
        client=("127.0.0.1", 54321),
    )
    uncertain = uncertain_client.post(f"/api/projects/{project['id']}/shots/S02/video")
    assert uncertain.status_code == 202
    uncertain_worker = uncertain_client.app.state.video_job_worker
    assert uncertain_worker.process_once() is True
    interrupted_project = uncertain_client.get(f"/api/projects/{project['id']}").json()
    interrupted_asset = interrupted_project["workflow"]["video"]["shots"][1]["video"]
    assert interrupted_asset["status"] == "interrupted"
    assert "响应丢失" in interrupted_asset["error"]
    assert uncertain_client.post(f"/api/projects/{project['id']}/shots/S02/video").status_code == 409
    retried = uncertain_client.post(
        f"/api/projects/{project['id']}/shots/S02/video?confirm_uncertain=true"
    )
    assert retried.status_code == 202
    assert uncertain_provider.submissions == 1


def test_workflow_shot_image_uncertain_submission_requires_acknowledgement(tmp_path):
    class ImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio):
            self.calls += 1
            if self.calls == 1:
                raise ImageSubmissionUncertainError("响应丢失 request_id=req-image-123")
            return {"asset_url": "https://media.example/retried-frame.png"}

    provider = ImageProvider()
    client = TestClient(
        create_app(settings=make_settings(tmp_path), image_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project_id = new_project(client).json()["id"]
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    first = client.post(f"/api/projects/{project_id}/shots/S01/image")
    assert first.status_code == 502
    image = client.get(f"/api/projects/{project_id}").json()["workflow"]["video"]["shots"][0]["image"]
    assert image["status"] == "interrupted"
    assert image["error_category"] == "submission_uncertain"
    assert image["provider_request_id"] == "req-image-123"

    blocked = client.post(f"/api/projects/{project_id}/shots/S01/image")
    assert blocked.status_code == 409
    assert provider.calls == 1

    retried = client.post(
        f"/api/projects/{project_id}/shots/S01/image?confirm_uncertain=true"
    )
    assert retried.status_code == 200, retried.text
    updated_image = retried.json()["workflow"]["video"]["shots"][0]["image"]
    assert updated_image["status"] == "ready"
    assert updated_image["asset_url"] == "https://media.example/retried-frame.png"
    assert updated_image["uncertain_history"][-1]["resolution"] == "explicit_retry"
    assert provider.calls == 2


def test_workflow_sync_video_uncertain_submission_requires_acknowledgement(tmp_path):
    class VideoProvider:
        ready = True

        def __init__(self):
            self.calls = 0

        def generate_video(self, *, project):
            self.calls += 1
            raise VideoSubmissionUncertainError("视频响应丢失")

    provider = VideoProvider()
    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project_id = new_project(client).json()["id"]
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project_id}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project_id}/approve/{stage}").status_code == 200

    first = client.post(f"/api/projects/{project_id}/shots/S01/video")
    assert first.status_code == 502
    video = client.get(f"/api/projects/{project_id}").json()["workflow"]["video"]["shots"][0]["video"]
    assert video["status"] == "interrupted"
    assert video["error_category"] == "submission_uncertain"

    blocked = client.post(f"/api/projects/{project_id}/shots/S01/video")
    assert blocked.status_code == 409
    assert provider.calls == 1

    retried = client.post(
        f"/api/projects/{project_id}/shots/S01/video?confirm_uncertain=true"
    )
    assert retried.status_code == 502
    assert provider.calls == 2
    updated = client.get(f"/api/projects/{project_id}").json()["workflow"]["video"]["shots"][0]["video"]
    assert updated["status"] == "interrupted"
    assert updated["uncertain_history"][-1]["resolution"] == "explicit_retry"


def test_submitting_video_job_is_recovered_as_uncertain_after_restart(tmp_path):
    class AsyncVideoProvider:
        ready = True

        def __init__(self):
            self.submissions = 0

        def submit_video(self, *, project):
            self.submissions += 1
            return {"provider_task_id": "must-not-submit-again", "task_id": "must-not-submit-again"}

        def poll_video(self, *, provider_task_id):
            raise AssertionError("an interrupted submission has no safe provider task ID to poll")

    first_provider = AsyncVideoProvider()
    first_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=first_provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(first_client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        first_client.post(f"/api/projects/{project['id']}/generate/{stage}", json={})
        first_client.post(f"/api/projects/{project['id']}/approve/{stage}")
    queued = first_client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert queued.status_code == 202
    job_id = queued.json()["workflow"]["video"]["shots"][0]["video"]["job_id"]
    claimed = first_client.app.state.workflow.store.claim_next_video_job()
    assert claimed["id"] == job_id
    assert claimed["status"] == "submitting"

    resumed_provider = AsyncVideoProvider()
    resumed_client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=resumed_provider),
        client=("127.0.0.1", 54321),
    )
    with resumed_client:
        recovered_project = resumed_client.get(f"/api/projects/{project['id']}").json()
        recovered_asset = recovered_project["workflow"]["video"]["shots"][0]["video"]
        assert recovered_asset["status"] == "interrupted"
        assert "服务在提交视频任务期间停止" in recovered_asset["error"]
        assert resumed_client.app.state.workflow.store.get_video_job(job_id)["status"] == "interrupted"
    assert first_provider.submissions == 0
    assert resumed_provider.submissions == 0


def test_agnes_video_provider_marks_server_error_submission_uncertain():
    profile = ModelCatalog.load(CATALOG_PATH).resolve("agnes-video", "video")
    provider = AgnesVideoProvider(
        profile,
        "test-key",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    502,
                    json={"code": "gateway_error", "message": "upstream unavailable"},
                    headers={"x-request-id": "req-uncertain-502"},
                )
            )
        ),
    )

    with pytest.raises(VideoSubmissionUncertainError) as error:
        provider.submit_video(project={
            "brief": {"duration_seconds": 6},
            "video_prompt": "A cinematic coffee ad",
            "aspect_ratio": "9:16",
        })

    assert "req-uncertain-502" in str(error.value)
    assert "供应商是否已受理未知" in str(error.value)


def test_agnes_video_provider_creates_and_polls_async_task():
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "agnes-video-2.5-flash"
            return httpx.Response(200, json={"id": "task-1", "video_id": "video-1"})
        return httpx.Response(200, json={"status": "completed", "url": "https://media.example/final.mp4"})

    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = catalog.resolve("agnes-video", "video")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AgnesVideoProvider(profile, "test-key", client=client, sleep=lambda _: None)
    result = provider.generate_video(project={
        "brief": {"duration_seconds": 5},
        "video_prompt": "A cinematic coffee ad",
        "aspect_ratio": "9:16",
    })

    assert result["asset_url"] == "https://media.example/final.mp4"
    assert len(requests) == 2
    assert str(requests[0].url) == "https://apihub.agnes-ai.com/v1/videos"
    assert requests[1].url.path == "/agnesapi"
    assert requests[1].url.params["model_name"] == "agnes-video-2.5-flash"


def test_agnes_video_poll_rate_limit_backs_off_without_resubmitting():
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "task-2", "video_id": "video-2"})
        if len([r for r in requests if r.method == "GET"]) == 1:
            return httpx.Response(429, json={"code": 429, "message": "查询过于频繁"})
        return httpx.Response(200, json={"status": "completed", "url": "https://media.example/final.mp4"})

    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = catalog.resolve("agnes-video", "video")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AgnesVideoProvider(profile, "test-key", client=client, sleep=lambda _: None)
    result = provider.generate_video(project={
        "brief": {"duration_seconds": 5},
        "video_prompt": "A cinematic coffee ad",
        "aspect_ratio": "9:16",
    })

    assert result["asset_url"] == "https://media.example/final.mp4"
    assert len([r for r in requests if r.method == "POST"]) == 1
    assert len([r for r in requests if r.method == "GET"]) == 2


def test_chat_image_tool_creates_an_attachment(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    class FakeTextProvider:
        calls = 0

        def chat(self, *, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                assert any(item["function"]["name"] == "generate_image" for item in tools)
                return ChatResult(tool_calls=[{
                    "id": "call-image-1",
                    "name": "generate_image",
                    "arguments": {"prompt": "咖啡产品海报", "aspect_ratio": "9:16"},
                }])
            return ChatResult(text="图片已经生成，见附件。")

    class FakeImageProvider:
        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            assert prompt == "咖啡产品海报"
            return {"asset_url": "/media/generated.png"}

    text_provider = FakeTextProvider()
    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: text_provider)
    monkeypatch.setattr(chat_module, "create_image_provider", lambda profile, key, assets: FakeImageProvider())
    client = TestClient(create_app(settings=make_settings(
        tmp_path, api_keys={"AGNES_API_KEY": "test-key"},
    )), client=("127.0.0.1", 54321))
    project = new_project(client).json()

    response = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "请生成一张咖啡产品海报"},
    )
    assert response.status_code == 200
    assert text_provider.calls == 1
    assert "可能产生供应商费用" in response.json()[-1]["content"]

    response = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "确认生成"},
    )
    assert response.status_code == 200
    assistant = [message for message in response.json() if message["role"] == "assistant" and not message.get("internal")]
    assert assistant[-1]["attachments"] == [{
        "type": "image", "url": "/media/generated.png", "model": "Agnes Image 2.5 Flash",
    }]


def test_chat_uncertain_image_submission_blocks_retry_until_supplier_check(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    image_call = {
        "id": "call-image-uncertain",
        "name": "generate_image",
        "arguments": {"prompt": "咖啡产品海报", "aspect_ratio": "9:16"},
    }

    class FakeTextProvider:
        def __init__(self):
            self.calls = 0

        def chat(self, *, messages, tools=None):
            self.calls += 1
            responses = [
                ChatResult(tool_calls=[image_call]),
                ChatResult(text="首次提交状态未知。"),
                ChatResult(tool_calls=[image_call]),
                ChatResult(tool_calls=[image_call]),
                ChatResult(text="已完成第二次生成。"),
            ]
            return responses[self.calls - 1]

    class FakeImageProvider:
        def __init__(self):
            self.calls = 0

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            self.calls += 1
            if self.calls == 1:
                raise ImageSubmissionUncertainError("供应商提交状态未知")
            return {"asset_url": "/media/retry.png"}

    text_provider = FakeTextProvider()
    image_provider = FakeImageProvider()
    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: text_provider)
    monkeypatch.setattr(chat_module, "create_image_provider", lambda profile, key, assets: image_provider)
    client = TestClient(create_app(settings=make_settings(
        tmp_path, api_keys={"AGNES_API_KEY": "test-key"},
    )), client=("127.0.0.1", 54321))
    project = new_project(client).json()

    first = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "请生成一张咖啡产品海报"},
    )
    assert first.status_code == 200
    confirmed = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "确认生成"},
    )
    assert confirmed.status_code == 200
    usage = client.app.state.chat.store.list_usage_events(project_id=project["id"])
    assert [event["status"] for event in usage if event["operation"] == "chat.generate_image"] == ["uncertain"]
    assert client.app.state.chat.store.get(project["id"])["pending_uncertain_media"]

    blocked = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "再生成一张咖啡产品海报"},
    )
    assert blocked.status_code == 200
    assert "先核对供应商任务状态和账单" in blocked.json()[-1]["content"]
    assert image_provider.calls == 1

    acknowledged = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "已核对供应商任务和账单，确认重新生成"},
    )
    assert acknowledged.status_code == 200
    assert "可能产生供应商费用" in acknowledged.json()[-1]["content"]
    retried = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "确认生成"},
    )
    assert retried.status_code == 200
    stored_project = client.app.state.chat.store.get(project["id"])
    assert not stored_project.get("pending_uncertain_media")
    assert stored_project["uncertain_media_history"][-1]["resolution"] == "explicit_retry"
    usage = client.app.state.chat.store.list_usage_events(project_id=project["id"])
    assert {event["status"] for event in usage if event["operation"] == "chat.generate_image"} == {
        "uncertain", "succeeded",
    }
    assert image_provider.calls == 2


def test_openai_speech_timeout_and_5xx_are_uncertain(tmp_path):
    from app.providers.media import AudioSubmissionUncertainError

    profile = ModelProfile.from_dict({
        "id": "test-audio", "name": "Test Audio", "modality": "audio",
        "adapter": "openai_audio", "model_id": "test-tts", "base_url": "https://audio.example/v1",
        "api_key_env": "TEST_AUDIO_KEY", "params": {"operation": "speech", "format": "mp3"},
    })
    assets = AssetStore(tmp_path / "media")

    def timeout(request):
        raise httpx.ReadTimeout("read timed out", request=request)

    timeout_provider = OpenAICompatibleAudioProvider(
        profile, "test-key", assets, client=httpx.Client(transport=httpx.MockTransport(timeout)),
    )
    with pytest.raises(AudioSubmissionUncertainError):
        timeout_provider.generate_speech(text="你好")

    error_provider = OpenAICompatibleAudioProvider(
        profile, "test-key", assets,
        client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            502, headers={"x-request-id": "speech-request-123"}, text="upstream error",
        ))),
    )
    with pytest.raises(AudioSubmissionUncertainError) as caught:
        error_provider.generate_speech(text="你好")
    assert caught.value.provider_status_code == 502
    assert caught.value.provider_request_id == "speech-request-123"
    assert list((tmp_path / "media").iterdir()) == []


def test_chat_speech_uncertainty_is_recorded_and_gates_later_media(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    profile = ModelProfile.from_dict({
        "id": "test-audio", "name": "Test Audio", "modality": "audio",
        "adapter": "openai_audio", "model_id": "test-tts", "base_url": "https://audio.example/v1",
        "api_key_env": "TEST_AUDIO_KEY", "params": {"operation": "speech", "format": "mp3"},
    })

    class FakeAudioProvider:
        def generate_speech(self, *, text, voice=None):
            raise AudioSubmissionUncertainError(
                "语音提交状态未知", provider_request_id="speech-request-456",
            )

    monkeypatch.setattr(chat_module, "create_audio_provider", lambda profile, key, assets: FakeAudioProvider())
    client = make_client(tmp_path)
    project = new_project(client).json()
    chat = client.app.state.chat
    monkeypatch.setattr(chat, "_default_profile", lambda modality: profile)

    with pytest.raises(AudioSubmissionUncertainError):
        chat._execute_tool_with_usage(
            project["id"], "generate_speech", {"text": "测试旁白"}, project,
        )

    stored_project = chat.store.get(project["id"])
    assert stored_project["pending_uncertain_media"][0]["provider_request_id"] == "speech-request-456"
    event = next(item for item in chat.store.list_usage_events(project_id=project["id"]) if item["operation"] == "chat.generate_speech")
    assert event["status"] == "uncertain"
    assert event["provider_request_id"] == "speech-request-456"

    class FakeTextProvider:
        def chat(self, *, messages, tools=None):
            return ChatResult(tool_calls=[{
                "id": "call-image-after-uncertain-speech",
                "name": "generate_image",
                "arguments": {"prompt": "不应提交的图片"},
            }])

    class FakeImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            self.calls += 1
            return {"asset_url": "/media/should-not-exist.png"}

    image_provider = FakeImageProvider()
    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: FakeTextProvider())
    monkeypatch.setattr(chat_module, "create_image_provider", lambda profile, key, assets: image_provider)
    blocked = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "再生成一张图片"},
    )

    assert blocked.status_code == 200
    assert "先核对供应商任务状态和账单" in blocked.json()[-1]["content"]
    assert image_provider.calls == 0


def test_chat_recovery_does_not_restore_resolved_usage_event_as_pending(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    chat = client.app.state.chat
    started = chat.usage.record(
        project_id=project["id"], modality="audio", model_id="test-audio",
        operation="chat.generate_speech", status="started",
    )
    chat.usage.record(
        project_id=project["id"], modality="audio", model_id="test-audio",
        operation="chat.generate_speech", status="succeeded",
        event_id=started["id"], created_at=started["created_at"],
    )
    stored = chat.store.get(project["id"])
    stored["pending_uncertain_media"] = [{
        "event_id": started["id"], "action": "generate_speech", "modality": "audio",
    }]
    chat.store.save(stored)

    recovered = chat.store.get(project["id"])
    chat._recover_uncertain_media(recovered, project["id"])

    assert recovered.get("pending_uncertain_media") is None
    assert recovered.get("uncertain_media_history") is None


def test_chat_recovers_started_media_event_as_uncertain(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    class FakeTextProvider:
        def chat(self, *, messages, tools=None):
            return ChatResult(text="我可以继续讨论，但媒体任务需要先核对。")

    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: FakeTextProvider())
    client = make_client(tmp_path)
    project = new_project(client).json()
    chat = client.app.state.chat
    started = chat.usage.record(
        project_id=project["id"], modality="video", model_id="agnes-video",
        operation="chat.generate_video", status="started",
    )

    response = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "项目现在是什么状态？"},
    )

    assert response.status_code == 200
    stored_project = chat.store.get(project["id"])
    assert stored_project["pending_uncertain_media"][0]["event_id"] == started["id"]
    recovered = next(item for item in chat.store.list_usage_events(project_id=project["id"]) if item["id"] == started["id"])
    assert recovered["status"] == "uncertain"
    assert recovered["error_category"] == "process_interrupted"


def test_chat_confirmation_uses_compare_and_swap_to_prevent_duplicate_execution(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    class FakeTextProvider:
        def chat(self, *, messages, tools=None):
            return ChatResult(tool_calls=[{
                "id": "call-image-cas", "name": "generate_image",
                "arguments": {"prompt": "咖啡产品海报"},
            }])

    class FakeImageProvider:
        calls = 0

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            self.calls += 1
            return {"asset_url": "/media/should-not-exist.png"}

    image_provider = FakeImageProvider()
    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: FakeTextProvider())
    monkeypatch.setattr(chat_module, "create_image_provider", lambda profile, key, assets: image_provider)
    client = TestClient(create_app(settings=make_settings(
        tmp_path, api_keys={"AGNES_API_KEY": "test-key"},
    )), client=("127.0.0.1", 54321))
    project = new_project(client).json()
    staged = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "请生成一张咖啡海报"},
    )
    assert staged.status_code == 200

    monkeypatch.setattr(client.app.state.chat.store, "save_if_updated_at", lambda *_args: False)
    confirmation = client.post(
        f"/api/projects/{project['id']}/chat", json={"message": "确认生成"},
    )

    assert confirmation.status_code == 409
    assert image_provider.calls == 0


def test_anthropic_text_adapter_converts_chat_image_parts():
    from app.providers.text import AnthropicTextProvider

    messages = AnthropicTextProvider._convert_messages([{
        "role": "user",
        "content": [
            {"type": "text", "text": "请描述这张图片"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}},
        ],
    }])

    assert messages == [{
        "role": "user",
        "content": [
            {"type": "text", "text": "请描述这张图片"},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="},
            },
        ],
    }]


def test_chat_uploads_and_passes_image_and_document_content_to_text_model(monkeypatch, tmp_path):
    import app.services.chat as chat_module

    captured = {}

    class FakeTextProvider:
        def chat(self, *, messages, tools=None):
            captured["messages"] = messages
            return ChatResult(text="我已读取图片和文件内容。")

    monkeypatch.setattr(chat_module, "create_text_provider", lambda profile, key: FakeTextProvider())
    client = make_client(tmp_path, api_keys={"AGNES_API_KEY": "test-key"})
    project = client.post("/api/chat/sessions", json={}).json()
    files = [
        ("files", ("reference.png", b"\x89PNG\r\n\x1a\n" + b"image-data", "image/png")),
        ("files", ("brief.txt", "产品特点：轻盈、耐用".encode("utf-8"), "text/plain")),
    ]
    uploaded = client.post(f"/api/projects/{project['id']}/chat/attachments", files=files)
    assert uploaded.status_code == 201, uploaded.text
    attachments = uploaded.json()
    assert [item["filename"] for item in attachments] == ["reference.png", "brief.txt"]

    response = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "结合图片和文件，概括产品信息", "attachment_ids": [item["id"] for item in attachments]},
    )
    assert response.status_code == 200, response.text
    user_content = next(
        item["content"] for item in captured["messages"]
        if item["role"] == "user" and isinstance(item["content"], list)
    )
    assert any(part.get("type") == "image_url" for part in user_content)
    assert any("轻盈、耐用" in part.get("text", "") for part in user_content)
    saved_user = next(item for item in response.json() if item["role"] == "user")
    assert [item["id"] for item in saved_user["attachments"]] == [item["id"] for item in attachments]


def test_chat_context_only_includes_the_most_recent_eight_attachments(tmp_path):
    client = make_client(tmp_path, api_keys={"AGNES_API_KEY": "test-key"})
    project = client.post("/api/chat/sessions", json={}).json()
    history = []
    for index in range(9):
        filename = f"reference-{index}.txt"
        response = client.post(
            f"/api/projects/{project['id']}/chat/attachments",
            files={"files": (filename, f"content-{index}".encode(), "text/plain")},
        )
        assert response.status_code == 201, response.text
        history.append({
            "role": "user",
            "content": f"message-{index}",
            "attachments": response.json(),
        })

    messages = client.app.state.chat._provider_messages(project["id"], history)

    assert "reference-0.txt" in messages[0]["content"][-1]["text"]
    assert "content-0" not in str(messages[0]["content"])
    assert any("content-8" in str(message["content"]) for message in messages[1:])


def test_video_attachment_frames_are_cached_between_chat_turns(monkeypatch, tmp_path):
    from app.services.attachments import ChatAttachmentService
    from app.store import ProjectStore

    assets = AssetStore(tmp_path / "media")
    store = ProjectStore(tmp_path / "attachments.db")
    service = ChatAttachmentService(store, assets)
    asset_url = assets.save(b"sample video", ".mp4")
    calls = []

    def extract_frames(path):
        calls.append(path)
        return [(0.5, b"frame-data")], 1.0, False

    monkeypatch.setattr(service, "_video_frames", extract_frames)
    attachment = {
        "id": "video-attachment",
        "type": "video",
        "filename": "clip.mp4",
        "storage_key": asset_url.rsplit("/", 1)[-1],
    }

    service.provider_parts(attachment)
    service.provider_parts(attachment)

    assert len(calls) == 1


def test_recent_conversation_rename_and_archive_preserve_project(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()

    renamed = client.put(
        f"/api/projects/{project['id']}/title", json={"title": "参考素材讨论"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "参考素材讨论"

    archived = client.post(f"/api/projects/{project['id']}/archive")
    assert archived.status_code == 200
    assert archived.json()["archived"] is True
    assert client.get(f"/api/projects/{project['id']}").json()["title"] == "参考素材讨论"
    listed = client.get("/api/projects").json()
    assert any(item["id"] == project["id"] and item["archived"] for item in listed)


def test_config_reports_media_provider_credentials_without_exposing_them(tmp_path):
    client = make_client(tmp_path, api_keys={"AGNES_API_KEY": "test-key"})
    config = client.get("/api/config").json()
    assert config["provider_mode"] == "connected"
    assert config["media_provider_ready"] is True
    assert all("test-key" not in str(profile) for profile in config["model_profiles"])


def test_chat_with_missing_text_key_does_not_persist_unsent_message(tmp_path):
    client = make_client(tmp_path, api_keys={})
    project = new_project(client).json()
    response = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "这条消息不能发送"},
    )
    assert response.status_code == 502
    assert "API Key" in response.json()["detail"]
    assert client.get(f"/api/projects/{project['id']}/chat").json() == []

    stream_response = client.post(
        f"/api/projects/{project['id']}/chat/stream",
        json={"message": "这条消息不能发送"},
    )
    stream_events = [
        json.loads(line[6:]) for line in stream_response.text.splitlines() if line.startswith("data: ")
    ]
    assert stream_events[-1]["type"] == "error"
    assert "API Key" in stream_events[-1]["message"]
    assert client.get(f"/api/projects/{project['id']}/chat").json() == []


def test_public_model_params_filter_credential_like_fields():
    profile = ModelProfile.from_dict({
        "id": "safe-model",
        "name": "Safe model",
        "modality": "text",
        "adapter": "openai_compatible",
        "model_id": "safe-model-v1",
        "base_url": "https://api.example.com/v1",
        "api_key_env": "TEST_API_KEY",
        "params": {
            "temperature": 0.5,
            "api_key": "must-not-be-returned",
            "extra": {"Authorization": "Bearer must-not-leak"},
        },
    })

    public = profile.public_dict({"TEST_API_KEY": "secret-value"})
    assert public["params"] == {"temperature": 0.5, "extra": {}}
    assert "secret-value" not in str(public)
    assert "must-not" not in str(public)


def test_model_catalog_can_be_edited_persisted_and_applied_immediately(tmp_path):
    client, catalog_path = app_with_temporary_catalog(tmp_path)
    initial = client.get("/api/config").json()
    payload = editable_model_catalog(initial)
    agnes = next(profile for profile in payload["models"] if profile["id"] == "agnes-text")
    agnes["name"] = "Agnes 文本（已编辑）"
    agnes["params"]["max_tokens"] = 4321
    payload["defaults"]["text"] = "claude-sonnet"

    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 200
    updated = response.json()
    edited = next(profile for profile in updated["model_profiles"] if profile["id"] == "agnes-text")
    assert edited["name"] == "Agnes 文本（已编辑）"
    assert edited["params"]["max_tokens"] == 4321
    assert updated["default_model"] == "claude-sonnet"
    assert client.get("/api/config").json()["default_model"] == "claude-sonnet"

    saved = catalog_path.read_text(encoding="utf-8")
    assert "test-key" not in saved
    assert '"api_key":' not in saved


def test_chat_stream_emits_text_deltas_before_done(monkeypatch, tmp_path):
    class StreamingTextProvider:
        def chat(self, *, messages, tools=None):
            return ChatResult(text="流式回复")

        def chat_stream(self, *, messages, tools=None, on_delta):
            on_delta("流式")
            on_delta("回复")
            return ChatResult(text="流式回复")

    monkeypatch.setattr(
        "app.services.chat.create_text_provider",
        lambda profile, api_key: StreamingTextProvider(),
    )
    client = make_client(tmp_path, api_keys={"AGNES_API_KEY": "test-key"})
    project = client.post("/api/chat/sessions", json={}).json()

    response = client.post(
        f"/api/projects/{project['id']}/chat/stream",
        json={"message": "请回复"},
    )
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert response.status_code == 200
    assert [event["type"] for event in events] == ["status", "delta", "delta", "done"]
    assert "流式回复" in "".join(event.get("text", "") for event in events)
    history = client.get(f"/api/projects/{project['id']}/chat").json()
    assert [item["role"] for item in history] == ["user", "assistant"]


def test_model_catalog_rejects_secret_params_and_accepts_separate_credentials(tmp_path):
    client, catalog_path = app_with_temporary_catalog(tmp_path)
    initial = client.get("/api/config").json()
    payload = editable_model_catalog(initial)
    payload["models"][0]["params"]["nested"] = {"api_key": "must-not-be-saved"}

    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 422
    assert "API Key" in response.json()["detail"]
    assert "must-not-be-saved" not in catalog_path.read_text(encoding="utf-8")

    payload = editable_model_catalog(initial)
    profile_id = payload["models"][0]["id"]
    payload["models"][0]["api_key"] = "direct-profile-secret"
    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 200
    assert "direct-profile-secret" not in response.text
    credential_file = tmp_path / "model-credentials.json"
    assert json.loads(credential_file.read_text(encoding="utf-8")) == {profile_id: "direct-profile-secret"}
    assert credential_file.stat().st_mode & 0o777 == 0o600
    assert "direct-profile-secret" not in catalog_path.read_text(encoding="utf-8")
    assert "direct-profile-secret" not in str(client.get("/api/config").json())

    loopback_client = TestClient(
        create_app(settings=make_settings(tmp_path)),
        client=("127.0.0.1", 54321),
    )
    credential_response = loopback_client.get(f"/api/config/models/{profile_id}/credential")
    assert credential_response.status_code == 200
    assert credential_response.headers["cache-control"] == "no-store, max-age=0"
    assert credential_response.json() == {"api_key": "direct-profile-secret"}

    payload = editable_model_catalog(initial)
    payload["models"][0]["adapter"] = "unimplemented_adapter"
    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 422
    assert "适配器" in response.json()["detail"]


def test_profile_credentials_are_isolated_from_shared_environment_names(tmp_path):
    client, catalog_path = app_with_temporary_catalog(tmp_path)
    initial = client.get("/api/config").json()
    payload = editable_model_catalog(initial)
    text_profile = next(item for item in payload["models"] if item["id"] == "agnes-text")
    text_profile["api_key"] = "text-profile-only-secret"
    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 200

    settings = replace(
        make_settings(tmp_path),
        model_catalog_path=catalog_path,
        model_catalog=ModelCatalog.load(catalog_path),
    )
    app = create_app(settings=settings)
    loopback = TestClient(app, client=("127.0.0.1", 54321))
    remote = TestClient(app, client=("203.0.113.8", 54321))
    assert loopback.get("/api/config/models/agnes-text/credential").json() == {
        "api_key": "text-profile-only-secret",
    }
    assert loopback.get("/api/config/models/agnes-image/credential").json() == {
        "api_key": "test-key",
    }
    denied = remote.get("/api/config/models/agnes-text/credential")
    assert denied.status_code == 403
    denied_update = remote.put("/api/config/models", json=payload)
    assert denied_update.status_code == 403
    assert loopback.get("/api/config/models/agnes-text/credential").json() == {
        "api_key": "text-profile-only-secret",
    }

    payload = editable_model_catalog(loopback.get("/api/config").json())
    text_profile = next(item for item in payload["models"] if item["id"] == "agnes-text")
    text_profile["api_key"] = ""
    assert loopback.put("/api/config/models", json=payload).status_code == 200
    assert loopback.get("/api/config/models/agnes-text/credential").json() == {
        "api_key": "test-key",
    }
    assert json.loads((tmp_path / "model-credentials.json").read_text(encoding="utf-8")) == {}


def test_legacy_environment_name_credentials_migrate_to_profile_ids(tmp_path):
    settings = make_settings(tmp_path, api_keys={})
    legacy_key_name = settings.model_catalog.profiles["agnes-text"].api_key_env
    credential_path = tmp_path / "model-credentials.json"
    credential_path.write_text(json.dumps({legacy_key_name: "legacy-local-secret"}), encoding="utf-8")
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))

    assert client.get("/api/config/models/agnes-text/credential").json() == {
        "api_key": "legacy-local-secret",
    }
    config = client.get("/api/config").json()
    response = client.put("/api/config/models", json=editable_model_catalog(config))
    assert response.status_code == 200
    migrated = json.loads(credential_path.read_text(encoding="utf-8"))
    assert migrated["agnes-text"] == "legacy-local-secret"
    assert legacy_key_name not in migrated


def test_model_in_use_by_project_cannot_be_deleted(tmp_path):
    client, catalog_path = app_with_temporary_catalog(tmp_path)
    project = new_project(client).json()
    initial_catalog = catalog_path.read_text(encoding="utf-8")
    payload = editable_model_catalog(client.get("/api/config").json())
    payload["models"] = [profile for profile in payload["models"] if profile["id"] != "agnes-text"]
    payload["defaults"]["text"] = "claude-sonnet"

    response = client.put("/api/config/models", json=payload)
    assert response.status_code == 409
    assert "agnes-text" in response.json()["detail"]
    assert catalog_path.read_text(encoding="utf-8") == initial_catalog
    assert client.get(f"/api/projects/{project['id']}").json()["model"] == "agnes-text"


def test_settings_reports_invalid_numeric_environment_values(monkeypatch):
    monkeypatch.setenv("MEDIA_GENERATION_DAILY_LIMIT", "not-a-number")
    with pytest.raises(ValueError, match="MEDIA_GENERATION_DAILY_LIMIT must be an integer"):
        Settings.from_env()


def test_video_job_cancel_timeout_resume_and_usage(tmp_path):
    class AsyncVideoProvider:
        ready = True

        def __init__(self):
            self.submissions = 0
            self.polls = []

        def submit_video(self, *, project):
            self.submissions += 1
            return {"provider_task_id": f"provider-{self.submissions}", "task_id": f"task-{self.submissions}"}

        def poll_video(self, *, provider_task_id):
            self.polls.append(provider_task_id)
            return {"status": "completed", "provider_status": "completed", "asset_url": "https://media.example/clip.mp4"}

    provider = AsyncVideoProvider()
    client = TestClient(
        create_app(settings=replace(make_settings(tmp_path), video_job_timeout_seconds=60, media_generation_daily_limit=1), video_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        assert client.post(f"/api/projects/{project['id']}/approve/{stage}").status_code == 200

    queued = client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert queued.status_code == 202
    cancelled = client.post(f"/api/projects/{project['id']}/shots/S01/video/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["workflow"]["video"]["shots"][0]["video"]["status"] == "cancelled"
    assert provider.submissions == 0

    queued = client.post(f"/api/projects/{project['id']}/shots/S02/video")
    job_id = queued.json()["workflow"]["video"]["shots"][1]["video"]["job_id"]
    worker = client.app.state.video_job_worker
    assert worker.process_once() is True
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "polling"
    assert job["provider_task_id"] == "provider-1"

    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    client.app.state.workflow.store.update_video_job(
        job_id,
        {"next_poll_at": datetime.now(timezone.utc).isoformat(), "deadline_at": past},
    )
    assert worker.process_once() is True
    timed_out = client.get(f"/api/projects/{project['id']}").json()["workflow"]["video"]["shots"][1]["video"]
    assert timed_out["status"] == "timed_out"
    assert timed_out["task_id"] == "task-1"
    assert provider.polls == []

    resumed = client.post(f"/api/projects/{project['id']}/shots/S02/video/resume")
    assert resumed.status_code == 200
    assert worker.process_once() is True
    ready = client.get(f"/api/projects/{project['id']}").json()["workflow"]["video"]["shots"][1]["video"]
    assert ready["status"] == "ready"
    assert provider.polls == ["provider-1"]
    assert client.app.state.workflow.store.get_video_job(job_id)["status"] == "completed"
    usage = client.get("/api/usage").json()
    assert usage["media_calls_today"] == 1
    matching_events = [item for item in usage["events"] if item["id"] == job_id]
    assert len(matching_events) == 1
    event = matching_events[0]
    assert event["status"] == "completed"
    assert event["provider_task_id"] == "provider-1"
    blocked = client.post(f"/api/projects/{project['id']}/shots/S03/video")
    assert blocked.status_code == 429
    assert provider.submissions == 1


def test_storage_cleanup_requires_confirmation_and_preserves_referenced_media(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    orphan_upload = client.post(
        f"/api/projects/{project['id']}/chat/attachments",
        files={"files": ("orphan.txt", b"unused attachment", "text/plain")},
    )
    referenced_upload = client.post(
        f"/api/projects/{project['id']}/chat/attachments",
        files={"files": ("referenced.txt", b"keep this attachment", "text/plain")},
    )
    assert orphan_upload.status_code == referenced_upload.status_code == 201
    orphan, referenced = orphan_upload.json()[0], referenced_upload.json()[0]
    client.app.state.workflow.store.append_chat_message(project["id"], {
        "id": "test-reference-message",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "role": "user",
        "content": "请阅读这个附件",
        "attachments": [referenced],
    })

    orphan_media_url = client.app.state.assets.save(b"unused media", ".bin")
    orphan_media_key = orphan_media_url.rsplit("/", 1)[-1]
    preview = client.get("/api/storage/cleanup/preview").json()
    assert {item["id"] for item in preview["attachments"]} == {orphan["id"]}
    assert orphan_media_key in {item["storage_key"] for item in preview["files"]}
    assert referenced["id"] not in {item["id"] for item in preview["attachments"]}

    denied = client.post("/api/storage/cleanup", json={
        "attachment_ids": [orphan["id"]], "storage_keys": [orphan_media_key],
    })
    assert denied.status_code == 409

    cleaned = client.post("/api/storage/cleanup", json={
        "confirm": True,
        "attachment_ids": [orphan["id"]],
        "storage_keys": [orphan_media_key],
    })
    assert cleaned.status_code == 200
    assert cleaned.json()["removed_attachments"] == 1
    orphan_key = orphan["url"].rsplit("/", 1)[-1]
    assert orphan_key in {item["storage_key"] for item in cleaned.json()["removed_files"]}
    assert orphan_media_key in {item["storage_key"] for item in cleaned.json()["removed_files"]}
    assert client.app.state.workflow.store.get_chat_attachment(orphan["id"], project["id"]) is None
    assert client.app.state.workflow.store.get_chat_attachment(referenced["id"], project["id"]) is not None
    assert (client.app.state.assets.directory / referenced["url"].rsplit("/", 1)[-1]).is_file()


def test_storage_cleanup_rechecks_references_after_preview(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    uploaded = client.post(
        f"/api/projects/{project['id']}/chat/attachments",
        files={"files": ("raced.txt", b"will become referenced", "text/plain")},
    )
    assert uploaded.status_code == 201
    attachment = uploaded.json()[0]
    media_url = client.app.state.assets.save(b"will become referenced", ".bin")
    media_key = media_url.rsplit("/", 1)[-1]
    preview = client.get("/api/storage/cleanup/preview").json()
    assert attachment["id"] in {item["id"] for item in preview["attachments"]}
    assert media_key in {item["storage_key"] for item in preview["files"]}

    client.app.state.workflow.store.append_chat_message(project["id"], {
        "id": "test-raced-reference-message",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "role": "user",
        "content": f"请保留 /media/{media_key}",
        "attachments": [attachment],
    })
    response = client.post("/api/storage/cleanup", json={
        "confirm": True,
        "attachment_ids": [attachment["id"]],
        "storage_keys": [media_key],
    })
    assert response.status_code == 409
    assert client.app.state.workflow.store.get_chat_attachment(attachment["id"], project["id"]) is not None
    assert (client.app.state.assets.directory / attachment["url"].rsplit("/", 1)[-1]).is_file()
    assert (client.app.state.assets.directory / media_key).is_file()


def test_comfyui_ltx_upload_poll_and_local_only_guards(tmp_path):
    assets = AssetStore(tmp_path / "media")
    image_url = assets.save(b"\x89PNG\r\n\x1a\nlocal-frame", ".png")
    profile = ModelProfile.from_dict({
        "id": "local-ltx-video-091", "name": "Local LTX", "modality": "video",
        "adapter": "comfyui_ltx_i2v", "model_id": "ltx-video-2b-v0.9.1-Q8_0.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 448, "height": 768, "frame_count": 65, "fps": 25, "steps": 25, "strength": 0.7},
    })
    calls = []
    graph_seen = {}
    mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"devices": []})
        if request.url.path == "/upload/image":
            assert b"local-frame" in request.content
            return httpx.Response(200, json={"name": "reference.png", "subfolder": ""})
        if request.url.path == "/prompt":
            payload = json.loads(request.content)
            graph_seen.update(payload["prompt"])
            assert payload["prompt"]["4"]["inputs"]["image"] == "reference.png"
            return httpx.Response(200, json={"prompt_id": "local-prompt-123"})
        if request.url.path == "/history/local-prompt-123":
            return httpx.Response(200, json={
                "local-prompt-123": {
                    "status": {"status_str": "success", "completed": True, "messages": []},
                    # ComfyUI 0.45 的 SaveVideo 把成片写在 outputs["13"]["images"]。
                    "outputs": {"13": {"images": [{"filename": "clip.mp4", "subfolder": "", "type": "output"}]}},
                },
            })
        if request.url.path == "/view":
            return httpx.Response(200, content=mp4, headers={"content-type": "video/mp4"})
        raise AssertionError(f"Unexpected ComfyUI request: {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    provider = ComfyUILTXVideoProvider(profile, assets, client=client)
    assert provider.ready is True
    task = provider.submit_video(project={
        "video_prompt": "Slow camera push toward the same subject.",
        "negative_prompt": "identity changes, flicker",
        "reference_images": [image_url],
    })
    assert task == {"provider_task_id": "local-prompt-123", "task_id": "local-prompt-123"}
    assert graph_seen["7"]["inputs"]["frame_rate"] == 25.0
    assert graph_seen["8"]["inputs"]["length"] == 65
    assert graph_seen["8"]["inputs"]["width"] == 448
    assert graph_seen["8"]["inputs"]["height"] == 768
    # 运动量靠首帧条件强度撑开：strength 为 1.0 时 LTX 几乎只做静帧微动。
    assert graph_seen["8"]["inputs"]["strength"] == 0.7
    assert graph_seen["10"]["inputs"]["steps"] == 25
    assert graph_seen["5"]["inputs"]["text"] == "Slow camera push toward the same subject."
    assert graph_seen["6"]["inputs"]["text"] == "identity changes, flicker"
    # ComfyUI 0.45 serializes DynamicCombo groups with dotted input ids.
    assert graph_seen["13"]["inputs"]["format"] == "mp4"
    assert graph_seen["13"]["inputs"]["format.codec"] == "h264"

    completed = provider.poll_video(provider_task_id=task["provider_task_id"])
    assert completed["status"] == "completed"
    assert completed["asset_url"].startswith("/media/")
    assert (assets.directory / completed["asset_url"].rsplit("/", 1)[-1]).read_bytes() == mp4

    calls_before_remote = len(calls)
    with pytest.raises(MediaProviderError, match="不会抓取远程图片"):
        provider.submit_video(project={"video_prompt": "test", "reference_images": ["https://example.com/frame.png"]})
    assert len(calls) == calls_before_remote
    remote_profile = ModelProfile.from_dict({**profile.to_dict(), "base_url": "http://example.com:8188"})
    with pytest.raises(MediaProviderError, match="本机 HTTP 地址"):
        ComfyUILTXVideoProvider(remote_profile, assets, client=client)


def test_comfyui_wan_upload_poll_and_graph_shape(tmp_path):
    assets = AssetStore(tmp_path / "media")
    image_url = assets.save(b"\x89PNG\r\n\x1a\nwan-frame", ".png")
    profile = ModelProfile.from_dict({
        "id": "local-wan22-ti2v-5b", "name": "Local Wan2.2", "modality": "video",
        "adapter": "comfyui_wan_i2v", "model_id": "Wan2.2-TI2V-5B-Q5_K_M.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 480, "height": 832, "frame_count": 121, "fps": 24, "steps": 20, "cfg": 5.0, "shift": 8.0},
    })
    graph_seen = {}
    mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"

    def handle(request):
        if request.url.path == "/upload/image":
            return httpx.Response(200, json={"name": "wan-ref.png", "subfolder": ""})
        if request.url.path == "/prompt":
            graph_seen.update(json.loads(request.content)["prompt"])
            return httpx.Response(200, json={"prompt_id": "wan-prompt-1"})
        if request.url.path == "/history/wan-prompt-1":
            return httpx.Response(200, json={"wan-prompt-1": {
                "status": {"status_str": "success", "completed": True, "messages": []},
                "outputs": {"12": {"images": [{"filename": "wan.mp4", "subfolder": "", "type": "output"}]}},
            }})
        if request.url.path == "/view":
            return httpx.Response(200, content=mp4, headers={"content-type": "video/mp4"})
        raise AssertionError(f"Unexpected ComfyUI request: {request.url}")

    provider = ComfyUIWanVideoProvider(profile, assets, client=httpx.Client(transport=httpx.MockTransport(handle)))
    task = provider.submit_video(project={"video_prompt": "He stands up slowly.", "reference_images": [image_url]})

    # Wan2.2 的图生视频走 Wan22ImageToVideoLatent + ModelSamplingSD3(shift=8)。
    assert graph_seen["7"]["class_type"] == "Wan22ImageToVideoLatent"
    assert graph_seen["7"]["inputs"]["length"] == 121
    assert graph_seen["7"]["inputs"]["width"] == 480
    assert graph_seen["7"]["inputs"]["height"] == 832
    assert graph_seen["7"]["inputs"]["start_image"] == ["4", 0]
    assert graph_seen["8"]["inputs"]["shift"] == 8.0
    assert graph_seen["9"]["inputs"]["cfg"] == 5.0
    assert graph_seen["9"]["inputs"]["steps"] == 20
    assert graph_seen["9"]["inputs"]["scheduler"] == "simple"
    assert graph_seen["2"]["inputs"]["type"] == "wan"

    result = provider.poll_video(provider_task_id=task["provider_task_id"])
    assert result["status"] == "completed"
    assert result["asset_url"].endswith(".mp4")


def test_comfyui_wan_rejects_frame_counts_not_matching_4n1(tmp_path):
    assets = AssetStore(tmp_path / "media")
    image_url = assets.save(b"\x89PNG\r\n\x1a\nwan-frame", ".png")
    profile = ModelProfile.from_dict({
        "id": "local-wan22-ti2v-5b", "name": "Local Wan2.2", "modality": "video",
        "adapter": "comfyui_wan_i2v", "model_id": "Wan2.2-TI2V-5B-Q5_K_M.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 480, "height": 832, "frame_count": 120, "fps": 24, "steps": 20},
    })
    provider = ComfyUIWanVideoProvider(profile, assets, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
    with pytest.raises(MediaProviderError, match="4n\\+1"):
        provider.submit_video(project={"video_prompt": "x", "reference_images": [image_url]})


def test_comfyui_wan_rejects_pixel_budget_overflow(tmp_path):
    assets = AssetStore(tmp_path / "media")
    profile = ModelProfile.from_dict({
        "id": "local-ltx-video-091", "name": "Local LTX", "modality": "video",
        "adapter": "comfyui_ltx_i2v", "model_id": "ltx-video-2b-v0.9.1-Q8_0.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 512, "height": 896, "frame_count": 65, "fps": 25, "steps": 25},
    })
    provider = ComfyUILTXVideoProvider(profile, assets, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
    image_url = assets.save(b"\x89PNG\r\n\x1a\nlocal-frame", ".png")
    with pytest.raises(MediaProviderError, match="像素上限"):
        provider.submit_video(project={"video_prompt": "x", "reference_images": [image_url]})


def test_comfyui_ltx_rejects_frame_counts_above_memory_budget(tmp_path):
    assets = AssetStore(tmp_path / "media")
    profile = ModelProfile.from_dict({
        "id": "local-ltx-video-091", "name": "Local LTX", "modality": "video",
        "adapter": "comfyui_ltx_i2v", "model_id": "ltx-video-2b-v0.9.1-Q8_0.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 256, "height": 448, "frame_count": 129, "fps": 25, "steps": 8},
    })
    provider = ComfyUILTXVideoProvider(profile, assets, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
    with pytest.raises(MediaProviderError):
        provider.submit_video(project={"video_prompt": "x", "reference_images": ["/media/a.png"]})


def test_comfyui_missing_history_is_treated_as_pending_until_grace_expires(tmp_path):
    assets = AssetStore(tmp_path / "media")
    profile = ModelProfile.from_dict({
        "id": "local-ltx-video-091", "name": "Local LTX", "modality": "video",
        "adapter": "comfyui_ltx_i2v", "model_id": "ltx-video-2b-v0.9.1-Q8_0.gguf",
        "base_url": "http://127.0.0.1:8188", "api_key_env": "",
        "params": {"width": 256, "height": 448, "frame_count": 17, "fps": 25, "steps": 8},
    })

    def handle(request):
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"devices": []})
        if request.url.path.startswith("/history/"):
            return httpx.Response(200, json={})
        if request.url.path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
        raise AssertionError(f"Unexpected ComfyUI request: {request.url}")

    provider = ComfyUILTXVideoProvider(
        profile, assets, client=httpx.Client(transport=httpx.MockTransport(handle))
    )
    first = provider.poll_video(provider_task_id="race-prompt-1")
    assert first["status"] == "processing"
    assert "历史" in first["provider_status"]

    second = provider.poll_video(provider_task_id="race-prompt-1")
    assert second["status"] == "processing"

    provider._missing_since["race-prompt-1"] -= provider.LOST_TASK_GRACE_SECONDS + 1
    lost = provider.poll_video(provider_task_id="race-prompt-1")
    assert lost["status"] == "failed"
    assert "找不到此任务" in lost["error"]


def test_local_keyframe_import_requires_explicit_approval_and_rechecks_digest(tmp_path):
    shipped = ModelCatalog.load(CATALOG_PATH)
    local_profile = ModelProfile.from_dict({
        "id": "local-wan22-ti2v-5b",
        "name": "本地 Wan2.2 TI2V-5B",
        "modality": "video",
        "adapter": "comfyui_wan_i2v",
        "model_id": "Wan2.2-TI2V-5B-Q5_K_M.gguf",
        "base_url": "http://127.0.0.1:8188",
        "api_key_env": "",
        "params": {"width": 480, "height": 832, "frame_count": 33, "fps": 24},
    })
    local_defaults = dict(shipped.defaults)
    local_defaults["video"] = local_profile.id
    local_catalog = ModelCatalog([*shipped.profiles.values(), local_profile], local_defaults)
    default_video = local_catalog.resolve(local_catalog.defaults["video"], "video")
    assert default_video is not None and default_video.adapter in LOCAL_VIDEO_ADAPTERS
    settings = replace(make_settings(tmp_path), model_catalog=local_catalog)
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard", "scenes"):
        assert client.post(f"/api/projects/{project['id']}/generate/{stage}", json={}).status_code == 200
        project = client.post(f"/api/projects/{project['id']}/approve/{stage}").json()

    shot_url = f"/api/projects/{project['id']}/shots/S01/image/import"
    png = b"\x89PNG\r\n\x1a\nfirst-frame"
    denied = client.post(shot_url, data={"expected_updated_at": project["updated_at"]}, files={"file": ("frame.png", png, "image/png")})
    assert denied.status_code == 403

    headers = {"Origin": "http://testserver"}
    imported = client.post(
        shot_url,
        data={"expected_updated_at": project["updated_at"]},
        files={"file": ("frame.png", png, "image/png")},
        headers=headers,
    )
    assert imported.status_code == 200
    project = imported.json()
    shot = project["workflow"]["video"]["shots"][0]
    assert shot["image"]["status"] == "review"
    assert "approved_at" not in shot["image"]
    assert shot["image"]["sha256"] == hashlib.sha256(png).hexdigest()
    assert shot["image"]["versions"][-1]["status"] == "review"

    blocked = client.post(f"/api/projects/{project['id']}/shots/S01/video")
    assert blocked.status_code == 409
    assert "人工确认" in blocked.json()["detail"]

    approved = client.post(
        f"/api/projects/{project['id']}/shots/S01/image/approve",
        json={"expected_updated_at": project["updated_at"]},
        headers=headers,
    )
    assert approved.status_code == 200
    project = approved.json()
    shot = project["workflow"]["video"]["shots"][0]
    image = shot["image"]
    assert image["status"] == "ready"
    assert image["approved_asset_url"] == image["asset_url"]
    assert image["approved_sha256"] == image["sha256"]
    assert client.app.state.workflow._video_job_request(project, shot)["reference_images"] == [image["asset_url"]]

    media_path = client.app.state.assets.directory / image["asset_url"].rsplit("/", 1)[-1]
    media_path.write_bytes(png + b"tampered")
    assert client.app.state.workflow._video_job_request(project, shot)["reference_images"] == []


def test_parse_video_metadata_reads_ffmpeg_stderr():
    output = (
        "  Duration: 00:00:01.38, start: 0.000000, bitrate: 2986 kb/s\n"
        "  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), "
        "yuv420p(tv, bt709, progressive), 480x832, 2964 kb/s, 24 fps, 24 tbr, "
        "12288 tbn (default)\n"
    )
    metadata = WorkflowService._parse_video_metadata(output)
    assert metadata == {
        "duration_seconds": 1.38,
        "width": 480,
        "height": 832,
        "fps": 24,
        "frame_count": 33,
    }


def test_parse_video_metadata_ignores_unreadable_output():
    assert WorkflowService._parse_video_metadata("no media here") == {}


def test_stage_prompt_states_real_video_clip_limit(tmp_path):
    catalog_path = tmp_path / "models-real.json"
    catalog_path.write_text(CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    shipped = ModelCatalog.load(catalog_path)
    local_profile = ModelProfile.from_dict({
        "id": "local-wan22-ti2v-5b",
        "name": "本地 Wan2.2 TI2V-5B",
        "modality": "video",
        "adapter": "comfyui_wan_i2v",
        "model_id": "Wan2.2-TI2V-5B-Q5_K_M.gguf",
        "base_url": "http://127.0.0.1:8188",
        "api_key_env": "",
        "params": {"width": 480, "height": 832, "frame_count": 33, "fps": 24},
    })
    local_defaults = dict(shipped.defaults)
    local_defaults.update({"video": local_profile.id, "text": "agnes-text", "image": "agnes-image"})
    local_catalog = ModelCatalog([*shipped.profiles.values(), local_profile], local_defaults)
    catalog_copy = tmp_path / "models-local.json"
    catalog_copy.write_text(
        json.dumps(local_catalog.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    settings = replace(
        make_settings(tmp_path),
        model_catalog_path=catalog_copy,
        model_catalog=ModelCatalog.load(catalog_copy),
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    workflow = client.app.state.workflow
    captured: list[str] = []

    class CapturingProvider:
        def generate(self, *, system, user):
            captured.append(system)
            return "分镜草稿：S01 开场"

        def chat(self, *, messages, tools=None):
            return ChatResult(text="ok")

    project = client.post("/api/projects", json={
        "track": "marketing",
        "business": "帮助小型咖啡馆经营会员",
        "product": "咖啡馆会员工具",
        "audience": "希望提高复购的小型咖啡馆经营者",
        "platform": "抖音",
        "style": "真实、温暖",
        "duration_seconds": 30,
    }).json()
    seeded = workflow.get_project(project["id"])
    seeded["workflow"]["script"].update({"status": "approved", "content": "已确认剧本"})
    seeded["workflow"]["prompt"].update({"status": "approved", "content": "已确认视觉设定"})
    seeded["active_stage"] = "storyboard"
    workflow.store.save(seeded)

    import app.services.workflow as workflow_module
    original = workflow_module.create_text_provider
    workflow_module.create_text_provider = lambda profile, api_key: CapturingProvider()
    try:
        workflow.generate(project["id"], "storyboard")
    finally:
        workflow_module.create_text_provider = original

    prompt = captured[-1]
    assert "单次最多生成约" in prompt
    assert "帧 @" in prompt
    assert "不要假设系统会自动拼接" in prompt


def test_video_clip_capability_matches_selected_profile(tmp_path):
    client = make_client(tmp_path)
    workflow = client.app.state.workflow
    # 测试默认选 Agnes：4–12 秒，不编造本地帧数
    agnes = workflow._video_clip_capability()
    assert "4–12 秒" in agnes and "帧 @" not in agnes

    local_entry = ModelProfile.from_dict({
        "id": "local-test-video",
        "name": "本地测试视频",
        "modality": "video",
        "adapter": "comfyui_wan_i2v",
        "model_id": "local-test",
        "base_url": "http://127.0.0.1:8188",
        "api_key_env": "",
        "params": {"frame_count": 33, "fps": 24},
    })
    workflow.settings.model_catalog.profiles[local_entry.id] = local_entry
    workflow.settings.model_catalog.defaults["video"] = local_entry.id
    local = workflow._video_clip_capability()
    seconds = int(local_entry.params["frame_count"]) / float(local_entry.params["fps"])
    assert f"{seconds:.2f} 秒" in local
    assert "拆成多个更短的镜头" in local


def test_scene_plan_records_generation_and_fill_seconds():
    from app.services.production import normalize_scene_plan

    payload = {
        "shots": [{
            "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
            "image_prompt": "码头夜雾", "video_prompt": "缓慢推近",
        }],
        "edit_plan": {"sequence": ["S01"]},
    }
    content = json.dumps(payload, ensure_ascii=False)

    capped = normalize_scene_plan(content, max_shot_seconds=1.375)["shots"][0]
    assert capped["duration_seconds"] == 5
    assert capped["generation_seconds"] == 1.38
    assert capped["fill_seconds"] == 3.62

    uncapped = normalize_scene_plan(content)["shots"][0]
    assert uncapped["generation_seconds"] == 5.0
    assert uncapped["fill_seconds"] == 0.0

    # 计划时长现在可以短于 4 秒（单次动作拍）
    short = dict(payload, shots=[{**payload["shots"][0], "duration_seconds": 1}])
    assert normalize_scene_plan(json.dumps(short, ensure_ascii=False))["shots"][0]["duration_seconds"] == 1


def test_derived_duration_fields_do_not_invalidate_existing_assets(tmp_path):
    client = make_client(tmp_path)
    workflow = client.app.state.workflow
    base_spec = {
        "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
        "image_prompt": "码头夜雾", "video_prompt": "缓慢推近",
        "purpose": "", "visual_description": "", "voiceover": "",
        "screen_text": "", "transition": "", "continuity": "", "negative_prompt": "",
    }
    video = {
        "shots": [{
            **base_spec,
            "image": {"status": "ready", "asset_url": "/media/a.png"},
            "video": {"status": "ready", "asset_url": "/media/a.mp4"},
        }],
        "edit_plan": {"sequence": ["S01"]},
    }
    # 只多了派生字段：属于同一创作意图，素材必须保持 ready
    derived_only = {**base_spec, "generation_seconds": 1.38, "fill_seconds": 3.62}
    workflow._reconcile_video_shots(video, [derived_only], {"sequence": ["S01"]})
    shot = video["shots"][0]
    assert shot["image"]["status"] == "ready"
    assert shot["video"]["status"] == "ready"
    assert shot["generation_seconds"] == 1.38

    # 真正改了计划时长：素材应过期
    changed = {**base_spec, "duration_seconds": 6, "generation_seconds": 1.38, "fill_seconds": 4.62}
    workflow._reconcile_video_shots(video, [changed], {"sequence": ["S01"]})
    shot = video["shots"][0]
    assert shot["video"]["status"] == "stale"
    assert shot["stale"] is True


def test_normalize_scene_metadata_backfills_derived_durations_without_touching_assets(tmp_path):
    client = make_client(tmp_path)
    workflow = client.app.state.workflow
    store = workflow.store
    now = "2025-01-01T00:00:00+00:00"
    spec = {
        "shot_id": "S01", "duration_seconds": 5, "aspect_ratio": "9:16",
        "purpose": "开场", "visual_description": "雨夜道观", "voiceover": "",
        "screen_text": "", "transition": "切入", "continuity": "保持夜色",
        "image_prompt": "雨夜道观", "video_prompt": "缓慢推近", "negative_prompt": "",
    }
    project = store.save({
        "id": "normalize-project", "mode": "workflow", "track": "drama",
        "created_at": now, "updated_at": now,
        "active_stage": "video",
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps(
                {"shots": [spec], "edit_plan": {"sequence": ["S01"]}}, ensure_ascii=False)},
            "video": {
                "status": "ready", "render_order": ["S01"],
                "shots": [{
                    **spec,
                    "image": {"status": "ready", "asset_url": "/media/a.png", "approved_at": now},
                    "video": {"status": "ready", "asset_url": "/media/a.mp4"},
                }],
            },
        },
    })

    updated = workflow.normalize_scene_metadata(project["id"])
    shot = updated["workflow"]["video"]["shots"][0]
    assert shot["generation_seconds"] + shot["fill_seconds"] == pytest.approx(5.0, abs=0.01)
    assert shot["video"]["status"] == "ready"
    assert shot["video"]["asset_url"] == "/media/a.mp4"
    assert shot["image"]["approved_at"] == now
    assert shot.get("stale") is None
    # 校准不改变任何阶段状态
    assert updated["workflow"]["scenes"]["status"] == "approved"
    assert updated["workflow"]["video"]["status"] == "ready"

    # 幂等：再跑一次结果一致
    again = workflow.normalize_scene_metadata(project["id"])
    assert again["workflow"]["video"]["shots"][0]["generation_seconds"] == shot["generation_seconds"]


def test_scene_plan_parser_repairs_bare_ascii_quotes_inside_chinese_text():
    """模型会在中文串里裸写 ASCII 双引号，JSON 因此非法；补转义后文字必须不变。"""
    from app.services.production import normalize_scene_plan

    purpose = '揭示"空剑带"叙事锚点'
    broken = (
        '```json\n{"shots":[{"shot_id":"S01","duration_seconds":5,'
        '"purpose":"' + purpose + '","image_prompt":"雨夜庭院","video_prompt":"缓推"}],'
        '"edit_plan":{}}\n```'
    )

    plan = normalize_scene_plan(broken)

    assert plan["shots"][0]["purpose"] == purpose
    assert plan["shots"][0]["image_prompt"] == "雨夜庭院"
    assert plan["edit_plan"]["sequence"] == ["S01"]


def test_image_provider_rejects_non_image_download(tmp_path):
    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(200, content=b"<html>not an image</html>")
        return httpx.Response(200, json={"data": [{"url": "https://media.example/broken.png"}]})

    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = catalog.resolve("agnes-image", "image")
    provider = OpenAICompatibleImageProvider(
        profile,
        "test-key",
        AssetStore(tmp_path / "media"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(MediaProviderError):
        provider.generate_image(prompt="A coffee product photo", aspect_ratio="9:16")


def test_scenes_stage_flags_screen_text_director_notes(tmp_path, monkeypatch):
    """屏幕文字写成制作说明时，在镜头任务阶段就给出提示（不阻塞确认）。"""
    class NotesProvider:
        def generate(self, *, system, user):
            if "当前步骤：scenes" in system:
                shots = [{
                    "shot_id": "S01", "duration_seconds": 4, "aspect_ratio": "9:16",
                    "purpose": "展示折扣", "visual_description": "咖啡杯置于桌面",
                    "voiceover": "限时八折。",
                    "screen_text": "字幕淡入（后期叠加）：「限时 8 折」居中偏下，0.5s起淡入",
                    "transition": "淡入", "continuity": "",
                    "image_prompt": "暖色木桌上的咖啡杯，柔和自然光，竖屏构图",
                    "video_prompt": "镜头缓慢推近咖啡杯，背景不变",
                    "negative_prompt": "避免文字变形",
                }]
                return json.dumps(
                    {"shots": shots, "edit_plan": {"sequence": ["S01"]}}, ensure_ascii=False
                )
            return "测试用的阶段草稿"

        def chat(self, *, messages, tools=None):
            return ChatResult(text="测试助手回复")

    monkeypatch.setattr(
        "app.services.workflow.create_text_provider",
        lambda profile, api_key: NotesProvider(),
    )
    client = make_client(tmp_path)
    project = new_project(client).json()
    for stage in ("script", "prompt", "storyboard"):
        client.post(f"/api/projects/{project['id']}/generate/{stage}", json={})
        client.post(f"/api/projects/{project['id']}/approve/{stage}")

    generated = client.post(f"/api/projects/{project['id']}/generate/scenes", json={})
    assert generated.status_code == 200
    warnings = generated.json()["workflow"]["scenes"]["screen_text_warnings"]
    assert warnings and "S01" in warnings[0] and "限时 8 折" in warnings[0]
    # 只提示、不阻塞
    assert client.post(f"/api/projects/{project['id']}/approve/scenes").status_code == 200


def test_project_payload_includes_generation_preflight(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    service = client.app.state.workflow
    stored = service.store.get(project["id"])
    stored.setdefault("workflow", {})["video"] = {
        "shots": [
            {"shot_id": "S01", "duration_seconds": 2},
            {"shot_id": "S02", "duration_seconds": 2},
            {"shot_id": "S03", "duration_seconds": 2},
        ]
    }
    service.store.save(stored)

    floor = service._video_generation_floor()
    detail = client.get(f"/api/projects/{project['id']}").json()
    preflight = detail["workflow"]["video"]["generation_preflight"]
    assert preflight["floor_seconds"] == floor
    assert preflight["shots"] == 3
    assert preflight["planned_seconds"] == 6
    assert preflight["billed_seconds"] == 3 * max(2, floor)
    assert preflight["waste_seconds"] == 3 * max(2, floor) - 6


def test_video_job_request_clamps_legacy_short_shot_to_grok_minimum(tmp_path):
    settings = make_settings(tmp_path)
    catalog = settings.model_catalog
    settings = replace(
        settings,
        model_catalog=ModelCatalog(
            list(catalog.profiles.values()),
            {**catalog.defaults, "video": "aixinghuo-grok-video-3-t"},
        ),
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = new_project(client).json()
    service = client.app.state.workflow
    stored = service.store.get(project["id"])
    shot = {
        "shot_id": "S01",
        "duration_seconds": 2,
        "generation_seconds": 2.0,
        "aspect_ratio": "9:16",
        "video_prompt": "人物抬手展示玉简",
        "negative_prompt": "",
        "image": {"status": "pending"},
    }

    request = service._video_job_request(stored, shot)

    assert request["brief"]["duration_seconds"] == 5
    assert request["generation_note"] == "视频模型最短只能生成 5 秒，本镜计划 2 秒；合成时会裁回计划时长。"


def test_grok_video_request_carries_native_audio_and_subtitle_data(tmp_path):
    settings = make_settings(tmp_path)
    catalog = settings.model_catalog
    settings = replace(
        settings,
        model_catalog=ModelCatalog(
            list(catalog.profiles.values()),
            {**catalog.defaults, "video": "aixinghuo-grok-video-3-t"},
        ),
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = new_project(client).json()
    service = client.app.state.workflow
    stored = service.store.get(project["id"])
    stored["workflow"]["video"]["shots"] = [
        {
            "shot_id": "S01",
            "duration_seconds": 5,
            "generation_seconds": 5,
            "aspect_ratio": "9:16",
            "video_prompt": "雨夜中人物回头",
            "dialogue": "你听见了吗？",
            "voiceover": "雨声越来越大。",
            "screen_text": "凌晨 2:17",
            "negative_prompt": "",
            "video": {},
        }
    ]
    shot = stored["workflow"]["video"]["shots"][0]

    request = service._video_job_request(stored, shot)

    assert request["native_audio"] is True
    assert request["native_subtitles"] is True
    assert request["dialogue"] == "你听见了吗？"
    assert request["voiceover"] == "雨声越来越大。"
    assert request["screen_text"] == "凌晨 2:17"


def test_grok_native_audio_respects_silent_project_mode(tmp_path):
    settings = make_settings(tmp_path)
    catalog = settings.model_catalog
    settings = replace(
        settings,
        model_catalog=ModelCatalog(
            list(catalog.profiles.values()),
            {**catalog.defaults, "video": "aixinghuo-grok-video-3-t"},
        ),
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = new_project(client).json()
    service = client.app.state.workflow
    stored = service.store.get(project["id"])
    stored["brief"]["audio_mode"] = "silent"
    shot = {
        "shot_id": "S01",
        "duration_seconds": 5,
        "generation_seconds": 5,
        "aspect_ratio": "9:16",
        "video_prompt": "雨夜",
        "dialogue": "",
        "voiceover": "",
        "screen_text": "凌晨 2:17",
        "negative_prompt": "",
        "video": {},
    }

    request = service._video_job_request(stored, shot)

    assert request["native_audio"] is False
    assert request["native_subtitles"] is True


def test_scene_normalization_merges_shots_below_generation_floor(tmp_path):
    client = make_client(tmp_path)
    project = new_project(client).json()
    service = client.app.state.workflow
    stored = service.store.get(project["id"])
    stored["brief"]["duration_seconds"] = 6
    stored["workflow"]["scenes"] = {
        "status": "ready",
        "content": json.dumps({
            "shots": [
                {
                    "shot_id": f"S{index:02d}", "duration_seconds": 2, "aspect_ratio": "9:16",
                    "image_prompt": f"画面 {index}", "video_prompt": f"运镜 {index}",
                }
                for index in (1, 2, 3)
            ],
            "edit_plan": {"sequence": ["S01", "S02", "S03"]},
        }, ensure_ascii=False),
    }
    service.store.save(stored)
    service._video_generation_floor = lambda: 5

    saved = service.normalize_scene_metadata(project["id"])
    shots = saved["workflow"]["scenes"]["shots"]
    assert [shot["duration_seconds"] for shot in shots] == [6]
    assert saved["workflow"]["scenes"]["edit_plan"]["sequence"] == ["S01"]


def test_marketing_scenes_gate_requires_real_source_material(tmp_path):
    """Strict mode must not send an empty brief straight to paid shot prompts."""
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
        "marketing_gate_mode": "strict",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["active_stage"] = "scenes"
    for stage in ("script", "prompt", "storyboard"):
        stored["workflow"][stage].update({"status": "approved", "content": "已确认"})
    workflow.store.save(stored)

    response = client.post(f"/api/projects/{project['id']}/generate/scenes", json={})
    assert response.status_code == 409
    assert "真实素材" in response.json()["detail"]


def test_marketing_scenes_gate_allows_demo_steps_as_source(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
        "product_demo_steps": "打开模型广场\n复制 API Key",
        "marketing_gate_mode": "strict",
    }).json()
    workflow = client.app.state.workflow
    stored = workflow.get_project(project["id"])
    stored["active_stage"] = "scenes"
    for stage in ("script", "prompt", "storyboard"):
        stored["workflow"][stage].update({"status": "approved", "content": "已确认"})
    workflow.store.save(stored)

    response = client.post(f"/api/projects/{project['id']}/generate/scenes", json={})
    assert response.status_code == 200


def _set_scenes(workflow, project_id, shots):
    stored = workflow.get_project(project_id)
    stored["workflow"]["scenes"].update({
        "status": "ready",
        "content": json.dumps({
            "shots": shots,
            "edit_plan": {"sequence": [s["shot_id"] for s in shots]},
        }, ensure_ascii=False),
    })
    workflow.store.save(stored)


def test_marketing_scene_quality_flags_abstract_filler_shots(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    _set_scenes(workflow, project["id"], [
        {
            "shot_id": "S01", "duration_seconds": 5, "asset_kind": "generated_broll",
            "purpose": "品牌氛围", "visual_description": "抽象光流与粒子背景",
            "image_prompt": "深蓝青色抽象光流与漂浮粒子", "video_prompt": "光带缓缓流动",
        },
        {
            "shot_id": "S02", "duration_seconds": 5, "asset_kind": "generated_broll",
            "purpose": "科技感", "visual_description": "发光球与数据流面板",
            "image_prompt": "抽象发光球与漂浮数据卡片", "video_prompt": "镜头缓慢推近光球",
        },
        {
            "shot_id": "S03", "duration_seconds": 5, "asset_kind": "brand_card",
            "purpose": "结尾", "visual_description": "留白卡片背景",
            "image_prompt": "简洁结束卡背景", "video_prompt": "静态",
        },
    ])

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    codes = {item["code"] for item in report["findings"]}
    assert "marketing_abstract_filler_shots" in codes
    assert "marketing_mostly_abstract_plan" in codes


def test_marketing_scene_quality_accepts_concrete_action_shots(tmp_path):
    client = make_client(tmp_path)
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "提供 API 服务", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    workflow = client.app.state.workflow
    _set_scenes(workflow, project["id"], [
        {
            "shot_id": "S01", "duration_seconds": 5, "asset_kind": "product_ui",
            "purpose": "演示配置", "visual_description": "开发者打开设置页并修改 Base URL",
            "image_prompt": "真实设置界面", "video_prompt": "点击输入框并修改 Base URL，出现保存成功提示",
            "action": "修改 Base URL", "entry_state": "设置页默认", "exit_state": "显示保存成功",
        },
        {
            "shot_id": "S02", "duration_seconds": 5, "asset_kind": "product_ui",
            "purpose": "发起请求", "visual_description": "点击发起请求后出现成功响应",
            "image_prompt": "真实请求界面", "video_prompt": "点击发起请求按钮，出现 200 成功响应",
            "action": "发起请求", "entry_state": "配置完成", "exit_state": "显示成功响应",
        },
        {
            "shot_id": "S03", "duration_seconds": 5, "asset_kind": "brand_card",
            "purpose": "结尾 CTA", "visual_description": "本地排版品牌与 CTA 卡片",
            "image_prompt": "简洁卡片", "video_prompt": "静态展示",
        },
    ])

    report = client.post(f"/api/projects/{project['id']}/quality/scenes").json()
    codes = {item["code"] for item in report["findings"]}
    assert "marketing_abstract_filler_shots" not in codes
    assert "marketing_mostly_abstract_plan" not in codes
