"""百炼文生图适配器（dashscope_image）的单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.providers.catalog import ModelProfile, SUPPORTED_ADAPTERS
from app.providers.media import (
    AssetStore,
    DashScopeImageProvider,
    ImageSubmissionUncertainError,
    MediaProviderError,
    create_image_provider,
)


def make_profile(**overrides) -> ModelProfile:
    payload = {
        "id": "bailian-image",
        "name": "百炼 Qwen-Image",
        "modality": "image",
        "adapter": "dashscope_image",
        "model_id": "qwen-image-3.0",
        "base_url": "https://example.test/compatible-mode/v1",
        "params": {},
    }
    payload.update(overrides)
    return ModelProfile.from_dict(payload)


def make_assets(tmp_path: Path) -> AssetStore:
    media = tmp_path / "media"
    media.mkdir()
    return AssetStore(media)


def image_response(url: str = "https://oss.example.test/a.png") -> httpx.Response:
    return httpx.Response(
        200,
        json={"output": {"choices": [{"message": {"content": [{"image": url}]}}]}},
    )


def test_adapter_is_registered_and_factory_returns_provider(tmp_path):
    assert "dashscope_image" in SUPPORTED_ADAPTERS["image"]
    provider = create_image_provider(make_profile(), "key", make_assets(tmp_path))
    assert isinstance(provider, DashScopeImageProvider)
    assert provider.ready is True


def test_generate_downloads_into_asset_store_and_uses_multimodal_endpoint(tmp_path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/multimodal-generation/generation"):
            return image_response()
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = provider.generate_image(prompt="长安雨夜", aspect_ratio="9:16")

    assert result["asset_url"].startswith("/media/")
    assert result["asset_url"].endswith(".png")
    saved = tmp_path / "media" / Path(result["asset_url"]).name
    assert saved.exists() and saved.stat().st_size > 32

    submit = calls[0]
    assert submit.url.path == "/api/v1/services/aigc/multimodal-generation/generation"
    body = json.loads(submit.content)
    assert body["model"] == "qwen-image-3.0"
    assert body["parameters"]["size"] == "928*1664"
    assert body["input"]["messages"][0]["content"][0]["text"] == "长安雨夜"


@pytest.mark.parametrize(
    "aspect,expected",
    [("9:16", "928*1664"), ("16:9", "1664*928"), ("1:1", "1328*1328"), ("3:4", "1104*1472")],
)
def test_aspect_ratio_maps_to_supported_pixel_size(tmp_path, aspect, expected):
    provider = DashScopeImageProvider(make_profile(), "key", make_assets(tmp_path))
    assert provider._size(aspect) == expected


def test_explicit_size_param_wins_over_aspect_ratio(tmp_path):
    provider = DashScopeImageProvider(make_profile(params={"size": "1024*1024"}), "key", make_assets(tmp_path))
    assert provider._size("9:16") == "1024*1024"


def test_quota_error_surfaces_vendor_message(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "code": "AccessDenied.Unpurchased",
                "message": "Access to model denied. Please make sure you are eligible for using the model.",
            },
        )

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(MediaProviderError) as excinfo:
        provider.generate_image(prompt="长安雨夜")
    assert "403" in str(excinfo.value)
    assert "AccessDenied.Unpurchased" in str(excinfo.value)


def test_missing_api_key_is_rejected_before_network(tmp_path):
    provider = DashScopeImageProvider(make_profile(), "", make_assets(tmp_path))
    assert provider.ready is False
    with pytest.raises(MediaProviderError):
        provider.generate_image(prompt="长安雨夜")


def test_empty_prompt_is_rejected(tmp_path):
    provider = DashScopeImageProvider(make_profile(), "key", make_assets(tmp_path))
    with pytest.raises(MediaProviderError):
        provider.generate_image(prompt="   ")


def test_response_without_image_url_raises_as_uncertain(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"output": {"choices": [{"message": {"content": [{"text": "无图"}]}}]}})

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(ImageSubmissionUncertainError) as excinfo:
        provider.generate_image(prompt="长安雨夜")
    assert "没有图片地址" in str(excinfo.value)


def test_non_object_success_payload_is_uncertain(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["not", "an object"])

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(ImageSubmissionUncertainError, match="没有图片地址"):
        provider.generate_image(prompt="长安雨夜")


def test_submission_server_error_is_uncertain_and_not_retried(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(500, json={"message": "upstream error"})

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(ImageSubmissionUncertainError, match="HTTP 500"):
        provider.generate_image(prompt="长安雨夜")
    assert calls == ["POST"]


def test_download_timeout_is_uncertain_and_does_not_resubmit(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "POST":
            return image_response()
        raise httpx.ReadTimeout("temporary image expired or network lost", request=request)

    provider = DashScopeImageProvider(
        make_profile(), "key", make_assets(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(ImageSubmissionUncertainError, match="已生成，但下载到本机媒体库失败"):
        provider.generate_image(prompt="长安雨夜")
    assert calls == ["POST", "GET"]
