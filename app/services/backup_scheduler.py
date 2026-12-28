from __future__ import annotations

import json
import logging
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from app.services.backup import BackupError, create_backup_archive, prune_backup_archives


logger = logging.getLogger(__name__)

BACKUP_NAME_FORMAT = "%Y%m%dT%H%M%S%fZ"
STATE_FILENAME = "backup-state.json"


class BackupScheduler:
    """Periodic database + media snapshots with retention pruning."""

    def __init__(
        self,
        database_path: Path,
        media_directory: Path,
        backup_directory: Path,
        *,
        interval_hours: int = 24,
        retention: int = 7,
        clock: Callable[[], datetime] | None = None,
        disk_usage: Callable[[Path], Any] | None = None,
        minimum_free_ratio: float = 0.01,
    ):
        self.database_path = Path(database_path)
        self.media_directory = Path(media_directory)
        self.backup_directory = Path(backup_directory)
        self.interval_hours = max(0, int(interval_hours))
        self.retention = max(1, int(retention))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._disk_usage = disk_usage or shutil.disk_usage
        self.minimum_free_ratio = min(1.0, max(0.0, float(minimum_free_ratio)))
        self._state_path = self.backup_directory / STATE_FILENAME
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.interval_hours > 0

    def _adaptive_retention(self, free_ratio: float) -> int:
        """磁盘吃紧时临时收紧保留份数，优先保住最新快照而不是直接放弃备份。"""
        if free_ratio < 0.02:
            return min(self.retention, 1)
        if free_ratio < 0.05:
            return min(self.retention, 2)
        if free_ratio < 0.10:
            return min(self.retention, 3)
        return self.retention

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="backup-scheduler",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self.due():
                    self.run_once()
            except Exception:
                logger.exception("Scheduled backup failed")
            self._stop.wait(timeout=300)

    def _read_state(self) -> dict[str, Any]:
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_state(self, state: dict[str, Any]) -> None:
        self.backup_directory.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self._state_path)

    def _list_backups(self) -> list[dict[str, Any]]:
        if not self.backup_directory.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(self.backup_directory.glob("agent-platform-backup-*.zip"), reverse=True):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                items.append({
                    "name": path.name,
                    "bytes": path.stat().st_size,
                    "created_at": datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                })
            except OSError:
                continue
        return items

    def _next_run_at(self, state: dict[str, Any]) -> str | None:
        if not self.enabled:
            return None
        last = state.get("last_run_at")
        if not last:
            return None
        try:
            base = datetime.fromisoformat(str(last))
        except ValueError:
            return None
        return (base + timedelta(hours=self.interval_hours)).isoformat()

    def due(self, *, now: datetime | None = None) -> bool:
        if not self.enabled:
            return False
        next_run = self._next_run_at(self._read_state())
        if next_run is None:
            return True
        return datetime.fromisoformat(next_run) <= (now or self._clock())

    def status(self) -> dict[str, Any]:
        state = self._read_state()
        backups = self._list_backups()
        next_run_at = self._next_run_at(state)
        if next_run_at is None and self.enabled and not state.get("last_error"):
            next_run_at = self._clock().isoformat()
        return {
            "enabled": self.enabled,
            "running": self.is_running,
            "interval_hours": self.interval_hours,
            "retention": self.retention,
            "backup_directory": str(self.backup_directory),
            "last_run_at": state.get("last_run_at"),
            "last_attempt_at": state.get("last_attempt_at"),
            "last_error": state.get("last_error"),
            "last_backup": state.get("last_backup"),
            "next_run_at": next_run_at,
            "backup_count": len(backups),
            "total_bytes": sum(item["bytes"] for item in backups),
            "backups": backups[:20],
        }

    def run_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        moment = now or self._clock()
        with self._lock:
            self.backup_directory.mkdir(parents=True, exist_ok=True)
            attempted_at = moment.isoformat()
            try:
                usage = self._disk_usage(self.backup_directory)
                free_ratio = float(usage.free) / float(usage.total) if usage.total else 0.0
            except (OSError, TypeError, ValueError, ZeroDivisionError) as exc:
                state = self._read_state()
                state.update({"last_attempt_at": attempted_at, "last_error": str(exc)})
                self._write_state(state)
                raise BackupError(f"无法检查备份磁盘剩余空间：{exc}") from exc
            # 磁盘吃紧时先清理旧备份，尽量保住最新快照；仍在安全线以下才放弃备份。
            keep = self._adaptive_retention(free_ratio)
            pruned_before: list[str] = []
            if keep < len(self._list_backups()):
                try:
                    pruned_before = list(
                        prune_backup_archives(
                            self.backup_directory, keep=keep, dry_run=False
                        ).get("removed", [])
                    )
                    usage = self._disk_usage(self.backup_directory)
                    free_ratio = float(usage.free) / float(usage.total) if usage.total else 0.0
                    keep = self._adaptive_retention(free_ratio)
                except (BackupError, OSError, TypeError, ValueError, ZeroDivisionError):
                    logger.exception("Emergency backup pruning failed")
            # The reported ratio is rounded for humans; keep the boundary
            # non-blocking so a machine at ~5.0% does not fail spuriously.
            if round(free_ratio, 4) < self.minimum_free_ratio:
                pruned_note = (
                    f"已清理 {len(pruned_before)} 个旧备份，仍"
                    if pruned_before else "已跳过本次备份，"
                )
                message = (
                    f"磁盘剩余空间不足（{free_ratio:.1%}，安全阈值 "
                    f"{self.minimum_free_ratio:.1%}），{pruned_note}"
                    "请先释放空间。"
                )
                state = self._read_state()
                state.update({
                    "last_attempt_at": attempted_at,
                    "last_error": message,
                    "disk_free_ratio": round(free_ratio, 4),
                    "pruned": pruned_before,
                })
                self._write_state(state)
                raise BackupError(message)
            name = f"agent-platform-backup-{moment.strftime(BACKUP_NAME_FORMAT)}.zip"
            target = self.backup_directory / name
            counter = 1
            while target.exists():
                target = self.backup_directory / name.replace(".zip", f"-{counter}.zip")
                counter += 1
            try:
                manifest = create_backup_archive(self.database_path, self.media_directory, target)
            except Exception as exc:
                state = self._read_state()
                state.update({"last_attempt_at": attempted_at, "last_error": str(exc)})
                self._write_state(state)
                raise
            removed: list[str] = list(pruned_before)
            try:
                removed.extend(
                    prune_backup_archives(
                        self.backup_directory, keep=keep, dry_run=False
                    ).get("removed", [])
                )
            except BackupError:
                logger.exception("Backup retention pruning failed")
            state = {
                "last_run_at": attempted_at,
                "last_attempt_at": attempted_at,
                "last_backup": {
                    "name": target.name,
                    "bytes": target.stat().st_size,
                    "path": str(target),
                    "manifest": manifest if isinstance(manifest, dict) else None,
                },
                "last_error": None,
                "pruned": removed,
            }
            self._write_state(state)
            return {"backup": state["last_backup"], "pruned": removed, "status": self.status()}
