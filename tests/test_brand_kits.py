from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.services.brand_kits import BrandKitError, BrandKitService
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def _client(tmp_path: Path) -> TestClient:
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={"AGNES_API_KEY": "test-key"},
    )
    return TestClient(
        create_app(settings=settings),
        client=("127.0.0.1", 54321),
        headers={"Origin": "http://testserver"},
    )


def _brand_kit_payload() -> dict:
    return {
        "name": "示例 API 网关",
        "website_url": "https://example.com",
        "positioning": "统一接入模型 API",
        "voice_style": "清晰、克制",
        "visual_guidelines": "真实产品页面优先，不编造控制台界面。",
        "facts": [
            {
                "claim": "支持统一 API 接入。",
                "source_url": "https://example.com/docs/integration",
                "confirmed_by_user": True,
            },
            {
                "claim": "未经核验的功能描述。",
                "source_url": "https://example.com/draft",
                "confirmed_by_user": False,
            },
        ],
    }


def test_brand_kit_versions_snapshots_and_archive_restore(tmp_path: Path):
    service = BrandKitService(ProjectStore(tmp_path / "db.sqlite"))
    kit = service.create_brand_kit(_brand_kit_payload())
    assert kit["version"] == 1

    original_snapshot = service.snapshot(kit)
    updated = service.update_brand_kit(kit["id"], {"voice_style": "明快、克制"})
    assert updated["version"] == 2
    assert updated["revisions"][0]["version"] == 1
    assert original_snapshot["voice_style"] == "清晰、克制"
    assert service.snapshot(updated)["voice_style"] == "明快、克制"

    archived = service.update_brand_kit(kit["id"], {"archived": True})
    assert archived["archived"] is True
    try:
        service.update_brand_kit(kit["id"], {"voice_style": "不允许改动"})
    except BrandKitError as error:
        assert error.status_code == 409
    else:
        raise AssertionError("archived brand kits must not be editable")
    restored = service.update_brand_kit(kit["id"], {"archived": False})
    assert restored["archived"] is False


def test_brand_kit_rejects_unverified_sources_and_unsafe_urls(tmp_path: Path):
    service = BrandKitService(ProjectStore(tmp_path / "db.sqlite"))
    payload = _brand_kit_payload()
    payload["facts"][0]["source_url"] = "javascript:alert(1)"
    try:
        service.create_brand_kit(payload)
    except BrandKitError as error:
        assert error.status_code == 422
        assert "HTTPS" in str(error)
    else:
        raise AssertionError("non-HTTPS product fact sources must be rejected")

    payload = _brand_kit_payload()
    payload["website_url"] = "https://user:secret@example.com"
    try:
        service.create_brand_kit(payload)
    except BrandKitError as error:
        assert error.status_code == 422
    else:
        raise AssertionError("credential-bearing URLs must be rejected")


def test_brand_kit_logo_is_retained_by_media_gc_references(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    service = BrandKitService(store)
    kit = service.create_brand_kit(_brand_kit_payload())
    service.set_logo(kit["id"], {"asset_url": "/media/brand-logo.png", "filename": "logo.png"})
    assert "brand-logo.png" in store.list_media_references()
    service.set_logo(kit["id"], {"asset_url": "/media/brand-logo-v2.png", "filename": "logo-v2.png"})
    assert {"brand-logo.png", "brand-logo-v2.png"}.issubset(store.list_media_references())


def test_brand_kit_api_project_snapshot_is_explicit_and_stable(tmp_path: Path):
    client = _client(tmp_path)
    created_kit = client.post("/api/brand-kits", json=_brand_kit_payload())
    assert created_kit.status_code == 201
    kit = created_kit.json()

    created_project = client.post("/api/projects", json={
        "track": "marketing",
        "brand_kit_id": kit["id"],
        "business": "模型 API 中转服务",
        "product": "示例 API 网关",
        "audience": "应用开发者",
        "platform": "短视频",
        "style": "真实、清晰",
        "duration_seconds": 30,
        "model": "agnes-text",
    })
    assert created_project.status_code == 201, created_project.text
    project = created_project.json()
    assert project["brand_kit_snapshot"]["version"] == 1
    assert project["brand_kit_snapshot"]["name"] == "示例 API 网关"

    updated_kit = client.put(
        f"/api/brand-kits/{kit['id']}",
        json={"voice_style": "更明快，但不夸张", "expected_updated_at": kit["updated_at"]},
    )
    assert updated_kit.status_code == 200
    assert updated_kit.json()["version"] == 2
    stale_kit_update = client.put(
        f"/api/brand-kits/{kit['id']}",
        json={"voice_style": "陈旧标签页不应覆盖新版本", "expected_updated_at": kit["updated_at"]},
    )
    assert stale_kit_update.status_code == 409

    unchanged_project = client.get(f"/api/projects/{project['id']}").json()
    assert unchanged_project["brand_kit_snapshot"]["version"] == 1
    assert unchanged_project["brand_kit_snapshot"]["voice_style"] == "清晰、克制"

    applied = client.put(
        f"/api/projects/{project['id']}/brand-kit",
        json={"brand_kit_id": kit["id"], "expected_updated_at": project["updated_at"]},
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["brand_kit_snapshot"]["version"] == 2

    stale = client.put(
        f"/api/projects/{project['id']}/brand-kit",
        json={"brand_kit_id": None, "expected_updated_at": project["updated_at"]},
    )
    assert stale.status_code == 409


def test_generation_prompt_only_receives_user_confirmed_brand_facts(tmp_path: Path, monkeypatch):
    captured: dict[str, str] = {}

    class FakeTextProvider:
        def generate(self, *, system: str, user: str):
            captured["system"] = system
            captured["user"] = user
            return "测试脚本草稿"

    monkeypatch.setattr("app.services.workflow.create_text_provider", lambda profile, api_key: FakeTextProvider())
    client = _client(tmp_path)
    kit = client.post("/api/brand-kits", json=_brand_kit_payload()).json()
    project = client.post("/api/projects", json={
        "track": "marketing",
        "brand_kit_id": kit["id"],
        "business": "模型 API 中转服务",
        "product": "示例 API 网关",
        "audience": "应用开发者",
        "platform": "短视频",
        "style": "真实、清晰",
        "duration_seconds": 30,
        "model": "agnes-text",
    }).json()

    generated = client.post(f"/api/projects/{project['id']}/generate/script", json={"model": "agnes-text"})
    assert generated.status_code == 200, generated.text
    assert "支持统一 API 接入。" in captured["user"]
    assert "https://example.com/docs/integration" in captured["user"]
    assert "未经核验的功能描述。" not in captured["user"]
    assert "只有明确标记为用户已核验" in captured["system"]


def test_logo_upload_accepts_supported_raster_files_and_rejects_svg(tmp_path: Path):
    client = _client(tmp_path)
    kit = client.post("/api/brand-kits", json=_brand_kit_payload()).json()

    rejected = client.post(
        f"/api/brand-kits/{kit['id']}/logo",
        data={"expected_updated_at": kit["updated_at"]},
        files={"file": ("logo.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert rejected.status_code == 415

    accepted = client.post(
        f"/api/brand-kits/{kit['id']}/logo",
        data={"expected_updated_at": kit["updated_at"]},
        files={"file": ("../brand-logo.png", b"\x89PNG\r\n\x1a\nsmall-test-image", "image/png")},
    )
    assert accepted.status_code == 200, accepted.text
    saved = accepted.json()["logo_asset"]
    assert saved["mime_type"] == "image/png"
    assert saved["filename"] == "brand-logo.png"
    assert saved["asset_url"].startswith("/media/")
    assert len(saved["sha256"]) == 64


def test_project_brand_kit_api_does_not_accept_drama_projects(tmp_path: Path):
    client = _client(tmp_path)
    kit = client.post("/api/brand-kits", json=_brand_kit_payload()).json()
    project = client.post("/api/projects", json={
        "track": "drama",
        "business": "故事背景",
        "product": "作品名称",
        "audience": "成年观众",
        "platform": "竖屏短剧",
        "style": "真人短剧",
        "duration_seconds": 60,
        "model": "agnes-text",
    }).json()
    response = client.put(f"/api/projects/{project['id']}/brand-kit", json={
        "brand_kit_id": kit["id"],
        "expected_updated_at": project["updated_at"],
    })
    assert response.status_code == 422
