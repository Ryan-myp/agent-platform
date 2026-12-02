"""生成主链加固：图片响应健壮性、批量部分成功、视频落盘与成片校验。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.providers.catalog import ModelCatalog, ModelProfile
from app.providers.media import (
    AixinghuoGrokVideoProvider,
    AssetStore,
    ImageSubmissionUncertainError,
    MediaProviderError,
    OpenAICompatibleImageProvider,
    ensure_video_bytes,
    looks_like_video,
)
from app.services.image_studio import ImageStudioError, ImageStudioService
from app.services.workflow import WorkflowService

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 256
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 4096


def profile(**overrides) -> ModelProfile:
    data = dict(
        id="agnes-image",
        name="Agnes 图片",
        modality="image",
        adapter="agnes_image",
        model_id="agnes-image-1",
        base_url="https://agnes.test",
        api_key_env="AGNES_KEY",
        params={},
    )
    data.update(overrides)
    return ModelProfile(**data)


def response(status: int = 200, *, json_data=None, content: bytes = b"", headers=None) -> httpx.Response:
    request = httpx.Request("POST", "https://agnes.test/images/generations")
    if json_data is not None:
        return httpx.Response(status, json=json_data, headers=headers, request=request)
    return httpx.Response(status, content=content, headers=headers, request=request)


class FakeClient:
    def __init__(self, *, post=None, get=None):
        self._post = list(post or [])
        self._get = list(get or [])
        self.posts: list[dict] = []
        self.gets: list[str] = []

    def post(self, url, headers=None, json=None):
        self.posts.append({"url": url, "json": json})
        item = self._post.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, headers=None, timeout=None, follow_redirects=False):
        self.gets.append(url)
        item = self._get.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def image_provider(client: FakeClient, tmp_path: Path) -> OpenAICompatibleImageProvider:
    return OpenAICompatibleImageProvider(
        profile(), "test-key", AssetStore(tmp_path / "media"), client=client, sleep=lambda _s: None
    )


# ---------------- 图片：供应商响应健壮性 ----------------


def test_image_provider_rejects_empty_data_list(tmp_path):
    client = FakeClient(post=[response(200, json_data={"data": []})])
    with pytest.raises(ImageSubmissionUncertainError, match="没有可用图片数据"):
        image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")


def test_image_provider_rejects_non_json_body(tmp_path):
    client = FakeClient(post=[response(200, content=b"<html>502 Bad Gateway</html>")])
    with pytest.raises(ImageSubmissionUncertainError, match="请求结果不确定"):
        image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")


def test_image_provider_retries_429_then_succeeds(tmp_path):
    client = FakeClient(
        post=[
            response(429, headers={"Retry-After": "0"}),
            response(200, json_data={"data": [{"url": "https://cdn.test/a.png"}]}),
        ],
        get=[response(200, content=PNG)],
    )
    result = image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")
    assert len(client.posts) == 2
    assert result["asset_url"].startswith("/media/")


def test_image_provider_retries_connect_error_then_succeeds(tmp_path):
    refused = httpx.ConnectError("refused", request=httpx.Request("POST", "https://agnes.test"))
    client = FakeClient(
        post=[refused, response(200, json_data={"data": [{"url": "https://cdn.test/a.png"}]})],
        get=[response(200, content=PNG)],
    )
    result = image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")
    assert len(client.posts) == 2
    assert result["asset_url"].startswith("/media/")


def test_image_provider_does_not_retry_server_error(tmp_path):
    client = FakeClient(post=[response(500, content=b"upstream boom")])
    with pytest.raises(ImageSubmissionUncertainError, match="HTTP 500"):
        image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")
    # 5xx 可能已经生成（会产生费用），绝不自动重试
    assert len(client.posts) == 1


def test_image_provider_treats_read_timeout_as_uncertain_without_retry(tmp_path):
    timeout = httpx.ReadTimeout(
        "response lost", request=httpx.Request("POST", "https://agnes.test/images/generations")
    )
    client = FakeClient(post=[timeout])
    with pytest.raises(ImageSubmissionUncertainError, match="未自动重试"):
        image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")
    assert len(client.posts) == 1


def test_image_provider_marks_localization_failure_uncertain_without_resubmitting(tmp_path):
    client = FakeClient(
        post=[response(200, json_data={"data": [{"url": "https://cdn.test/a.png"}]})],
        get=[httpx.ReadTimeout("download timeout", request=httpx.Request("GET", "https://cdn.test/a.png"))],
    )
    with pytest.raises(ImageSubmissionUncertainError, match="已生成，但下载到本机媒体库失败"):
        image_provider(client, tmp_path).generate_image(prompt="白色陶瓷杯")
    assert len(client.posts) == 1
    assert len(client.gets) == 1


# ---------------- 图片：批量部分成功 ----------------

class FlakyProvider:
    def __init__(self, assets: AssetStore, *, fail_on=(2,)):
        self.assets = assets
        self.fail_on = set(fail_on)
        self.calls: list[int] = []

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict:
        self.calls.append(len(self.calls) + 1)
        if len(self.calls) in self.fail_on:
            raise MediaProviderError("供应商 500")
        return {"asset_url": self.assets.save(PNG, ".png"), "mime_type": "image/png"}


def make_studio(tmp_path: Path, provider) -> ImageStudioService:
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={item.api_key_env: "test-key" for item in catalog.profiles.values()},
    )
    assets = AssetStore(settings.database_path.parent / "media")
    return ImageStudioService(settings=settings, assets=assets, provider=provider)


def test_partial_batch_keeps_successful_images(tmp_path):
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={item.api_key_env: "test-key" for item in catalog.profiles.values()},
    )
    assets = AssetStore(settings.database_path.parent / "media")
    provider = FlakyProvider(assets, fail_on=(2,))
    service = ImageStudioService(settings=settings, assets=assets, provider=provider)

    result = service.generate(prompt="白色陶瓷杯放在木桌上", count=3)

    assert result["count"] == 2
    assert result["partial"] is True
    assert [item["index"] for item in result["failures"]] == [2]
    listed = service.list_images()
    assert len(listed["images"]) == 2


def test_all_failed_batch_raises_502_without_records(tmp_path):
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={item.api_key_env: "test-key" for item in catalog.profiles.values()},
    )
    assets = AssetStore(settings.database_path.parent / "media")
    provider = FlakyProvider(assets, fail_on=(1,))
    service = ImageStudioService(settings=settings, assets=assets, provider=provider)

    with pytest.raises(ImageStudioError, match="图片生成失败"):
        service.generate(prompt="白色陶瓷杯放在木桌上", count=1)
    assert service.list_images()["images"] == []


# ---------------- 视频：落盘字节校验 ----------------


def test_ensure_video_bytes_rejects_html_page():
    with pytest.raises(MediaProviderError, match="不是可识别的视频"):
        ensure_video_bytes(b"<html>" + b"x" * 4096, source="成片下载")


def test_ensure_video_bytes_rejects_empty_and_tiny():
    with pytest.raises(MediaProviderError, match="空的"):
        ensure_video_bytes(b"", source="成片下载")
    with pytest.raises(MediaProviderError, match="不是可识别的视频"):
        ensure_video_bytes(MP4[:512], source="成片下载")


def test_looks_like_video_accepts_common_containers():
    assert looks_like_video(MP4)
    assert looks_like_video(b"\x1a\x45\xdf\xa3" + b"\x00" * 4096)  # WebM
    ts = bytes([0x47]) + b"\x00" * 187
    assert looks_like_video(ts * 8)  # MPEG-TS（8×188 = 1504 字节）
    assert not looks_like_video(PNG * 20)


def video_provider(client: FakeClient, tmp_path: Path) -> AixinghuoGrokVideoProvider:
    return AixinghuoGrokVideoProvider(
        profile(modality="video", adapter="aixinghuo_grok_video", base_url="https://aixinghuo.test"),
        "test-key",
        AssetStore(tmp_path / "media"),
        client=client,
        sleep=lambda _s: None,
    )


def test_video_localise_refuses_to_save_error_page(tmp_path):
    client = FakeClient(get=[response(200, content=b"<html>" + b"x" * 4096)])
    provider = video_provider(client, tmp_path)
    with pytest.raises(MediaProviderError, match="不是可识别的视频"):
        provider._localise("https://cdn.test/v.mp4")
    assert list((tmp_path / "media").glob("*")) == []


def test_video_localise_saves_real_mp4(tmp_path):
    client = FakeClient(get=[response(200, content=MP4)])
    provider = video_provider(client, tmp_path)
    url = provider._localise("https://cdn.test/v.mp4")
    assert url.startswith("/media/") and url.endswith(".mp4")
    assert (tmp_path / "media" / url.rsplit("/", 1)[-1]).stat().st_size == len(MP4)


# ---------------- 视频：成片完成前校验 ----------------


def validator(tmp_path: Path, probe=None) -> WorkflowService:
    service = object.__new__(WorkflowService)
    service.assets = AssetStore(tmp_path / "media")
    service._probe_video_metadata = lambda _url: probe if probe is not None else {}
    return service


def test_validate_video_output_rejects_missing_file(tmp_path):
    assert "没有落盘" in validator(tmp_path)._validate_video_output("/media/missing.mp4")


def test_validate_video_output_rejects_tiny_file_and_removes_it(tmp_path):
    service = validator(tmp_path)
    path = service.assets.directory / "tiny.mp4"
    path.write_bytes(b"x" * 10)
    message = service._validate_video_output("/media/tiny.mp4")
    assert message is not None and "字节" in message
    assert not path.exists()


def test_validate_video_output_rejects_undecodable_file(tmp_path):
    service = validator(tmp_path, probe={"size_bytes": 4096})
    path = service.assets.directory / "broken.mp4"
    path.write_bytes(MP4)
    message = service._validate_video_output("/media/broken.mp4")
    assert message is not None and "解析不出时长" in message
    assert not path.exists()


def test_validate_video_output_accepts_probed_video(tmp_path):
    service = validator(tmp_path, probe={"duration_seconds": 2.5, "size_bytes": len(MP4)})
    path = service.assets.directory / "good.mp4"
    path.write_bytes(MP4)
    assert service._validate_video_output("/media/good.mp4") is None
    assert path.exists()
