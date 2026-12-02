from __future__ import annotations

import httpx

from app.providers.text import OpenAICompatibleTextProvider, ProviderHTTPError
from app.services.usage import UsageService, sanitize_error_detail, usage_error_fields


def test_provider_http_error_captures_status_request_id_and_detail() -> None:
    request = httpx.Request("POST", "https://text.example/chat/completions")
    response = httpx.Response(
        400,
        request=request,
        headers={"x-request-id": "req-abc-123"},
        json={"error": {"message": "unknown model"}},
    )

    try:
        OpenAICompatibleTextProvider._raise_for_response(response)
    except ProviderHTTPError as error:
        fields = usage_error_fields(error)
    else:
        raise AssertionError("expected provider HTTP error")

    assert fields == {
        "provider_status_code": 400,
        "provider_request_id": "req-abc-123",
        "error_detail": "unknown model",
    }


def test_diagnostics_follow_wrapped_exception_and_redact_secrets() -> None:
    cause = ProviderHTTPError(
        "HTTP 400: invalid api_key=supersecretvalue",
        status_code=400,
        request_id="req-123",
        diagnostic_detail="invalid api_key=supersecretvalue",
    )
    wrapper = RuntimeError("text request failed")
    wrapper.__cause__ = cause

    fields = usage_error_fields(wrapper)

    assert fields["provider_status_code"] == 400
    assert fields["provider_request_id"] == "req-123"
    assert "supersecretvalue" not in fields["error_detail"]
    assert "[REDACTED]" in fields["error_detail"]


def test_usage_record_persists_sanitized_provider_diagnostics() -> None:
    class MemoryStore:
        events = []

        def record_usage_event(self, event):
            self.events.insert(0, dict(event))
            return event

    store = MemoryStore()
    usage = UsageService(store, daily_media_limit=0)
    usage.record(
        project_id=None, modality="text", model_id="agnes-text", operation="chat",
        status="failed", error_category="provider_error", error_detail="bad api_key=supersecretvalue",
        provider_status_code=400, provider_request_id="req-safe-1",
    )

    event = store.events[0]
    assert event["provider_status_code"] == 400
    assert event["provider_request_id"] == "req-safe-1"
    assert "supersecretvalue" not in event["error_detail"]
    assert "[REDACTED]" in event["error_detail"]


def test_usage_summary_reports_uncertain_calls_separately_from_failures() -> None:
    class MemoryStore:
        events = [{
            "id": "uncertain-1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "modality": "image",
            "model_id": "agnes-image",
            "operation": "image_studio.generate",
            "status": "uncertain",
            "cost": None,
        }]

        def list_usage_events(self, limit=100):
            return self.events[:limit]

        def count_usage_events_since(self, _start, modalities=None):
            return sum(event["modality"] in modalities for event in self.events)

    summary = UsageService(MemoryStore()).summary()
    row = summary["totals"][0]
    assert row["calls"] == 1
    assert row["succeeded"] == 0
    assert row["failed"] == 0
    assert row["uncertain"] == 1


def test_sanitize_error_detail_removes_bearer_tokens_and_limits_length() -> None:
    detail = sanitize_error_detail("Authorization: Bearer abc.def.ghi " + "x" * 1000)
    assert detail is not None
    assert "abc.def.ghi" not in detail
    assert "Authorization: [REDACTED]" in detail
    assert len(detail) == 600
