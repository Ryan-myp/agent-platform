"""生成结果的客观质检：只产出告警字符串，绝不阻塞出片。

判断口径刻意保守——宁可漏报也不误报，因为误报会让用户忽略告警：
- 画面近纯色：64×64 采样的亮度标准差低于 2.0（真实画面通常 >20）。
- 黑帧：blackdetect 命中时长占比超过 50%。
- 时长偏差：与计划时长相差超过 50% 且绝对值超过 1 秒。
- 首帧偏离关键帧：64×64 平均绝对差超过 40/255。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

SAMPLE = 64
SOLID_STD_THRESHOLD = 2.0
FRAME_DIFF_THRESHOLD = 40.0
BLACK_RATIO_THRESHOLD = 0.5
DURATION_DEVIATION = 0.5
DURATION_FLOOR_SECONDS = 1.0
REVIEW_SAMPLE_PERCENTAGES = (10, 50, 90)
FFMPEG_CANDIDATES = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")


def find_ffmpeg() -> str | None:
    override = os.environ.get("MEDIA_CHECKS_FFMPEG")
    if override and Path(override).is_file():
        return override
    for candidate in FFMPEG_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return shutil.which("ffmpeg")


def _run(binary: str, args: list[str], timeout: int = 60) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [binary, "-hide_banner", *args],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def sample_frame(path: str | Path, *, ffmpeg: str | None = None) -> bytes | None:
    """把首帧缩到 64×64 RGB24；任何失败都返回 None（质检不是必需品）。"""
    binary = ffmpeg or find_ffmpeg()
    if not binary:
        return None
    completed = _run(
        binary,
        [
            "-v", "error",
            "-i", str(path),
            "-vf", f"scale={SAMPLE}:{SAMPLE}",
            "-frames:v", "1",
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-",
        ],
    )
    if completed is None or completed.returncode != 0:
        return None
    data = completed.stdout
    expected = SAMPLE * SAMPLE * 3
    if len(data) < expected:
        return None
    return data[:expected]


def luminance_std(frame: bytes) -> float:
    """帧内亮度标准差；纯色帧为 0，真实画面通常 20 以上。"""
    count = len(frame) // 3
    if not count:
        return 0.0
    values = []
    for index in range(0, count * 3, 3):
        r, g, b = frame[index], frame[index + 1], frame[index + 2]
        values.append(0.299 * r + 0.587 * g + 0.114 * b)
    mean = sum(values) / count
    return (sum((value - mean) ** 2 for value in values) / count) ** 0.5


def mean_abs_diff(left: bytes, right: bytes) -> float:
    """两帧逐像素平均绝对差（0–255）；长度不一致返回 255。"""
    if not left or not right or len(left) != len(right):
        return 255.0
    return sum(abs(a - b) for a, b in zip(left, right)) / len(left)


def _duration_seconds(stderr: str) -> float | None:
    for line in stderr.splitlines():
        marker = "Duration:"
        if marker not in line:
            continue
        stamp = line.split(marker, 1)[1].split(",", 1)[0].strip()
        try:
            hours, minutes, seconds = stamp.split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        except ValueError:
            continue
    return None


def black_ratio(path: str | Path, *, ffmpeg: str | None = None) -> float | None:
    """blackdetect 命中的黑帧时长占总时长的比例。"""
    binary = ffmpeg or find_ffmpeg()
    if not binary:
        return None
    completed = _run(
        binary,
        ["-v", "info", "-i", str(path), "-vf", "blackdetect=d=0.2:pic_th=0.98", "-an", "-f", "null", "-"],
    )
    if completed is None or completed.returncode != 0:
        return None
    stderr = completed.stderr.decode("utf-8", "replace")
    total = _duration_seconds(stderr)
    if not total:
        return None
    black = 0.0
    for line in stderr.splitlines():
        marker = "black_duration:"
        if marker in line:
            try:
                black += float(line.split(marker, 1)[1].split()[0])
            except (ValueError, IndexError):
                continue
    if black <= 0:
        return 0.0
    return min(black / total, 1.0)


def video_review_sheet(
    path: str | Path,
    *,
    duration_seconds: float | None,
    ffmpeg: str | None = None,
) -> bytes | None:
    """Create a local 10% / 50% / 90% frame strip for human motion review.

    This is a review aid, not an anatomy or continuity verdict. Any ffmpeg failure is
    non-fatal so it cannot prevent a generated clip from being delivered.
    """
    target = Path(path)
    binary = ffmpeg or find_ffmpeg()
    if not target.is_file() or not binary or not duration_seconds or duration_seconds <= 0:
        return None
    sample_times = [
        max(0.0, float(duration_seconds) * percentage / 100)
        for percentage in REVIEW_SAMPLE_PERCENTAGES
    ]
    command = [binary, "-y", "-v", "error"]
    for timestamp in sample_times:
        command.extend(("-ss", f"{timestamp:.3f}", "-i", str(target)))
    filters = [
        f"[{index}:v]scale=320:240:force_original_aspect_ratio=decrease,"
        "pad=320:240:(ow-iw)/2:(oh-ih)/2:color=0x101418,setsar=1,format=rgb24"
        f"[frame{index}]"
        for index in range(len(sample_times))
    ]
    filters.append("[frame0][frame1][frame2]hstack=inputs=3[out]")
    command.extend((
        "-filter_complex", ";".join(filters),
        "-map", "[out]", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
    ))
    completed = _run(binary, command[1:], timeout=90)
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout if completed.stdout.startswith(b"\x89PNG\r\n\x1a\n") else None


def image_warnings(path: str | Path, *, ffmpeg: str | None = None) -> list[str]:
    """单图质检：近纯色 / 解码失败留空。"""
    target = Path(path)
    if not target.is_file():
        return []
    frame = sample_frame(target, ffmpeg=ffmpeg)
    if frame is None:
        return []
    if luminance_std(frame) < SOLID_STD_THRESHOLD:
        return ["这张图几乎只有一种颜色，可能是生成失败的空图。"]
    return []


def clip_warnings(
    path: str | Path,
    *,
    expected_seconds: float | None = None,
    keyframe_path: str | Path | None = None,
    ffmpeg: str | None = None,
) -> list[str]:
    """单片段质检：黑帧 / 近纯色 / 时长偏差 / 首帧偏离关键帧。"""
    target = Path(path)
    if not target.is_file():
        return []
    binary = ffmpeg or find_ffmpeg()
    frame = sample_frame(target, ffmpeg=binary)
    if frame is None:
        return []
    warnings: list[str] = []
    if luminance_std(frame) < SOLID_STD_THRESHOLD:
        warnings.append("片段从第一帧看几乎没有画面细节，可能是生成失败的空镜。")
    ratio = black_ratio(target, ffmpeg=binary)
    if ratio is not None and ratio > BLACK_RATIO_THRESHOLD:
        warnings.append(f"片段有 {ratio:.0%} 的时长是全黑画面，可能是黑帧。")
    if expected_seconds and expected_seconds > 0:
        completed = _run(binary, ["-v", "info", "-i", str(target), "-an", "-f", "null", "-"]) if binary else None
        if completed is not None:
            duration = _duration_seconds(completed.stderr.decode("utf-8", "replace"))
            if duration:
                expected = float(expected_seconds)
                # 只报「明显偏短」：供应商常有最短生成秒数（Grok 5 秒），
                # 长于请求是设计内的下限行为，不当缺陷报告。
                threshold = max(DURATION_FLOOR_SECONDS, expected * DURATION_DEVIATION)
                if duration < expected - threshold:
                    warnings.append(
                        f"片段只有 {duration:.1f} 秒，明显短于请求的 {expected:.1f} 秒，可能被截断。"
                    )
    if keyframe_path is not None:
        keyframe = Path(keyframe_path)
        if keyframe.is_file():
            keyframe_frame = sample_frame(keyframe, ffmpeg=binary)
            if keyframe_frame is not None:
                diff = mean_abs_diff(frame, keyframe_frame)
                if diff > FRAME_DIFF_THRESHOLD:
                    warnings.append(
                        f"片段首帧与关键帧差异较大（平均差 {diff:.0f}/255），可能没照着关键帧生成。"
                    )
    return warnings
