from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.services.backup_scheduler import BackupScheduler
from app.services.diagnostics import DiagnosticsService
from app.services.media_gc import MediaGarbageCollector
from app.services.video_jobs import VideoJobWorker
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_project(store: ProjectStore, project_id: str = "p1", **extra) -> dict:
    now = _now().isoformat()
    project = {
        "id": project_id,
        "title": "commercial ops",
        "mode": "chat",
        "created_at": now,
        "updated_at": now,
        "workflow": {},
    }
    project.update(extra)
    return store.save(project)


def test_schema_version_and_integrity_check(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assert store.schema_version() == 2
    check = store.integrity_check()
    assert check == {"ok": True, "detail": "ok"}


def test_media_references_cover_payload_urls_and_attachment_keys(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    _make_project(
        store,
        workflow={"video": {"shots": [{"asset_url": "/media/keep.mp4"}]}},
    )
    now = _now().isoformat()
    store.save_chat_attachment({
        "id": "a1",
        "project_id": "p1",
        "created_at": now,
        "filename": "att.pdf",
        "storage_key": "att.pdf",
    })
    assert store.list_media_references() == {"keep.mp4", "att.pdf"}


class _FakeWorkflow:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def _mark_video_job_interrupted(self, job: dict, message: str) -> None:
        self.calls.append((job["id"], message))


def _enqueue_and_claim(store: ProjectStore, project: dict, job_id: str) -> None:
    now = _now().isoformat()
    store.enqueue_video_job(project, {
        "id": job_id,
        "project_id": project["id"],
        "shot_id": "S01",
        "status": "queued",
        "created_at": now,
        "updated_at": now,
    })
    assert store.claim_next_video_job()["id"] == job_id


def _age_job(store: ProjectStore, job_id: str, moment: datetime) -> None:
    with sqlite3.connect(store.database_path) as connection:
        payload = json.loads(connection.execute(
            "SELECT payload FROM video_jobs WHERE id = ?", (job_id,)
        ).fetchone()[0])
        payload["updated_at"] = moment.isoformat()
        connection.execute(
            "UPDATE video_jobs SET updated_at = ?, payload = ? WHERE id = ?",
            (moment.isoformat(), json.dumps(payload, ensure_ascii=False), job_id),
        )


def test_reaper_interrupts_only_stale_submissions(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    project = _make_project(store)
    _enqueue_and_claim(store, project, "job-stale")
    stale_at = _now() - timedelta(minutes=30)
    _age_job(store, "job-stale", stale_at)

    workflow = _FakeWorkflow()
    worker = VideoJobWorker(workflow, store, lease_seconds=60)
    reaped = worker.reap_stale_jobs(now=_now())

    assert [job["id"] for job in reaped] == ["job-stale"]
    assert len(workflow.calls) == 1
    assert "60 秒" in workflow.calls[0][1]
    assert worker.heartbeat["last_reap_at"] is not None


def test_reaper_leaves_fresh_submission_alone(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    project = _make_project(store)
    _enqueue_and_claim(store, project, "job-fresh")

    workflow = _FakeWorkflow()
    worker = VideoJobWorker(workflow, store, lease_seconds=900)
    assert worker.reap_stale_jobs(now=_now() + timedelta(seconds=5)) == []
    assert workflow.calls == []


def test_backup_scheduler_creates_prunes_and_reports(tmp_path: Path):
    data = tmp_path / "data"
    (data / "media").mkdir(parents=True)
    (data / "media" / "clip.mp4").write_bytes(b"x" * 64)
    store = ProjectStore(data / "db.sqlite")
    _make_project(store)

    clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    scheduler = BackupScheduler(
        data / "db.sqlite", data / "media", data / "backups",
        interval_hours=24, retention=2, clock=lambda: clock[0],
        disk_usage=lambda _path: type("Disk", (), {"free": 50, "total": 100})(),
    )
    assert scheduler.due()
    first = scheduler.run_once()
    archive = Path(first["backup"]["path"])
    assert archive.is_file() and archive.suffix == ".zip"
    status = scheduler.status()
    assert status["backup_count"] == 1
    assert status["last_error"] is None
    assert not scheduler.due()

    clock[0] += timedelta(hours=25)
    scheduler.run_once()
    clock[0] += timedelta(hours=25)
    third = scheduler.run_once()
    assert third["status"]["backup_count"] == 2
    assert len(third["pruned"]) == 1


def test_backup_scheduler_runs_immediately_with_real_clock(tmp_path: Path):
    data = tmp_path / "data"
    (data / "media").mkdir(parents=True)
    (data / "media" / "clip.mp4").write_bytes(b"x" * 64)
    store = ProjectStore(data / "db.sqlite")
    _make_project(store)

    scheduler = BackupScheduler(
        data / "db.sqlite", data / "media", data / "backups", interval_hours=24
    )
    assert scheduler.due() is True
    result = scheduler.run_once()
    assert Path(result["backup"]["path"]).is_file()
    assert scheduler.due() is False
    assert scheduler.status()["next_run_at"] is not None


def test_backup_scheduler_is_disabled_without_interval(tmp_path: Path):
    scheduler = BackupScheduler(
        tmp_path / "db.sqlite", tmp_path / "media", tmp_path / "backups",
        interval_hours=0,
    )
    assert not scheduler.enabled
    assert not scheduler.due()
    scheduler.start()
    assert not scheduler.is_running
    scheduler.stop()


def test_media_gc_preview_and_delete_only_unreferenced_old_files(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    media = tmp_path / "media"
    media.mkdir()
    keep = media / "keep.png"
    keep.write_bytes(b"k")
    orphan = media / "orphan.png"
    orphan.write_bytes(b"o" * 10)
    fresh = media / "fresh.png"
    fresh.write_bytes(b"f")
    old = time.time() - 48 * 3600
    os.utime(orphan, (old, old))
    _make_project(store, workflow={"video": {"asset_url": "/media/keep.png"}})

    gc = MediaGarbageCollector(store, media)
    preview = gc.preview()
    assert preview["orphan_count"] == 1
    assert preview["orphans"][0]["name"] == "orphan.png"
    assert preview["protected_recent"] == 1

    result = gc.delete(["orphan.png", "keep.png", "../escape.png"])
    assert result["deleted"] == ["orphan.png"]
    assert set(result["skipped"]) == {"keep.png", "../escape.png"}
    assert keep.exists() and fresh.exists() and not orphan.exists()
    assert result["remaining_orphans"] == 0


def test_media_gc_rechecks_references_after_preview_before_unlink(tmp_path: Path, monkeypatch):
    store = ProjectStore(tmp_path / "db.sqlite")
    media = tmp_path / "media"
    media.mkdir()
    candidate = media / "appears-orphaned.png"
    candidate.write_bytes(b"image")
    old = time.time() - 48 * 3600
    os.utime(candidate, (old, old))
    gc = MediaGarbageCollector(store, media)
    stale_preview = gc.preview()
    assert [item["name"] for item in stale_preview["orphans"]] == [candidate.name]

    _make_project(store, workflow={"video": {"asset_url": f"/media/{candidate.name}"}})
    original_scan = gc._scan
    scan_count = 0

    def return_stale_scan_once():
        nonlocal scan_count
        scan_count += 1
        return stale_preview if scan_count == 1 else original_scan()

    monkeypatch.setattr(gc, "_scan", return_stale_scan_once)
    result = gc.delete([candidate.name])

    assert result["deleted"] == []
    assert result["skipped"] == [candidate.name]
    assert candidate.read_bytes() == b"image"


def _diagnostics(tmp_path: Path, *, ffmpeg=None, say=None, backup_interval=24, running=True):
    data = tmp_path / "data"
    (data / "media").mkdir(parents=True)
    store = ProjectStore(data / "db.sqlite")
    _make_project(store)
    scheduler = BackupScheduler(
        data / "db.sqlite", data / "media", data / "backups",
        interval_hours=backup_interval,
    )
    if backup_interval:
        scheduler.run_once(now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    settings = Settings(
        database_path=data / "db.sqlite",
        model_catalog_path=CATALOG_PATH,
        model_catalog=ModelCatalog.load(CATALOG_PATH),
        api_keys={},
        backup_dir=data / "backups",
        backup_interval_hours=backup_interval,
    )

    class _Worker:
        heartbeat = {
            "running": running,
            "cycles": 5,
            "last_cycle_at": _now().isoformat(),
            "last_reap_at": None,
            "lease_seconds": 900,
        }

    service = DiagnosticsService(
        settings=settings,
        store=store,
        worker=_Worker(),
        backup_scheduler=scheduler,
        media_gc=MediaGarbageCollector(store, data / "media"),
        ffmpeg_probe=ffmpeg or (lambda **_: {
            "available": True, "path": "/opt/ffmpeg", "version": "ffmpeg 9", "libass": True,
        }),
        say_probe=say or (lambda **_: {
            "available": True, "path": "/usr/bin/say", "chinese_voices": 3,
        }),
        disk_usage_probe=lambda _path: SimpleNamespace(
            free=200 * 1024**3, total=460 * 1024**3
        ),
    )
    return service


def test_diagnostics_reports_ok_with_healthy_dependencies(tmp_path: Path):
    service = _diagnostics(tmp_path)
    snapshot = service.snapshot()
    assert snapshot["status"] == "ok"
    assert snapshot["checks"]["database"]["schema_version"] == 2
    assert snapshot["checks"]["ffmpeg"]["libass"] is True
    assert snapshot["checks"]["backup"]["interval_hours"] == 24
    assert snapshot["checks"]["backup"]["retention"] >= 1
    storage = snapshot["checks"]["storage"]
    assert storage["media_bytes"] >= 0
    assert storage["backup_count"] == 1
    assert storage["backup_bytes"] > 0
    assert storage["backup_block_ratio"] == 0.02
    assert service.snapshot() is snapshot
    assert service.snapshot(force=True) is not snapshot


def test_diagnostics_degrades_when_ffmpeg_and_backup_are_missing(tmp_path: Path):
    service = _diagnostics(
        tmp_path,
        ffmpeg=lambda **_: {"available": False, "path": None, "version": None, "libass": False},
        backup_interval=0,
    )
    snapshot = service.snapshot()
    assert snapshot["status"] == "degraded"
    assert "ffmpeg" in snapshot["warning_checks"]
    assert "backup" in snapshot["warning_checks"]


def test_diagnostics_fails_when_media_directory_is_missing(tmp_path: Path):
    service = _diagnostics(tmp_path)
    import shutil

    shutil.rmtree(tmp_path / "data" / "media")
    snapshot = service.snapshot(force=True)
    assert snapshot["status"] == "failed"
    assert "storage" in snapshot["failed_checks"]


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=ModelCatalog.load(CATALOG_PATH),
        api_keys={},
    )
    return TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))


def test_diagnostics_backup_and_media_gc_endpoints(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    orphan = media / "orphan.bin"
    orphan.write_bytes(b"o" * 12)
    old = time.time() - 48 * 3600
    os.utime(orphan, (old, old))

    client = _client(tmp_path)
    diagnostics = client.get("/api/system/diagnostics")
    assert diagnostics.status_code == 200
    body = diagnostics.json()
    assert body["checks"]["database"]["schema_version"] == 2
    assert body["checks"]["database"]["ok"] is True

    status = client.get("/api/backup/status")
    assert status.status_code == 200
    assert "backup_count" in status.json()

    run = client.post("/api/backup/run", headers={"origin": "http://testserver"})
    assert run.status_code == 200
    assert run.json()["backup"]["name"].endswith(".zip")

    preview = client.get("/api/media/gc/preview")
    assert preview.status_code == 200
    assert preview.json()["orphan_count"] == 1

    refused = client.post(
        "/api/media/gc", json={"names": []}, headers={"origin": "http://testserver"}
    )
    assert refused.status_code == 409

    deleted = client.post(
        "/api/media/gc", json={"names": ["orphan.bin"]}, headers={"origin": "http://testserver"}
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == ["orphan.bin"]
    assert not orphan.exists()


def test_backup_inspect_and_restore_endpoints(tmp_path: Path):
    client = _client(tmp_path)

    bad = client.get("/api/backup/inspect", params={"name": "../secrets.zip"})
    assert bad.status_code == 422
    missing = client.get(
        "/api/backup/inspect",
        params={"name": "agent-platform-backup-20260101T120000000000Z.zip"},
    )
    assert missing.status_code == 404

    run = client.post("/api/backup/run", headers={"origin": "http://testserver"})
    assert run.status_code == 200
    name = run.json()["backup"]["name"]

    inspect = client.get("/api/backup/inspect", params={"name": name})
    assert inspect.status_code == 200
    summary = inspect.json()
    assert summary["valid"] is True
    assert summary["file_count"] >= 1
    assert summary["size_bytes"] > 0
    assert summary["created_at"]

    wrong = client.post(
        "/api/backup/restore",
        json={"name": name, "confirm": "wrong.zip"},
        headers={"origin": "http://testserver"},
    )
    assert wrong.status_code == 422
    assert "确认框" in wrong.json()["detail"]

    live_database = tmp_path / "test.db"
    assert live_database.is_file()

    restored = client.post(
        "/api/backup/restore",
        json={"name": name, "confirm": name},
        headers={"origin": "http://testserver"},
    )
    assert restored.status_code == 200
    body = restored.json()
    target = Path(body["target"])
    assert target.is_dir()
    assert (target / "agent-platform.db").is_file()
    assert (target / "media").is_dir()
    assert body["file_count"] == summary["file_count"]
    assert body["total_bytes"] == summary["total_bytes"]
    assert body["note"]
    # 运行中的数据没被替换
    assert live_database.is_file()
    assert target != live_database.parent
