"""一键品牌片接口测试：门禁只读预检、本机同源限制、生成成功路径。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


class StubVideoProvider:
    ready = True

    def __init__(self, media_dir: Path):
        self.calls: list[dict] = []
        self.media_dir = media_dir
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.profile = type("P", (), {"model_id": "grok-imagine-video-H", "id": "aixinghuo-grok-video-3"})()

    def generate_video(self, *, project):
        self.calls.append(project)
        target = self.media_dir / f"api-brand-{len(self.calls)}.mp4"
        target.write_bytes(b"BRAND_MP4" * 200)
        return {"asset_url": str(target)}


def _app_with_stub(tmp_path: Path):
    provider = StubVideoProvider(tmp_path / "media")
    app = create_app(database_path=tmp_path / "app.db", video_provider=provider)
    return app, provider


def _make_brand_project(client: TestClient) -> str:
    response = client.post(
        "/api/projects",
        json={
            "track": "marketing",
            "business": "为咖啡馆做会员运营",
            "product": "会员运营工具",
            "audience": "小型咖啡馆老板",
            "product_facts": "已服务 200 家门店",
            "cta": "立即预约试用",
            "duration_seconds": 30,
        },
    )
    assert response.status_code == 201
    return response.json()["id"]


def _inject_shots(client: TestClient, project_id: str, monkeypatch, tmp_path: Path):
    """直接把项目写入已确认的场景与镜头任务，绕过逐阶段生成（本测试只验证一键出片编排）。"""
    from app.store import ProjectStore

    store = ProjectStore(tmp_path / "app.db")
    project = store.get(project_id)
    project["workflow"]["scenes"] = {"status": "approved"}
    project["workflow"]["video"]["shots"] = [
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
    project["workflow"]["product_demo"] = {"source_url": "/media/demo.mp4", "steps": []}
    project["brand_kit_snapshot"] = {"name": "AI 星火", "version": 1, "visual_guidelines": "简洁现代"}
    project["marketing_readiness"] = {"ready": True, "blocking": []}
    store.save(project)
    return project


def _patch_renderer(app, monkeypatch):
    """用假 runner 顶掉 ffmpeg 子进程，避免测试依赖真实媒体工具链。"""

    def fake_runner(cmd, **kwargs):
        out = str(cmd[-1])
        if "ffprobe" in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="8.0\n", stderr="")
        if out.endswith(".mp4"):
            Path(out).write_bytes(b"SUBTITLED" * 200)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(app.state.brand_video, "runner", fake_runner)
    return fake_runner


def test_brand_video_gate_is_readonly(tmp_path, monkeypatch):
    app, provider = _app_with_stub(tmp_path)
    monkeypatch.setattr(
        "app.services.brand_video.BrandVideoService._find_ffmpeg",
        staticmethod(lambda: "/usr/bin/ffmpeg"),
    )
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        project_id = _make_brand_project(client)
        response = client.get(f"/api/projects/{project_id}/brand-video/gate")
        assert response.status_code == 200
        gate = response.json()
        assert "ready" in gate and "blocking" in gate
        assert "estimate" in gate and "fact_risks" in gate
        assert gate["ready"] is False  # 缺品牌资料包与已确认分镜
        assert provider.calls == []


def test_brand_video_render_requires_local_origin(tmp_path, monkeypatch):
    app, provider = _app_with_stub(tmp_path)
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        project_id = _make_brand_project(client)
        response = client.post(
            f"/api/projects/{project_id}/brand-video/render",
            headers={"Origin": "https://evil.example.com"},
        )
        assert response.status_code == 403
        assert provider.calls == []


def test_brand_video_render_success(tmp_path, monkeypatch):
    app, provider = _app_with_stub(tmp_path)
    _patch_renderer(app, monkeypatch)
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        project_id = _make_brand_project(client)
        _inject_shots(client, project_id, monkeypatch, tmp_path)
        response = client.post(
            f"/api/projects/{project_id}/brand-video/render",
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["mode"] == "brand_video"
        assert payload["segment_count"] == 2
        assert payload["asset_url"].endswith(".mp4")
        assert len(provider.calls) == 2
        assert payload["project"]["workflow"]["video"]["brand_video"]["segment_count"] == 2


def test_brand_video_gate_and_render_forward_explicit_profile(tmp_path, monkeypatch):
    app, provider = _app_with_stub(tmp_path)
    _patch_renderer(app, monkeypatch)
    seen: list[str] = []
    monkeypatch.setattr(
        app.state.brand_video,
        "provider_resolver",
        lambda profile_id: (seen.append(str(profile_id)), provider)[1],
    )
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        project_id = _make_brand_project(client)
        _inject_shots(client, project_id, monkeypatch, tmp_path)
        gate = client.get(
            f"/api/projects/{project_id}/brand-video/gate",
            params={"profile_id": "agnes-agent-video-flash"},
        )
        assert gate.status_code == 200
        rendered = client.post(
            f"/api/projects/{project_id}/brand-video/render",
            params={"profile_id": "agnes-agent-video-flash"},
            headers={"Origin": "http://testserver"},
        )
        assert rendered.status_code == 200, rendered.text
        assert seen == ["agnes-agent-video-flash", "agnes-agent-video-flash"]
        assert provider.calls and len(provider.calls) == 2
