"""视频供应商诊断接口测试：本机限制、只读、不提交任务。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def test_video_provider_status_requires_loopback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "app.main.probe_video_provider",
        lambda **kwargs: {"reachable": True, "models": [], "notes": [], "generation_started": False, "cost": "none"},
    )
    app = create_app(database_path=tmp_path / "app.db")
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        response = client.get("/api/video-provider/status", headers={"Origin": "http://testserver"})
    assert response.status_code == 200
    assert response.json()["reachable"] is True


def test_video_provider_status_passes_recent_task_id(tmp_path: Path, monkeypatch):
    captured = {}

    def fake_probe(**kwargs):
        captured.update(kwargs)
        return {
            "reachable": True, "models": ["grok-imagine-video-T"],
            "task": {"task_id": kwargs.get("recent_task_id")},
            "notes": [], "generation_started": False, "cost": "none",
        }

    monkeypatch.setattr("app.main.probe_video_provider", fake_probe)
    app = create_app(database_path=tmp_path / "app.db")
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        response = client.get("/api/video-provider/status", headers={"Origin": "http://testserver"})
    assert response.status_code == 200
    assert response.json()["task"]["task_id"] == captured.get("recent_task_id")
    assert captured.get("api_key") is not None
