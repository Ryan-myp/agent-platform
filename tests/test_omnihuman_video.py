"""OmniHuman 数字人出镜适配器测试：人像+音频提交、轮询、缺输入显式报错。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.providers.catalog import SUPPORTED_ADAPTERS, ModelProfile
from app.providers.media import (
    MediaProviderError,
    OmniHumanVideoProvider,
    VideoLocalizationError,
    VideoSubmissionUncertainError,
    create_video_provider,
)

BASE_URL = "https://omnihuman.example.com/v1"


def _profile(**params) -> ModelProfile:
    return ModelProfile.from_dict(
        {
            "id": "omnihuman-2",
            "name": "OmniHuman 2.0",
            "modality": "video",
            "adapter": "omnihuman_video",
            "model_id": "omnihuman-2.0",
            "base_url": BASE_URL,
            "api_key_env": "VOLC_OMNIHUMAN_KEY",
            "params": {"timeout_seconds": 5, "poll_interval_seconds": 0.01, **params},
        }
    )


def _provider(handler, **params) -> OmniHumanVideoProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OmniHumanVideoProvider(_profile(**params), "sk-test", client=client, sleep=lambda _s: None)


def _project(**overrides):
    project = {
        "portrait_url": "https://cdn.example.com/face.png",
        "audio_url": "https://cdn.example.com/voice.wav",
        "motion_prompt": "自然讲解，轻微点头",
    }
    project.update(overrides)
    return project


def test_omnihuman_adapter_registered():
    assert "omnihuman_video" in SUPPORTED_ADAPTERS["video"]


def test_submit_requires_portrait_and_audio():
    provider = _provider(lambda request: httpx.Response(200, json={"id": "t1"}))
    with pytest.raises(MediaProviderError) as exc:
        provider.submit_video(project={"audio_url": "https://x/a.wav"})
    assert "人像" in str(exc.value)
    with pytest.raises(MediaProviderError) as exc:
        provider.submit_video(project={"portrait_url": "https://x/f.png"})
    assert "配音" in str(exc.value)


def test_submit_posts_image_and_audio():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "task-42"})

    provider = _provider(handler)
    task = provider.submit_video(project=_project())
    assert task["provider_task_id"] == "task-42"
    assert captured["url"].endswith("/tasks")
    assert captured["body"]["model"] == "omnihuman-2.0"
    assert captured["body"]["input"]["image_url"].endswith("face.png")
    assert captured["body"]["input"]["audio_url"].endswith("voice.wav")


def test_submit_missing_task_id_is_uncertain():
    provider = _provider(lambda request: httpx.Response(200, json={}))
    with pytest.raises(VideoSubmissionUncertainError):
        provider.submit_video(project=_project())


def test_poll_completed_returns_url():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "/tasks/task-42" in str(request.url)
        return httpx.Response(200, json={"status": "completed", "video_url": "https://cdn.example.com/out.mp4"})

    provider = _provider(handler)
    status = provider.poll_video(provider_task_id="task-42")
    assert status["status"] == "completed"
    assert status["asset_url"].endswith("out.mp4")


def test_poll_completed_with_output_object():
    provider = _provider(
        lambda request: httpx.Response(
            200, json={"status": "success", "output": {"url": "https://cdn.example.com/o.mp4"}}
        )
    )
    status = provider.poll_video(provider_task_id="t")
    assert status["asset_url"].endswith("o.mp4")


def test_poll_completed_without_url_raises_localization():
    provider = _provider(lambda request: httpx.Response(200, json={"status": "completed"}))
    with pytest.raises(VideoLocalizationError):
        provider.poll_video(provider_task_id="t")


def test_poll_failed_reports_error():
    provider = _provider(
        lambda request: httpx.Response(200, json={"status": "failed", "error": "audio too loud"})
    )
    status = provider.poll_video(provider_task_id="t")
    assert status["status"] == "failed"
    assert "audio too loud" in status["error"]


def test_poll_queued_and_processing():
    provider = _provider(lambda request: httpx.Response(200, json={"status": "queued"}))
    assert provider.poll_video(provider_task_id="t")["status"] == "queued"
    provider2 = _provider(lambda request: httpx.Response(200, json={"status": "running"}))
    assert provider2.poll_video(provider_task_id="t")["status"] == "processing"


def test_generate_video_end_to_end():
    calls = {"poll": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "t1"})
        calls["poll"] += 1
        if calls["poll"] < 2:
            return httpx.Response(200, json={"status": "processing"})
        return httpx.Response(200, json={"status": "completed", "video_url": "https://cdn/x.mp4"})

    provider = _provider(handler)
    result = provider.generate_video(project=_project())
    assert result["asset_url"].endswith("x.mp4")


def test_ready_reflects_api_key():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert OmniHumanVideoProvider(_profile(), "", client=client).ready is False
    assert OmniHumanVideoProvider(_profile(), "k", client=client).ready is True


def test_create_video_provider_returns_omnihuman():
    provider = create_video_provider(_profile(), "sk-test")
    assert isinstance(provider, OmniHumanVideoProvider)
