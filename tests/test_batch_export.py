"""批量导出服务：多项目打一个 ZIP，失败项写进 manifest。"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.batch_export import BatchExportError, BatchExportService, MAX_BATCH_PROJECTS
from app.services.delivery import DeliveryPackageError
from app.store import ProjectStore


class StubDelivery:
    def __init__(self, *, fail_ids: set[str] | None = None):
        self.fail_ids = fail_ids or set()
        self.calls: list[str] = []

    def create_package(self, project_id: str, output_path: Path):
        self.calls.append(project_id)
        if project_id in self.fail_ids:
            raise DeliveryPackageError("这个项目还没有可交付的成片。", status_code=409)
        output_path.write_bytes(b"PK\x03\x04fake-package")
        return {"final_video": None}


def make_store(tmp_path: Path, ids: list[str]) -> ProjectStore:
    store = ProjectStore(tmp_path / "test.db")
    stamp = datetime.now(timezone.utc).isoformat()
    for index, project_id in enumerate(ids):
        store.save({
            "id": project_id,
            "title": f"项目{index + 1}",
            "created_at": stamp,
            "updated_at": stamp,
            "workflow": {"video": {"final_video": {"asset_url": f"/media/{project_id}.mp4"}}},
        })
    return store


def test_builds_zip_with_manifest(tmp_path: Path) -> None:
    store = make_store(tmp_path, ["p1", "p2"])
    delivery = StubDelivery()
    service = BatchExportService(store, delivery)
    output = tmp_path / "batch.zip"

    manifest = service.build(["p1", "p2"], output)

    assert manifest["packaged_count"] == 2
    assert manifest["failed_count"] == 0
    assert output.is_file()
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        assert any(name.startswith("项目1-") for name in names)
        assert "manifest.json" in names
        payload = json.loads(archive.read("manifest.json"))
    assert payload["packaged"][0]["final_video_url"] == "/media/p1.mp4"
    assert delivery.calls == ["p1", "p2"]


def test_failed_project_does_not_block_others(tmp_path: Path) -> None:
    store = make_store(tmp_path, ["p1", "p2"])
    service = BatchExportService(store, StubDelivery(fail_ids={"p2"}))
    output = tmp_path / "batch.zip"

    manifest = service.build(["p1", "p2"], output)

    assert manifest["packaged_count"] == 1
    assert manifest["failed"] == [{"project_id": "p2", "title": "项目2",
                                   "error": "这个项目还没有可交付的成片。"}]


def test_missing_project_recorded_as_failure(tmp_path: Path) -> None:
    store = make_store(tmp_path, ["p1"])
    service = BatchExportService(store, StubDelivery())
    output = tmp_path / "batch.zip"

    manifest = service.build(["p1", "ghost"], output)

    assert manifest["packaged_count"] == 1
    assert manifest["failed"][0]["project_id"] == "ghost"
    assert "找不到" in manifest["failed"][0]["error"]


def test_all_failures_raise_and_leave_no_zip(tmp_path: Path) -> None:
    store = make_store(tmp_path, ["p1"])
    service = BatchExportService(store, StubDelivery(fail_ids={"p1"}))
    output = tmp_path / "batch.zip"

    with pytest.raises(BatchExportError) as error:
        service.build(["p1"], output)

    assert error.value.status_code == 422
    assert "都无法导出" in str(error.value)
    assert not output.exists()


def test_empty_selection_is_422(tmp_path: Path) -> None:
    service = BatchExportService(make_store(tmp_path, []), StubDelivery())

    with pytest.raises(BatchExportError) as error:
        service.build([], tmp_path / "batch.zip")

    assert error.value.status_code == 422
    assert "请先选择" in str(error.value)


def test_too_many_projects_is_422(tmp_path: Path) -> None:
    ids = [f"p{index}" for index in range(MAX_BATCH_PROJECTS + 1)]
    service = BatchExportService(make_store(tmp_path, ids), StubDelivery())

    with pytest.raises(BatchExportError) as error:
        service.build(ids, tmp_path / "batch.zip")

    assert error.value.status_code == 422
    assert str(MAX_BATCH_PROJECTS) in str(error.value)


def test_duplicate_ids_are_deduplicated(tmp_path: Path) -> None:
    store = make_store(tmp_path, ["p1"])
    delivery = StubDelivery()
    service = BatchExportService(store, delivery)

    manifest = service.build(["p1", "p1", " p1 "], tmp_path / "batch.zip")

    assert manifest["requested_count"] == 1
    assert delivery.calls == ["p1"]
