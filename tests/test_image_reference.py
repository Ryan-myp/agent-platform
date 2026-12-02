"""图片创作参考图：本地取色 / 量画幅；仅当供应商支持图像输入（Agnes）时才上传。"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog, ModelProfile
from app.providers.media import (
    AssetStore,
    MediaProviderError,
    OpenAICompatibleImageProvider,
)
from app.services.image_studio import ImageStudioError, ImageStudioService

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
ORIGIN = {"Origin": "http://testserver"}


def real_png(width: int, height: int, color: tuple[int, int, int] = (200, 120, 60)) -> bytes:
    raw = b"".join(b"\x00" + bytes(color) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeImageProvider:
    def __init__(self, assets: AssetStore | None = None):
        self.assets = assets
        self.calls: list[dict] = []

    @property
    def ready(self) -> bool:
        return True

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict:
        self.calls.append({"prompt": prompt, "aspect_ratio": aspect_ratio})
        if self.assets is None:
            raise MediaProviderError("测试替身没有媒体目录")
        return {"asset_url": self.assets.save(real_png(64, 64), ".png"), "mime_type": "image/png"}


def make_settings(tmp_path: Path) -> Settings:
    catalog = ModelCatalog.load(CATALOG_PATH)
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )


def make_service(tmp_path: Path) -> tuple[ImageStudioService, FakeImageProvider]:
    settings = make_settings(tmp_path)
    service = ImageStudioService(settings=settings, assets=AssetStore(tmp_path / "media"))
    fake = FakeImageProvider(service.assets)
    service.provider_override = fake
    return service, fake


@pytest.fixture
def reference_png(tmp_path: Path) -> tuple[ImageStudioService, str]:
    service, _fake = make_service(tmp_path)
    url = service.assets.save(real_png(300, 400, (220, 130, 60)), ".png")
    return service, url


def test_analyze_reference_reports_palette_and_size(
    reference_png: tuple[ImageStudioService, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, url = reference_png
    monkeypatch.setattr(service, "_sample_pixels", lambda path: bytes([220, 130, 60]) * 64)

    analysis = service.analyze_reference(url)

    assert analysis["width"] == 300 and analysis["height"] == 400
    assert analysis["palette"][0] == "#e08040"
    assert analysis["brightness"] == pytest.approx(137, abs=2)
    assert analysis["uploaded_to_provider"] is False


def test_palette_picks_three_dominant_buckets() -> None:
    pixels = bytes([10, 20, 30] * 40 + [200, 200, 200] * 20 + [250, 0, 0] * 4)

    palette = ImageStudioService._palette(pixels)

    assert palette == ["#002020", "#c0c0c0", "#ff0000"]


def test_reference_url_is_inlined_into_prompt(
    reference_png: tuple[ImageStudioService, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, url = reference_png
    monkeypatch.setattr(service, "_sample_pixels", lambda path: bytes([220, 130, 60]) * 64)

    result = service.generate(prompt="同款保温杯主图", reference_url=url)

    record = result["images"][0]
    assert "配色参考" in record["final_prompt"]
    assert "未上传供应商" in record["final_prompt"]
    assert record["reference"]["palette"] == ["#e08040"]
    assert service.provider_override.calls[0]["prompt"] == record["final_prompt"]


def test_without_reference_prompt_is_unchanged(reference_png: tuple[ImageStudioService, str]) -> None:
    service, _url = reference_png

    result = service.generate(prompt="纯色背景杯子")

    assert result["images"][0]["reference"] is None
    assert "配色参考" not in result["images"][0]["final_prompt"]


def test_remote_reference_is_rejected(reference_png: tuple[ImageStudioService, str]) -> None:
    service, _url = reference_png

    with pytest.raises(ImageStudioError) as error:
        service.analyze_reference("https://example.com/a.png")

    assert error.value.status_code == 409
    assert "/media/" in str(error.value)


def test_missing_reference_file_is_404(reference_png: tuple[ImageStudioService, str]) -> None:
    service, _url = reference_png

    with pytest.raises(ImageStudioError) as error:
        service.analyze_reference("/media/nonexistent.png")

    assert error.value.status_code == 404


def test_two_reference_sources_are_rejected_at_api(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings=settings, database_path=tmp_path / "app.db",
                     image_provider=FakeImageProvider())
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        response = client.post(
            "/api/images/generate",
            headers=ORIGIN,
            json={"prompt": "杯子", "reference_image_id": "abc", "reference_url": "/media/x.png"},
        )

    assert response.status_code == 422
    assert "只能选一种来源" in response.json()["detail"]


class ReferenceFakeImageProvider(FakeImageProvider):
    """模拟支持图像入参的供应商（Agnes 实测行为）。"""

    supports_reference_image = True

    def __init__(self, assets: AssetStore | None = None):
        super().__init__(assets)
        self.references: list[dict] = []

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16",
                       reference_image: bytes | None = None,
                       reference_mime: str | None = None) -> dict:
        self.references.append({"image": reference_image, "mime": reference_mime})
        return super().generate_image(prompt=prompt, aspect_ratio=aspect_ratio)


def test_studio_uploads_reference_when_provider_supports(
    reference_png: tuple[ImageStudioService, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, url = reference_png
    fake = ReferenceFakeImageProvider(service.assets)
    service.provider_override = fake
    monkeypatch.setattr(service, "_sample_pixels", lambda path: bytes([220, 130, 60]) * 64)

    result = service.generate(prompt="同款保温杯主图", reference_url=url)

    record = result["images"][0]
    assert record["reference"]["uploaded_to_provider"] is True
    assert "已作为图像输入一并发给供应商" in record["final_prompt"]
    assert fake.references[0]["image"].startswith(b"\x89PNG")
    assert fake.references[0]["mime"] == "image/png"


def make_profile(adapter: str = "agnes_image") -> ModelProfile:
    return ModelProfile(
        id="agnes-image", name="Agnes Image", modality="image", adapter=adapter,
        model_id="agnes-image-2.5-flash",
        base_url="https://apihub.agnes-ai.com/v1",
        api_key_env="AGNES_API_KEY",
        params={"size": "2K", "ratio": "9:16", "extra_body": {"response_format": "url"}},
    )


def test_agnes_provider_embeds_reference_as_data_url(tmp_path: Path) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "data": [{"url": "https://out.example/a.png", "mime_type": "image/png"}]
            })
        return httpx.Response(200, content=real_png(8, 8, (9, 9, 9)))

    provider = OpenAICompatibleImageProvider(
        make_profile(), "test-key", AssetStore(tmp_path / "media"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = provider.generate_image(
        prompt="把背景换成红色", aspect_ratio="1:1",
        reference_image=real_png(16, 16, (0, 0, 255)), reference_mime="image/png",
    )

    assert result["asset_url"].startswith("/media/")
    assert captured["body"]["image"].startswith("data:image/png;base64,")
    assert captured["body"]["ratio"] == "1:1"


def test_provider_without_reference_support_raises(tmp_path: Path) -> None:
    provider = OpenAICompatibleImageProvider(
        make_profile("openai_compatible"), "test-key", AssetStore(tmp_path / "media"),
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
    )

    with pytest.raises(MediaProviderError) as error:
        provider.generate_image(prompt="杯子", reference_image=b"\x89PNG fake")

    assert "不支持参考图" in str(error.value)


def test_agnes_provider_sends_no_image_field_without_reference(tmp_path: Path) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "data": [{"url": "https://out.example/b.png", "mime_type": "image/png"}]
            })
        return httpx.Response(200, content=real_png(8, 8, (9, 9, 9)))

    provider = OpenAICompatibleImageProvider(
        make_profile(), "test-key", AssetStore(tmp_path / "media"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    provider.generate_image(prompt="白底杯子", aspect_ratio="1:1")

    assert "image" not in captured["body"]
