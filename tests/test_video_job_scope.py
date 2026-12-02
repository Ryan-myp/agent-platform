"""任务中心：GET /api/video-jobs 的范围切换与取消资格标记。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
DB_NAME = "job-scope.db"


def make_client(tmp_path: Path) -> tuple[TestClient, ProjectStore]:
    settings = Settings(
        database_path=tmp_path / DB_NAME,
        model_catalog_path=CATALOG_PATH,
        model_catalog=ModelCatalog.load(CATALOG_PATH),
        api_keys={},
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    return client, ProjectStore(tmp_path / DB_NAME)


def make_project(client: TestClient) -> str:
    payload = {
        "track": "drama",
        "business": "妹妹调查姐姐的失踪。",
        "product": "任务范围测试",
        "audience": "悬疑短剧观众",
        "platform": "竖屏短剧",
        "style": "克制写实",
        "duration_seconds": 60,
    }
    response = client.post("/api/projects", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def make_job(project_id: str, shot_id: str, status: str) -> dict:
    stamp = datetime.now(timezone.utc).isoformat()
    return {
        "id": f"job-{shot_id}",
        "project_id": project_id,
        "shot_id": shot_id,
        "status": status,
        "created_at": stamp,
        "updated_at": stamp,
        "next_poll_at": None,
        "provider_task_id": None,
        "error": None,
    }


def seed_jobs(store: ProjectStore, project_id: str) -> None:
    project = store.get(project_id)
    assert project is not None
    for shot_id, status in (("S01", "queued"), ("S02", "succeeded"), ("S03", "failed")):
        store.enqueue_video_job(project, make_job(project_id, shot_id, status))


def test_active_scope_hides_finished_jobs(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    project_id = make_project(client)
    seed_jobs(store, project_id)

    payload = client.get("/api/video-jobs").json()

    assert payload["scope"] == "active"
    assert {job["shot_id"] for job in payload["jobs"]} == {"S01", "S03"}
    assert payload["counts"] == {"queued": 1, "failed": 1}
    assert payload["active_count"] == 1


def test_all_scope_includes_succeeded(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    project_id = make_project(client)
    seed_jobs(store, project_id)

    payload = client.get("/api/video-jobs", params={"scope": "all"}).json()

    assert payload["scope"] == "all"
    assert {job["shot_id"] for job in payload["jobs"]} == {"S01", "S02", "S03"}
    assert payload["counts"] == {"queued": 1, "succeeded": 1, "failed": 1}
    # active_count 只统计仍需关注的进行中状态
    assert payload["active_count"] == 1


def test_cancelable_only_for_queued_jobs(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    project_id = make_project(client)
    seed_jobs(store, project_id)

    flags = {
        job["shot_id"]: job["cancelable"]
        for job in client.get("/api/video-jobs", params={"scope": "all"}).json()["jobs"]
    }

    assert flags == {"S01": True, "S02": False, "S03": False}


def test_unknown_scope_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.get("/api/video-jobs", params={"scope": "everything"})

    assert response.status_code == 400
    assert "scope" in response.json()["detail"]


def test_jobs_expose_project_mode_for_correct_entry(tmp_path: Path) -> None:
    """前端要按 project_mode 决定点「打开」是进制作详情还是对话页。"""
    client, store = make_client(tmp_path)
    project_id = make_project(client)
    seed_jobs(store, project_id)

    modes = {
        job["shot_id"]: job["project_mode"]
        for job in client.get("/api/video-jobs", params={"scope": "all"}).json()["jobs"]
    }

    assert set(modes.values()) == {"workflow"}
