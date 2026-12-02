"""图片创作 → 镜头关键帧直通链路（POST .../image/from-studio）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import AssetStore
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
ORIGIN = {"Origin": "http://testserver"}


def png_header(width: int = 600, height: int = 400) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR"
            + width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00")


class FakeImageProvider:
    def __init__(self, assets: AssetStore):
        self.assets = assets

    @property
    def ready(self) -> bool:
        return True

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict:
        return {"asset_url": self.assets.save(png_header(), ".png"), "mime_type": "image/png"}


def make_settings(tmp_path: Path) -> Settings:
    catalog = ModelCatalog.load(CATALOG_PATH)
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )


def make_project(store: ProjectStore) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return store.save({
        "id": "studio-import-project",
        "title": "导入测试",
        "mode": "workflow",
        "track": "drama",
        "active_stage": "video",
        "created_at": now,
        "updated_at": now,
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    {"shot_id": "S01", "duration_seconds": 4, "purpose": "开场"},
                    {"shot_id": "S02", "duration_seconds": 4, "purpose": "收束"},
                ]}, ensure_ascii=False),
            },
            "video": {"shots": [
                {"shot_id": "S01", "duration_seconds": 4},
                {"shot_id": "S02", "duration_seconds": 4},
            ]},
        },
    })


def make_client(tmp_path: Path) -> tuple[Settings, TestClient]:
    settings = make_settings(tmp_path)
    assets = AssetStore(tmp_path / "media")
    client = TestClient(
        create_app(settings=settings, image_provider=FakeImageProvider(assets)),
        client=("127.0.0.1", 54321),
    )
    return settings, client


def create_studio_image(client: TestClient) -> dict:
    created = client.post(
        "/api/images/generate",
        json={"prompt": "古装少年特写", "preset": "poster"},
        headers=ORIGIN,
    )
    assert created.status_code == 201, created.text
    return created.json()["images"][0]


def import_url(project_id: str, shot_id: str) -> str:
    return f"/api/projects/{project_id}/shots/{shot_id}/image/from-studio"


def test_studio_image_becomes_shot_keyframe_waiting_for_review(tmp_path):
    settings, client = make_client(tmp_path)
    store = ProjectStore(settings.database_path)
    project = make_project(store)
    image = create_studio_image(client)

    response = client.post(
        import_url(project["id"], "S02"),
        json={"image_id": image["id"], "expected_updated_at": project["updated_at"]},
        headers=ORIGIN,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    shot = next(item for item in payload["workflow"]["video"]["shots"] if item["shot_id"] == "S02")
    assert shot["image"]["status"] == "review"
    assert shot["image"]["source"] == "studio"
    assert shot["image"]["asset_url"].startswith("/media/")
    # 复制进项目媒体：删掉作品集里的原图也不会影响这个关键帧
    assert shot["image"]["asset_url"] != image["asset_url"]
    assert shot["image"]["sha256"]
    assert "等待人工检查" in shot["image"]["stale_reason"]


def test_import_from_studio_requires_same_origin(tmp_path):
    settings, client = make_client(tmp_path)
    project = make_project(ProjectStore(settings.database_path))
    image = create_studio_image(client)

    response = client.post(
        import_url(project["id"], "S01"),
        json={"image_id": image["id"], "expected_updated_at": project["updated_at"]},
    )

    assert response.status_code == 403


def test_import_from_studio_reports_unknown_image(tmp_path):
    settings, client = make_client(tmp_path)
    project = make_project(ProjectStore(settings.database_path))

    response = client.post(
        import_url(project["id"], "S01"),
        json={"image_id": "deadbeefdeadbeef", "expected_updated_at": project["updated_at"]},
        headers=ORIGIN,
    )

    assert response.status_code == 404
    assert "找不到这张图片" in response.json()["detail"]


def test_import_from_studio_rejects_remote_only_image(tmp_path):
    settings, client = make_client(tmp_path)
    project = make_project(ProjectStore(settings.database_path))
    storage = settings.database_path.parent / "image-studio.json"
    storage.write_text(json.dumps({"images": [{
        "id": "remote-image-01",
        "asset_url": "https://example.com/tmp.png",
        "storage": "remote",
        "prompt": "远端图",
        "preset": "poster",
        "style": "photoreal",
        "aspect_ratio": "9:16",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }]}, ensure_ascii=False), encoding="utf-8")

    response = client.post(
        import_url(project["id"], "S01"),
        json={"image_id": "remote-image-01", "expected_updated_at": project["updated_at"]},
        headers=ORIGIN,
    )

    assert response.status_code == 409
    assert "远端临时链接" in response.json()["detail"]


def test_import_from_studio_rejects_stale_project_timestamp(tmp_path):
    settings, client = make_client(tmp_path)
    project = make_project(ProjectStore(settings.database_path))
    image = create_studio_image(client)

    response = client.post(
        import_url(project["id"], "S01"),
        json={"image_id": image["id"], "expected_updated_at": "2020-01-01T00:00:00+00:00"},
        headers=ORIGIN,
    )

    assert response.status_code == 409
    assert "已被其他操作更新" in response.json()["detail"]


def test_import_from_studio_defaults_to_current_project_version(tmp_path):
    settings, client = make_client(tmp_path)
    project = make_project(ProjectStore(settings.database_path))
    image = create_studio_image(client)

    response = client.post(
        import_url(project["id"], "S01"),
        json={"image_id": image["id"]},
        headers=ORIGIN,
    )

    assert response.status_code == 200, response.text
