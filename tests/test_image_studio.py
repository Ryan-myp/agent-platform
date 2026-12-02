"""独立图片创作服务（ImageStudioService）与 /api/images 端点的测试。"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import ImageSubmissionUncertainError, MediaProviderError
from app.services import image_studio as studio_module
from app.services.image_studio import (
    MAX_BATCH,
    PRESETS,
    STYLES,
    ImageStudioError,
    ImageStudioService,
    normalize_prompt,
    probe_image_size,
)
from app.services.usage import UsageLimitExceeded

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
ORIGIN = {"Origin": "http://testserver"}


class FakeImageProvider:
    """把固定字节写进媒体目录，便于验证体积统计与删文件行为。"""

    def __init__(self, assets, *, payload: bytes = b"\x89PNG\r\n\x1a\n" + b"x" * 64, fail: bool = False):
        self.assets = assets
        self.payload = payload
        self.fail = fail
        self.calls: list[dict] = []

    @property
    def ready(self) -> bool:
        return True

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict:
        self.calls.append({"prompt": prompt, "aspect_ratio": aspect_ratio})
        if self.fail:
            raise MediaProviderError("供应商服务不可用")
        return {"asset_url": self.assets.save(self.payload, ".png"), "mime_type": "image/png"}


class UncertainThenSuccessProvider:
    def __init__(self, assets):
        self.assets = assets
        self.calls = 0

    @property
    def ready(self) -> bool:
        return True

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict:
        self.calls += 1
        if self.calls == 1:
            raise ImageSubmissionUncertainError("供应商请求状态不确定；未自动重试。")
        return {"asset_url": self.assets.save(b"\x89PNG\r\n\x1a\n" + b"ok" * 40, ".png"), "mime_type": "image/png"}


def make_settings(tmp_path: Path) -> Settings:
    catalog = ModelCatalog.load(CATALOG_PATH)
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )


def make_service(tmp_path: Path, provider=None) -> tuple[ImageStudioService, FakeImageProvider]:
    settings = make_settings(tmp_path)
    service = ImageStudioService(settings=settings, assets=settings_assets(settings))
    fake = provider or FakeImageProvider(service.assets)
    service.provider_override = fake
    return service, fake


def settings_assets(settings: Settings):
    from app.providers.media import AssetStore

    return AssetStore(settings.database_path.parent / "media")


def make_client(tmp_path: Path, provider=None) -> TestClient:
    settings = make_settings(tmp_path)
    if provider is None:
        provider = FakeImageProvider(settings_assets(settings))
    return TestClient(create_app(settings=settings, image_provider=provider), client=("127.0.0.1", 54321))


# ---------------- 描述信息 ----------------


def test_describe_exposes_presets_styles_and_provider(tmp_path):
    service, _ = make_service(tmp_path)
    described = service.describe()
    assert {item["id"] for item in described["presets"]} == set(PRESETS)
    assert {item["id"] for item in described["styles"]} == set(STYLES)
    assert described["provider"]["ready"] is True
    assert described["provider"]["profile_id"] == "agnes-image"
    assert described["max_batch"] == MAX_BATCH


def test_ecommerce_presets_cover_the_expected_surfaces():
    for key in ("product_main", "product_scene", "poster", "social", "banner", "detail"):
        assert key in PRESETS
    assert PRESETS["product_main"]["aspect_ratio"] == "1:1"
    assert PRESETS["poster"]["aspect_ratio"] == "9:16"
    assert PRESETS["banner"]["aspect_ratio"] == "16:9"
    assert all(PRESETS[key]["hint"] for key in PRESETS)


# ---------------- 生成 ----------------


def test_generate_saves_image_and_record(tmp_path):
    service, fake = make_service(tmp_path)
    result = service.generate(prompt="白色陶瓷咖啡杯，大理石台面", preset="product_main", style="clean")

    assert result["count"] == 1
    record = result["images"][0]
    assert record["asset_url"].startswith("/media/")
    assert (tmp_path / "media" / record["asset_url"].rsplit("/", 1)[-1]).exists()
    assert record["preset_label"] == "电商主图"
    assert record["style_label"] == "极简白底"
    assert record["aspect_ratio"] == "1:1"
    assert record["size_bytes"] and record["size_bytes"] > 0
    assert record["provider"] == "agnes-image"
    assert record["prompt"] == "白色陶瓷咖啡杯，大理石台面"
    assert fake.calls[0]["aspect_ratio"] == "1:1"


def test_composed_prompt_carries_scene_and_style_constraints(tmp_path):
    service, fake = make_service(tmp_path)
    service.generate(prompt="咖啡杯", preset="poster", style="ink")
    sent = fake.calls[0]["prompt"]
    assert sent.startswith("咖啡杯")
    assert PRESETS["poster"]["hint"] in sent
    assert STYLES["ink"]["hint"] in sent


def test_batch_generation_respects_max_batch(tmp_path):
    service, _ = make_service(tmp_path)
    result = service.generate(prompt="口红产品图", count=99)
    assert result["count"] == MAX_BATCH


def test_generate_rejects_too_short_and_too_long_prompts(tmp_path):
    service, _ = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as short:
        service.generate(prompt="  ")
    assert short.value.status_code == 400
    with pytest.raises(ImageStudioError) as long:
        service.generate(prompt="画" * 1300)
    assert long.value.status_code == 400


def test_unknown_preset_error_lists_supported_options(tmp_path):
    """非法值必须显式报错，并在文案里给出可用选项（前端可直接展示）。"""
    service, fake = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机", preset="不存在", style="不存在")
    message = str(excinfo.value)
    assert "未知的投放场景" in message
    assert "product_main" in message and "poster" in message
    assert fake.calls == []


def test_explicit_aspect_ratio_overrides_preset(tmp_path):
    service, fake = make_service(tmp_path)
    result = service.generate(prompt="耳机", preset="product_main", aspect_ratio="16:9")
    assert result["images"][0]["aspect_ratio"] == "16:9"
    assert fake.calls[0]["aspect_ratio"] == "16:9"


def test_provider_failure_surfaces_as_502(tmp_path):
    service, _ = make_service(tmp_path, provider=FakeImageProvider(None, fail=True))
    service.assets = type("A", (), {"save": lambda self, c, s: "/media/x.png", "directory": tmp_path / "media"})()
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机")
    assert excinfo.value.status_code == 502
    assert "供应商服务不可用" in str(excinfo.value)


def test_remote_image_url_is_downloaded_into_media_library(tmp_path, monkeypatch):
    class RemoteProvider:
        ready = True

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            return {"asset_url": "https://platform-outputs.example/images/t2i/task_a/output_b.png",
                    "mime_type": "image/png"}

    service, _ = make_service(tmp_path, provider=RemoteProvider())

    def fake_get(url, **kwargs):
        assert url.startswith("https://platform-outputs.example/")
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n" + b"y" * 128,
                              headers={"content-type": "image/png"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(studio_module.httpx, "get", fake_get)
    record = service.generate(prompt="耳机")["images"][0]
    assert record["asset_url"].startswith("/media/")
    assert record["storage"] == "local"
    assert record["size_bytes"] and record["size_bytes"] == 136
    assert (tmp_path / "media" / record["asset_url"].rsplit("/", 1)[-1]).exists()


def test_download_failure_keeps_remote_url_instead_of_losing_the_image(tmp_path, monkeypatch):
    class RemoteProvider:
        ready = True

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            return {"asset_url": "https://platform-outputs.example/images/t2i/task_a/output_b.png",
                    "mime_type": "image/png"}

    service, _ = make_service(tmp_path, provider=RemoteProvider())

    def failing_get(url, **kwargs):
        raise httpx.ConnectError("网络不可用")

    monkeypatch.setattr(studio_module.httpx, "get", failing_get)
    result = service.generate(prompt="耳机")
    record = result["images"][0]
    assert record["asset_url"].startswith("https://platform-outputs.example/")
    assert record["storage"] == "remote"
    assert record["size_bytes"] is None
    assert "可能过期" in record["localization_warning"]
    assert result["uncertain_submission_pending"] is False


def test_local_save_failure_keeps_supplier_result_without_marking_generation_failed(tmp_path, monkeypatch):
    class RemoteProvider:
        ready = True

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            return {"asset_url": "https://platform-outputs.example/images/output.png", "mime_type": "image/png"}

    service, _ = make_service(tmp_path, provider=RemoteProvider())

    def fake_get(url, **kwargs):
        return httpx.Response(
            200,
            content=b"\\x89PNG\\r\\n\\x1a\\n" + b"x" * 128,
            headers={"content-type": "image/png"},
            request=httpx.Request("GET", url),
        )

    def fail_save(content, suffix):
        raise OSError("disk full")

    monkeypatch.setattr(studio_module.httpx, "get", fake_get)
    monkeypatch.setattr(service.assets, "save", fail_save)
    result = service.generate(prompt="耳机")
    record = result["images"][0]

    assert record["storage"] == "remote"
    assert record["asset_url"].startswith("https://platform-outputs.example/")
    assert "disk full" in record["localization_warning"]
    assert result["uncertain_submission_pending"] is False


def test_missing_local_result_is_not_labeled_as_available(tmp_path):
    class LocalProvider:
        ready = True

        def generate_image(self, *, prompt, aspect_ratio="9:16"):
            return {"asset_url": "/media/missing.png"}

    service, _ = make_service(tmp_path, provider=LocalProvider())
    record = service.generate(prompt="耳机")["images"][0]

    assert record["storage"] == "unavailable"
    assert "本地媒体文件不可用" in record["localization_warning"]
    with pytest.raises(ImageStudioError) as excinfo:
        service.read_local(record["id"])
    assert excinfo.value.status_code == 404


def test_listing_marks_removed_local_media_unavailable(tmp_path):
    service, _ = make_service(tmp_path)
    record = service.generate(prompt="耳机")["images"][0]
    media_path = tmp_path / "media" / record["asset_url"].rsplit("/", 1)[-1]
    media_path.unlink()

    listed = service.list_images()
    unavailable = listed["images"][0]

    assert unavailable["storage"] == "unavailable"
    assert "本地媒体文件不可用" in unavailable["localization_warning"]
    assert service.get_image(record["id"])["storage"] == "unavailable"
    with pytest.raises(ImageStudioError) as excinfo:
        service.read_local(record["id"])
    assert excinfo.value.status_code == 404


# ---------------- 浏览 / 删除 ----------------


def test_newest_images_come_first_and_pagination_works(tmp_path):
    service, _ = make_service(tmp_path)
    for index in range(3):
        service.generate(prompt=f"商品 {index}")
    first = service.list_images(limit=2)
    assert first["total"] == 3
    assert len(first["images"]) == 2
    assert first["images"][0]["prompt"] == "商品 2"
    second = service.list_images(limit=2, offset=2)
    assert second["next_offset"] is None
    assert second["images"][0]["prompt"] == "商品 0"


def test_delete_removes_record_and_media_file(tmp_path):
    service, _ = make_service(tmp_path)
    record = service.generate(prompt="耳机")["images"][0]
    path = tmp_path / "media" / record["asset_url"].rsplit("/", 1)[-1]
    assert path.exists()

    result = service.delete_image(record["id"])
    assert result["removed_media"] is True
    assert not path.exists()
    assert service.list_images()["total"] == 0


def test_delete_keeps_shared_media_file(tmp_path):
    service, _ = make_service(tmp_path)
    provider = FakeImageProvider(service.assets)
    service.provider_override = provider
    first = service.generate(prompt="耳机")["images"][0]
    # 手工造一条指向同一媒体文件的记录，模拟复用
    state = service._load()
    duplicate = dict(state["images"][0], id="dup-id")
    state["images"].insert(0, duplicate)
    service._save(state)

    service.delete_image("dup-id")
    path = tmp_path / "media" / first["asset_url"].rsplit("/", 1)[-1]
    assert path.exists()


def test_delete_unknown_image_reports_404(tmp_path):
    service, _ = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.delete_image("nope")
    assert excinfo.value.status_code == 404


# ---------------- HTTP 端点 ----------------


def test_api_generate_list_and_delete_roundtrip(tmp_path):
    client = make_client(tmp_path)
    presets = client.get("/api/images/presets").json()
    assert presets["provider"]["ready"] is True

    created = client.post(
        "/api/images/generate",
        json={"prompt": "夏季防晒霜主图", "preset": "product_main", "style": "clean", "count": 2},
        headers=ORIGIN,
    )
    assert created.status_code == 201, created.text
    images = created.json()["images"]
    assert len(images) == 2

    listed = client.get("/api/images").json()
    assert listed["total"] == 2
    assert listed["images"][0]["prompt"] == "夏季防晒霜主图"

    deleted = client.delete(f"/api/images/{images[0]['id']}", headers=ORIGIN)
    assert deleted.status_code == 200
    assert client.get("/api/images").json()["total"] == 1


def test_api_generate_rejects_cross_origin(tmp_path):
    client = make_client(tmp_path)
    response = client.post(
        "/api/images/generate",
        json={"prompt": "耳机"},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403


def test_api_generate_rejects_blank_prompt(tmp_path):
    client = make_client(tmp_path)
    response = client.post("/api/images/generate", json={"prompt": ""}, headers=ORIGIN)
    assert response.status_code == 400
    assert "至少" in response.json()["detail"]


def test_api_uncertain_submission_blocks_requests_until_verified(tmp_path):
    settings = make_settings(tmp_path)
    provider = UncertainThenSuccessProvider(settings_assets(settings))
    client = TestClient(
        create_app(settings=settings, image_provider=provider), client=("127.0.0.1", 54321)
    )
    body = {"prompt": "白色耳机产品图"}

    uncertain = client.post("/api/images/generate", json=body, headers=ORIGIN)
    assert uncertain.status_code == 409
    assert provider.calls == 1
    assert client.get("/api/images/presets").json()["uncertain_submission_pending"] is True

    blocked = client.post("/api/images/generate", json=body, headers=ORIGIN)
    assert blocked.status_code == 409
    assert provider.calls == 1

    cross_origin = client.post(
        "/api/images/uncertain/resolve", headers={"Origin": "http://evil.example"}
    )
    assert cross_origin.status_code == 403
    resolved = client.post("/api/images/uncertain/resolve", headers=ORIGIN)
    assert resolved.status_code == 200
    assert resolved.json() == {"resolved": True, "uncertain_submission_pending": False}

    created = client.post("/api/images/generate", json=body, headers=ORIGIN)
    assert created.status_code == 201, created.text
    assert provider.calls == 2


def test_api_confirm_uncertain_requires_boolean_and_explicit_confirmation(tmp_path):
    settings = make_settings(tmp_path)
    provider = UncertainThenSuccessProvider(settings_assets(settings))
    client = TestClient(
        create_app(settings=settings, image_provider=provider), client=("127.0.0.1", 54321)
    )
    body = {"prompt": "白色耳机产品图"}
    assert client.post("/api/images/generate", json=body, headers=ORIGIN).status_code == 409

    invalid = client.post(
        "/api/images/generate", json={**body, "confirm_uncertain": "yes"}, headers=ORIGIN
    )
    assert invalid.status_code == 422
    assert provider.calls == 1

    confirmed = client.post(
        "/api/images/generate", json={**body, "confirm_uncertain": True}, headers=ORIGIN
    )
    assert confirmed.status_code == 201, confirmed.text
    assert provider.calls == 2


def test_api_delete_unknown_image_returns_404(tmp_path):
    client = make_client(tmp_path)
    assert client.delete("/api/images/missing", headers=ORIGIN).status_code == 404


def test_api_persists_across_restart(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/images/generate", json={"prompt": "耳机"}, headers=ORIGIN)
    restarted = make_client(tmp_path)
    assert restarted.get("/api/images").json()["total"] == 1


def test_history_file_is_valid_json(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/images/generate", json={"prompt": "耳机"}, headers=ORIGIN)
    stored = json.loads((tmp_path / "image-studio.json").read_text(encoding="utf-8"))
    assert isinstance(stored["images"], list) and len(stored["images"]) == 1


# ---------------- 提示词规范化 ----------------


def test_prompt_normalization_strips_control_chars_and_collapses_spaces():
    assert normalize_prompt("咖啡杯\x00  放在   台面\n\n柔和光") == "咖啡杯 放在 台面 柔和光"
    assert normalize_prompt("  耳机  ") == "耳机"


def test_punctuation_only_prompt_is_rejected(tmp_path):
    service, _ = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="！！！……")
    assert excinfo.value.status_code == 400


# ---------------- 并发与用量 ----------------


def test_concurrent_generate_returns_409(tmp_path):
    service, _ = make_service(tmp_path)
    assert service._generation_lock.acquire(blocking=False)
    try:
        with pytest.raises(ImageStudioError) as excinfo:
            service.generate(prompt="耳机")
        assert excinfo.value.status_code == 409
        assert "还在生成中" in str(excinfo.value)
    finally:
        service._generation_lock.release()


class FakeUsage:
    def __init__(self, limit: int = 0):
        self.daily_media_limit = limit
        self.events: list[dict] = []

    def begin_media_call(self, **kwargs):
        started = sum(1 for event in self.events if event.get("status") == "started")
        if self.daily_media_limit and started >= self.daily_media_limit:
            raise UsageLimitExceeded(f"已达到本地每日媒体生成上限（{self.daily_media_limit} 次）。")
        event = {"id": f"ev-{started}", "created_at": "2026-01-01T00:00:00+00:00", **kwargs,
                 "status": "started"}
        self.events.append(event)
        return event

    def record(self, **kwargs):
        self.events.append(kwargs)


def test_generation_writes_usage_events(tmp_path):
    service, _ = make_service(tmp_path)
    usage = FakeUsage()
    service.usage = usage
    service.generate(prompt="耳机", count=2)

    started = [e for e in usage.events if e.get("status") == "started"]
    succeeded = [e for e in usage.events if e.get("status") == "succeeded"]
    assert len(started) == 2 and len(succeeded) == 2
    assert all(e["modality"] == "image" for e in usage.events)
    assert all(e["operation"] == "image_studio.generate" for e in usage.events)
    assert all(e["model_id"] == "agnes-image" for e in usage.events)


def test_uncertain_submission_records_usage_and_blocks_unconfirmed_retries(tmp_path):
    service, _ = make_service(tmp_path)
    provider = UncertainThenSuccessProvider(service.assets)
    service.provider_override = provider
    usage = FakeUsage()
    service.usage = usage

    with pytest.raises(ImageStudioError) as uncertain:
        service.generate(prompt="白色耳机产品图")
    assert uncertain.value.status_code == 409
    assert provider.calls == 1
    assert service.describe()["uncertain_submission_pending"] is True
    assert [event["status"] for event in usage.events if event.get("status") == "uncertain"] == ["uncertain"]

    with pytest.raises(ImageStudioError, match="核对供应商任务与账单") as blocked:
        service.generate(prompt="另一个商品图")
    assert blocked.value.status_code == 409
    assert provider.calls == 1

    result = service.generate(prompt="白色耳机产品图", confirm_uncertain=True)
    assert result["count"] == 1
    assert provider.calls == 2
    assert service.describe()["uncertain_submission_pending"] is False
    assert service._load()["uncertain_history"][0]["resolution"] == "explicit_retry"


def test_invalid_confirmed_retry_keeps_uncertainty_gate(tmp_path):
    service, _ = make_service(tmp_path)
    provider = UncertainThenSuccessProvider(service.assets)
    service.provider_override = provider
    with pytest.raises(ImageStudioError):
        service.generate(prompt="白色耳机产品图")

    with pytest.raises(ImageStudioError) as invalid:
        service.generate(prompt="", confirm_uncertain=True)
    assert invalid.value.status_code == 400
    assert provider.calls == 1
    assert service.describe()["uncertain_submission_pending"] is True


def test_verified_uncertainty_can_be_resolved_without_provider_retry(tmp_path):
    service, _ = make_service(tmp_path)
    provider = UncertainThenSuccessProvider(service.assets)
    service.provider_override = provider
    with pytest.raises(ImageStudioError):
        service.generate(prompt="白色耳机产品图")

    result = service.resolve_uncertain_submission()
    assert result == {"resolved": True, "uncertain_submission_pending": False}
    assert provider.calls == 1
    assert service._load()["uncertain_history"][0]["resolution"] == "verified_no_retry"

    assert service.generate(prompt="新的商品图")["count"] == 1
    assert provider.calls == 2


def test_failed_generation_records_failed_usage(tmp_path):
    service, _ = make_service(tmp_path)
    usage = FakeUsage()
    service.usage = usage
    service.provider_override = FakeImageProvider(None, fail=True)
    service.assets = type("A", (), {"save": lambda self, c, s: "/media/x.png", "directory": tmp_path / "media"})()
    with pytest.raises(ImageStudioError):
        service.generate(prompt="耳机")
    failed = [e for e in usage.events if e.get("status") == "failed"]
    assert len(failed) == 1
    assert failed[0]["error_category"] == "provider_error"


def test_daily_media_limit_blocks_further_images(tmp_path):
    service, fake = make_service(tmp_path)
    service.usage = FakeUsage(limit=1)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机", count=2)
    assert excinfo.value.status_code == 429
    assert len(fake.calls) == 1, "超限后不应继续调用供应商"


# ---------------- 尺寸探测 ----------------


def png_header(width: int, height: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR"
            + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00")


def test_probe_reads_png_jpeg_and_webp_dimensions():
    assert probe_image_size(png_header(1472, 2624)) == (1472, 2624)
    jpeg = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 17, 8, 600, 400) + b"\x03" + b"\x00" * 9
    assert probe_image_size(jpeg) == (400, 600)
    webp = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"VP8X" + b"\x00" * 8 + (399).to_bytes(3, "little") + (599).to_bytes(3, "little")
    assert probe_image_size(webp) == (400, 600)
    assert probe_image_size(b"not-an-image") == (None, None)


def test_record_carries_real_pixel_dimensions(tmp_path):
    service, _ = make_service(tmp_path)
    service.provider_override = FakeImageProvider(service.assets, payload=png_header(1472, 2624))
    record = service.generate(prompt="海报", preset="poster")["images"][0]
    assert (record["width"], record["height"]) == (1472, 2624)
    assert record["size_bytes"] == len(png_header(1472, 2624))


# ---------------- 筛选与计数 ----------------


def test_list_filters_by_preset_and_query(tmp_path):
    service, _ = make_service(tmp_path)
    service.generate(prompt="咖啡杯主图", preset="product_main")
    service.generate(prompt="咖啡杯海报", preset="poster")
    service.generate(prompt="运动鞋", preset="social")

    only_poster = service.list_images(preset="poster")
    assert only_poster["total"] == 1
    assert only_poster["total_all"] == 3
    assert only_poster["counts"]["poster"] == 1
    assert only_poster["counts"]["product_main"] == 1
    assert only_poster["counts"]["banner"] == 0

    searched = service.list_images(query="咖啡")
    assert searched["total"] == 2
    assert all("咖啡" in item["prompt"] for item in searched["images"])


def test_api_list_supports_preset_and_search(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/images/generate", json={"prompt": "咖啡杯", "preset": "product_main"}, headers=ORIGIN)
    client.post("/api/images/generate", json={"prompt": "咖啡海报", "preset": "poster"}, headers=ORIGIN)

    filtered = client.get("/api/images?preset=poster").json()
    assert filtered["total"] == 1
    assert filtered["images"][0]["preset"] == "poster"
    assert filtered["counts"]["product_main"] == 1

    searched = client.get("/api/images?q=海报").json()
    assert searched["total"] == 1
    assert client.get("/api/images?preset=banner").json()["total"] == 0


def test_describe_exposes_examples_and_limits(tmp_path):
    service, _ = make_service(tmp_path)
    described = service.describe()
    assert described["examples"] and all(item["prompt"] for item in described["examples"])
    assert described["max_prompt_chars"] == 1200
    assert described["daily_media_limit"] == 0


def test_list_backfills_missing_dimensions_from_local_file(tmp_path):
    service, _ = make_service(tmp_path)
    service.provider_override = FakeImageProvider(service.assets, payload=png_header(640, 960))
    record = service.generate(prompt="海报", preset="poster")["images"][0]
    assert (record["width"], record["height"]) == (640, 960)
    # 模拟早期记录：清掉尺寸并落盘
    state = service._load()
    for item in state["images"]:
        item.pop("width", None)
        item.pop("height", None)
    service._save(state)

    listed = service.list_images(limit=5)
    item = listed["images"][0]
    assert (item["width"], item["height"]) == (record["width"], record["height"])
    # 已回写落盘，二次读取不需要再探测
    assert service._load()["images"][0]["width"] == record["width"]


def test_unknown_preset_is_rejected_not_ignored(tmp_path):
    service, fake = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机", preset="nope")
    assert excinfo.value.status_code == 400
    assert "未知的投放场景" in str(excinfo.value)
    assert fake.calls == [], "非法场景不应触发出图"


def test_unknown_style_is_rejected(tmp_path):
    service, fake = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机", style="cyberpunk")
    assert excinfo.value.status_code == 400
    assert "未知的风格" in str(excinfo.value)
    assert fake.calls == []


def test_unknown_aspect_ratio_is_rejected(tmp_path):
    service, fake = make_service(tmp_path)
    with pytest.raises(ImageStudioError) as excinfo:
        service.generate(prompt="耳机", aspect_ratio="bogus")
    assert excinfo.value.status_code == 400
    assert "不支持的画幅" in str(excinfo.value)
    assert fake.calls == []


def test_blank_aspect_ratio_falls_back_to_preset(tmp_path):
    service, _ = make_service(tmp_path)
    record = service.generate(prompt="耳机", preset="poster", aspect_ratio="  ")["images"][0]
    assert record["aspect_ratio"] == PRESETS["poster"]["aspect_ratio"]


def test_api_rejects_unknown_preset_with_400(tmp_path):
    client = make_client(tmp_path)
    response = client.post(
        "/api/images/generate",
        json={"prompt": "耳机", "preset": "nope"},
        headers=ORIGIN,
    )
    assert response.status_code == 400
    assert "未知的投放场景" in response.json()["detail"]


# ---------------- 缩略图 ----------------


def real_png(width: int, height: int) -> bytes:
    """可被 ffmpeg 解码的最小 PNG，用于验证缩略图生成。"""
    import zlib

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_generate_writes_webp_thumbnail_smaller_than_source(tmp_path):
    service, _ = make_service(tmp_path)
    payload = real_png(960, 640)
    service.provider_override = FakeImageProvider(service.assets, payload=payload)
    record = service.generate(prompt="海报主视觉", preset="poster")["images"][0]

    assert record["thumb_url"].startswith("/media/")
    assert record["thumb_url"].endswith("-thumb.webp")
    thumb_path = service.assets.directory / record["thumb_url"].rsplit("/", 1)[-1]
    assert thumb_path.is_file()
    assert thumb_path.stat().st_size < len(payload)
    assert probe_image_size(thumb_path.read_bytes()) == (480, 320)


def test_delete_removes_thumbnail_file(tmp_path):
    service, _ = make_service(tmp_path)
    service.provider_override = FakeImageProvider(service.assets, payload=real_png(600, 400))
    record = service.generate(prompt="白底鞋", preset="product_main")["images"][0]
    thumb_path = service.assets.directory / record["thumb_url"].rsplit("/", 1)[-1]
    assert thumb_path.is_file()

    service.delete_image(record["id"])
    assert not thumb_path.exists()


def test_list_backfills_missing_thumbnail_for_legacy_records(tmp_path):
    service, _ = make_service(tmp_path)
    service.provider_override = FakeImageProvider(service.assets, payload=real_png(600, 400))
    service.generate(prompt="旧图", preset="poster")

    storage = Path(service.storage_path)
    state = json.loads(storage.read_text(encoding="utf-8"))
    for item in state["images"]:
        item.pop("thumb_url", None)
    storage.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    listed = service.list_images()
    assert listed["images"][0]["thumb_url"].endswith("-thumb.webp")
    saved = json.loads(storage.read_text(encoding="utf-8"))
    assert saved["images"][0]["thumb_url"].endswith("-thumb.webp")


def test_api_serves_thumbnail_file(tmp_path):
    settings = make_settings(tmp_path)
    provider = FakeImageProvider(settings_assets(settings), payload=real_png(600, 400))
    client = TestClient(create_app(settings=settings, image_provider=provider), client=("127.0.0.1", 54321))
    created = client.post("/api/images/generate", json={"prompt": "白底口红", "preset": "poster"}, headers=ORIGIN)
    assert created.status_code == 201
    record = created.json()["images"][0]
    assert record["thumb_url"].endswith("-thumb.webp")
    served = client.get(record["thumb_url"])
    assert served.status_code == 200
