"""Grok 视频（AI星火中转）适配器测试。

端点以线上实测为准：文档里的 /v1/video/create、/v1/video/query、/api/upload
在 aixinghuo.net 上返回 404 Invalid URL，因此实现走「官方格式」：

提交 POST /v1/videos/generations        -> {id | request_id}
轮询 GET  /v1/videos/{request_id}        -> {status, video_url | url}
兜底 GET  /v1/videos/{request_id}/content -> 视频字节
图床 POST /v1/files（multipart）          -> 公网图片地址
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.providers.catalog import SUPPORTED_ADAPTERS, ModelProfile
from app.providers.media import (
    AixinghuoGrokVideoProvider,
    AssetStore,
    MediaProviderError,
    VideoLocalizationError,
    VideoSubmissionUncertainError,
    create_video_provider,
)

BASE_URL = "https://aixinghuo.net/v1"
TASK_ID = "grok:299604b7-c5ea-47b5-bc64-c06f300f0d27"


def _profile(**params) -> ModelProfile:
    merged = {
        "resolution": "720p",
        "supports_reference_image": True,
        "timeout_seconds": 60,
        "poll_interval_seconds": 0.01,
        **params,
    }
    return ModelProfile.from_dict(
        {
            "id": "aixinghuo-grok-video-3",
            "name": "Grok Video 3（AI星火中转）",
            "modality": "video",
            "adapter": "aixinghuo_grok_video",
            "model_id": "grok-video-3",
            "base_url": BASE_URL,
            "api_key_env": "AIXINGHUO_API_KEY",
            "params": merged,
        }
    )


def _provider(tmp_path: Path, handler, **params):
    assets = AssetStore(tmp_path / "media")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return AixinghuoGrokVideoProvider(_profile(**params), "sk-test", assets, client=client), assets


def _project(**overrides):
    project = {
        "video_prompt": "小猫在吃鱼",
        "aspect_ratio": "9:16",
        "duration_seconds": 5,
        "reference_images": [],
    }
    project.update(overrides)
    return project


def test_adapter_is_registered_and_factory_builds_provider(tmp_path):
    assert "aixinghuo_grok_video" in SUPPORTED_ADAPTERS["video"]
    assets = AssetStore(tmp_path / "media")
    provider = create_video_provider(_profile(), "sk-test", assets)
    assert isinstance(provider, AixinghuoGrokVideoProvider)
    assert provider.ready is True
    assert provider._root() == "https://aixinghuo.net"
    assert create_video_provider(_profile(), "").ready is False


def test_submit_uses_official_endpoint_and_keeps_native_aspect_ratio(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    task = provider.submit_video(project=_project())

    assert seen["method"] == "POST"
    assert seen["url"] == "https://aixinghuo.net/v1/videos/generations"
    assert seen["auth"] == "Bearer sk-test"
    # 官方格式原生支持 9:16，不需要再映射成 2:3
    assert seen["body"] == {
        "model": "grok-video-3",
        "prompt": "小猫在吃鱼",
        "resolution": "720p",
        "aspect_ratio": "9:16",
        "duration": 5,
    }
    assert task == {"provider_task_id": TASK_ID, "task_id": TASK_ID, "create_format": "official"}


def test_submit_includes_native_sound_and_subtitle_guidance(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    provider.submit_video(
        project=_project(
            native_audio=True,
            native_subtitles=True,
            dialogue="你听见了吗？",
            voiceover="雨声越来越大。",
            screen_text="凌晨 2:17",
        )
    )

    prompt = seen["body"]["prompt"]
    assert "原生音轨" in prompt
    assert "你听见了吗？" in prompt
    assert "雨声越来越大。" in prompt
    assert "凌晨 2:17" in prompt
    assert "字幕" in prompt


def test_native_media_flags_can_be_disabled_per_request(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    provider.submit_video(
        project=_project(
            native_audio=False,
            native_subtitles=False,
            dialogue="不要放入视频",
            screen_text="不应出现",
        )
    )

    prompt = seen["body"]["prompt"]
    assert "不要放入视频" not in prompt
    assert "不应出现" not in prompt
    assert "原生音轨" not in prompt


def test_native_audio_flag_is_opt_in_from_profile(tmp_path):
    provider, _ = _provider(
        tmp_path,
        lambda request: httpx.Response(200, json={"id": TASK_ID}),
        native_audio=False,
        native_subtitles=False,
    )
    body = provider._video_request_body(
        _project(native_audio=True, native_subtitles=True, dialogue="测试台词")
    )
    assert "测试台词" in body["prompt"]


def test_query_quotes_task_id_with_colon(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["raw_path"] = request.url.raw_path.decode()
        return httpx.Response(200, json={"id": TASK_ID, "status": "pending"})

    provider, _ = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=TASK_ID)

    # 任务 id 带冒号，必须以上线发出去的 raw path 为准（path 属性会被 httpx 解码）
    assert seen["raw_path"].startswith("/v1/videos/grok%3A299604b7")
    assert status["status"] == "queued"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("pending", "queued"),
        ("queued", "queued"),
        ("submitted", "queued"),
        ("processing", "processing"),
        ("video_generating", "processing"),
        ("video_upsampling", "processing"),
        ("running", "processing"),
    ],
)
def test_poll_maps_intermediate_statuses(tmp_path, raw, expected):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": TASK_ID, "status": raw}))
    assert provider.poll_video(provider_task_id=TASK_ID)["status"] == expected


# 落盘校验会拒绝错误页/空壳，测试夹具必须给真实容器头。
MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 2048


def test_poll_completed_downloads_video_into_local_assets(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/videos/"):
            return httpx.Response(
                200, json={"id": TASK_ID, "status": "completed", "video_url": "https://cdn.example.com/out.mp4"}
            )
        return httpx.Response(200, content=MP4_BYTES)

    provider, assets = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=TASK_ID)

    assert status["status"] == "completed"
    assert status["asset_url"].startswith("/media/")
    assert status["asset_url"].endswith(".mp4")
    assert (assets.directory / Path(status["asset_url"]).name).read_bytes() == MP4_BYTES


def test_nested_video_url_is_found_when_schema_is_not_documented(tmp_path):
    payload = {"id": TASK_ID, "status": "completed", "data": {"output": {"videos": [{"url": "https://cdn.example.com/a.mp4"}]}}}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/content"):
            raise AssertionError("有地址时不应再走 content 兜底")
        if request.url.path.startswith("/v1/videos/"):
            return httpx.Response(200, json=payload)
        return httpx.Response(200, content=MP4_BYTES)

    provider, _ = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=TASK_ID)
    assert status["status"] == "completed"
    assert status["asset_url"].endswith(".mp4")


def test_completed_without_url_falls_back_to_content_endpoint(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=MP4_BYTES)
        return httpx.Response(200, json={"id": TASK_ID, "status": "completed"})

    provider, assets = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=TASK_ID)

    assert status["status"] == "completed"
    assert any(path.endswith("/content") for path in calls)
    assert (assets.directory / Path(status["asset_url"]).name).read_bytes() == MP4_BYTES


def test_completed_without_any_download_path_fails_honestly(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/content"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"id": TASK_ID, "status": "completed"})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(VideoLocalizationError, match="内容下载也失败") as excinfo:
        provider.poll_video(provider_task_id=TASK_ID)
    assert excinfo.value.provider_task_id == TASK_ID
    assert excinfo.value.provider_status == "completed"


@pytest.mark.parametrize("raw", ["failed", "error", "cancelled", "expired"])
def test_poll_maps_failure_statuses(tmp_path, raw):
    def handler(request):
        return httpx.Response(200, json={"id": TASK_ID, "status": raw, "error": {"message": "审核不通过"}})

    provider, _ = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=TASK_ID)
    assert status["status"] == "failed"
    assert "审核不通过" in status["error"]


def test_unsupported_aspect_ratio_is_rejected_not_clamped(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": "x"}))
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project(aspect_ratio="21:9"))
    assert "不支持画幅" in str(excinfo.value)
    assert "21:9" in str(excinfo.value)


@pytest.mark.parametrize("aspect", ["1:1", "16:9", "9:16"])
def test_documented_aspect_ratios_are_accepted(tmp_path, aspect):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    provider.submit_video(project=_project(aspect_ratio=aspect))
    assert seen["body"]["aspect_ratio"] == aspect


def test_1080p_resolution_is_rejected_because_only_480p_720p_supported(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": "x"}), resolution="1080p")
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())
    assert "480p / 720p" in str(excinfo.value)


def test_duration_outside_documented_range_is_rejected(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": "x"}))
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project(duration_seconds=20))
    assert "5–15 秒" in str(excinfo.value)


def test_too_short_duration_is_rejected_before_spending_money(tmp_path):
    """上游原文：seconds must be an integer from 5 to 15。2 秒镜头必须本地就拒。"""
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": "x"}))
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project(duration_seconds=2))
    message = str(excinfo.value)
    assert "5–15 秒" in message
    assert "seconds must be an integer from 5 to 15" in message


def test_local_keyframe_is_uploaded_and_sent_as_image(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            seen["upload_auth"] = request.headers.get("authorization")
            seen["upload_ct"] = request.headers.get("content-type", "")
            seen["upload_has_file"] = b"filename=" in request.content
            return httpx.Response(200, json={"data": {"url": "https://img.example.com/keyframe.png"}})
        seen["create_body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, assets = _provider(tmp_path, handler)
    local_url = assets.save(b"\x89PNG\r\n\x1a\nfake", ".png")

    provider.submit_video(project=_project(reference_images=[local_url]))

    assert seen["upload_auth"] == "Bearer sk-test"
    assert "multipart/form-data" in seen["upload_ct"]
    assert seen["upload_has_file"] is True
    assert seen["create_body"]["image"] == {"url": "https://img.example.com/keyframe.png"}
    assert "reference_images" not in seen["create_body"]


def test_multiple_references_use_reference_images_field(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["create_body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    provider.submit_video(
        project=_project(reference_images=["https://cdn.example.com/a.png", "https://cdn.example.com/b.png"])
    )

    assert seen["create_body"]["reference_images"] == [
        {"url": "https://cdn.example.com/a.png"},
        {"url": "https://cdn.example.com/b.png"},
    ]
    assert "image" not in seen["create_body"]


def test_upload_without_public_url_falls_back_to_data_url(tmp_path):
    """图床拿不到公网地址时退回内嵌 data URL，而不是丢掉关键帧。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(
                400,
                json={"error": {"code": "", "message": "Model name not specified, model name cannot be empty"}},
            )
        seen["create_body"] = json.loads(request.content)
        return httpx.Response(200, json={"request_id": TASK_ID})

    provider, assets = _provider(tmp_path, handler)
    provider._reference_data_url = lambda path: "data:image/jpeg;base64,ZmFrZQ=="
    local_url = assets.save(b"\x89PNG\r\n\x1a\nfake", ".png")

    provider.submit_video(project=_project(reference_images=[local_url]))

    assert seen["create_body"]["image"] == {"url": "data:image/jpeg;base64,ZmFrZQ=="}


def test_broken_keyframe_fails_instead_of_silently_dropping_it(tmp_path):
    """两条路都不通时必须报错，不能偷偷变成文生视频。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(500, text="boom")
        raise AssertionError("关键帧没拿到就不应该提交生成")

    provider, assets = _provider(tmp_path, handler)
    local_url = assets.save(b"not-an-image", ".png")

    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project(reference_images=[local_url]))
    assert "垫图没生效" in str(excinfo.value)


def test_public_reference_url_is_passed_through_without_upload(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            raise AssertionError("公网地址不应再上传")
        seen["create_body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": TASK_ID})

    provider, _ = _provider(tmp_path, handler)
    provider.submit_video(project=_project(reference_images=["https://cdn.example.com/a.png"]))
    assert seen["create_body"]["image"] == {"url": "https://cdn.example.com/a.png"}


def test_server_error_on_create_is_uncertain_submission(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(502, json={"message": "bad gateway"}))
    with pytest.raises(VideoSubmissionUncertainError):
        provider.submit_video(project=_project())


def test_missing_task_id_is_uncertain_submission(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"status": "pending"}))
    with pytest.raises(VideoSubmissionUncertainError):
        provider.submit_video(project=_project())


def test_request_id_field_is_also_accepted(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"request_id": "req-123"}))
    assert provider.submit_video(project=_project())["provider_task_id"] == "req-123"


def test_unauthorized_error_points_at_token_console(tmp_path):
    provider, _ = _provider(
        tmp_path,
        lambda request: httpx.Response(401, json={"error": {"message": "Invalid token", "type": "new_api_error"}}),
    )
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())
    message = str(excinfo.value)
    assert "Invalid token" in message
    assert "令牌" in message


def test_insufficient_credits_is_actionable_and_not_retryable(tmp_path):
    provider, _ = _provider(
        tmp_path,
        lambda request: httpx.Response(
            402,
            json={
                "code": 402,
                "success": False,
                "error_code": "insufficient_credits",
                "message": "积分不足，请充值后重试",
            },
        ),
    )

    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())

    message = str(excinfo.value)
    assert "积分不足" in message
    assert "分组" in message
    assert "不要立即重试" in message


def test_generate_video_polls_until_completed(tmp_path):
    calls = {"query": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/videos/generations":
            return httpx.Response(200, json={"id": TASK_ID})
        if request.url.path.startswith("/v1/videos/"):
            calls["query"] += 1
            if calls["query"] < 3:
                return httpx.Response(200, json={"status": "processing"})
            return httpx.Response(200, json={"status": "completed", "video_url": "https://cdn.example.com/out.mp4"})
        return httpx.Response(200, content=MP4_BYTES)

    provider, _ = _provider(tmp_path, handler)
    result = provider.generate_video(project=_project())

    assert calls["query"] == 3
    assert result["asset_url"].endswith(".mp4")
    assert result["task_id"] == TASK_ID
    assert "Grok" in result["summary"]


def test_generate_video_raises_on_failed_task(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/videos/generations":
            return httpx.Response(200, json={"id": TASK_ID})
        return httpx.Response(200, json={"status": "failed", "error": "内容不合规"})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError) as excinfo:
        provider.generate_video(project=_project())
    assert "内容不合规" in str(excinfo.value)


def test_auto_skips_create_shapes_that_do_not_exist_on_the_host(tmp_path):
    """文档里的 /v1/video/create 线上 404；要能自动落到真实存在的形态上。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/videos/generations":
            return httpx.Response(404, json={"error": {"message": "Invalid URL (POST /v1/videos/generations)"}})
        if request.url.path == "/v1/video/generations":
            return httpx.Response(200, json={"request_id": "req-xai-1"})
        return httpx.Response(500, json={"error": "should not reach openai shape"})

    provider, _ = _provider(tmp_path, handler)
    task = provider.submit_video(project=_project())

    assert seen == ["/v1/videos/generations", "/v1/video/generations"]
    assert task["provider_task_id"] == "req-xai-1"
    assert task["create_format"] == "xai"


def test_ordinary_404_is_not_treated_as_missing_route(tmp_path):
    """模型不存在之类的 404 不能当成“路由不存在”去换形态，否则会重复提交。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404, json={"error": {"message": "model grok-video-9 not found"}})

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())
    assert calls == ["/v1/videos/generations"]
    assert "model grok-video-9 not found" in str(excinfo.value)


def test_openai_shape_uses_multipart_fields(tmp_path):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"url": "https://img.example.com/k.png"})
        seen["ct"] = request.headers.get("content-type", "")
        seen["body"] = request.content.decode("utf-8", "replace")
        return httpx.Response(200, json={"id": "video_abc"})

    provider, _ = _provider(tmp_path, handler, format="openai")
    provider.submit_video(project=_project(reference_images=["https://cdn.example.com/a.png"]))

    assert "multipart/form-data" in seen["ct"]
    for field in ('name="model"', 'name="prompt"', 'name="seconds"', 'name="size"', 'name="input_reference"'):
        assert field in seen["body"]


def test_forced_format_rejects_unknown_value(tmp_path):
    provider, _ = _provider(tmp_path, lambda request: httpx.Response(200, json={"id": "x"}), format="grpc")
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())
    assert "未知的提交形态" in str(excinfo.value)


# --- 以下三条用 2026-11-16 真实调用抓到的线上报文做回归 ---

REAL_TASK_ID = "task_SB3EQ5KXsVMv3hZLPRcSEyIjixur4qYm"
REAL_VIDEO_URL = "https://www.yeepay.top/api/video-content/vid_95f748f0727cdb8cb756718ef33bf049"


def test_real_create_response_uses_request_id(tmp_path):
    """真实提交响应只有 {"request_id": "task_..."}，没有 id 字段。"""
    provider, _ = _provider(
        tmp_path,
        lambda request: httpx.Response(200, json={"request_id": REAL_TASK_ID}),
    )
    task = provider.submit_video(project=_project())
    assert task["provider_task_id"] == REAL_TASK_ID
    assert task["create_format"] == "official"


def test_real_completed_payload_status_done_and_bare_video_url(tmp_path):
    """真实完成态：status=done，地址在 video.url 且没有 .mp4 后缀。

    回归两个线上 bug：done 曾被当成未完成；video.url 曾被三种后缀匹配全部漏掉。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/content"):
            raise AssertionError("地址就在响应里，不该回退 content")
        if request.url.path.startswith("/v1/videos/"):
            return httpx.Response(
                200,
                json={
                    "model": "grok-imagine-video-T",
                    "status": "done",
                    "video": {"url": REAL_VIDEO_URL},
                },
            )
        return httpx.Response(200, content=MP4_BYTES)

    provider, assets = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id=REAL_TASK_ID)

    assert status["status"] == "completed"
    assert status["provider_status"] == "done"
    assert status["asset_url"].endswith(".mp4")
    assert (assets.directory / Path(status["asset_url"]).name).read_bytes() == MP4_BYTES


def test_real_error_envelopes_surface_the_message(tmp_path):
    """真实错误包体是 {code, message, data}，不是 OpenAI 的 {error:{...}}。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"code": "invalid_video_usage", "message": "Grok video duration must be between 1 and 15 seconds", "data": None},
        )

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError) as excinfo:
        provider.submit_video(project=_project())
    assert "between 1 and 15 seconds" in str(excinfo.value)
