from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import re
import threading
from typing import Any
from uuid import uuid4

from app.store import ProjectStore

MEDIA_MODALITIES = {"image", "video", "audio"}
_ERROR_DETAIL_LIMIT = 600
_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|client[-_ ]?secret|authorization|password)(\s*[:=]\s*)(?:bearer\s+)?([\"']?)[^\s\"',;}]+"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b(?:sk|xai)-[A-Za-z0-9_-]{12,}\b", re.IGNORECASE), "[REDACTED_KEY]"),
)


def sanitize_error_detail(value: Any) -> str | None:
    """Keep a short diagnostic message, never request bodies or obvious credentials."""
    if value is None:
        return None
    detail = " ".join(str(value).split())
    if not detail:
        return None
    for pattern, replacement in _SECRET_PATTERNS:
        detail = pattern.sub(replacement, detail)
    return detail[:_ERROR_DETAIL_LIMIT]


def usage_error_fields(error: BaseException) -> dict[str, Any]:
    """Extract safe provider diagnostics through wrapped exception chains."""
    status_code = None
    request_id = None
    detail = None
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        status_code = status_code or getattr(current, "provider_status_code", None) or getattr(current, "status_code", None)
        request_id = request_id or getattr(current, "provider_request_id", None) or getattr(current, "request_id", None)
        detail = detail or getattr(current, "diagnostic_detail", None)
        if status_code is None:
            match = re.search(r"\bHTTP\s+(\d{3})\b", str(current), re.IGNORECASE)
            if match:
                status_code = int(match.group(1))
        if request_id is None:
            match = re.search(
                r"(?i)\b(?:x-request-id|request[_ -]?id|trace[_ -]?id)\s*[:=]\s*([A-Za-z0-9._:-]{4,})",
                str(current),
            )
            if match:
                request_id = match.group(1)
        current = current.__cause__ or current.__context__
    return {
        "provider_status_code": int(status_code) if status_code is not None else None,
        "provider_request_id": sanitize_error_detail(request_id),
        "error_detail": sanitize_error_detail(detail or error),
    }


class UsageLimitExceeded(RuntimeError):
    pass


class UsageService:
    def __init__(self, store: ProjectStore, daily_media_limit: int = 0):
        self.store = store
        self.daily_media_limit = max(0, int(daily_media_limit))
        self._limit_lock = threading.Lock()

    @staticmethod
    def _utc_now() -> datetime:
        return datetime.now(timezone.utc)

    def today_count(self) -> int:
        now = self._utc_now()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        return self.store.count_usage_events_since(start, modalities=MEDIA_MODALITIES)

    def ensure_media_allowed(self) -> None:
        if not self.daily_media_limit:
            return
        used = self.today_count()
        if used >= self.daily_media_limit:
            raise UsageLimitExceeded(
                f"已达到本地每日媒体生成上限（{self.daily_media_limit} 次）；本次未提交给供应商。"
            )

    def begin_media_call(
        self,
        *,
        project_id: str | None,
        modality: str,
        model_id: str | None,
        operation: str,
        event_id: str | None = None,
        created_at: str | None = None,
        status: str = "started",
        resolution: str | None = None,
        resolves_event_id: str | None = None,
    ) -> dict[str, Any]:
        if modality not in MEDIA_MODALITIES:
            raise ValueError("媒体用量只能使用 image/video/audio 模态。")
        with self._limit_lock:
            self.ensure_media_allowed()
            return self.record(
                project_id=project_id,
                modality=modality,
                model_id=model_id,
                operation=operation,
                status=status,
                resolution=resolution,
                resolves_event_id=resolves_event_id,
                event_id=event_id,
                created_at=created_at,
            )

    def record(
        self,
        *,
        project_id: str | None,
        modality: str,
        model_id: str | None,
        operation: str,
        status: str,
        duration_ms: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost: float | None = None,
        error_category: str | None = None,
        error_detail: str | None = None,
        provider_status_code: int | None = None,
        provider_request_id: str | None = None,
        provider_task_id: str | None = None,
        resolution: str | None = None,
        resolves_event_id: str | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        event = {
            "id": event_id or str(uuid4()),
            "project_id": project_id,
            "created_at": created_at or self._utc_now().isoformat(),
            "modality": modality,
            "model_id": model_id,
            "operation": operation,
            "status": status,
            "duration_ms": max(0, int(duration_ms)) if duration_ms is not None else None,
            "input_tokens": max(0, int(input_tokens)) if input_tokens is not None else None,
            "output_tokens": max(0, int(output_tokens)) if output_tokens is not None else None,
            "cost": float(cost) if cost is not None else None,
            "error_category": error_category,
            "error_detail": sanitize_error_detail(error_detail),
            "provider_status_code": int(provider_status_code) if provider_status_code is not None else None,
            "provider_request_id": sanitize_error_detail(provider_request_id),
            "provider_task_id": provider_task_id,
        }
        if resolution:
            event["resolution"] = resolution
        if resolves_event_id:
            event["resolves_event_id"] = resolves_event_id
        return self.store.record_usage_event(event)

    def summary(self, *, limit: int = 100) -> dict[str, Any]:
        events = self.store.list_usage_events(limit=limit)
        grouped: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(
            lambda: {
                "modality": "",
                "model_id": "",
                "operation": "",
                "calls": 0,
                "succeeded": 0,
                "failed": 0,
                "uncertain": 0,
                "duration_ms": 0,
                "known_cost": 0.0,
                "cost_events": 0,
                "input_tokens": 0,
                "output_tokens": 0,
            }
        )
        for event in events:
            key = (event.get("modality", "unknown"), event.get("model_id") or "unknown", event.get("operation", "unknown"))
            row = grouped[key]
            row.update({"modality": key[0], "model_id": key[1], "operation": key[2]})
            if event.get("status") not in {"cancelled", "blocked_limit"}:
                row["calls"] += 1
            if event.get("status") in {"succeeded", "completed", "ready"}:
                row["succeeded"] += 1
            elif event.get("status") == "uncertain":
                row["uncertain"] += 1
            elif event.get("status") in {"failed", "timed_out", "stalled", "interrupted"}:
                row["failed"] += 1
            row["duration_ms"] += int(event.get("duration_ms") or 0)
            row["input_tokens"] += int(event.get("input_tokens") or 0)
            row["output_tokens"] += int(event.get("output_tokens") or 0)
            if event.get("cost") is not None:
                row["known_cost"] += float(event["cost"])
                row["cost_events"] += 1
        rows = sorted(grouped.values(), key=lambda item: (item["modality"], item["model_id"], item["operation"]))
        today_count = self.today_count()
        return {
            "daily_media_limit": self.daily_media_limit,
            "media_calls_today": today_count,
            "media_calls_remaining_today": max(0, self.daily_media_limit - today_count) if self.daily_media_limit else None,
            "events": events,
            "totals": rows,
        }
