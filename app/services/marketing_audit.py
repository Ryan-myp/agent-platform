from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Callable


class MarketingAuditError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class MarketingVideoAudit:
    """Deterministic checks on an exported marketing video, not a model's prose."""

    MIN_DURATION_SECONDS = 3
    MAX_DURATION_SECONDS = 180
    MIN_WIDTH = 720
    MIN_HEIGHT = 720
    MAX_BLACK_SECONDS = 0.25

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

    def audit(self, media_url: str, project: dict[str, Any]) -> dict[str, Any]:
        path = self._local_path(media_url)
        ffmpeg = self._find_ffmpeg()
        probe = self._probe(ffmpeg, path)
        findings: list[dict[str, str]] = []

        def add(code: str, severity: str, title: str, message: str) -> None:
            findings.append(
                {"code": code, "severity": severity, "title": title, "message": message}
            )

        if not probe["has_video"]:
            add("missing_video", "error", "没有可读的视频流", "请导出标准 H.264 视频后再提交。")
        if not probe["has_audio"]:
            add(
                "missing_audio",
                "warning",
                "没有音轨",
                "静音品牌片可以成立，但当前项目若设置了旁白/配乐，应补齐真实音轨。",
            )
        if probe["width"] < self.MIN_WIDTH or probe["height"] < self.MIN_HEIGHT:
            add(
                "low_resolution",
                "warning",
                "分辨率偏低",
                "竖屏品牌片建议至少 720p；小字界面在全屏观看时可能无法辨认。",
            )
        if probe["duration"] < self.MIN_DURATION_SECONDS:
            add("too_short", "error", "成片过短", "少于 3 秒的素材不能作为完整品牌推广片。")
        if probe["duration"] > self.MAX_DURATION_SECONDS:
            add("too_long", "warning", "成片时长超出当前目标", "请确认不是误把长录屏当作推广成片。")

        product_demo = ((project.get("workflow") or {}).get("product_demo") or {})
        has_product_demo = bool(product_demo.get("steps"))
        has_rendered_demo = bool(
            isinstance(product_demo.get("rendered_timeline"), dict)
            and product_demo["rendered_timeline"].get("asset_url")
        )
        if project.get("track") == "marketing":
            if not has_product_demo:
                add(
                    "product_demo_missing",
                    "warning",
                    "没有真实产品操作证据",
                    "仅用生成 B-roll 很难支撑官网能力；请登记真实产品录屏和步骤。",
                )
            elif not has_rendered_demo:
                add(
                    "product_demo_not_rendered",
                    "warning",
                    "真实产品录屏还没有生成证据片段",
                    "请先生成带焦点裁切的真实操作片段，再进入最终合成。",
                )
            brand = project.get("brand_kit_snapshot")
            if not isinstance(brand, dict):
                add(
                    "brand_landing_missing",
                    "error",
                    "缺少品牌落版资料",
                    "品牌名、官网和单一 CTA 必须来自已确认的资料快照。",
                )
            elif not str((project.get("brief") or {}).get("cta") or "").strip():
                add("cta_missing", "error", "缺少单一 CTA", "品牌片结尾需要一个明确的下一步。")

        black_seconds = self._black_seconds(ffmpeg, path)
        if black_seconds > self.MAX_BLACK_SECONDS:
            add(
                "black_frames",
                "warning",
                "画面存在较长的黑场",
                f"检测到约 {black_seconds:.2f} 秒黑场；请检查片头、转场或素材加载失败。",
            )
        error_count = sum(item["severity"] == "error" for item in findings)
        warning_count = sum(item["severity"] == "warning" for item in findings)
        status = "blocked" if error_count else "review" if warning_count else "ready"
        return {
            "status": status,
            "score": max(0, 100 - error_count * 35 - warning_count * 10),
            "probe": probe,
            "original_url": media_url,
            "original_path": str(path),
            "black_seconds": round(black_seconds, 3),
            "findings": findings,
            "disclaimer": (
                "自动检查只验证容器、分辨率、音轨、黑场与项目证据登记；"
                "不会判断创意质量、真实产品是否可读、事实真实性或平台审核结果。"
            ),
        }

    def _local_path(self, media_url: str) -> Path:
        match = re.fullmatch(r"/media/([A-Za-z0-9._-]+)", str(media_url or ""))
        if not match:
            raise MarketingAuditError("成片必须来自本机 /media/ 文件。", 422)
        path = self.media_directory / match.group(1)
        if not path.is_file():
            raise MarketingAuditError("找不到待审计的成片。", 404)
        return path

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        import shutil

        found = shutil.which("ffmpeg")
        if found:
            return found
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return candidate
        except (ImportError, RuntimeError, OSError):
            pass
        raise MarketingAuditError("本机未找到 FFmpeg，无法审计成片。", 503)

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
        codec = re.search(r"Video:\s*([A-Za-z0-9_]+)", video_line)
        return {
            "duration": round(duration, 3),
            "width": width,
            "height": height,
            "codec": codec.group(1).lower() if codec else "",
            "has_video": bool(video_line),
            "has_audio": any("Audio:" in line and "Stream #" in line for line in diagnostic.splitlines()),
        }

    def _black_seconds(self, ffmpeg: str, path: Path) -> float:
        result = self.runner(
            [
                ffmpeg, "-hide_banner", "-nostdin", "-i", str(path),
                "-vf", "blackdetect=d=0.25:pix_th=0.06",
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
        return total


__all__ = ["MarketingAuditError", "MarketingVideoAudit"]
