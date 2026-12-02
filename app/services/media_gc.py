from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from app.store import ProjectStore


DEFAULT_MIN_AGE_HOURS = 24.0


class MediaGarbageCollector:
    """Find and remove media files that no stored payload references anymore."""

    def __init__(
        self,
        store: ProjectStore,
        media_directory: Path,
        *,
        min_age_hours: float = DEFAULT_MIN_AGE_HOURS,
    ):
        self.store = store
        self.media_directory = Path(media_directory)
        self.min_age_hours = max(0.0, float(min_age_hours))

    def _scan(self) -> dict[str, Any]:
        referenced = self.store.list_media_references()
        orphans: list[dict[str, Any]] = []
        protected_recent = 0
        total_files = 0
        if self.media_directory.is_dir():
            for path in self.media_directory.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                total_files += 1
                if path.name in referenced:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                age_hours = max(0.0, (time.time() - stat.st_mtime) / 3600.0)
                if age_hours < self.min_age_hours:
                    protected_recent += 1
                    continue
                orphans.append({
                    "name": path.name,
                    "bytes": stat.st_size,
                    "age_hours": round(age_hours, 1),
                })
        orphans.sort(key=lambda item: item["bytes"], reverse=True)
        return {
            "media_directory": str(self.media_directory),
            "min_age_hours": self.min_age_hours,
            "total_files": total_files,
            "referenced_count": len(referenced),
            "protected_recent": protected_recent,
            "orphans": orphans,
            "orphan_count": len(orphans),
            "orphan_bytes": sum(item["bytes"] for item in orphans),
        }

    def preview(self) -> dict[str, Any]:
        return self._scan()

    def delete(self, names: list[str]) -> dict[str, Any]:
        allowed = {
            item["name"]: item
            for item in self._scan()["orphans"]
        }
        deleted: list[str] = []
        skipped: list[str] = []
        freed = 0
        errors: list[dict[str, str]] = []
        for name in dict.fromkeys(names):
            if Path(name).name != name or name not in allowed:
                skipped.append(name)
                continue
            path = self.media_directory / name
            removed_size = 0

            def unlink_if_still_orphan() -> bool:
                nonlocal removed_size
                if path.is_symlink() or not path.is_file():
                    return False
                stat = path.stat()
                age_hours = max(0.0, (time.time() - stat.st_mtime) / 3600.0)
                if age_hours < self.min_age_hours:
                    return False
                removed_size = stat.st_size
                path.unlink()
                return True

            try:
                if not self.store.delete_media_file_if_unreferenced(name, unlink_if_still_orphan):
                    skipped.append(name)
                    continue
            except OSError as error:
                errors.append({"name": name, "error": str(error)})
                continue
            deleted.append(name)
            freed += removed_size
        return {
            "deleted": deleted,
            "skipped": skipped,
            "errors": errors,
            "freed_bytes": freed,
            "remaining_orphans": self._scan()["orphan_count"],
        }
