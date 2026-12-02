from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable


class ProductDemoAuditError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class ProductDemoAudit:
    """Inspect the source recording before it is promoted into a brand film."""

    MIN_LONG_EDGE = 1280
    MIN_SHORT_EDGE = 720
    MIN_STEP_SECONDS = 0.8
    MAX_STEP_SECONDS = 8.0
    MAX_DARK_RATIO = 0.6

    def __init__(
        self,
        media_directory: Path,
        *,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout_seconds: int = 60,
    ):
        self.media_directory = Path(media_directory)
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.timeout_seconds = timeout_seconds

    def audit(self, project: dict[str, Any]) -> dict[str, Any]:
        demo = (project.get("workflow") or {}).get("product_demo")
        if not isinstance(demo, dict):
            raise ProductDemoAuditError("请先登记真实产品录屏和操作步骤。", 409)
        source_url = str(demo.get("source_url") or "")
        match = re.fullmatch(r"/media/([A-Za-z0-9._-]+)", source_url)
        if not match:
            raise ProductDemoAuditError("产品录屏必须来自本机 /media/ 文件。", 422)
        path = self.media_directory / match.group(1)
        if not path.is_file():
            raise ProductDemoAuditError("找不到产品录屏文件；请重新上传。", 404)
        ffmpeg = self._find_ffmpeg()
        probe = self._probe(ffmpeg, path)
        if not probe["has_video"]:
            raise ProductDemoAuditError("产品录屏没有可解码的视频流。", 422)
        ratio = self._target_ratio(project)
        findings: list[dict[str, str]] = []

        def add(code: str, severity: str, title: str, message: str) -> None:
            findings.append({
                "code": code,
                "severity": severity,
                "title": title,
                "message": message,
            })

        self._check_format(probe, ratio, add)
        self._check_steps(demo, add)
        self._check_black_frames(ffmpeg, path, probe["duration"], add)
        status = (
            "blocked"
            if any(item["severity"] == "error" for item in findings)
            else "review" if findings else "ready"
        )
        return {
            "status": status,
            "score": max(0, 100 - len(findings) * 12),
            "source_url": source_url,
            "source_path": str(path),
            "probe": probe,
            "target_aspect_ratio": ratio,
            "findings": findings,
            "note": (
                "录屏体检只检查可解码信息、画幅、步骤和暗场；"
                "不会自动判断按钮文字是否可读或操作是否符合真实业务。"
            ),
        }

    def _check_black_frames(
        self,
        ffmpeg: str,
        path: Path,
        duration: float,
        add: Any,
    ) -> None:
        dark_ratio = self._dark_ratio(ffmpeg, path, duration)
        if dark_ratio is None or dark_ratio <= self.MAX_DARK_RATIO:
            return
        add(
            "source_too_dark",
            "warning",
            "源录屏大面积为暗场",
            f"约 {dark_ratio:.0%} 的画面被检测为暗场；请检查是否录到了"
            "浏览器遮罩、空页面或系统深色背景。",
        )

    def _check_format(self, probe: dict[str, Any], ratio: str, add: Any) -> None:
        width, height = probe["width"], probe["height"]
        long_edge, short_edge = max(width, height), min(width, height)
        if long_edge < self.MIN_LONG_EDGE or short_edge < self.MIN_SHORT_EDGE:
            add(
                "low_resolution_source",
                "warning",
                "源录屏分辨率偏低",
                f"当前录屏为 {width}×{height}；竖屏品牌片建议至少 1080×1920，"
                "横屏至少 1920×1080。",
            )
        source_landscape = width > height * 1.15
        target_portrait = ratio in {"9:16", "3:4", "2:3"}
        if source_landscape and target_portrait:
            add(
                "landscape_to_portrait",
                "warning",
                "横屏录屏将放进竖屏成片",
                "横屏界面在 9:16 中会留下大面积黑边或被迫裁切。"
                "请优先使用 1080×1920 竖屏录屏，或只录需要展示的面板区域。",
            )

    def _check_steps(self, demo: dict[str, Any], add: Any) -> None:
        steps = [item for item in (demo.get("steps") or []) if isinstance(item, dict)]
        for index, step in enumerate(steps, start=1):
            try:
                seconds = float(step.get("end_seconds")) - float(step.get("start_seconds"))
            except (TypeError, ValueError):
                continue
            label = str(step.get("label") or f"第 {index} 步")[:60]
            if seconds < self.MIN_STEP_SECONDS:
                add(
                    f"step_too_short_{index}",
                    "warning",
                    "操作步骤过短",
                    f"「{label}」只有 {seconds:.1f} 秒，观众可能看不清动作和结果；"
                    "建议至少保留 0.8–1.5 秒。",
                )
            elif seconds > self.MAX_STEP_SECONDS:
                add(
                    f"step_too_long_{index}",
                    "warning",
                    "单个操作步骤过长",
                    f"「{label}」有 {seconds:.1f} 秒，通常包含等待、犹豫或无关操作；"
                    "建议裁成清楚的动作段。",
                )

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        found = shutil.which("ffmpeg")
        if found:
            return found
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return candidate
        except (ImportError, RuntimeError, OSError) as error:
            raise ProductDemoAuditError(
                "无法定位 imageio-ffmpeg 提供的 FFmpeg。",
                503,
            ) from error
        raise ProductDemoAuditError("本机未找到 FFmpeg，无法体检产品录屏。", 503)

    def _probe(self, ffmpeg: str, path: Path) -> dict[str, Any]:
        result = self.runner(
            [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        diagnostic = result.stderr or ""
        video_line = next(
            (line for line in diagnostic.splitlines() if "Video:" in line and "Stream #" in line),
            "",
        )
        dimensions = re.search(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)", video_line)
        duration_match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", diagnostic)
        duration = 0.0
        if duration_match:
            hours, minutes, seconds = duration_match.groups()
            duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        width, height = (map(int, dimensions.groups()) if dimensions else (0, 0))
        return {
            "width": width,
            "height": height,
            "duration": round(duration, 3),
            "has_video": bool(video_line),
            "has_audio": any(
                "Audio:" in line and "Stream #" in line
                for line in diagnostic.splitlines()
            ),
        }

    def _dark_ratio(self, ffmpeg: str, path: Path, duration: float) -> float | None:
        if duration <= 0:
            return None
        result = self.runner(
            [
                ffmpeg, "-hide_banner", "-nostdin", "-i", str(path),
                "-vf", "blackdetect=d=0.2:pic_th=0.95",
                "-an", "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        total = 0.0
        for match in re.finditer(
            r"black_start:([\d.]+)\s+black_end:([\d.]+)",
            result.stderr or "",
        ):
            start, end = map(float, match.groups())
            total += max(0.0, end - start)
        return min(1.0, total / duration)

    @staticmethod
    def _target_ratio(project: dict[str, Any]) -> str:
        ratio = str((project.get("brief") or {}).get("output_aspect_ratio") or "9:16")
        supported = {"9:16", "16:9", "1:1", "4:3", "3:4", "2:3", "3:2", "21:9"}
        return ratio if ratio in supported else "9:16"


__all__ = ["ProductDemoAudit", "ProductDemoAuditError"]
