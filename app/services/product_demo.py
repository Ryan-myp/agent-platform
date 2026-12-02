from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.store import ProjectStore


class ProductDemoError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class ProductDemoService:
    """Versioned, real product-operation recording with explicit timeline steps."""

    MAX_STEPS = 12
    MAX_DURATION_SECONDS = 180
    MAX_UPLOAD_BYTES = 500 * 1024 * 1024
    _LOCAL_MEDIA = re.compile(r"^/media/[A-Za-z0-9._-]+$")

    def __init__(self, store: ProjectStore, media_directory: Path):
        self.store = store
        self.media_directory = Path(media_directory)

    def get(self, project_id: str) -> dict[str, Any] | None:
        project = self.store.get(project_id)
        if project is None:
            raise ProductDemoError("找不到这个创作项目。", 404)
        demo = (project.get("workflow") or {}).get("product_demo")
        return demo if isinstance(demo, dict) else None

    def save(
        self, project_id: str, payload: dict[str, Any], expected_updated_at: str
    ) -> dict[str, Any]:
        project = self.store.get(project_id)
        if project is None:
            raise ProductDemoError("找不到这个创作项目。", 404)
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            raise ProductDemoError("产品演示序列只适用于品牌推广创作流程。", 409)
        if project.get("updated_at") != expected_updated_at:
            raise ProductDemoError("项目刚刚被其他操作更新；请刷新后再保存产品演示。", 409)
        source_url = str(payload.get("source_url") or "")
        if not self._LOCAL_MEDIA.fullmatch(source_url):
            raise ProductDemoError("产品演示必须使用本机 /media/ 录制文件。")
        path = self.media_directory / source_url.rsplit("/", 1)[-1]
        if not path.is_file():
            raise ProductDemoError("找不到产品演示录制文件；请重新上传。", 404)
        duration = self._probe_duration(path)
        if duration <= 0 or duration > self.MAX_DURATION_SECONDS:
            raise ProductDemoError(
                f"产品演示时长必须在 0–{self.MAX_DURATION_SECONDS} 秒之间。"
            )
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > self.MAX_STEPS:
            raise ProductDemoError(f"产品演示需要 1–{self.MAX_STEPS} 个操作步骤。")
        steps: list[dict[str, Any]] = []
        previous_end = 0.0
        for index, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict):
                raise ProductDemoError(f"第 {index} 个产品演示步骤格式无效。")
            label = str(raw.get("label") or "").strip()
            if not label or len(label) > 120:
                raise ProductDemoError(f"第 {index} 个步骤缺少名称或名称过长。")
            start, end = raw.get("start_seconds"), raw.get("end_seconds")
            if isinstance(start, bool) or isinstance(end, bool):
                raise ProductDemoError(f"第 {index} 个步骤的时间无效。")
            try:
                start_value, end_value = float(start), float(end)
            except (TypeError, ValueError) as error:
                raise ProductDemoError(f"第 {index} 个步骤的时间无效。") from error
            if start_value < previous_end - 0.05 or end_value <= start_value:
                raise ProductDemoError(f"第 {index} 个步骤的时间必须递增且不重叠。")
            if end_value > duration + 0.05:
                raise ProductDemoError(f"第 {index} 个步骤超出录制视频时长。")
            focus = raw.get("focus")
            if focus is not None:
                if not isinstance(focus, dict):
                    raise ProductDemoError(f"第 {index} 个步骤的聚焦区域无效。")
                try:
                    x = float(focus.get("x"))
                    y = float(focus.get("y"))
                    width = float(focus.get("width"))
                    height = float(focus.get("height"))
                except (TypeError, ValueError) as error:
                    raise ProductDemoError(f"第 {index} 个步骤的聚焦区域无效。") from error
                if not (0 <= x < 1 and 0 <= y < 1 and 0 < width <= 1 - x and 0 < height <= 1 - y):
                    raise ProductDemoError(f"第 {index} 个步骤的聚焦区域超出画面。")
                focus = {"x": x, "y": y, "width": width, "height": height}
            steps.append({
                "label": label,
                "start_seconds": round(start_value, 3),
                "end_seconds": round(end_value, 3),
                **({"focus": focus} if focus else {}),
            })
            previous_end = end_value
        demo = {
            "id": str(uuid4()),
            "source_url": source_url,
            "source_type": "recording",
            "duration_seconds": round(duration, 3),
            "steps": steps,
            "version": int(payload.get("version") or 1),
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        workflow = project.setdefault("workflow", {})
        workflow["product_demo"] = demo
        project["updated_at"] = demo["saved_at"]
        self.store.save(project)
        return project

    def save_upload(
        self,
        project_id: str,
        filename: str,
        content: bytes,
    ) -> dict[str, Any]:
        project = self.store.get(project_id)
        if project is None:
            raise ProductDemoError("找不到这个创作项目。", 404)
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            raise ProductDemoError("产品演示序列只适用于品牌推广创作流程。", 409)
        if not content:
            raise ProductDemoError("产品演示录屏不能为空。")
        if len(content) > self.MAX_UPLOAD_BYTES:
            raise ProductDemoError("产品演示录屏不能超过 500 MiB。", 413)
        suffix = self._video_suffix(content)
        if suffix is None:
            raise ProductDemoError("仅支持有效的 MP4、MOV 或 WebM 录屏。", 415)
        clean_name = re.sub(r"[\x00-\x1f\x7f]", "", Path(filename or "product-demo").name)[:180]
        filename = f"{uuid4().hex}{suffix}"
        target = self.media_directory / filename
        self.media_directory.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        try:
            duration = self._probe_duration(target)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return {
            "source_url": f"/media/{filename}",
            "source_type": "recording",
            "duration_seconds": round(duration, 3),
            "filename": clean_name,
            "size": len(content),
        }

    @staticmethod
    def _video_suffix(content: bytes) -> str | None:
        if len(content) >= 12 and content[4:8] == b"ftyp":
            brand = content[8:12]
            return ".mov" if brand in {b"qt  ", b"moov"} else ".mp4"
        if len(content) >= 4 and content[:4] == b"\x1a\x45\xdf\xa3":
            return ".webm"
        return None

    @staticmethod
    def _probe_duration(path: Path) -> float:
        try:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except (ImportError, RuntimeError, OSError):
            ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ProductDemoError("本机未找到 FFmpeg，无法读取产品演示时长。", 503)
        try:
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(path)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ProductDemoError("无法读取产品演示视频。") from error
        text = f"{result.stdout or ''}\n{result.stderr or ''}"
        match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
        if not match:
            raise ProductDemoError("产品演示视频无法解析时长。")
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
