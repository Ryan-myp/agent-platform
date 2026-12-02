from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from app.providers.media import AssetStore
from app.services.product_demo import ProductDemoService
from app.services.product_demo_audit import ProductDemoAudit


STEP_PADDING_SECONDS = 0.12
STEP_CAPTION_MAX_SECONDS = 2.4
STEP_PUSH_SECONDS = 0.65
MAX_RENDERED_STEPS = 12
MAX_RENDERED_SECONDS = 45.0
OUTPUT_SIZES = {
    "9:16": (720, 1280),
    "16:9": (1280, 720),
    "1:1": (1080, 1080),
    "4:3": (960, 720),
    "3:4": (720, 960),
    "2:3": (720, 1080),
    "3:2": (1080, 720),
    "21:9": (1680, 720),
}


class ProductDemoRenderError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class ProductDemoRenderer:
    """Turn a real product recording timeline into deterministic short-form clips."""

    def __init__(
        self,
        assets: AssetStore,
        *,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout_seconds: int = 180,
    ):
        self.assets = assets
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.timeout_seconds = timeout_seconds
        self.audit = ProductDemoAudit(
            self.assets.directory,
            ffmpeg_path=ffmpeg_path,
            runner=runner,
            timeout_seconds=min(timeout_seconds, 60),
        )

    def plan(self, project: dict[str, Any]) -> dict[str, Any]:
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            raise ProductDemoRenderError("产品操作时间线只适用于品牌推广项目。", 409)
        demo = (project.get("workflow") or {}).get("product_demo")
        if not isinstance(demo, dict):
            raise ProductDemoRenderError("请先登记真实产品录屏和操作步骤。", 409)
        source_url = str(demo.get("source_url") or "")
        source_name = self._media_name(source_url)
        source_path = self.assets.directory / source_name
        if not source_path.is_file():
            raise ProductDemoRenderError("产品录屏文件不存在；请重新上传。", 404)
        steps = demo.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ProductDemoRenderError("产品演示还没有可用的操作步骤。", 409)
        if len(steps) > MAX_RENDERED_STEPS:
            raise ProductDemoRenderError(f"产品演示最多渲染 {MAX_RENDERED_STEPS} 个步骤。", 422)
        source_duration = float(demo.get("duration_seconds") or 0)
        if source_duration <= 0:
            source_duration = ProductDemoService._probe_duration(source_path)

        timeline = self._build_timeline(
            steps,
            source_duration=source_duration,
            source_url=source_url,
            source_path=source_path,
        )
        cursor = sum(item["duration_seconds"] for item in timeline)
        if cursor > MAX_RENDERED_SECONDS:
            raise ProductDemoRenderError(
                f"产品操作片段合计 {cursor:.1f} 秒，超过 {MAX_RENDERED_SECONDS:g} 秒上限；"
                "请缩短步骤或拆成多次品牌片。",
                422,
            )
        return {
            "source_url": source_url,
            "source_duration_seconds": round(source_duration, 3),
            "timeline_duration_seconds": round(cursor, 3),
            "steps": timeline,
        }

    def render(
        self,
        project_id: str,
        project: dict[str, Any],
        *,
        expected_updated_at: str,
    ) -> dict[str, Any]:
        if str(project.get("updated_at") or "") != expected_updated_at:
            raise ProductDemoRenderError("项目刚刚被其他操作更新；请刷新后再生成产品片段。", 409)
        plan = self.plan(project)
        width, height = self._output_size(project)
        source_audit = self.audit.audit(project)
        if source_audit["status"] == "blocked":
            raise ProductDemoRenderError("产品录屏体检未通过，请先处理源录屏问题。", 422)
        ffmpeg = self._find_ffmpeg()
        source_path = Path(plan["steps"][0]["source_path"])
        probe = self._probe(ffmpeg, source_path)
        if not probe["has_video"]:
            raise ProductDemoRenderError("产品录屏没有可解码的视频流。", 422)
        if probe["width"] < 320 or probe["height"] < 180:
            raise ProductDemoRenderError("产品录屏分辨率过低；请使用至少 320×180 的录屏。", 422)
        output = (
            self.assets.directory
            / f"product-demo-timeline-{project_id[:12]}-{uuid4().hex[:10]}.mp4"
        )
        temporary = output.with_suffix(".tmp.mp4")
        inputs, filters = self._render_graph(plan["steps"], width=width, height=height)
        try:
            result = self.runner(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                    *inputs, "-filter_complex", ";".join(filters), "-map", "[vout]",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", str(temporary),
                ],
                capture_output=True, text=True, timeout=self.timeout_seconds,
                stdin=subprocess.DEVNULL, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            temporary.unlink(missing_ok=True)
            raise ProductDemoRenderError(f"无法渲染产品操作片段：{error}", 503) from error
        if result.returncode != 0 or not temporary.is_file() or temporary.stat().st_size == 0:
            temporary.unlink(missing_ok=True)
            detail = (result.stderr or "").strip().splitlines()[-3:]
            raise ProductDemoRenderError(
                "FFmpeg 未能生成产品操作片段；请检查录屏格式。"
                + (f" {' '.join(detail)}" if detail else ""),
                422,
            )
        temporary.replace(output)
        asset_url = f"{self.assets.public_prefix}/{output.name}"
        timeline = {
            **plan,
            "asset_url": asset_url,
            "rendered_at": datetime.now(timezone.utc).isoformat(),
            "render_settings": {"width": width, "height": height, "fps": 30, "crf": 18},
            "source_audit": source_audit,
        }
        return {"project": project, "timeline": timeline, "output_path": output}

    @classmethod
    def _build_timeline(
        cls,
        steps: list[Any],
        *,
        source_duration: float,
        source_url: str,
        source_path: Path,
    ) -> list[dict[str, Any]]:
        timeline: list[dict[str, Any]] = []
        cursor = 0.0
        for index, raw in enumerate(steps, start=1):
            if not isinstance(raw, dict):
                raise ProductDemoRenderError(f"第 {index} 个产品步骤格式无效。", 422)
            start = max(
                0.0,
                float(raw.get("start_seconds") or 0) - STEP_PADDING_SECONDS,
            )
            end = min(
                source_duration,
                float(raw.get("end_seconds") or 0) + STEP_PADDING_SECONDS,
            )
            if end <= start:
                raise ProductDemoRenderError(f"第 {index} 个产品步骤时间无效。", 422)
            duration = end - start
            focus = cls._focus(raw.get("focus"))
            timeline.append({
                "index": index,
                "shot_id": f"DEMO{index:02d}",
                "label": str(raw.get("label") or "").strip()[:120],
                "source_start": round(start, 3),
                "source_end": round(end, 3),
                "timeline_start": round(cursor, 3),
                "timeline_end": round(cursor + duration, 3),
                "caption_start": round(cursor, 3),
                "caption_end": round(min(cursor + duration, cursor + STEP_CAPTION_MAX_SECONDS), 3),
                "duration_seconds": round(duration, 3),
                "focus": focus,
                "zoom": cls._zoom_for_focus(focus),
                "source_url": source_url,
                "source_path": str(source_path),
            })
            cursor += duration
        return timeline

    @classmethod
    def _render_graph(
        cls,
        steps: list[dict[str, Any]],
        *,
        width: int = 1280,
        height: int = 720,
    ) -> tuple[list[str], list[str]]:
        inputs: list[str] = []
        filters: list[str] = []
        for index, step in enumerate(steps):
            inputs.extend([
                "-ss", f"{step['source_start']:.3f}",
                "-t", f"{step['duration_seconds']:.3f}",
                "-i", step["source_path"],
            ])
            filters.append(
                f"[{index}:v]fps=30,{cls._step_motion_filter(step, width, height)},"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"setsar=1,format=yuv420p[v{index}]"
            )
        labels = "".join(f"[v{index}]" for index in range(len(steps)))
        filters.append(f"{labels}concat=n={len(steps)}:v=1:a=0[vout]")
        return inputs, filters

    @classmethod
    def _step_motion_filter(
        cls,
        step: dict[str, Any],
        output_width: int = 1280,
        output_height: int = 720,
    ) -> str:
        focus = step.get("focus")
        if not isinstance(focus, dict):
            return (
                f"zoompan=z=1:x=0:y=0:d=1:s={output_width}x{output_height}:fps=30"
            )
        duration = max(0.1, float(step.get("duration_seconds") or 0))
        push = min(STEP_PUSH_SECONDS, max(0.25, duration * 0.35))
        frames = max(1, round(push * 30))
        width = min(1.0, max(0.05, float(focus["width"])))
        focus_height = min(1.0, max(0.05, float(focus["height"])))
        zoom = max(1.0, min(2.2, float(step.get("zoom") or 1.0)))
        center_x = min(1.0, max(0.0, float(focus["x"]) + width / 2))
        center_y = min(1.0, max(0.0, float(focus["y"]) + focus_height / 2))
        x = f"clip(({center_x:.6f}-0.5/{zoom:.6f})*(iw-iw/zoom)/(1-1/{zoom:.6f}),0,iw-iw/zoom)"
        y = f"clip(({center_y:.6f}-0.5/{zoom:.6f})*(ih-ih/zoom)/(1-1/{zoom:.6f}),0,ih-ih/zoom)"
        z = f"if(lte(on,{frames}),1+{zoom - 1:.6f}*pow(on/{frames},2),{zoom:.6f})"
        ripple_enable = f"between(t,{min(0.18, duration / 3):.3f},{min(0.75, duration - 0.08):.3f})"
        ripple_age = f"mod(t-{min(0.18, duration / 3):.3f},0.57)"
        ripple = (
            f"drawbox=x='w*{center_x:.6f}-10-55*{ripple_age}':"
            f"y='h*{center_y:.6f}-10-55*{ripple_age}':"
            f"w='20+110*{ripple_age}':h='20+110*{ripple_age}':"
            f"color=0x70D7FF@0.72:t=3:enable='{ripple_enable}'"
        )
        return (
            f"zoompan=z='{z}':x='{x}':y='{y}':"
            f"d=1:s={output_width}x{output_height}:fps=30,{ripple}"
        )

    @staticmethod
    def _output_size(project: dict[str, Any]) -> tuple[int, int]:
        ratio = str((project.get("brief") or {}).get("output_aspect_ratio") or "16:9")
        return OUTPUT_SIZES.get(ratio, OUTPUT_SIZES["16:9"])

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        found = shutil.which("ffmpeg")
        if found:
            return found
        lookup_error: Exception | None = None
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return candidate
        except (ImportError, RuntimeError, OSError) as error:
            lookup_error = error
        if lookup_error is not None:
            raise ProductDemoRenderError(
                "无法定位 imageio-ffmpeg 提供的 FFmpeg。",
                503,
            ) from lookup_error
        raise ProductDemoRenderError("本机未找到 FFmpeg，无法渲染产品操作片段。", 503)

    def _probe(self, ffmpeg: str, path: Path) -> dict[str, Any]:
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
                capture_output=True, text=True, timeout=30,
                stdin=subprocess.DEVNULL, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ProductDemoRenderError(f"无法读取产品录屏：{error}", 422) from error
        diagnostic = result.stderr or ""
        video_line = next(
            (line for line in diagnostic.splitlines() if "Video:" in line and "Stream #" in line),
            "",
        )
        dimensions = re.search(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)", video_line)
        if not video_line or not dimensions:
            return {"has_video": False, "width": 0, "height": 0}
        width, height = map(int, dimensions.groups())
        return {"has_video": True, "width": width, "height": height}

    @staticmethod
    def _media_name(source_url: str) -> str:
        match = re.fullmatch(r"/media/([A-Za-z0-9._-]+)", source_url)
        if not match:
            raise ProductDemoRenderError("产品录屏必须使用本机 /media/ 文件。", 422)
        return match.group(1)

    @staticmethod
    def _focus(value: Any) -> dict[str, float] | None:
        if not isinstance(value, dict):
            return None
        try:
            focus = {key: float(value[key]) for key in ("x", "y", "width", "height")}
        except (KeyError, TypeError, ValueError):
            return None
        if not (0 <= focus["x"] < 1 and 0 <= focus["y"] < 1 and
                0 < focus["width"] <= 1 - focus["x"] and focus["height"] <= 1 - focus["y"]):
            return None
        return focus

    @staticmethod
    def _zoom_for_focus(focus: dict[str, float] | None) -> float:
        if not focus:
            return 1.0
        return round(min(2.2, max(1.0, 0.72 / max(focus["width"], focus["height"]))), 3)

    @staticmethod
    def _focus_crop(focus: dict[str, float] | None) -> str:
        if not focus:
            return "crop=iw:ih:0:0"
        width = min(1.0, max(0.05, focus["width"]))
        height = min(1.0, max(0.05, focus["height"]))
        center_x = focus["x"] + width / 2
        center_y = focus["y"] + height / 2
        # crop x/y are offsets, whereas focus x/y are normalized top-left
        # coordinates. Centring the crop avoids shifting a selected control.
        left = min(max(0.0, center_x - width / 2), 1 - width)
        top = min(max(0.0, center_y - height / 2), 1 - height)
        return (
            f"crop=floor(iw*{width:.6f}):floor(ih*{height:.6f}):"
            f"floor(iw*{left:.6f}):floor(ih*{top:.6f})"
        )


__all__ = [
    "MAX_RENDERED_SECONDS",
    "ProductDemoRenderError",
    "ProductDemoRenderer",
]
