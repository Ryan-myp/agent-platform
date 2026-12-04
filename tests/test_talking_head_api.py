"""口播智能体 API 测试：track 创建、音色管理、一键出片（本地兜底路径）。"""

from __future__ import annotations

import shutil
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def _wav_bytes(seconds: float = 2.0) -> bytes:
    import io

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buffer.getvalue()


def _png_bytes() -> bytes:
    import base64

    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )


@pytest.fixture
def client(tmp_path: Path):
    return TestClient(create_app(database_path=tmp_path / "app.db"), client=("127.0.0.1", 54321))


def test_create_talking_head_project(client: TestClient):
    response = client.post(
        "/api/projects",
        json={
            "track": "talking_head",
            "business": "做 AI 科普内容",
            "product": "AI 科普口播",
            "audience": "想了解 AI 的普通人",
            "duration_seconds": 30,
        },
    )
    assert response.status_code == 201
    project = response.json()
    assert project["track"] == "talking_head"


def test_create_project_rejects_unknown_track(client: TestClient):
    response = client.post(
        "/api/projects",
        json={"track": "nonsense", "business": "x", "product": "y", "audience": "z",
              "duration_seconds": 10},
    )
    assert response.status_code == 422


def test_upload_talking_head_portrait(client: TestClient):
    """工作台上传出镜人像后，项目应持久保存 portrait_asset_url。"""
    project = client.post(
        "/api/projects",
        json={"track": "talking_head", "business": "AI 科普", "product": "口播",
              "audience": "大众", "duration_seconds": 20},
    ).json()
    pid = project["id"]
    response = client.post(
        f"/api/projects/{pid}/talking-head/portrait",
        files={"file": ("portrait.png", _png_bytes(), "image/png")},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["portrait_asset_url"].endswith(".png")
    assert payload["project"]["portrait_asset_url"] == payload["portrait_asset_url"]
    stored = client.app.state.workflow.store.get(pid)
    assert stored["portrait_asset_url"] == payload["portrait_asset_url"]


def test_upload_talking_head_portrait_guards(client: TestClient):
    """人像上传必须是本机同源请求，且只接受真实图片字节。"""
    project = client.post(
        "/api/projects",
        json={"track": "talking_head", "business": "AI 科普", "product": "口播",
              "audience": "大众", "duration_seconds": 20},
    ).json()
    url = f"/api/projects/{project['id']}/talking-head/portrait"
    assert client.post(
        url, files={"file": ("p.png", _png_bytes(), "image/png")},
        headers={"Origin": "http://evil.example"},
    ).status_code == 403
    bad = client.post(
        url, files={"file": ("p.png", b"not-an-image", "image/png")},
        headers={"Origin": "http://testserver"},
    )
    assert bad.status_code == 415


def test_voice_profile_clone_and_list(client: TestClient):
    # 未配置火山 → 本地兜底，档案标 simulated
    response = client.post(
        "/api/voice-profiles/clone",
        data={"name": "我的声音"},
        files={"file": ("sample.wav", _wav_bytes(2.0), "audio/wav")},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200, response.text
    profile = response.json()
    assert profile["simulated"] is True
    assert profile["voice_id"].startswith("local-")

    listing = client.get("/api/voice-profiles").json()
    assert listing["provider"] == "simulated"
    assert any(item["voice_id"] == profile["voice_id"] for item in listing["profiles"])

    # 删除
    deleted = client.delete(
        f"/api/voice-profiles/{profile['voice_id']}", headers={"Origin": "http://testserver"}
    )
    assert deleted.status_code == 200


def test_voice_profile_mutations_reject_cross_origin(client: TestClient):
    """音色档案的写操作（克隆/删除）只接受本机同源请求。"""
    assert client.post(
        "/api/voice-profiles/clone",
        data={"name": "跨站"},
        files={"file": ("s.wav", _wav_bytes(0.5), "audio/wav")},
        headers={"Origin": "http://evil.example"},
    ).status_code == 403
    assert client.delete(
        "/api/voice-profiles/local-nobody", headers={"Origin": "http://evil.example"}
    ).status_code == 403


def test_voice_profile_clone_rejects_empty_sample(client: TestClient):
    response = client.post(
        "/api/voice-profiles/clone",
        data={"name": "空"},
        files={"file": ("empty.wav", b"", "audio/wav")},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 422


def test_render_requires_scenes_shots(client: TestClient):
    project = client.post(
        "/api/projects",
        json={"track": "talking_head", "business": "AI 科普", "product": "口播",
              "audience": "大众", "duration_seconds": 20},
    ).json()
    response = client.post(
        f"/api/projects/{project['id']}/talking-head/render",
        json={"voice_id": "local-x"},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 409
    assert "镜头任务" in response.json()["detail"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要本机 ffmpeg")
def test_render_talking_head_produces_video(client: TestClient, tmp_path: Path):
    """完整 API 路径：创建口播项目 → 造镜头 → 上传人像 → 克隆音色 → 出片。"""
    project = client.post(
        "/api/projects",
        json={"track": "talking_head", "business": "AI 科普", "product": "AI 科普口播",
              "audience": "大众", "duration_seconds": 20},
    ).json()
    pid = project["id"]

    # 用真 PNG 人像
    png = tmp_path / "portrait.png"
    import subprocess

    subprocess.run(
        [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=white:s=64x64:d=1", "-frames:v", "1", str(png)],
        check=True, capture_output=True,
    )
    portrait_url = client.app.state.assets.save(png.read_bytes(), ".png")

    # 直接写镜头到 store（模拟已确认 scenes）
    store = client.app.state.workflow.store
    stored = store.get(pid)
    stored["workflow"]["video"] = {
        "shots": [
            {"shot_id": "S01", "duration_seconds": 2, "voiceover": "第一段口播内容。",
             "image": {"status": "ready", "asset_url": portrait_url}},
        ]
    }
    store.save(stored)

    # 创建音色
    clone = client.post(
        "/api/voice-profiles/clone",
        data={"name": "测试音色"},
        files={"file": ("s.wav", _wav_bytes(2.0), "audio/wav")},
        headers={"Origin": "http://testserver"},
    ).json()

    response = client.post(
        f"/api/projects/{pid}/talking-head/render",
        json={"voice_id": clone["voice_id"], "mode": "hybrid"},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["asset_url"].endswith(".mp4")
    assert result["segment_count"] == 1
    assert result["mode"] == "hybrid"
    # 未配置数字人 → 本地兜底
    assert result["simulated"] is True


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要本机 ffmpeg")
def test_native_mode_is_default_and_reports_missing_provider(client: TestClient, tmp_path: Path):
    """工作台默认走纯文生视频；没有视频模型凭据时明确报错，不静默降级。"""
    project = client.post(
        "/api/projects",
        json={"track": "talking_head", "business": "AI 科普", "product": "口播",
              "audience": "大众", "duration_seconds": 20},
    ).json()
    pid = project["id"]

    png = tmp_path / "portrait.png"
    import subprocess

    subprocess.run(
        [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=white:s=64x64:d=1", "-frames:v", "1", str(png)],
        check=True, capture_output=True,
    )
    portrait_url = client.app.state.assets.save(png.read_bytes(), ".png")
    store = client.app.state.workflow.store
    stored = store.get(pid)
    stored["workflow"]["video"] = {
        "shots": [
            {"shot_id": "S01", "duration_seconds": 5, "voiceover": "原生口播测试内容。",
             "screen_text": "测试", "image": {"status": "ready", "asset_url": portrait_url}},
        ]
    }
    store.save(stored)

    # 不传 voice_id：native 用模型原生音轨，本来就不需要克隆音色
    response = client.post(
        f"/api/projects/{pid}/talking-head/render",
        json={},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 503, response.text
    assert "视频模型" in response.json()["detail"]
