from __future__ import annotations

import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def _default_ffmpeg_probe(*, timeout: float = 10.0) -> dict[str, Any]:
    candidates: list[str] = []
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    try:
        import imageio_ffmpeg

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    candidates.extend(["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"])
    path = next((item for item in candidates if item and Path(item).is_file()), None)
    if not path:
        return {"available": False, "path": None, "version": None, "libass": False}
    version = ""
    try:
        result = subprocess.run(
            [path, "-version"], capture_output=True, text=True, timeout=timeout
        )
        version = (result.stdout or "").splitlines()[0].strip() if result.stdout else ""
    except Exception:
        version = ""
    libass = False
    try:
        result = subprocess.run(
            [path, "-hide_banner", "-h", "filter=subtitles"],
            capture_output=True, text=True, timeout=timeout,
        )
        text = f"{result.stdout}\n{result.stderr}".lower()
        libass = "unknown filter" not in text and "no such filter" not in text and "subtitles" in text
    except Exception:
        libass = False
    return {"available": True, "path": path, "version": version, "libass": libass}


def _default_say_probe(*, timeout: float = 20.0) -> dict[str, Any]:
    path = shutil.which("say")
    if not path:
        return {"available": False, "path": None, "chinese_voices": 0}
    try:
        result = subprocess.run(
            [path, "-v", "?"], capture_output=True, text=True, timeout=timeout
        )
    except Exception:
        return {"available": True, "path": path, "chinese_voices": 0}
    chinese = [
        line for line in (result.stdout or "").splitlines()
        if "zh_CN" in line or "zh_TW" in line or "zh_HK" in line
    ]
    return {"available": True, "path": path, "chinese_voices": len(chinese)}


class DiagnosticsService:
    """Real dependency checks for the local workstation, cached briefly."""

    CACHE_SECONDS = 30.0

    def __init__(
        self,
        *,
        settings: Any,
        store: Any,
        worker: Any,
        backup_scheduler: Any,
        media_gc: Any,
        usage: Any | None = None,
        ffmpeg_probe: Callable[..., dict[str, Any]] | None = None,
        say_probe: Callable[..., dict[str, Any]] | None = None,
        disk_usage_probe: Callable[..., Any] | None = None,
    ):
        self.settings = settings
        self.store = store
        self.worker = worker
        self.backup_scheduler = backup_scheduler
        self.media_gc = media_gc
        self.usage = usage
        self._ffmpeg_probe = ffmpeg_probe or _default_ffmpeg_probe
        self._say_probe = say_probe or _default_say_probe
        self._disk_usage = disk_usage_probe or shutil.disk_usage
        self._cache_at = 0.0
        self._cache: dict[str, Any] | None = None

    def snapshot(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cache is not None and now - self._cache_at < self.CACHE_SECONDS:
            return self._cache
        checks: dict[str, dict[str, Any]] = {
            "database": self._database_check(),
            "storage": self._storage_check(),
            "ffmpeg": self._ffmpeg_check(),
            "speech": self._speech_check(),
            "video_worker": self._worker_check(),
            "backup": self._backup_check(),
            "usage": self._usage_check(),
        }
        failed = [name for name, check in checks.items() if check["status"] == "failed"]
        warned = [name for name, check in checks.items() if check["status"] == "warn"]
        status = "failed" if failed else "degraded" if warned else "ok"
        payload = {
            "status": status,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "failed_checks": failed,
            "warning_checks": warned,
            "checks": checks,
        }
        self._cache = payload
        self._cache_at = now
        return payload

    def _database_check(self) -> dict[str, Any]:
        try:
            integrity = self.store.integrity_check()
            version = self.store.schema_version()
            size = Path(self.settings.database_path).stat().st_size
        except Exception as error:
            return {"status": "failed", "ok": False, "detail": str(error)}
        check = {
            "status": "ok" if integrity["ok"] else "failed",
            "ok": integrity["ok"],
            "detail": integrity["detail"],
            "schema_version": version,
            "size_bytes": size,
        }
        return check

    def _storage_check(self) -> dict[str, Any]:
        media = Path(self.settings.database_path).parent / "media"
        backups = Path(self.settings.database_path).parent / "backups"
        exists = media.is_dir()
        writable = os.access(media, os.W_OK) if exists else False
        free_bytes = total_bytes = 0
        try:
            usage = self._disk_usage(media if exists else media.parent)
            free_bytes, total_bytes = usage.free, usage.total
        except OSError:
            pass
        orphan_count = orphan_bytes = 0
        try:
            preview = self.media_gc.preview()
            orphan_count = preview["orphan_count"]
            orphan_bytes = preview["orphan_bytes"]
        except Exception:
            orphan_count = orphan_bytes = 0
        media_bytes = 0
        backup_count = 0
        backup_bytes = 0
        try:
            if exists:
                media_bytes = sum(
                    path.stat().st_size
                    for path in media.iterdir()
                    if path.is_file() and not path.is_symlink()
                )
            for path in backups.glob("agent-platform-backup-*.zip"):
                if path.is_file() and not path.is_symlink():
                    backup_count += 1
                    backup_bytes += path.stat().st_size
        except OSError:
            media_bytes = backup_count = backup_bytes = 0
        status = "ok" if exists and writable else "failed"
        if status == "ok" and total_bytes and free_bytes / total_bytes < 0.05:
            status = "warn"
        return {
            "status": status,
            "path": str(media),
            "exists": exists,
            "writable": writable,
            "free_gb": round(free_bytes / 1024**3, 2),
            "total_gb": round(total_bytes / 1024**3, 2),
            "orphan_count": orphan_count,
            "orphan_bytes": orphan_bytes,
            "media_bytes": media_bytes,
            "backup_count": backup_count,
            "backup_bytes": backup_bytes,
            "free_ratio": round(free_bytes / total_bytes, 4) if total_bytes else None,
            "backup_warn_ratio": 0.05,
            "backup_block_ratio": 0.02,
        }

    def _ffmpeg_check(self) -> dict[str, Any]:
        try:
            probe = self._ffmpeg_probe()
        except Exception as error:
            return {"status": "warn", "available": False, "detail": str(error)}
        if not probe.get("available"):
            return {"status": "warn", "available": False, "detail": "未找到 ffmpeg，视频合成不可用。"}
        status = "ok" if probe.get("libass") else "warn"
        return {
            "status": status,
            "available": True,
            "path": probe.get("path"),
            "version": probe.get("version"),
            "libass": bool(probe.get("libass")),
            "detail": None if probe.get("libass") else "当前 ffmpeg 缺少 libass，字幕烧录会改用备用二进制或跳过。",
        }

    def _speech_check(self) -> dict[str, Any]:
        try:
            probe = self._say_probe()
        except Exception as error:
            return {"status": "warn", "available": False, "detail": str(error)}
        if not probe.get("available"):
            return {"status": "warn", "available": False, "detail": "未找到 say，旁白生成不可用。"}
        voices = int(probe.get("chinese_voices") or 0)
        return {
            "status": "ok" if voices else "warn",
            "available": True,
            "path": probe.get("path"),
            "chinese_voices": voices,
            "detail": None if voices else "未检测到中文音色，旁白可能退化为默认英文语音。",
        }

    def _worker_check(self) -> dict[str, Any]:
        heartbeat = self.worker.heartbeat
        counts: dict[str, int] = {}
        for status in ("queued", "submitting", "polling", "interrupted"):
            try:
                counts[status] = len(self.store.list_video_jobs({status}))
            except Exception:
                counts[status] = 0
        running = bool(heartbeat.get("running"))
        return {
            "status": "ok" if running else "warn",
            "running": running,
            "cycles": heartbeat.get("cycles"),
            "last_cycle_at": heartbeat.get("last_cycle_at"),
            "last_reap_at": heartbeat.get("last_reap_at"),
            "lease_seconds": heartbeat.get("lease_seconds"),
            "queue": counts,
        }

    def _backup_check(self) -> dict[str, Any]:
        try:
            status = self.backup_scheduler.status()
        except Exception as error:
            return {"status": "warn", "detail": str(error)}
        check_status = "ok"
        if not status.get("enabled"):
            check_status = "warn"
        elif status.get("last_error"):
            check_status = "warn"
        return {
            "status": check_status,
            "enabled": status.get("enabled"),
            "running": status.get("running"),
            "interval_hours": status.get("interval_hours"),
            "retention": status.get("retention"),
            "last_run_at": status.get("last_run_at"),
            "last_error": status.get("last_error"),
            "next_run_at": status.get("next_run_at"),
            "backup_count": status.get("backup_count"),
            "total_bytes": status.get("total_bytes"),
            "detail": None if status.get("enabled") else "未启用定时备份，建议设置 BACKUP_INTERVAL_HOURS。",
        }

    def _usage_check(self) -> dict[str, Any]:
        if self.usage is None:
            return {"status": "ok"}
        try:
            summary = self.usage.summary(limit=1)
        except Exception as error:
            return {"status": "warn", "detail": str(error)}
        return {
            "status": "ok",
            "daily_media_limit": summary.get("daily_media_limit"),
            "media_calls_today": summary.get("media_calls_today"),
            "media_calls_remaining_today": summary.get("media_calls_remaining_today"),
        }
