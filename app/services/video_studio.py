"""视频创作台：LibTV 风格的统一多模式视频创作入口。

与五阶段工作流解耦：一句话 + 模式 + 参数即可提交，产出进独立作品集。
视频是分钟级任务，因此走后台线程提交/轮询，状态与成片落盘可恢复。

设计约束（与平台其余付费链路一致）：
- 模式矩阵如实声明「当前是否有真实 provider 支撑」，不支持的模式直接拒绝，绝不假装生成；
- 生成前预检素材、提示词、provider 配置与成本，缺什么明确告诉用户；
- 提交结果不确定（5xx / 超时）标记中断且不自动重试，避免重复扣费；
- 每次调用记用量账本并遵守每日媒生态上限；成片立刻下载进本地媒体库。
"""

from __future__ import annotations

import json
import mimetypes
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.providers.media import (
    AssetStore,
    MediaProviderError,
    VideoProvider,
    VideoSubmissionUncertainError,
    create_video_provider,
)
from app.services.usage import (
    UsageLimitExceeded,
    UsageService,
    sanitize_error_detail,
    usage_error_fields,
)


class VideoStudioError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


MIN_PROMPT_CHARS = 2
MAX_PROMPT_CHARS = 1200
MAX_SECONDS = 15
MIN_SECONDS = 4
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WS_RUN = re.compile(r"\s+")

# 统一模式矩阵。adapters 为空表示当前平台没有能真实驱动该模式的 provider，
# 预检会明确拒绝，界面也会标注「待接入」——这是诚实边界，不是空壳。
MODES: dict[str, dict[str, Any]] = {
    "text": {
        "label": "文生视频",
        "description": "一句话直出画面与原生音轨，适合概念片、氛围镜头",
        "inputs": [],
        "adapters": ["agnes_video", "aixinghuo_grok_video", "dashscope_async_video"],
        "hint": "镜头语言、主体动作、光线氛围写清楚；不需要上传素材。",
        "example": "一台哑光黑智能台灯放在白色书桌，清晨柔光，镜头缓慢推近，安静高级的氛围",
    },
    "image": {
        "label": "图生视频",
        "description": "用一张图作首帧，让静态画面动起来",
        "inputs": ["reference_image"],
        "adapters": ["agnes_video", "aixinghuo_grok_video"],
        "hint": "上传一张本机媒体库里的图作为画面起点，提示词描述接下来的运动。",
        "example": "让画面里的咖啡杯缓缓旋转，热气上升，镜头轻微推近",
    },
    "first_last": {
        "label": "首尾帧",
        "description": "给定首帧与尾帧，让模型补齐中间过渡",
        "inputs": ["first_frame", "last_frame"],
        "adapters": [],
        "hint": "当前供应商没有真正的首尾帧条件接口，暂不可提交；可用「图生视频」代替。",
        "example": "从产品特写过渡到品牌落版",
    },
    "global_ref": {
        "label": "全局参考",
        "description": "多张参考图统一主体、配色与风格",
        "inputs": ["reference_images"],
        "adapters": ["aixinghuo_grok_video"],
        "hint": "选 2 张及以上参考图，适合锁定同一人物/产品在多镜头里的一致性。",
        "example": "参考这套品牌色与主角形象，生成一段走秀镜头",
    },
    "video_edit": {
        "label": "视频编辑",
        "description": "拿现成片段重绘成另一种风格",
        "inputs": ["source_video"],
        "adapters": ["dashscope_style_transform"],
        "hint": "输入一段本机媒体库里的短片（≤30 秒），提示词描述目标风格。",
        "example": "转成国风水墨电影质感，青灰冷色调，保留人物动作",
    },
    "video_continue": {
        "label": "视频续写",
        "description": "从一段片子的结尾接着往后生成",
        "inputs": ["source_video"],
        "adapters": [],
        "hint": "当前供应商没有视频续写接口，暂不可提交；可用「视频编辑」做风格延续。",
        "example": "接上一段镜头，人物继续向前走并转身",
    },
}

ASPECT_RATIOS = ("1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2")
RESOLUTIONS = ("480p", "720p", "1080p")
DURATIONS = (5, 8, 10, 15)
EXAMPLES = (
    {"title": "产品氛围", "mode": "text", "prompt": MODES["text"]["example"]},
    {"title": "静图转动", "mode": "image", "prompt": MODES["image"]["example"]},
    {"title": "风格重绘", "mode": "video_edit", "prompt": MODES["video_edit"]["example"]},
)

TERMINAL_STATUSES = {"completed", "failed", "interrupted", "cancelled"}
ACTIVE_STATUSES = {"queued", "submitting", "polling"}


def normalize_prompt(raw: str) -> str:
    text = CONTROL_CHARS.sub(" ", str(raw or ""))
    return WS_RUN.sub(" ", text).strip()


def prompt_is_meaningful(text: str) -> bool:
    return any(char.isalnum() or "\u4e00" <= char <= "\u9fff" for char in text)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class VideoStudioService:
    """一句话多模式视频创作：预检 -> 异步提交/轮询 -> 成片进独立作品集。"""

    def __init__(
        self,
        *,
        settings: Any,
        assets: AssetStore,
        usage: UsageService | None = None,
        storage_path: Path | None = None,
        provider: VideoProvider | None = None,
    ):
        self.settings = settings
        self.assets = assets
        self.usage = usage
        self.provider_override = provider
        self.storage_path = storage_path or Path(settings.database_path).parent / "video-studio.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    # ---------- 描述 / 预检 ----------

    def describe(self) -> dict[str, Any]:
        modes = []
        for key, spec in MODES.items():
            profile = self._profile_for_mode(key)
            configured = bool(profile) and self.settings.profile_is_configured(profile)
            supported = bool(spec["adapters"]) and profile is not None
            modes.append(
                {
                    "id": key,
                    "label": spec["label"],
                    "description": spec["description"],
                    "inputs": list(spec["inputs"]),
                    "hint": spec["hint"],
                    "example": spec["example"],
                    "supported": supported,
                    "provider_ready": configured,
                    "provider_id": profile.id if profile else None,
                    "provider_label": profile.name if profile else None,
                    "provider_note": (
                        "当前供应商未配置密钥"
                        if profile and not configured
                        else ("当前没有支持该模式的模型" if not supported else "已配置，实际可用性以供应商为准")
                    ),
                    "alternative_count": len(
                        self._alternatives(key, profile.id if profile else None, 5)
                    ),
                }
            )
        default_profile = self._profile_for_mode("text")
        providers = [
            {
                "id": item.id,
                "label": item.name,
                "modes": [key for key, spec in MODES.items() if item.adapter in spec["adapters"]],
            }
            for item in self._candidate_profiles("text")
            + [
                profile for profile in self.settings.model_catalog.profiles.values()
                if getattr(profile, "modality", None) == "video"
                and self.settings.profile_is_configured(profile)
                and profile.adapter not in MODES["text"]["adapters"]
            ]
        ]
        seen: set[str] = set()
        unique_providers = []
        for item in providers:
            if item["id"] not in seen:
                seen.add(item["id"])
                unique_providers.append(item)
        return {
            "modes": modes,
            "providers": unique_providers,
            "aspect_ratios": list(ASPECT_RATIOS),
            "resolutions": list(RESOLUTIONS),
            "durations": list(DURATIONS),
            "examples": EXAMPLES,
            "max_prompt_chars": MAX_PROMPT_CHARS,
            "daily_media_limit": getattr(self.usage, "daily_media_limit", 0) or 0,
            "default_provider_id": default_profile.id if default_profile else None,
        }

    def _candidate_profiles(self, mode: str) -> list[Any]:
        """按优先级返回该模式所有已配置密钥的候选供应商。"""
        spec = MODES.get(mode)
        if spec is None or not spec["adapters"]:
            return []
        catalog = self.settings.model_catalog
        profiles = catalog.profiles if hasattr(catalog, "profiles") else {}
        candidates = [
            profile for profile in profiles.values()
            if getattr(profile, "modality", None) == "video"
            and profile.adapter in spec["adapters"]
            and self.settings.profile_is_configured(profile)
        ]
        default_id = (catalog.defaults or {}).get("video")
        if default_id:
            candidates.sort(key=lambda profile: 0 if profile.id == default_id else 1)
        return candidates

    def _estimate_cost(self, profile: Any, duration: int) -> float | None:
        unit_price = (getattr(profile, "params", {}) or {}).get("unit_price_cny_per_second")
        try:
            return round(float(unit_price) * duration, 2) if unit_price is not None else None
        except (TypeError, ValueError):
            return None

    def _alternatives(self, mode: str, current_id: str | None, duration: int) -> list[dict[str, Any]]:
        return [
            {
                "id": profile.id,
                "label": profile.name,
                "estimated_cost_cny": self._estimate_cost(profile, duration),
            }
            for profile in self._candidate_profiles(mode)
            if profile.id != current_id
        ]

    def preflight(
        self,
        *,
        mode: str,
        prompt: str,
        reference_images: list[str] | None = None,
        source_video: str | None = None,
        seconds: int = 5,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """只读预检：不提交任何付费任务。返回能否生成、缺什么、预计成本。"""
        spec = MODES.get(mode)
        if spec is None:
            raise VideoStudioError(
                f"未知的创作模式：{mode}。可用：" + "、".join(MODES)
            )
        text = normalize_prompt(prompt)
        problems: list[str] = []
        if len(text) < MIN_PROMPT_CHARS or not prompt_is_meaningful(text):
            problems.append("请先写下想生成的内容，至少两个字")
        if len(text) > MAX_PROMPT_CHARS:
            problems.append(f"提示词最多 {MAX_PROMPT_CHARS} 字")
        try:
            duration = int(seconds)
        except (TypeError, ValueError):
            duration = 5
        duration = max(MIN_SECONDS, min(MAX_SECONDS, duration))

        refs = [str(item).strip() for item in (reference_images or []) if str(item).strip()]
        source = str(source_video or "").strip()
        if "reference_image" in spec["inputs"] and not refs:
            problems.append("该模式需要上传一张参考图")
        if "reference_images" in spec["inputs"] and len(refs) < 2:
            problems.append("全局参考至少需要两张参考图")
        if "first_frame" in spec["inputs"] and not refs:
            problems.append("该模式需要上传首帧图")
        if "last_frame" in spec["inputs"] and len(refs) < 2:
            problems.append("该模式需要上传尾帧图")
        if "source_video" in spec["inputs"] and not source:
            problems.append("该模式需要上传一段源视频")

        for url in refs + ([source] if source else []):
            if url and self._asset_path(url) is None:
                problems.append("素材必须是本机媒体库里的文件（/media/...）")
                break

        profile = self._resolve_profile(mode, profile_id)
        configured = bool(profile) and self.settings.profile_is_configured(profile)
        if not spec["adapters"] or profile is None:
            problems.append("当前没有能真实驱动该模式的模型，暂不可生成")
        elif not configured:
            problems.append(f"{profile.name} 未配置密钥，请先在模型配置中填写")

        cost = self._estimate_cost(profile, duration) if profile else None
        cost_note = "参考价，以供应商账单为准"
        if cost == 0:
            cost_note = "限免或套餐 Credits 抵扣，以控制台账单为准"
        elif cost is None:
            cost_note = "该模型暂无参考单价"

        return {
            "mode": mode,
            "mode_label": spec["label"],
            "can_submit": not problems,
            "problems": problems,
            "prompt": text,
            "seconds": duration,
            "provider": {
                "id": profile.id if profile else None,
                "label": profile.name if profile else None,
                "configured": configured,
            },
            "alternatives": self._alternatives(mode, profile.id if profile else None, duration),
            "estimated_cost_cny": cost,
            "cost_note": cost_note,
        }

    # ---------- 生成 ----------

    def generate(
        self,
        *,
        mode: str,
        prompt: str,
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        reference_images: list[str] | None = None,
        source_video: str | None = None,
        seconds: int = 5,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        preflight = self.preflight(
            mode=mode, prompt=prompt, reference_images=reference_images,
            source_video=source_video, seconds=seconds, profile_id=profile_id,
        )
        if not preflight["can_submit"]:
            raise VideoStudioError("；".join(preflight["problems"]), 409)

        with self._lock:
            state = self._load()
            pending = [
                item for item in state["jobs"]
                if item.get("status") in ACTIVE_STATUSES
            ]
            if pending:
                raise VideoStudioError(
                    "已有一个视频创作任务在排队或生成中，请等它完成再提交。", 409
                )
            job_id = uuid4().hex
            created = _now_iso()
            profile_id = preflight["provider"]["id"]
            request = {
                "mode": mode,
                "video_prompt": preflight["prompt"],
                "brief": {"duration_seconds": preflight["seconds"]},
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "reference_images": [
                    str(item).strip()
                    for item in (reference_images or [])
                    if str(item).strip()
                ],
                "source_video": str(source_video or "").strip(),
            }
            job = {
                "id": job_id,
                "status": "queued",
                "mode": mode,
                "mode_label": preflight["mode_label"],
                "profile_id": profile_id,
                "request": request,
                "estimated_cost_cny": preflight["estimated_cost_cny"],
                "error": None,
                "provider_task_id": None,
                "provider_status": "等待提交",
                "created_at": created,
                "updated_at": created,
                "next_poll_at": None,
                "deadline_at": None,
                "poll_count": 0,
            }
            self._begin_usage(job)
            state["jobs"] = [job] + state["jobs"]
            self._save(state)
        self.wake()
        return {
            "job_id": job_id,
            "status": "queued",
            "mode": mode,
            "estimated_cost_cny": preflight["estimated_cost_cny"],
            "cost_note": preflight["cost_note"],
        }

    # ---------- 浏览 ----------

    def list_clips(self, *, limit: int = DEFAULT_LIMIT, offset: int = 0,
                   mode: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = self._load()
        clips = state["clips"]
        if mode and mode in MODES:
            clips = [item for item in clips if item.get("mode") == mode]
        try:
            size = max(1, min(MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            size = DEFAULT_LIMIT
        try:
            start = max(0, int(offset))
        except (TypeError, ValueError):
            start = 0
        window = clips[start:start + size]
        counts = {key: 0 for key in MODES}
        for item in state["clips"]:
            if item.get("mode") in counts:
                counts[item["mode"]] += 1
        return {
            "clips": window,
            "total": len(clips),
            "total_all": len(state["clips"]),
            "counts": counts,
            "offset": start,
            "next_offset": start + len(window) if start + len(window) < len(clips) else None,
        }

    def list_jobs(self) -> dict[str, Any]:
        with self._lock:
            state = self._load()
        return {"jobs": state["jobs"][:20]}

    # ---------- 后台处理 ----------

    def start_worker(self) -> None:
        with self._start_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="video-studio-worker", daemon=True
            )
            self._thread.start()

    def stop_worker(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    def wake(self) -> None:
        self._wake.set()

    @property
    def worker_heartbeat(self) -> dict[str, Any]:
        return {"running": bool(self._thread and self._thread.is_alive())}

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_once()
            except Exception:  # noqa: BLE001 - 后台循环不能因单次异常退出
                pass
            self._wake.wait(timeout=2.0)
            self._wake.clear()

    def process_once(self) -> bool:
        """处理一个待提交任务或到期的轮询任务。供测试直接调用。"""
        now = datetime.now(timezone.utc)
        with self._lock:
            state = self._load()
            changed = False
            for job in state["jobs"]:
                if job.get("status") != "queued":
                    continue
                job["status"] = "submitting"
                job["updated_at"] = _now_iso()
                changed = True
                break
            if changed:
                self._save(state)
                target = next(j for j in state["jobs"] if j.get("status") == "submitting")
                self._submit(target)
                return True
            target = None
            for job in state["jobs"]:
                if job.get("status") != "polling":
                    continue
                due = job.get("next_poll_at")
                if due:
                    try:
                        moment = datetime.fromisoformat(due)
                        if moment.tzinfo is None:
                            moment = moment.replace(tzinfo=timezone.utc)
                        if moment > now:
                            continue
                    except ValueError:
                        pass
                target = job
                break
        if target is not None:
            self._poll(target)
            return True
        return False

    def _provider(self, profile_id: str | None) -> VideoProvider:
        if self.provider_override is not None:
            return self.provider_override
        profile_id = profile_id or (self.settings.model_catalog.defaults or {}).get("video")
        profile = self.settings.model_catalog.resolve(profile_id, "video") if profile_id else None
        if profile is None:
            raise VideoStudioError("视频模型配置不存在，请检查模型配置。", 503)
        if not self.settings.profile_is_configured(profile):
            raise VideoStudioError(f"{profile.name} 未配置密钥，请先在模型配置中填写。", 503)
        try:
            return create_video_provider(profile, self.settings.api_key_for(profile), self.assets)
        except MediaProviderError as exc:
            raise VideoStudioError(str(exc), 501) from exc

    def _submit(self, job: dict[str, Any]) -> None:
        try:
            provider = self._provider(job.get("profile_id"))
            task = provider.submit_video(project=dict(job["request"]))
        except VideoSubmissionUncertainError as exc:
            self._finish_job(
                job["id"], "interrupted",
                error=f"{exc}；未自动重试，请先核对供应商任务与账单。",
            )
            return
        except (MediaProviderError, VideoStudioError) as exc:
            request = job.get("request") or {}
            brief = request.get("brief") or {}
            alternatives = self._alternatives(
                str(job.get("mode") or ""),
                job.get("profile_id"),
                int(brief.get("duration_seconds") or 5),
            )
            message = str(exc)
            if alternatives:
                message += "；可手动切换备选供应商重试（平台不会自动重复提交）。"
            self._finish_job(
                job["id"], "failed", error=message,
                suggested_alternatives=alternatives,
            )
            return
        except Exception as exc:  # noqa: BLE001
            self._finish_job(
                job["id"], "interrupted",
                error="视频提交时发生异常，供应商是否已受理未知；未自动重试。"
                      + (sanitize_error_detail(exc) or ""),
            )
            return
        provider_task_id = task.get("provider_task_id") if isinstance(task, dict) else None
        if not provider_task_id:
            self._finish_job(
                job["id"], "interrupted",
                error="供应商响应中没有任务 ID，是否已受理未知；未自动重试。",
            )
            return
        profile_timeout = (getattr(getattr(provider, "profile", None), "params", {}) or {}).get(
            "timeout_seconds"
        )
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=int(profile_timeout or 900))).isoformat()
        self._update_job(
            job["id"],
            {
                "status": "polling",
                "provider_task_id": str(provider_task_id),
                "task_id": str(task.get("task_id") or provider_task_id),
                "provider_status": "已提交，等待供应商处理",
                "next_poll_at": (datetime.now(timezone.utc) + timedelta(seconds=3)).isoformat(),
                "deadline_at": deadline,
                "error": None,
            },
        )

    def _poll(self, job: dict[str, Any]) -> None:
        deadline = job.get("deadline_at")
        if deadline:
            try:
                moment = datetime.fromisoformat(deadline)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= moment:
                    self._finish_job(job["id"], "interrupted", error="视频生成超过约定时间，已停止自动查询。")
                    return
            except ValueError:
                pass
        try:
            provider = self._provider(job.get("profile_id"))
            result = provider.poll_video(provider_task_id=str(job["provider_task_id"]))
        except Exception as exc:  # noqa: BLE001
            self._update_job(
                job["id"],
                {
                    "provider_status": "查询暂时失败，稍后重试",
                    "next_poll_at": (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat(),
                    "poll_count": int(job.get("poll_count") or 0) + 1,
                    "error": sanitize_error_detail(exc) or "查询失败",
                },
            )
            return
        status = result.get("status") if isinstance(result, dict) else None
        poll_count = int(job.get("poll_count") or 0) + 1
        if status == "completed" and result.get("asset_url"):
            self._complete(job, result, poll_count)
            return
        if status == "failed":
            self._finish_job(
                job["id"], "failed",
                error=str(result.get("error") or "供应商报告生成失败"),
                poll_count=poll_count,
            )
            return
        self._update_job(
            job["id"],
            {
                "provider_status": str(result.get("provider_status") or status or "processing")[:100],
                "next_poll_at": (datetime.now(timezone.utc) + timedelta(seconds=6)).isoformat(),
                "poll_count": poll_count,
            },
        )

    def _complete(self, job: dict[str, Any], result: dict[str, Any], poll_count: int) -> None:
        asset_url = str(result.get("asset_url") or "")
        storage = "remote"
        warning = None
        if asset_url.startswith(("http://", "https://")):
            try:
                content = self._download(asset_url)
                suffix = mimetypes.guess_extension(str(result.get("mime_type") or "")) or ".mp4"
                asset_url = self.assets.save(content, suffix)
                storage = "local"
            except Exception as exc:  # noqa: BLE001
                warning = f"成片本地化失败（{sanitize_error_detail(exc) or '未知错误'}）；已保留供应商链接"
        elif asset_url.startswith("/media/"):
            path = self._asset_path(asset_url)
            storage = "local" if path and path.is_file() else "unavailable"
        clip = {
            "id": uuid4().hex,
            "job_id": job["id"],
            "asset_url": asset_url,
            "storage": storage,
            "mode": job["mode"],
            "mode_label": job["mode_label"],
            "prompt": job["request"].get("video_prompt", ""),
            "aspect_ratio": job["request"].get("aspect_ratio"),
            "seconds": (job["request"].get("brief") or {}).get("duration_seconds"),
            "provider": job.get("profile_id"),
            "estimated_cost_cny": job.get("estimated_cost_cny"),
            "warning": warning,
            "created_at": _now_iso(),
        }
        with self._lock:
            state = self._load()
            state["clips"] = [clip] + state["clips"]
            state["clips"] = state["clips"][:200]
            for item in state["jobs"]:
                if item["id"] == job["id"]:
                    item.update({
                        "status": "completed", "provider_status": "已完成",
                        "asset_url": asset_url, "poll_count": poll_count,
                        "updated_at": _now_iso(),
                    })
            self._save(state)
        self._record_usage(job, "succeeded")

    def _finish_job(self, job_id: str, status: str, *, error: str,
                    poll_count: int | None = None,
                    suggested_alternatives: list[dict[str, Any]] | None = None) -> None:
        with self._lock:
            state = self._load()
            for item in state["jobs"]:
                if item["id"] == job_id:
                    item.update({
                        "status": status, "provider_status": status, "error": error[:600],
                        "updated_at": _now_iso(),
                    })
                    if poll_count is not None:
                        item["poll_count"] = poll_count
                    if suggested_alternatives is not None:
                        item["suggested_alternatives"] = suggested_alternatives[:4]
                    break
            self._save(state)
        self._record_usage_by_id(job_id, status, error)

    def _update_job(self, job_id: str, updates: dict[str, Any]) -> None:
        with self._lock:
            state = self._load()
            for item in state["jobs"]:
                if item["id"] == job_id:
                    item.update(updates)
                    item["updated_at"] = _now_iso()
                    break
            self._save(state)

    # ---------- 用量 ----------

    def _begin_usage(self, job: dict[str, Any]) -> None:
        if self.usage is None:
            return
        try:
            self.usage.begin_media_call(
                project_id=None,
                modality="video",
                model_id=job.get("profile_id"),
                operation="video_studio.generate",
                event_id=job["id"],
                created_at=job["created_at"],
                status="queued",
            )
        except UsageLimitExceeded as exc:
            self.usage.record(
                project_id=None, modality="video", model_id=job.get("profile_id"),
                operation="video_studio.generate", status="blocked_limit",
                error_category="daily_limit", event_id=job["id"], created_at=job["created_at"],
            )
            raise VideoStudioError(str(exc), 429) from exc

    def _record_usage(self, job: dict[str, Any], status: str) -> None:
        if self.usage is None:
            return
        self.usage.record(
            project_id=None, modality="video", model_id=job.get("profile_id"),
            operation="video_studio.generate", status=status,
            event_id=job["id"], created_at=job["created_at"],
        )

    def _record_usage_by_id(self, job_id: str, status: str, error: str) -> None:
        with self._lock:
            state = self._load()
        job = next((item for item in state["jobs"] if item["id"] == job_id), None)
        if job is None:
            return
        if self.usage is None:
            return
        self.usage.record(
            project_id=None, modality="video", model_id=job.get("profile_id"),
            operation="video_studio.generate", status=status,
            error_category="provider_error", error=error[:600],
            event_id=job["id"], created_at=job["created_at"],
        )

    # ---------- 内部 ----------

    def _resolve_profile(self, mode: str, profile_id: str | None):
        spec = MODES.get(mode)
        if spec is None or not spec["adapters"]:
            return None
        if profile_id:
            profile = self.settings.model_catalog.profiles.get(str(profile_id))
            if (
                profile is not None
                and getattr(profile, "modality", None) == "video"
                and profile.adapter in spec["adapters"]
            ):
                return profile
            raise VideoStudioError("指定的视频供应商不支持当前模式。", 409)
        return self._profile_for_mode(mode)

    def _profile_for_mode(self, mode: str):
        spec = MODES.get(mode)
        if spec is None or not spec["adapters"]:
            return None
        catalog = self.settings.model_catalog
        profiles = catalog.profiles if hasattr(catalog, "profiles") else {}
        default_id = (catalog.defaults or {}).get("video")
        if default_id:
            profile = profiles.get(default_id)
            if profile is not None and profile.adapter in spec["adapters"]:
                return profile
        for profile in profiles.values():
            if getattr(profile, "modality", None) == "video" and profile.adapter in spec["adapters"]:
                return profile
        return None

    def _asset_path(self, url: str) -> Path | None:
        value = str(url or "")
        if not value.startswith("/media/"):
            return None
        name = value.rsplit("/", 1)[-1]
        if not name or name in {".", ".."} or "/" in name or "\\" in name or "?" in name or "#" in name:
            return None
        directory = getattr(self.assets, "directory", None)
        if directory is None:
            return None
        return Path(directory) / name

    @staticmethod
    def _download(url: str) -> bytes:
        response = httpx.get(url, timeout=httpx.Timeout(90.0, connect=15.0), follow_redirects=True)
        response.raise_for_status()
        if not response.content:
            raise ValueError("视频内容为空")
        return response.content

    def _load(self) -> dict[str, Any]:
        empty = {"jobs": [], "clips": []}
        if not self.storage_path.exists():
            return empty
        try:
            payload = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return empty
        if not isinstance(payload, dict):
            return empty
        jobs = payload.get("jobs")
        clips = payload.get("clips")
        return {
            "jobs": jobs if isinstance(jobs, list) else [],
            "clips": clips if isinstance(clips, list) else [],
        }

    def _save(self, state: dict[str, Any]) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.storage_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.storage_path)
