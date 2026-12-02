"""模型连接自检：只做鉴权与可达性探测，绝不起生成任务，因此不产生费用。

对不同类型的 profile 做各自最省的一份探测：
- 本地 ComfyUI：`GET /system_stats`，能通说明服务在跑。
- OpenAI 兼容（含 Agnes / 百炼兼容模式 / DashScope）：`GET {base_url}/models`，带 Bearer 校验 Key。
- Anthropic：`GET /v1/models`，带 `x-api-key`。
- 其它适配器：只探测 `base_url` 根路径可达性，并明确标注「鉴权未经校验」。

返回值里固定带 `generation_started: False` 与 `cost: "none"`，避免被误读成真的跑了一次生成。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.providers.catalog import LOCAL_VIDEO_ADAPTERS, ModelProfile


class ModelProbeError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


PROBE_PATHS: dict[str, str] = {
    "openai_compatible": "/models",
    "openai_images": "/models",
    "openai_audio": "/models",
    "agnes_image": "/models",
    "agnes_video": "/models",
    "dashscope_image": "/models",
    "dashscope_async_video": "/models",
    "dashscope_style_transform": "/models",
    "aixinghuo_grok_video": "/models",
    "anthropic": "/models",
}

DEFAULT_TIMEOUT = 8.0


def _strip_trailing_slash(value: str) -> str:
    return value[:-1] if value.endswith("/") else value


def _headers_for(profile: ModelProfile, api_key: str | None) -> dict[str, str]:
    if not api_key:
        return {}
    if profile.adapter == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {api_key}"}


def _http_probe(url: str, headers: dict[str, str], client: httpx.Client | None,
                timeout: float) -> tuple[int | None, float, str | None]:
    started = time.perf_counter()
    try:
        if client is not None:
            response = client.get(url, headers=headers, timeout=timeout)
            status_code = response.status_code
        else:
            with httpx.Client(timeout=timeout) as own:
                response = own.get(url, headers=headers)
                status_code = response.status_code
    except httpx.HTTPError as error:
        return None, (time.perf_counter() - started) * 1000, f"{type(error).__name__}: {error}"
    return status_code, (time.perf_counter() - started) * 1000, None


def probe_profile(
    profile: ModelProfile,
    api_key: str | None,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    base_url = (profile.base_url or "").strip()
    report: dict[str, Any] = {
        "profile_id": profile.id,
        "name": profile.name,
        "modality": profile.modality,
        "adapter": profile.adapter,
        "generation_started": False,
        "cost": "none",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    if profile.adapter in LOCAL_VIDEO_ADAPTERS or not base_url:
        url = f"{_strip_trailing_slash(base_url)}/system_stats" if base_url else ""
        report["kind"] = "local_service" if base_url else "unconfigured"
        report["auth_checked"] = False
        if not url:
            report.update(ok=False, reachable=False, status_code=None, latency_ms=None,
                          message="这个模型没有配置服务地址，无法探测。")
            return report
        status_code, latency_ms, error = _http_probe(url, {}, client, timeout)
        report.update(
            status_code=status_code,
            latency_ms=round(latency_ms),
            reachable=status_code is not None,
            ok=status_code == 200,
        )
        if error:
            report["message"] = f"本地服务连不上：{error}"
        elif status_code == 200:
            report["message"] = "本地服务在线（ComfyUI /system_stats 返回 200）。"
        else:
            report["message"] = f"本地服务响应 HTTP {status_code}，请检查是否已启动。"
        return report

    path = PROBE_PATHS.get(profile.adapter)
    url = f"{_strip_trailing_slash(base_url)}{path}" if path else base_url
    headers = _headers_for(profile, api_key)
    report["kind"] = "credential" if path else "reachability"
    report["auth_checked"] = bool(api_key) and path is not None
    report["probe_url"] = url

    status_code, latency_ms, error = _http_probe(url, headers, client, timeout)
    report.update(status_code=status_code, latency_ms=round(latency_ms),
                  reachable=status_code is not None)
    if error:
        report.update(ok=False, message=f"网络请求失败：{error}")
        return report
    if not api_key:
        report.update(
            ok=False,
            message=f"服务可达（HTTP {status_code}），但尚未配置 API Key，鉴权没有校验。",
        )
        return report
    if status_code in (401, 403):
        report.update(ok=False, message=f"API Key 被拒绝（HTTP {status_code}）。")
        return report
    if status_code == 200:
        report["ok"] = True
        report["message"] = (
            "鉴权通过（GET /models 返回 200）。" if path and profile.adapter != "anthropic"
            else "端点可达且返回 200。"
        )
        return report
    if status_code in (404, 405):
        report.update(
            ok=False,
            message=f"服务可达，但探测路径返回 HTTP {status_code}；该供应商可能不提供 "
                    "GET /models，请改用真实生成验证。",
        )
        return report
    report.update(ok=False, message=f"服务返回 HTTP {status_code}。")
    return report
