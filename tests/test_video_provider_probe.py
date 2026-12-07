"""视频供应商只读诊断测试：不发真实请求、不提交任何生成任务。"""

from __future__ import annotations

import httpx

from app.services.video_provider_probe import probe_video_provider


class StubClient:
    def __init__(self, routes: dict[str, tuple[int, object]]):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        status, payload = self.routes.get(url, (404, {"error": "not found"}))
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))


def test_probe_reports_models_and_task_read_only():
    client = StubClient({
        "https://aixinghuo.net/v1/models": (
            200, {"data": [{"id": "grok-imagine-video-T"}]}
        ),
        "https://aixinghuo.net/v1/video/generations/task_1": (
            200, {"data": {
                "task_id": "task_1", "status": "SUCCESS", "progress": "100%",
                "group": "grok-video-saver", "channel_id": 82, "quota": 280000,
            }}
        ),
    })
    report = probe_video_provider(
        base_url="https://aixinghuo.net/v1", api_key="k", recent_task_id="task_1",
        client=client,
    )
    assert report["reachable"] is True
    assert report["models"] == ["grok-imagine-video-T"]
    assert report["task"]["status"] == "SUCCESS"
    assert report["task"]["quota"] == 280000
    assert report["generation_started"] is False
    assert report["cost"] == "none"
    assert all(url.startswith("https://aixinghuo.net/v1/") for url in client.calls)
    assert len(client.calls) == 2


def test_probe_without_task_only_checks_models():
    client = StubClient({
        "https://aixinghuo.net/v1/models": (200, {"data": []}),
    })
    report = probe_video_provider(
        base_url="https://aixinghuo.net", api_key="k", client=client,
    )
    assert report["reachable"] is True
    assert report["task"] is None
    assert len(client.calls) == 1


def test_probe_handles_auth_failure():
    client = StubClient({
        "https://aixinghuo.net/v1/models": (401, {"error": "unauthorized"}),
    })
    report = probe_video_provider(
        base_url="https://aixinghuo.net", api_key="bad", client=client,
    )
    assert report["reachable"] is False
    assert report["models_status"] == 401
    assert any("鉴权失败" in note for note in report["notes"])


def test_probe_without_key_does_not_call_network():
    client = StubClient({})
    report = probe_video_provider(
        base_url="https://aixinghuo.net", api_key=None, client=client,
    )
    assert report["reachable"] is False
    assert client.calls == []


def test_probe_network_error_degrades_gracefully():
    class BrokenClient:
        def get(self, *args, **kwargs):
            raise httpx.ConnectError("offline")

    report = probe_video_provider(
        base_url="https://aixinghuo.net", api_key="k", client=BrokenClient(),
    )
    assert report["reachable"] is False
    assert report["models_status"] is None
    assert any("连不上" in note for note in report["notes"])
