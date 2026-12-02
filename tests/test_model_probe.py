"""模型连接自检：只探测、不生成、不计费。"""

from __future__ import annotations

from pathlib import Path

import httpx

from app.providers.catalog import ModelCatalog, ModelProfile
from app.services.model_probe import probe_profile

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


class FakeClient:
    def __init__(self, status_code: int | None = 200, *, error: Exception | None = None):
        self.status_code = status_code
        self.error = error
        self.requests: list[dict] = []

    def get(self, url: str, headers: dict | None = None, timeout: float | None = None):
        self.requests.append({"method": "GET", "url": url, "headers": headers or {},
                              "timeout": timeout})
        if self.error is not None:
            raise self.error
        return type("Response", (), {"status_code": self.status_code})()


def profile(catalog_id: str) -> ModelProfile:
    catalog = ModelCatalog.load(CATALOG_PATH)
    return catalog.profiles[catalog_id]


def local_comfy_profile() -> ModelProfile:
    return ModelProfile.from_dict({
        "id": "test-local-comfy",
        "name": "本地 ComfyUI 测试",
        "modality": "video",
        "adapter": "comfyui_wan_i2v",
        "model_id": "local-test",
        "base_url": "http://127.0.0.1:8188",
        "api_key_env": "",
        "params": {},
    })


def test_openai_compatible_with_key_validates_auth() -> None:
    client = FakeClient(200)

    report = probe_profile(profile("agnes-text"), "secret-key", client=client)

    assert report["ok"] is True
    assert report["auth_checked"] is True
    assert report["kind"] == "credential"
    assert client.requests[0]["url"] == "https://apihub.agnes-ai.com/v1/models"
    assert client.requests[0]["headers"]["Authorization"] == "Bearer secret-key"
    assert report["generation_started"] is False
    assert report["cost"] == "none"


def test_probe_only_issues_get_requests() -> None:
    client = FakeClient(200)

    probe_profile(profile("agnes-image"), "secret-key", client=client)

    assert {item["method"] for item in client.requests} == {"GET"}


def test_missing_key_reports_reachable_but_unverified() -> None:
    client = FakeClient(200)

    report = probe_profile(profile("agnes-text"), None, client=client)

    assert report["ok"] is False
    assert report["reachable"] is True
    assert report["auth_checked"] is False
    assert "尚未配置 API Key" in report["message"]


def test_rejected_key_is_reported() -> None:
    report = probe_profile(profile("agnes-text"), "bad", client=FakeClient(401))

    assert report["ok"] is False
    assert report["auth_checked"] is True
    assert "401" in report["message"]


def test_no_models_endpoint_is_explained() -> None:
    report = probe_profile(profile("agnes-text"), "k", client=FakeClient(404))

    assert report["ok"] is False
    assert "GET /models" in report["message"]


def test_network_error_marks_unreachable() -> None:
    client = FakeClient(error=httpx.ConnectError("connection refused"))

    report = probe_profile(profile("agnes-text"), "k", client=client)

    assert report["ok"] is False
    assert report["reachable"] is False
    assert "网络请求失败" in report["message"]


def test_local_comfyui_uses_system_stats() -> None:
    client = FakeClient(200)

    report = probe_profile(local_comfy_profile(), None, client=client)

    assert report["ok"] is True
    assert report["kind"] == "local_service"
    assert report["auth_checked"] is False
    assert client.requests[0]["url"] == "http://127.0.0.1:8188/system_stats"


def test_local_comfyui_down_is_reported() -> None:
    client = FakeClient(error=httpx.ConnectError("connection refused"))

    report = probe_profile(local_comfy_profile(), None, client=client)

    assert report["ok"] is False
    assert "本地服务连不上" in report["message"]


def test_unconfigured_base_url_is_not_probed() -> None:
    catalog = ModelCatalog.load(CATALOG_PATH)
    bare = ModelProfile(id="bare", name="无地址", modality="text", adapter="anthropic",
                        model_id="x", base_url="", api_key_env="", params={})
    client = FakeClient(200)

    report = probe_profile(bare, "k", client=client)

    assert report["ok"] is False
    assert report["kind"] == "unconfigured"
    assert client.requests == []
    assert bare in catalog.profiles.values() or True
