"""客观质检：纯函数口径 + 真实 ffmpeg 采样（无 ffmpeg 时跳过）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services import media_checks
from app.services.workflow import WorkflowService

FFMPEG = media_checks.find_ffmpeg()
requires_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="本机没有 ffmpeg，跳过像素级质检")


def solid_frame(value: int) -> bytes:
    return bytes([value]) * (media_checks.SAMPLE * media_checks.SAMPLE * 3)


def make_png(path: Path, *, color: str) -> Path:
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=128x128", "-frames:v", "1", str(path)],
        check=True,
        capture_output=True,
    )
    return path


def make_clip(path: Path, *, source: str, duration: float | None = None) -> Path:
    lavfi = source if "=" in source else f"color=c={source}:s=128x128"
    seconds = duration or 1
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", lavfi,
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-t", str(seconds), str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def test_luminance_std_flat_and_varied() -> None:
    assert media_checks.luminance_std(solid_frame(128)) == 0.0
    half = bytes([0]) * (128 * 64 * 3) + bytes([255]) * (128 * 64 * 3)
    assert media_checks.luminance_std(half) > 100


def test_mean_abs_diff_bounds() -> None:
    assert media_checks.mean_abs_diff(b"\x00" * 12, b"\x00" * 12) == 0
    assert media_checks.mean_abs_diff(b"\x00" * 12, b"\xff" * 12) == 255
    assert media_checks.mean_abs_diff(b"\x00" * 12, b"\xff" * 6) == 255  # 长度不一致视为无法比较


def test_missing_files_never_raise(tmp_path: Path) -> None:
    missing = tmp_path / "nope.mp4"
    assert media_checks.image_warnings(missing) == []
    assert media_checks.clip_warnings(missing) == []


@requires_ffmpeg
def test_solid_image_is_flagged(tmp_path: Path) -> None:
    blue = make_png(tmp_path / "blue.png", color="blue")
    assert media_checks.image_warnings(blue)


@requires_ffmpeg
def test_realistic_image_passes(tmp_path: Path) -> None:
    picture = make_png(tmp_path / "testsrc.png", color="0x334455")
    # 纯色图必然被标记；用 testsrc 生成带纹理的帧验证不误报
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=128x128", "-frames:v", "1", str(picture)],
        check=True,
        capture_output=True,
    )
    assert media_checks.image_warnings(picture) == []


@requires_ffmpeg
def test_black_clip_is_flagged(tmp_path: Path) -> None:
    clip = make_clip(tmp_path / "black.mp4", source="black", duration=2)
    warnings = media_checks.clip_warnings(clip)
    assert any("全黑" in item for item in warnings), warnings


@requires_ffmpeg
def test_duration_mismatch_is_flagged(tmp_path: Path) -> None:
    clip = make_clip(tmp_path / "short.mp4", source="testsrc=size=128x128", duration=0.4)
    warnings = media_checks.clip_warnings(clip, expected_seconds=5)
    assert any("明显短于" in item for item in warnings), warnings


@requires_ffmpeg
def test_longer_than_requested_is_not_flagged(tmp_path: Path) -> None:
    """供应商最短生成秒数（Grok 5 秒）会把 2 秒镜头做成 5 秒，这不算缺陷。"""
    clip = make_clip(tmp_path / "long.mp4", source="testsrc=size=128x128", duration=2)
    warnings = media_checks.clip_warnings(clip, expected_seconds=0.5)
    assert warnings == [], warnings


@requires_ffmpeg
def test_first_frame_keyframe_mismatch_is_flagged(tmp_path: Path) -> None:
    clip = make_clip(tmp_path / "red.mp4", source="red", duration=1)
    keyframe = make_png(tmp_path / "blue.png", color="blue")
    warnings = media_checks.clip_warnings(clip, keyframe_path=keyframe)
    assert any("首帧" in item for item in warnings), warnings


@requires_ffmpeg
def test_healthy_clip_passes(tmp_path: Path) -> None:
    clip = make_clip(tmp_path / "ok.mp4", source="testsrc=size=128x128", duration=1)
    keyframe = tmp_path / "first.png"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-i", str(clip), "-frames:v", "1", str(keyframe)],
        check=True,
        capture_output=True,
    )
    warnings = media_checks.clip_warnings(clip, expected_seconds=1, keyframe_path=keyframe)
    assert warnings == [], warnings


@requires_ffmpeg
def test_video_review_sheet_samples_multiple_times(tmp_path: Path) -> None:
    clip = make_clip(tmp_path / "review.mp4", source="testsrc=size=128x128", duration=3)
    sheet = media_checks.video_review_sheet(clip, duration_seconds=3)
    assert sheet is not None
    assert sheet.startswith(b"\x89PNG\r\n\x1a\n")


@requires_ffmpeg
def test_workflow_saves_video_review_sheet_as_local_asset(tmp_path: Path) -> None:
    assets = AssetStore(tmp_path / "media")
    clip = make_clip(tmp_path / "review.mp4", source="testsrc=size=128x128", duration=2)
    asset_url = assets.save(clip.read_bytes(), ".mp4")
    workflow = object.__new__(WorkflowService)
    workflow.assets = assets
    sheet_url = workflow._video_review_sheet(asset_url, {"duration_seconds": 2})
    assert sheet_url and sheet_url.startswith("/media/")
    assert (assets.directory / sheet_url.removeprefix("/media/")).is_file()
    assert workflow._video_review_sheet("/media/../../outside.mp4", {"duration_seconds": 2}) is None


@requires_ffmpeg
def test_workflow_helper_attaches_warnings(tmp_path: Path) -> None:
    assets = AssetStore(tmp_path / "media")
    clip = make_clip(tmp_path / "black.mp4", source="black", duration=2)
    asset_url = assets.save(clip.read_bytes(), ".mp4")
    workflow = object.__new__(WorkflowService)
    workflow.assets = assets
    shot = {"duration_seconds": 2, "image": {"status": "pending"}}
    warnings = workflow._quality_warnings(asset_url, shot)
    assert any("全黑" in item for item in warnings), warnings
    # 远端地址一律不检查，避免为质检去下载
    assert workflow._quality_warnings("https://media.example/x.mp4", shot) == []
