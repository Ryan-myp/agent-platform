"""联系表：本地 FFmpeg 拼图（POST /api/projects/{id}/contact-sheet 的服务层）。"""

from __future__ import annotations

import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services.contact_sheet import ContactSheetError, ContactSheetService
from app.store import ProjectStore


def real_png(width: int, height: int, color: tuple[int, int, int] = (40, 90, 160)) -> bytes:
    raw = b"".join(b"\x00" + bytes(color) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeRunner:
    def __init__(self, *, fail: bool = False, output_size: tuple[int, int] = (720, 1280)):
        self.commands: list[list[str]] = []
        self.fail = fail
        self.output_size = output_size

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        if self.fail:
            return type("Result", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        Path(command[-1]).write_bytes(real_png(*self.output_size))
        return Result()


def make_store(tmp_path: Path) -> ProjectStore:
    return ProjectStore(tmp_path / "test.db")


def make_project(store: ProjectStore, assets: AssetStore, count: int,
                 missing: int = 0, project_id: str = "p-contact") -> str:
    stamp = datetime.now(timezone.utc).isoformat()
    shots = []
    for index in range(count):
        if index < missing:
            shots.append({"shot_id": f"S{index + 1:02d}", "image": {"status": "pending"}})
            continue
        url = assets.save(real_png(360, 640), ".png")
        shots.append({"shot_id": f"S{index + 1:02d}",
                      "image": {"status": "ready", "asset_url": url}})
    store.save({
        "id": project_id,
        "title": "联系表测试",
        "created_at": stamp,
        "updated_at": stamp,
        "workflow": {"video": {"shots": shots}},
    })
    return project_id


def make_service(tmp_path: Path, runner=None) -> tuple[ContactSheetService, AssetStore, ProjectStore]:
    store = make_store(tmp_path)
    assets = AssetStore(tmp_path / "media")
    service = ContactSheetService(store, assets, ffmpeg_path="/bin/echo", runner=runner or FakeRunner())
    return service, assets, store


def test_build_returns_grid_metadata(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path)
    project_id = make_project(store, assets, 4)

    result = service.build(project_id)

    assert result["tile_count"] == 4
    assert result["columns"] == 2 and result["rows"] == 2
    assert result["asset_url"].startswith("/media/contact-sheet-")
    assert result["width"] == 720 and result["height"] == 1280
    assert (Path(assets.directory) / result["asset_url"].rsplit("/", 1)[-1]).is_file()
    assert result["missing_shot_ids"] == []


def test_filter_graph_uses_contain_scaling_and_stack(tmp_path: Path) -> None:
    runner = FakeRunner()
    service, assets, store = make_service(tmp_path, runner)
    project_id = make_project(store, assets, 4)

    service.build(project_id)

    command = " ".join(runner.commands[0])
    assert "force_original_aspect_ratio=decrease" in command
    assert "pad=360:" in command
    assert "hstack=inputs=2" in command
    assert "vstack=inputs=2" in command
    assert "-frames:v 1" in command


def test_blank_cells_are_filled_with_color_source(tmp_path: Path) -> None:
    runner = FakeRunner()
    service, assets, store = make_service(tmp_path, runner)
    project_id = make_project(store, assets, 3)

    result = service.build(project_id)

    command = runner.commands[0]
    assert "-f" in command and "lavfi" in command
    assert result["columns"] == 2 and result["rows"] == 2
    assert result["tile_count"] == 3


def test_missing_keyframes_are_reported(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path)
    project_id = make_project(store, assets, 4, missing=2)

    result = service.build(project_id)

    assert result["tile_count"] == 2
    assert result["missing_shot_ids"] == ["S01", "S02"]


def test_needs_at_least_two_keyframes(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path)
    project_id = make_project(store, assets, 1)

    with pytest.raises(ContactSheetError) as error:
        service.build(project_id)

    assert error.value.status_code == 422
    assert "至少需要 2 张" in str(error.value)


def test_caps_tiles_and_reports_dropped(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path)
    project_id = make_project(store, assets, 26)

    result = service.build(project_id)

    assert result["tile_count"] == 24
    assert result["dropped"] == 2


def test_unknown_project_is_404(tmp_path: Path) -> None:
    service, _assets, _store = make_service(tmp_path)

    with pytest.raises(ContactSheetError) as error:
        service.build("nope")

    assert error.value.status_code == 404


def test_ffmpeg_failure_is_reported(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path, FakeRunner(fail=True))
    project_id = make_project(store, assets, 2)

    with pytest.raises(ContactSheetError) as error:
        service.build(project_id)

    assert error.value.status_code == 502
    assert "boom" in str(error.value)


def test_remote_assets_are_skipped(tmp_path: Path) -> None:
    service, assets, store = make_service(tmp_path)
    stamp = datetime.now(timezone.utc).isoformat()
    first = assets.save(real_png(360, 640), ".png")
    second = assets.save(real_png(360, 640, (10, 200, 90)), ".png")
    store.save({
        "id": "p-remote",
        "title": "远端图",
        "created_at": stamp,
        "updated_at": stamp,
        "workflow": {"video": {"shots": [
            {"shot_id": "S01", "image": {"status": "ready", "asset_url": first}},
            {"shot_id": "S02", "image": {"status": "ready", "asset_url": "https://example.com/a.png"}},
            {"shot_id": "S03", "image": {"status": "approved", "asset_url": second}},
        ]}},
    })

    result = service.build("p-remote")

    assert result["tile_count"] == 2
    assert result["missing_shot_ids"] == ["S02"]


def test_tiles_are_labelled_with_shot_ids_when_font_exists(tmp_path: Path, monkeypatch) -> None:
    runner = FakeRunner()
    service, assets, store = make_service(tmp_path, runner)
    project_id = make_project(store, assets, 3)
    monkeypatch.setattr(
        ContactSheetService, "_find_label_font", lambda self: "/Library/Fonts/Arial.ttf"
    )

    result = service.build(project_id)

    command = " ".join(runner.commands[0])
    assert "drawtext=fontfile=/Library/Fonts/Arial.ttf" in command
    assert "text='S01'" in command and "text='S02'" in command and "text='S03'" in command
    assert result["labels"] is True
    assert result["label_font"] == "/Library/Fonts/Arial.ttf"


def test_labels_are_disabled_honestly_without_font(tmp_path: Path, monkeypatch) -> None:
    runner = FakeRunner()
    service, assets, store = make_service(tmp_path, runner)
    project_id = make_project(store, assets, 2)
    monkeypatch.setattr(ContactSheetService, "_find_label_font", lambda self: None)

    result = service.build(project_id)

    command = " ".join(runner.commands[0])
    assert "drawtext=" not in command
    assert result["labels"] is False
    assert result["label_font"] is None


def test_drawtext_text_is_sanitized_for_filter_syntax() -> None:
    value = ContactSheetService._drawtext_filter("S01:it's 100%", "/tmp/f.ttf")

    assert "text='S01its 100'" in value
    assert "fontfile=/tmp/f.ttf" in value
