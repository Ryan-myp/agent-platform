"""本机背景音乐库：只管理放在 data/bgm 里的音频文件，不上传任何在线服务。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
MAX_BGM_BYTES = 24 * 1024 * 1024
MIN_BGM_SECONDS = 3.0
MAX_BGM_SECONDS = 900.0
MAX_TRACKS = 40
PROBE_TIMEOUT_SECONDS = 60
DURATION = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class BgmError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_name(filename: str) -> str:
    name = Path(str(filename or "bgm")).name
    name = CONTROL_CHARS.sub("", name).strip() or "bgm"
    return name[:80]


class BgmService:
    """列出 / 导入 / 删除本机背景音乐，并给出真实时长供合成使用。"""

    def __init__(
        self,
        directory: Path,
        *,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.index_path = self.directory / "index.json"
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self._lock = threading.Lock()

    # ---- 内部工具 ----
    def _ffmpeg(self) -> str:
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
        except (ImportError, RuntimeError, OSError):
            pass
        raise BgmError("本机未找到 FFmpeg，无法读取背景音乐时长。", 503)

    def _load(self) -> list[dict[str, Any]]:
        if not self.index_path.is_file():
            return []
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        tracks = data.get("tracks") if isinstance(data, dict) else None
        return [item for item in (tracks or []) if isinstance(item, dict)]

    def _save(self, tracks: list[dict[str, Any]]) -> None:
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tracks": tracks}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def _probe_duration(self, path: Path) -> float:
        ffmpeg = self._ffmpeg()
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as error:
            raise BgmError(f"读取背景音乐失败：{error}", 502) from error
        match = DURATION.search(result.stderr or "")
        if not match:
            raise BgmError("这个文件无法解码为音频，请换 MP3 / WAV / M4A / FLAC。", 415)
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    # ---- 对外接口 ----
    def list_tracks(self) -> list[dict[str, Any]]:
        tracks = [item for item in self._load() if self.path_for(str(item.get("id") or ""))]
        tracks.sort(key=lambda item: str(item.get("uploaded_at") or ""), reverse=True)
        return tracks

    def path_for(self, track_id: str) -> Path | None:
        for item in self._load():
            if str(item.get("id")) != str(track_id):
                continue
            path = self.directory / f"{item['id']}{item.get('suffix') or ''}"
            return path if path.is_file() else None
        return None

    def save_track(self, filename: str, content: bytes) -> dict[str, Any]:
        name = _clean_name(filename)
        suffix = Path(name).suffix.lower()
        if suffix not in AUDIO_SUFFIXES:
            raise BgmError(
                "只支持 MP3 / WAV / M4A / AAC / FLAC / OGG 音频。", 415
            )
        if not content:
            raise BgmError("上传的音频是空文件。", 422)
        if len(content) > MAX_BGM_BYTES:
            raise BgmError(f"背景音乐最大 {MAX_BGM_BYTES // (1024 * 1024)} MiB。", 413)
        with self._lock:
            tracks = self._load()
            if len(tracks) >= MAX_TRACKS:
                raise BgmError(f"背景音乐最多保留 {MAX_TRACKS} 首，请先删除不用的。", 413)
            track_id = uuid.uuid4().hex
            target = self.directory / f"{track_id}{suffix}"
            target.write_bytes(content)
            try:
                duration = self._probe_duration(target)
                if duration < MIN_BGM_SECONDS:
                    raise BgmError(f"背景音乐至少 {MIN_BGM_SECONDS:.0f} 秒。", 422)
                if duration > MAX_BGM_SECONDS:
                    raise BgmError(
                        f"背景音乐最长 {MAX_BGM_SECONDS / 60:.0f} 分钟，超长素材请先剪辑。", 422
                    )
            except BgmError:
                target.unlink(missing_ok=True)
                raise
            except Exception:
                target.unlink(missing_ok=True)
                raise
            record = {
                "id": track_id,
                "name": name,
                "suffix": suffix,
                "size_bytes": len(content),
                "duration_seconds": round(duration, 2),
                "uploaded_at": _utc_now(),
            }
            tracks.append(record)
            self._save(tracks)
            return record

    def delete_track(self, track_id: str) -> None:
        with self._lock:
            tracks = self._load()
            kept = [item for item in tracks if str(item.get("id")) != str(track_id)]
            if len(kept) == len(tracks):
                raise BgmError("找不到这首背景音乐。", 404)
            for item in tracks:
                if str(item.get("id")) == str(track_id):
                    (self.directory / f"{item['id']}{item.get('suffix') or ''}").unlink(missing_ok=True)
            self._save(kept)
