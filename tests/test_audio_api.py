"""音频端点：守卫、列表、以及「绝不静默失败」的错误码。"""

import io
import json
import wave

import httpx
import pytest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import AudioSubmissionUncertainError, AssetStore, OpenAICompatibleAudioProvider

CATALOG_PATH = Path(__file__).resolve().parents[1] / "config" / "models.json"
ORIGIN = {"Origin": "http://testserver"}


def make_client(tmp_path: Path) -> TestClient:
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )
    return TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))


def test_narration_voices_lists_chinese_presets(tmp_path):
    payload = make_client(tmp_path).get("/api/narration/voices").json()

    voices = [preset["voice"] for preset in payload["presets"]]
    assert {"Tingting", "Meijia", "Sinji"} <= set(voices)
    assert {
        "Eddy (中文（中国大陆）)",
        "Reed (中文（中国大陆）)",
        "Sandy (中文（中国大陆）)",
    } <= set(voices)
    assert payload["default_voice"] == "Tingting"
    assert payload["default_rate"] == 180
    assert payload["marketing_default_voice"] == "Meijia"
    assert payload["marketing_default_rate"] == 170
    assert payload["marketing_audio_profile"] == "marketing_clear_v1"
    assert payload["min_rate"] < payload["default_rate"] < payload["max_rate"]
    assert all("available" in preset for preset in payload["presets"])


def test_bgm_listing_starts_empty(tmp_path):
    assert make_client(tmp_path).get("/api/audio/bgm").json() == {"tracks": []}


def test_audio_writes_require_same_origin(tmp_path):
    client = make_client(tmp_path)

    preview = client.post("/api/narration/preview", json={"text": "你好"})
    upload = client.post("/api/audio/bgm", files={"file": ("a.mp3", b"data", "audio/mpeg")})
    delete = client.delete("/api/audio/bgm/whatever")

    assert preview.status_code == 403
    assert upload.status_code == 403
    assert delete.status_code == 403


def test_bgm_upload_rejects_unsupported_suffix_before_decoding(tmp_path):
    client = make_client(tmp_path)

    response = client.post(
        "/api/audio/bgm",
        files={"file": ("cover.png", b"\x89PNG", "image/png")},
        headers=ORIGIN,
    )

    assert response.status_code == 415
    assert "音频" in response.json()["detail"]
    assert client.get("/api/audio/bgm").json()["tracks"] == []


def test_bgm_delete_of_unknown_track_is_404(tmp_path):
    response = make_client(tmp_path).delete("/api/audio/bgm/not-a-track", headers=ORIGIN)

    assert response.status_code == 404


def _test_bgm_bytes(seconds: int = 3) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(48_000)
        audio.writeframes(b"\0\0" * 48_000 * seconds)
    return output.getvalue()


def _finalize_payload(bgm_id: str | None) -> dict:
    return {
        "output_aspect_ratio": "9:16",
        "output_frame_mode": "pad",
        "output_preset": "standard",
        "output_transition": "cut",
        "burn_subtitles": True,
        "bgm_id": bgm_id,
        "bgm_volume": 0.2,
        "bgm_ducking": True,
        "sfx_id": None,
        "sfx_volume": 0.35,
        "audio_mode": "voiceover_music",
        "voice": None,
        "rate": None,
    }


def test_marketing_finalize_requires_bgm_before_generating_narration(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    created = client.post("/api/projects", json={
        "track": "marketing", "business": "开发者 API 接入", "product": "品牌片",
        "audience": "开发者", "duration_seconds": 15,
    })
    assert created.status_code == 201
    narration_calls = []
    monkeypatch.setattr(client.app.state.narration, "generate", lambda *args: narration_calls.append(args))

    response = client.post(
        f"/api/projects/{created.json()['id']}/marketing-finalize",
        json=_finalize_payload("missing-track"),
        headers=ORIGIN,
    )

    assert response.status_code == 422
    assert "导入并选择" in response.json()["detail"]
    assert narration_calls == []


def test_marketing_finalize_generates_narration_then_assembles_locally(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    app = client.app
    created = client.post("/api/projects", json={
        "track": "marketing", "business": "开发者 API 接入", "product": "品牌片",
        "audience": "开发者", "duration_seconds": 15,
    })
    assert created.status_code == 201
    project_id = created.json()["id"]
    project = app.state.workflow.get_project(project_id)
    scene_content = {"shots": [{"shot_id": "S01", "duration_seconds": 5, "voiceover": "官网介绍统一 API 接入。"}]}
    project["workflow"]["scenes"].update({"status": "approved", "content": json.dumps(scene_content, ensure_ascii=False)})
    project["workflow"]["video"]["shots"] = [{
        "shot_id": "S01", "duration_seconds": 5, "voiceover": "官网介绍统一 API 接入。",
        "video": {"status": "ready", "asset_url": "/media/ready.mp4"},
    }]
    app.state.workflow.store.save(project)
    bgm = app.state.bgm.save_track("review-bed.wav", _test_bgm_bytes())
    calls = []

    def generate(project_id, voice, rate, voice_map=None):
        calls.append(("narration", project_id, voice, rate))
        return app.state.workflow.get_project(project_id)

    def assemble(project_id):
        calls.append(("assemble", project_id))
        return app.state.workflow.get_project(project_id)

    monkeypatch.setattr(app.state.narration, "generate", generate)
    monkeypatch.setattr(app.state.video_assembly, "assemble", assemble)

    payload = _finalize_payload(bgm["id"])
    payload["rate"] = None
    response = client.post(
        f"/api/projects/{project_id}/marketing-finalize",
        json=payload,
        headers=ORIGIN,
    )

    assert response.status_code == 200, response.text
    assert [call[0] for call in calls] == ["narration", "assemble"]
    assert calls[0] == ("narration", project_id, None, None)
    saved = app.state.workflow.get_project(project_id)
    assert saved["brief"]["audio_mode"] == "voiceover_music"
    assert saved["brief"]["bgm_id"] == bgm["id"]


def test_narration_preview_validates_text_before_synthesizing(tmp_path):
    client = make_client(tmp_path)

    empty = client.post("/api/narration/preview", json={"text": "   "}, headers=ORIGIN)
    too_long = client.post("/api/narration/preview", json={"text": "字" * 201}, headers=ORIGIN)
    bad_rate = client.post("/api/narration/preview", json={"text": "你好", "rate": 999}, headers=ORIGIN)

    assert empty.status_code == 422
    assert too_long.status_code == 422
    assert bad_rate.status_code == 422


def test_transcription_uncertainty_requires_explicit_retry_and_records_usage(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    calls = []

    class FakeProvider:
        def transcribe(self, *, filename, content):
            calls.append((filename, content))
            if len(calls) == 1:
                raise AudioSubmissionUncertainError("供应商转写结果未知，请先核对任务和账单。")
            return "识别文本"

    monkeypatch.setattr("app.main.create_audio_provider", lambda *_args, **_kwargs: FakeProvider())
    files = {"audio_file": ("voice.wav", b"audio bytes", "audio/wav")}

    first = client.post("/api/audio/transcriptions", files=files, headers=ORIGIN)
    assert first.status_code == 502
    assert len(calls) == 1
    event = client.app.state.workflow.store.latest_usage_event(
        modality="audio", operation="audio.transcriptions"
    )
    assert event["status"] == "uncertain"

    blocked = client.post(
        "/api/audio/transcriptions",
        files={"audio_file": ("voice.wav", b"audio bytes", "audio/wav")},
        headers=ORIGIN,
    )
    assert blocked.status_code == 409
    assert len(calls) == 1

    retried = client.post(
        "/api/audio/transcriptions",
        files={"audio_file": ("voice.wav", b"audio bytes", "audio/wav")},
        data={"confirm_uncertain": "true"},
        headers=ORIGIN,
    )
    assert retried.status_code == 200
    assert retried.json()["text"] == "识别文本"
    assert len(calls) == 2
    event = client.app.state.workflow.store.latest_usage_event(
        modality="audio", operation="audio.transcriptions"
    )
    assert event["status"] == "succeeded"
    assert event["resolution"] == "explicit_retry"
    assert event["resolves_event_id"]


def test_transcription_provider_marks_timeouts_and_invalid_responses_uncertain(tmp_path):
    catalog = ModelCatalog.load(CATALOG_PATH)
    profile = next(item for item in catalog.list("audio") if item.params.get("operation") == "transcription")

    class TimeoutClient:
        def post(self, *_args, **_kwargs):
            raise httpx.ReadTimeout("request timed out")

    timeout_provider = OpenAICompatibleAudioProvider(
        profile, "test-key", AssetStore(tmp_path / "media-timeout"), client=TimeoutClient()
    )
    with pytest.raises(AudioSubmissionUncertainError):
        timeout_provider.transcribe(filename="voice.wav", content=b"audio")

    class InvalidResponseClient:
        def post(self, *_args, **_kwargs):
            return httpx.Response(
                200,
                content=b"not json",
                headers={"x-request-id": "transcription-request-123"},
                request=httpx.Request("POST", "https://audio.example/audio/transcriptions"),
            )

    invalid_provider = OpenAICompatibleAudioProvider(
        profile, "test-key", AssetStore(tmp_path / "media-invalid"), client=InvalidResponseClient()
    )
    with pytest.raises(AudioSubmissionUncertainError) as excinfo:
        invalid_provider.transcribe(filename="voice.wav", content=b"audio")
    assert excinfo.value.provider_request_id == "transcription-request-123"
