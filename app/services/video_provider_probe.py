"""视频供应商只读诊断：判断当前供应端是否健康，绝不起生成任务、不产生费用。

背景（2026-12-04 的 409 排查）：AI 星火 /v1/models 正常返回 200，但视频生成
对 duration>=2 一律 409 ``Unable to reserve video balance/quota``，账户余额充足。
排查时真正有用的信号来自 ``GET /v1/video/generations/{task_id}`` 里的
status / quota / group / channel_id，以及 /v1/models 的授权列表。

本服务把这两类只读检查收敛到一个接口，供工作台一键诊断：
- ``GET /v1/models``：鉴权与可达性、授权了哪些模型；
- 若传入或能找到最近的 provider_task_id，查其任务状态与额度归属。

严格约束：
- 只发 GET，绝不 POST 任何生成端点；
- 不推断「能否提交长视频」作为保证，只如实回报探测到的信号与已知边界；
- 任何网络异常都降级为字段值，不让诊断接口本身 500。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 10.0


def _root(base_url: str) -> str:
    root = (base_url or "").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    return root


def _get_json(url: str, headers: dict[str, str], client: httpx.Client | None,
              timeout: float) -> tuple[int | None, Any]:
    started = time.perf_counter()
    try:
        if client is not None:
            response = client.get(url, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as own:
                response = own.get(url, headers=headers)
        return response.status_code, _safe_json(response)
    except Exception:  # noqa: BLE001 - 诊断接口不应因网络抖动 500
        return None, None


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"raw": (response.text or "")[:300]}


def probe_video_provider(
    *,
    base_url: str,
    api_key: str | None,
    recent_task_id: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """只读探测视频供应商，返回结构化健康报告（不产生费用）。"""
    report: dict[str, Any] = {
        "adapter": "aixinghuo_grok_video",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generation_started": False,
        "cost": "none",
        "reachable": False,
        "auth_checked": bool(api_key),
        "models": [],
        "task": None,
        "notes": [],
    }
    root = _root(base_url)
    if not root or not api_key:
        report["notes"].append("缺少服务地址或 API Key，无法探测。")
        return report

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
    }
    status, payload = _get_json(f"{root}/v1/models", headers, client, timeout)
    report["models_status"] = status
    if status == 200 and isinstance(payload, dict):
        report["reachable"] = True
        models = payload.get("data")
        report["models"] = [
            str(item.get("id")) for item in models
            if isinstance(item, dict) and item.get("id")
        ] if isinstance(models, list) else []
        report["notes"].append("鉴权有效，接口可达。模型授权列表见 models 字段。")
    elif status is None:
        report["notes"].append("接口连不上（网络异常或网关不可达）。")
    elif status in {401, 403}:
        report["notes"].append(f"鉴权失败（HTTP {status}），请检查 API Key。")
    else:
        report["notes"].append(f"接口返回 HTTP {status}，请稍后再试。")

    if recent_task_id:
        task_status, task_payload = _get_json(
            f"{root}/v1/video/generations/{recent_task_id}", headers, client, timeout
        )
        data = (task_payload or {}).get("data") if isinstance(task_payload, dict) else None
        if task_status == 200 and isinstance(data, dict):
            report["task"] = {
                "task_id": str(data.get("task_id") or recent_task_id),
                "status": str(data.get("status") or ""),
                "progress": str(data.get("progress") or ""),
                "fail_reason": str(data.get("fail_reason") or ""),
                "group": str(data.get("group") or ""),
                "channel_id": data.get("channel_id"),
                "quota": data.get("quota"),
            }
        else:
            report["task"] = {
                "task_id": str(recent_task_id),
                "query_status": task_status,
                "note": "任务状态查询失败或任务不存在。",
            }

    report["notes"].append(
        "本诊断只做只读探测，不提交任何生成任务。若生成报 409 "
        "Unable to reserve video balance/quota，属供应商上游额度限制，"
        "请结合 models 授权与任务状态判断，不要盲目重试付费任务。"
    )
    return report
