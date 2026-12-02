from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.providers.catalog import SUPPORTED_ADAPTERS, ModelProfile
from app.providers.media import (
    AssetStore,
    DashScopeVideoProvider,
    MediaProviderError,
    VideoLocalizationError,
    VideoSubmissionUncertainError,
    create_video_provider,
)

BASE_URL = "https://llm-9img2qy6rlr3n214.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def _profile() -> ModelProfile:
    return ModelProfile.from_dict(
        {
            "id": "wan30-video",
            "name": "阿里云 MaaS Wan 3.0 Video",
            "modality": "video",
            "adapter": "dashscope_async_video",
            "model_id": "wan3.0-video",
            "base_url": BASE_URL,
            "api_key_env": "WAN30_VIDEO_API_KEY",
            "params": {
                "durations": [5, 10],
                "duration": 5,
                "resolution": "1080P",
                "ratio": "9:16",
                "timeout_seconds": 900,
            },
        }
    )


def _provider(tmp_path: Path, handler) -> tuple[DashScopeVideoProvider, AssetStore]:
    assets = AssetStore(tmp_path / "media")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return DashScopeVideoProvider(_profile(), "sk-test", assets, client=client), assets


def test_adapter_is_registered_and_factory_builds_provider(tmp_path):
    assert "dashscope_async_video" in SUPPORTED_ADAPTERS["video"]
    provider = create_video_provider(_profile(), "sk-test", AssetStore(tmp_path / "media"))
    assert isinstance(provider, DashScopeVideoProvider)
    assert provider.ready is True
    assert provider._endpoint_root() == "https://llm-9img2qy6rlr3n214.cn-beijing.maas.aliyuncs.com"
    assert create_video_provider(_profile(), "").ready is False


def test_submit_uses_dashscope_async_endpoint_and_clamps_duration(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"output": {"task_id": "task-1", "task_status": "PENDING"}})

    provider, _ = _provider(tmp_path, handler)
    task = provider.submit_video(
        project={"video_prompt": "雨夜道观，少年撑伞走上石阶", "aspect_ratio": "9:16", "brief": {"duration_seconds": 6}}
    )
    assert task == {"provider_task_id": "task-1", "task_id": "task-1"}
    assert seen["url"] == f"{provider._endpoint_root()}/api/v1/services/aigc/video-generation/video-synthesis"
    assert seen["headers"]["x-dashscope-async"] == "enable"
    assert seen["headers"]["authorization"] == "Bearer sk-test"
    body = seen["body"]
    assert body["model"] == "wan3.0-video"
    assert body["input"]["prompt"].startswith("雨夜道观")
    # 6 秒没有对应档位时向上取 10 秒，绝不下取导致画面不够
    # 实测该服务只认 ratio + resolution；size 会被静默忽略
    assert body["parameters"] == {"ratio": "9:16", "resolution": "1080P", "duration": 10}


def test_submit_rejects_reference_images_because_provider_ignores_them(tmp_path):
    """实测 img_url 被静默忽略，因此必须显式报错而不是假装支持图生视频。"""

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应发生
        raise AssertionError("不应发出请求")

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="不支持图生视频"):
        provider.submit_video(
            project={"video_prompt": "雨夜道观", "aspect_ratio": "9:16", "reference_images": ["/media/key.png"]}
        )


def test_submit_passes_image_only_when_profile_declares_support(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"output": {"task_id": "task-2", "task_status": "PENDING"}})

    profile = _profile()
    profile.params["supports_reference_image"] = True
    provider = DashScopeVideoProvider(
        profile, "sk-test", AssetStore(tmp_path / "media"), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    provider.submit_video(
        project={"video_prompt": "雨夜道观", "aspect_ratio": "9:16", "reference_images": ["https://example.com/a.png"]}
    )
    assert seen["body"]["input"]["img_url"] == "https://example.com/a.png"


def test_submit_rejects_unsupported_aspect_ratio(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应发生
        raise AssertionError("不应发出请求")

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="不支持画幅"):
        provider.submit_video(project={"video_prompt": "雨夜道观", "aspect_ratio": "2.39:1"})


MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 2048


def test_poll_maps_status_and_downloads_video_into_asset_store(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/tasks/"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "task-1",
                        "task_status": "SUCCEEDED",
                        "video_url": "https://dashscope.example/out.mp4",
                    },
                    "usage": {"duration": 5.0, "video_count": 1},
                },
            )
        return httpx.Response(200, content=MP4_BYTES)

    provider, assets = _provider(tmp_path, handler)
    result = provider.poll_video(provider_task_id="task-1")
    assert result["status"] == "completed"
    assert result["provider_status"] == "SUCCEEDED"
    assert result["asset_url"].startswith("/media/")
    saved = assets.directory / Path(result["asset_url"]).name
    assert saved.read_bytes() == MP4_BYTES


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"output": {"task_status": "PENDING"}}, "queued"),
        ({"output": {"task_status": "RUNNING"}}, "processing"),
    ],
)
def test_poll_keeps_in_flight_states(tmp_path, payload, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    provider, _ = _provider(tmp_path, handler)
    result = provider.poll_video(provider_task_id="task-1")
    assert result["status"] == expected


def test_poll_localization_failure_preserves_completed_task_as_uncertain(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/tasks/"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "task-localize",
                        "task_status": "SUCCEEDED",
                        "video_url": "https://dashscope.example/out.mp4",
                    }
                },
            )
        return httpx.Response(502, json={"message": "temporary download failure"})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(VideoLocalizationError) as excinfo:
        provider.poll_video(provider_task_id="task-localize")

    assert excinfo.value.provider_task_id == "task-localize"
    assert excinfo.value.provider_status == "SUCCEEDED"
    assert "已完成" in str(excinfo.value)


def test_sync_video_poll_error_after_submission_is_uncertain(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/video-synthesis"):
            return httpx.Response(200, json={"output": {"task_id": "task-sync"}})
        return httpx.Response(503, json={"message": "poll unavailable"})

    profile = _profile()
    profile.params["timeout_seconds"] = 30
    provider = DashScopeVideoProvider(
        profile,
        "sk-test",
        AssetStore(tmp_path / "media"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(VideoSubmissionUncertainError) as excinfo:
        provider.generate_video(project={"video_prompt": "雨夜道观"})

    assert excinfo.value.provider_task_id == "task-sync"
    assert "任务 ID：task-sync" in str(excinfo.value)


def test_poll_reports_provider_failure_message(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"output": {"task_status": "FAILED", "message": "内容审核未通过"}})

    provider, _ = _provider(tmp_path, handler)
    result = provider.poll_video(provider_task_id="task-1")
    assert result["status"] == "failed"
    assert "内容审核未通过" in result["error"]


def test_submit_rejects_missing_prompt_before_calling_provider(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("缺少提示词时不应发起请求")

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="缺少提示词"):
        provider.submit_video(project={"video_prompt": "   "})


def test_submit_treats_server_error_as_uncertain(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": "ServiceUnavailable", "message": "busy"})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(VideoSubmissionUncertainError):
        provider.submit_video(project={"video_prompt": "雨夜道观"})


def test_submit_reports_client_error_without_retry_advice(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": "InvalidParameter", "message": "duration 不支持"})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="duration 不支持"):
        provider.submit_video(project={"video_prompt": "雨夜道观"})
