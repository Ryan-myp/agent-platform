from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.services.workflow import WorkflowService
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
SAME_ORIGIN = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


def make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_path=tmp_path / "query.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=ModelCatalog.load(CATALOG_PATH),
        api_keys={},
    )
    return TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))


def create_project(
    client: TestClient,
    *,
    business: str = "短剧业务",
    product: str = "产品",
    audience: str = "观众",
    track: str = "drama",
    title: str | None = None,
) -> dict:
    response = client.post(
        "/api/projects",
        json={"track": track, "business": business, "product": product, "audience": audience},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 201
    project = response.json()
    if title:
        renamed = client.put(
            f"/api/projects/{project['id']}/title",
            json={"title": title},
            headers=SAME_ORIGIN,
        )
        assert renamed.status_code == 200
        project = renamed.json()
    return project


def test_query_projects_paginates_with_totals(tmp_path):
    client = make_client(tmp_path)
    for index in range(5):
        create_project(client, business=f"业务 {index}")

    first = client.get("/api/projects/query", params={"page": 1, "page_size": 2}).json()
    assert first["total"] == 5
    assert first["total_pages"] == 3
    assert first["page"] == 1
    assert first["page_size"] == 2
    assert len(first["items"]) == 2

    last = client.get("/api/projects/query", params={"page": 3, "page_size": 2}).json()
    assert last["page"] == 3
    assert len(last["items"]) == 1

    clamped = client.get("/api/projects/query", params={"page": 99, "page_size": 2}).json()
    assert clamped["page"] == 3
    assert len(clamped["items"]) == 1


def test_query_projects_matches_keyword_in_brief(tmp_path):
    client = make_client(tmp_path)
    create_project(client, business="桂花拿铁会员活动", product="咖啡馆", title="桂花会员计划")
    create_project(client, business="健身房年卡推广", product="健身")

    hit = client.get("/api/projects/query", params={"q": "桂花"}).json()
    assert hit["total"] == 1
    assert hit["items"][0]["title"] == "桂花会员计划"
    assert "桂花" in hit["items"][0]["brief"]["business"]

    miss = client.get("/api/projects/query", params={"q": "不存在的关键词"}).json()
    assert miss["total"] == 0
    assert miss["items"] == []
    assert miss["total_pages"] == 1


def test_query_projects_filters_by_track_and_status(tmp_path):
    client = make_client(tmp_path)
    drama = create_project(client, track="drama")
    create_project(client, track="marketing")

    drama_only = client.get("/api/projects/query", params={"track": "drama"}).json()
    assert [item["id"] for item in drama_only["items"]] == [drama["id"]]

    assert client.get("/api/projects/query", params={"status": "active"}).json()["total"] == 2
    assert client.get("/api/projects/query", params={"status": "complete"}).json()["total"] == 0


def test_query_projects_filters_talking_head_track(tmp_path):
    """AI 口播是正式轨道，按 track 筛选必须能把它单独筛出来。"""
    client = make_client(tmp_path)
    talking = create_project(client, track="talking_head", business="AI 科普口播")
    create_project(client, track="drama")
    create_project(client, track="marketing")

    only_talking = client.get("/api/projects/query", params={"track": "talking_head"}).json()
    assert only_talking["total"] == 1
    assert [item["id"] for item in only_talking["items"]] == [talking["id"]]


def test_query_projects_matches_chinese_track_label(tmp_path):
    """用户用中文轨道名搜索（口播 / 短剧 / 营销）也应命中。"""
    client = make_client(tmp_path)
    talking = create_project(client, track="talking_head", business="模型原理讲解")
    create_project(client, track="drama", business="古宅悬疑")
    create_project(client, track="marketing", business="咖啡会员")

    assert [item["id"] for item in client.get("/api/projects/query", params={"q": "口播"}).json()["items"]] == [talking["id"]]
    assert client.get("/api/projects/query", params={"q": "短剧"}).json()["total"] == 1
    assert client.get("/api/projects/query", params={"q": "营销"}).json()["total"] == 1


def test_query_projects_sorts_by_title_when_requested(tmp_path):
    client = make_client(tmp_path)
    create_project(client, title="乙项目")
    create_project(client, title="甲项目")

    ordered = client.get("/api/projects/query", params={"sort": "title"}).json()
    assert [item["title"] for item in ordered["items"]] == sorted(
        [item["title"] for item in ordered["items"]]
    )


def test_project_state_mirrors_frontend_completion_rules():
    ready_shot = {"shot_id": "S01", "video": {"status": "ready", "asset_url": "/media/a.mp4"}}

    assert WorkflowService.project_state({"workflow": {"video": {"shots": [ready_shot]}}}) == {
        "complete": True,
        "stage": "shots-ready",
        "total": 1,
        "ready": 1,
    }
    legacy = WorkflowService.project_state(
        {"workflow": {"video": {"asset_url": "/media/final.mp4"}}}
    )
    assert legacy["complete"] is True
    assert legacy["stage"] == "legacy-video"
    stale = WorkflowService.project_state(
        {"workflow": {"video": {"status": "stale", "shots": [ready_shot]}}}
    )
    assert stale["complete"] is False
    assert stale["stage"] == "video-stale"
    pending = WorkflowService.project_state(
        {"workflow": {"video": {"shots": [{"shot_id": "S01", "video": {}}]}}, "active_stage": "storyboard"}
    )
    assert pending == {"complete": False, "stage": "storyboard", "total": 1, "ready": 0}


def test_delete_project_removes_orphan_media_and_keeps_shared(tmp_path):
    client = make_client(tmp_path)
    assets_dir = client.app.state.assets.directory
    assets_dir.mkdir(parents=True, exist_ok=True)
    shared = assets_dir / "shared.png"
    shared.write_bytes(b"shared")
    only_a = assets_dir / "only-a.png"
    only_a.write_bytes(b"a")

    store = client.app.state.workflow.store
    project_a = create_project(client, business="项目 A")
    project_b = create_project(client, business="项目 B")
    for project, extra in ((project_a, True), (project_b, False)):
        payload = store.get(project["id"])
        shots = [
            {"shot_id": "S01", "video": {"status": "ready", "asset_url": "/media/shared.png"}},
        ]
        if extra:
            shots.append({"shot_id": "S02", "video": {"status": "ready", "asset_url": "/media/only-a.png"}})
        payload["workflow"]["video"]["shots"] = shots
        store.save(payload)

    response = client.delete(f"/api/projects/{project_a['id']}", headers=SAME_ORIGIN)
    assert response.status_code == 200
    assert response.json()["removed_media"] == 1
    assert not only_a.exists()
    assert shared.exists()
    assert client.get(f"/api/projects/{project_a['id']}").status_code == 404
    assert client.get(f"/api/projects/{project_b['id']}").status_code == 200


def test_delete_project_requires_same_origin(tmp_path):
    client = make_client(tmp_path)
    project = create_project(client)
    url = f"/api/projects/{project['id']}"

    assert client.delete(url, headers={"Origin": "https://attacker.example"}).status_code == 403
    assert client.delete(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(url).status_code == 200


def test_delete_project_missing_id_returns_404(tmp_path):
    client = make_client(tmp_path)
    assert client.delete("/api/projects/does-not-exist", headers=SAME_ORIGIN).status_code == 404


def test_batch_delete_removes_multiple_and_reports_ids(tmp_path):
    client = make_client(tmp_path)
    first = create_project(client, business="批量 A")
    second = create_project(client, business="批量 B")
    keep = create_project(client, business="保留 C")

    response = client.post(
        "/api/projects/batch-delete",
        json={"ids": [first["id"], second["id"], "missing-id"]},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200
    payload = response.json()
    assert sorted(payload["deleted"]) == sorted([first["id"], second["id"]])
    assert payload["removed_media"] == 0
    assert client.get(f"/api/projects/{first['id']}").status_code == 404
    assert client.get(f"/api/projects/{keep['id']}").status_code == 200
    assert client.get("/api/projects/query").json()["total"] == 1


def test_batch_delete_requires_same_origin_and_ids(tmp_path):
    client = make_client(tmp_path)
    project = create_project(client)

    assert client.post(
        "/api/projects/batch-delete",
        json={"ids": [project["id"]]},
        headers={"Origin": "https://attacker.example"},
    ).status_code == 403
    assert client.post(
        "/api/projects/batch-delete", json={"ids": []}, headers=SAME_ORIGIN
    ).status_code == 400
    assert client.post(
        "/api/projects/batch-delete", json={}, headers=SAME_ORIGIN
    ).status_code == 400
    assert client.get(f"/api/projects/{project['id']}").status_code == 200


def test_batch_delete_keeps_media_still_referenced(tmp_path):
    client = make_client(tmp_path)
    assets_dir = client.app.state.assets.directory
    assets_dir.mkdir(parents=True, exist_ok=True)
    shared = assets_dir / "batch-shared.png"
    shared.write_bytes(b"shared")
    orphan = assets_dir / "batch-orphan.png"
    orphan.write_bytes(b"orphan")

    store = client.app.state.workflow.store
    first = create_project(client, business="批量媒体 A")
    keep = create_project(client, business="批量媒体 B")
    payload = store.get(first["id"])
    payload["workflow"]["video"]["shots"] = [
        {"shot_id": "S01", "video": {"status": "ready", "asset_url": "/media/batch-shared.png"}},
        {"shot_id": "S02", "video": {"status": "ready", "asset_url": "/media/batch-orphan.png"}},
    ]
    store.save(payload)
    keeper = store.get(keep["id"])
    keeper["workflow"]["video"]["shots"] = [
        {"shot_id": "S01", "video": {"status": "ready", "asset_url": "/media/batch-shared.png"}},
    ]
    store.save(keeper)

    response = client.post(
        "/api/projects/batch-delete", json={"ids": [first["id"]]}, headers=SAME_ORIGIN
    )
    assert response.status_code == 200
    assert response.json()["removed_media"] == 1
    assert not orphan.exists()
    assert shared.exists()


def test_static_assets_are_revalidated(tmp_path):
    client = make_client(tmp_path)
    response = client.get("/static/app.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


def test_projects_summary_view_returns_light_list(tmp_path):
    client = make_client(tmp_path)
    project = create_project(client, title="摘要项目")

    full = client.get("/api/projects").json()
    assert isinstance(full, list)
    assert "workflow" in full[0]

    summary = client.get("/api/projects?view=summary").json()
    assert isinstance(summary, list)
    item = summary[0]
    assert item["id"] == project["id"]
    assert item["title"] == "摘要项目"
    assert "workflow" not in item
    assert set(item) <= {
        "id", "title", "mode", "track", "active_stage", "created_at", "updated_at", "archived",
    }
    assert len(client.get("/api/projects?view=summary").content) < len(client.get("/api/projects").content)


def test_projects_summary_matches_full_view_fields(tmp_path):
    """The SQL-projected summary must be field-for-field identical to the full view."""
    client = make_client(tmp_path)
    create_project(client, title="字段一致性项目")

    full = client.get("/api/projects").json()[0]
    summary = client.get("/api/projects?view=summary").json()[0]

    identity_fields = {
        "id", "title", "mode", "track", "active_stage", "created_at", "updated_at",
    }
    for key in identity_fields:
        assert summary[key] == full.get(key), f"summary field {key} differs"
    assert summary["archived"] is bool(full.get("archived"))
    assert set(summary) == identity_fields | {"archived"}


def test_media_files_are_cached_immutably(tmp_path):
    client = make_client(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "abc123.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)

    response = client.get("/media/abc123.png")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"

    # 静态资源仍需每次校验，避免前端缓存过期
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"


def test_store_uses_wal_journal(tmp_path):
    store = ProjectStore(tmp_path / "wal.db")
    with store._connection() as connection:
        journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    assert journal.lower() == "wal"
    assert busy_timeout == 10000
