"""批量导出：把多个项目的制作交付包打成一个 ZIP，便于一次性归档或多项目交付。

设计取舍：
- 每个项目仍复用单项目的交付包逻辑，避免两套打包口径。
- 某个项目打包失败（例如还没有成片）不影响其他项目，失败原因写进 `manifest.json`。
- 全部失败才整体报错，避免用户拿到一个空包却以为成功了。
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.delivery import DeliveryPackageError, DeliveryService
from app.store import ProjectStore


class BatchExportError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


MAX_BATCH_PROJECTS = 12


def _safe_name(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", value or "").strip("-")
    return (cleaned or fallback)[:40]


class BatchExportService:
    def __init__(self, store: ProjectStore, delivery: DeliveryService):
        self.store = store
        self.delivery = delivery

    def build(self, project_ids: Iterable[Any], output_path: Path) -> dict[str, Any]:
        ids: list[str] = []
        for raw in project_ids or []:
            value = str(raw or "").strip()
            if value and value not in ids:
                ids.append(value)
        if not ids:
            raise BatchExportError("请先选择要导出的项目。", 422)
        if len(ids) > MAX_BATCH_PROJECTS:
            raise BatchExportError(f"一次最多导出 {MAX_BATCH_PROJECTS} 个项目。", 422)

        staging = Path(tempfile.mkdtemp(prefix="agent-platform-batch-"))
        packaged: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        used_names: set[str] = set()
        try:
            for project_id in ids:
                project = self.store.get(project_id)
                if not project:
                    failed.append({"project_id": project_id, "title": "已删除项目",
                                   "error": "找不到这个项目。"})
                    continue
                title = str(project.get("title") or "未命名项目")
                package_path = staging / f"{project_id[:12]}.zip"
                try:
                    self.delivery.create_package(project_id, package_path)
                except DeliveryPackageError as error:
                    failed.append({"project_id": project_id, "title": title, "error": str(error)})
                    continue
                base = f"{_safe_name(title, 'project')}-{project_id[:8]}"
                name = f"{base}.zip"
                suffix = 2
                while name in used_names:
                    name = f"{base}-{suffix}.zip"
                    suffix += 1
                used_names.add(name)
                final_video = ((project.get("workflow") or {}).get("video") or {}).get("final_video") or {}
                packaged.append({
                    "project_id": project_id,
                    "title": title,
                    "entry": name,
                    "path": package_path,
                    "size_bytes": package_path.stat().st_size,
                    "final_video_url": final_video.get("asset_url"),
                })

            if not packaged:
                reasons = "；".join(f"{item['title']}：{item['error']}" for item in failed[:3])
                raise BatchExportError(f"所选项目都无法导出交付包。{reasons}", 422)

            manifest = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "requested_count": len(ids),
                "packaged_count": len(packaged),
                "failed_count": len(failed),
                "packaged": [{key: value for key, value in item.items() if key != "path"}
                             for item in packaged],
                "failed": failed,
                "note": "每个 .zip 都是单项目的制作交付包（人读文档 + 成片 + 审阅历史），不用于恢复或导入。",
            }
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for item in packaged:
                    archive.write(item["path"], arcname=item["entry"])
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                )
            manifest["output_size_bytes"] = output_path.stat().st_size
            return manifest
        finally:
            shutil.rmtree(staging, ignore_errors=True)
