"""镜头联系表：把项目里已就绪的关键帧拼成一张总览图，用来一眼看全片节奏。

纯本地 FFmpeg 拼图，不调用任何供应商、不改动项目任何字段。
拼图按「contain」缩放（不裁切内容），空格位补深色底，便于判断构图与人物比例。
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.providers.media import AssetStore
from app.store import ProjectStore


class ContactSheetError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


MIN_KEYFRAMES = 2
MAX_TILES = 24
MAX_COLUMNS = 6
TILE_WIDTH = 360
MIN_TILE_ASPECT = 0.5   # 宽 / 高：最窄 1:2
MAX_TILE_ASPECT = 2.0   # 最宽 2:1
BACKDROP = "0x101418"
LABEL_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
LABEL_FONT_SIZE = 24
LABEL_MARGIN = 12


class ContactSheetService:
    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        *,
        ffmpeg_path: str | None = None,
        runner: Any = subprocess.run,
        timeout_seconds: int = 180,
    ):
        self.store = store
        self.assets = assets
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.timeout_seconds = timeout_seconds

    # ---------- 基础 ----------

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return str(self.ffmpeg_path)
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
        raise ContactSheetError("本机未找到 FFmpeg，无法生成联系表。", 503)

    def _find_label_font(self) -> str | None:
        """找不到可读字体时不标编号，并由调用方如实写进返回结果。"""
        for candidate in LABEL_FONT_CANDIDATES:
            if Path(candidate).is_file():
                return candidate
        return None

    @staticmethod
    def _drawtext_filter(shot_id: str, font: str) -> str:
        safe_text = shot_id.replace("\\", "").replace(":", "").replace("'", "").replace("%", "")
        safe_font = font.replace("\\", "\\\\").replace(":", "\\:")
        return (
            f"drawtext=fontfile={safe_font}:text='{safe_text}':"
            f"x={LABEL_MARGIN}:y={LABEL_MARGIN}:fontsize={LABEL_FONT_SIZE}:"
            f"fontcolor=white:box=1:boxcolor=0x000000@0.55:boxborderw=6"
        )

    def _local_path(self, asset_url: Any) -> Path | None:
        """只接受本地 /media/ 资产；远端链接一律跳过（可能已过期）。"""
        if not isinstance(asset_url, str) or not asset_url.startswith("/media/"):
            return None
        name = asset_url.rsplit("/", 1)[-1]
        if not name or "/" in name or ".." in name:
            return None
        candidate = Path(self.assets.directory) / name
        return candidate if candidate.is_file() else None

    def _keyframes(self, project: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        shots = (project.get("workflow") or {}).get("video", {}).get("shots") or []
        usable: list[dict[str, Any]] = []
        missing: list[str] = []
        for shot in shots:
            shot_id = str(shot.get("shot_id") or "?")
            image = shot.get("image") or {}
            path = None
            if image.get("status") in ("ready", "approved"):
                path = self._local_path(image.get("asset_url"))
            if path is None:
                missing.append(shot_id)
                continue
            usable.append({"shot_id": shot_id, "path": path})
        return usable, missing

    def build(self, project_id: str, *, columns: int | None = None) -> dict[str, Any]:
        project = self.store.get(project_id)
        if not project:
            raise ContactSheetError("找不到这个创作项目。", 404)
        usable, missing = self._keyframes(project)
        if len(usable) < MIN_KEYFRAMES:
            raise ContactSheetError(
                f"至少需要 {MIN_KEYFRAMES} 张已就绪的关键帧才能拼联系表；"
                f"当前可用 {len(usable)} 张。",
                422,
            )
        dropped = 0
        if len(usable) > MAX_TILES:
            dropped = len(usable) - MAX_TILES
            usable = usable[:MAX_TILES]

        if columns is None:
            columns = min(MAX_COLUMNS, max(2, math.ceil(math.sqrt(len(usable)))))
        columns = max(1, min(MAX_COLUMNS, int(columns)))
        columns = min(columns, len(usable))
        rows = math.ceil(len(usable) / columns)

        tile_width = TILE_WIDTH
        tile_height = max(180, round(tile_width / self._median_aspect(usable)))
        # 高度取偶数，避免部分编码器对奇数尺寸挑剔
        tile_height -= tile_height % 2

        label_font = self._find_label_font()
        filters: list[str] = []
        for index, item in enumerate(usable):
            label = f",{self._drawtext_filter(str(item['shot_id']), label_font)}" if label_font else ""
            filters.append(
                f"[{index}:v]scale={tile_width}:{tile_height}:force_original_aspect_ratio=decrease,"
                f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-ih)/2:color={BACKDROP},"
                f"setsar=1,format=rgb24{label}[v{index}]"
            )

        # 空格位用纯色块补齐，保证网格整齐
        filler_index = len(usable)
        labels: list[str] = [f"v{index}" for index in range(len(usable))]
        blanks = rows * columns - len(usable)
        extra_inputs: list[list[str]] = []
        for offset in range(blanks):
            extra_inputs.append(["-f", "lavfi", "-i", f"color=c={BACKDROP}:s={tile_width}x{tile_height}"])
            filters.append(
                f"[{filler_index + offset}:v]scale={tile_width}:{tile_height},setsar=1,format=rgb24[v{filler_index + offset}]"
            )
            labels.append(f"v{filler_index + offset}")

        cursor = 0
        row_labels: list[str] = []
        for row in range(rows):
            members = labels[cursor:cursor + columns]
            cursor += columns
            if len(members) == 1:
                row_labels.append(members[0])
                continue
            joined = "".join(f"[{name}]" for name in members)
            filters.append(f"{joined}hstack=inputs={len(members)}[row{row}]")
            row_labels.append(f"row{row}")
        if len(row_labels) == 1:
            filters.append(f"[{row_labels[0]}]copy[out]")
        else:
            joined = "".join(f"[{name}]" for name in row_labels)
            filters.append(f"{joined}vstack=inputs={len(row_labels)}[out]")

        ffmpeg = self._find_ffmpeg()
        output_path = Path(self.assets.directory) / f"contact-sheet-{project_id[:8]}-{len(usable)}.png"
        command: list[str] = [ffmpeg, "-y", "-v", "error"]
        for item in usable:
            command.extend(("-i", str(item["path"])))
        for extra in extra_inputs:
            command.extend(extra)
        command.extend((
            "-filter_complex", ";".join(filters),
            "-map", "[out]", "-frames:v", "1", str(output_path),
        ))
        try:
            result = self.runner(command, capture_output=True, text=True, timeout=self.timeout_seconds)
        except (OSError, subprocess.SubprocessError) as error:
            raise ContactSheetError(f"调用本机 FFmpeg 失败：{error}", 502) from error
        if getattr(result, "returncode", 1) != 0 or not output_path.is_file():
            detail = (getattr(result, "stderr", "") or "").strip()[-400:]
            raise ContactSheetError(f"拼联系表失败：{detail or 'FFmpeg 没有输出文件'}", 502)

        # 复用图片库的尺寸探测，避免重复实现 PNG/JPEG 头解析
        from app.services.image_studio import probe_image_size

        content = output_path.read_bytes()
        width, height = probe_image_size(content)
        asset_url = f"/media/{output_path.name}"
        return {
            "asset_url": asset_url,
            "width": width,
            "height": height,
            "tile_width": tile_width,
            "tile_height": tile_height,
            "columns": columns,
            "rows": rows,
            "tile_count": len(usable),
            "shot_ids": [item["shot_id"] for item in usable],
            "missing_shot_ids": missing,
            "dropped": dropped,
            "labels": label_font is not None,
            "label_font": label_font,
            "size_bytes": len(content),
            "generated_at": project.get("updated_at"),
        }

    @staticmethod
    def _median_aspect(items: list[dict[str, Any]]) -> float:
        aspects: list[float] = []
        for item in items:
            try:
                from app.services.image_studio import probe_image_size

                width, height = probe_image_size(Path(item["path"]).read_bytes())
            except Exception:  # noqa: BLE001 - 尺寸未知就退回竖屏默认
                continue
            if width and height:
                aspects.append(width / height)
        if not aspects:
            return 0.65
        aspects.sort()
        middle = len(aspects) // 2
        median = aspects[middle] if len(aspects) % 2 else (aspects[middle - 1] + aspects[middle]) / 2
        return min(MAX_TILE_ASPECT, max(MIN_TILE_ASPECT, median))
