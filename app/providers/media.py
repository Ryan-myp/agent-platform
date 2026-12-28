from __future__ import annotations

import base64
import json
import mimetypes
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, unquote, urlparse
from uuid import uuid4

import httpx

from app.providers.catalog import ModelProfile


class MediaProviderError(RuntimeError):
    pass


class AudioSubmissionUncertainError(MediaProviderError):
    """Speech generation may have been accepted, but output is not safely available."""

    def __init__(
        self,
        message: str,
        *,
        provider_status_code: int | None = None,
        provider_request_id: str | None = None,
        error_category: str = "submission_uncertain",
    ):
        super().__init__(message)
        self.provider_status_code = provider_status_code
        self.provider_request_id = provider_request_id
        self.error_category = error_category


class ImageSubmissionUncertainError(MediaProviderError):
    """Image generation may have been accepted, but its outcome is not verifiable."""


_MP4_BOX_TYPES = frozenset({b"ftyp", b"moov", b"mdat"})
_TS_SYNC_BYTE = 0x47


def looks_like_video(content: bytes) -> bool:
    """按容器签名判断字节流是否可能是视频，避免把网关错误页当 mp4 落盘。"""
    if len(content) < 1024:
        return False
    if content[4:8] in _MP4_BOX_TYPES:
        return True
    if content[:4] == b"\x1a\x45\xdf\xa3":  # WebM / Matroska
        return True
    if content[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):  # MPEG-PS
        return True
    if len(content) > 376 and content[0] == _TS_SYNC_BYTE and content[188] == _TS_SYNC_BYTE:
        return True
    return False


def ensure_video_bytes(content: bytes, *, source: str) -> None:
    """落盘前校验视频字节，坏内容必须抛错而不是静默保存。"""
    if not content:
        raise MediaProviderError(f"{source}：下载到的内容是空的。")
    if not looks_like_video(content):
        raise MediaProviderError(
            f"{source}：下载到的内容不是可识别的视频（可能是错误页或占位内容），未落盘。"
        )


class VideoSubmissionUncertainError(MediaProviderError):
    """The provider may have accepted a request, but its outcome cannot be verified."""

    def __init__(self, message: str, *, provider_task_id: str | None = None):
        task_id = str(provider_task_id or "").strip()
        if task_id and task_id not in message:
            message = f"{message}（供应商任务 ID：{task_id}）"
        super().__init__(message)
        self.provider_task_id = task_id or None


class VideoLocalizationError(VideoSubmissionUncertainError):
    """The provider completed a task, but its output could not be localized."""

    def __init__(
        self,
        message: str,
        *,
        provider_task_id: str | None = None,
        provider_status: str | None = None,
    ):
        super().__init__(message, provider_task_id=provider_task_id)
        self.provider_status = provider_status


def _poll_video_after_submission(provider: Any, provider_task_id: str) -> dict[str, Any]:
    """A failed status query after submission is not proof the paid task failed.

    HTTP 429 / 频率限制只发生在只读状态查询上，退避后继续轮询；绝不重新提交
    已受理的付费生成任务。
    """
    sleep = getattr(provider, "sleep", time.sleep)
    for attempt in range(6):
        try:
            return provider.poll_video(provider_task_id=provider_task_id)
        except VideoSubmissionUncertainError:
            raise
        except Exception as exc:
            text = str(exc)
            is_rate_limit = "429" in text or "过于频繁" in text or "rate limit" in text.lower()
            if is_rate_limit and attempt < 5:
                sleep(min(2 * (attempt + 1), 10))
                continue
            raise VideoSubmissionUncertainError(
                f"视频任务已提交（供应商任务 ID：{provider_task_id}），后续查询失败，当前状态未知。"
                f"请核对供应商任务后再决定是否重试。原始错误：{exc}",
                provider_task_id=provider_task_id,
            ) from exc
    raise VideoSubmissionUncertainError(
        f"视频任务已提交（供应商任务 ID：{provider_task_id}），状态查询持续被限流。"
        "请核对供应商任务后再决定是否重试。",
        provider_task_id=provider_task_id,
    )


class AssetStore:
    def __init__(self, directory: Path, public_prefix: str = "/media"):
        self.directory = directory
        self.public_prefix = public_prefix.rstrip("/")
        self.directory.mkdir(parents=True, exist_ok=True)

    def save(self, content: bytes, suffix: str) -> str:
        safe_suffix = suffix if suffix.startswith(".") else f".{suffix}"
        filename = f"{uuid4().hex}{safe_suffix}"
        (self.directory / filename).write_bytes(content)
        return f"{self.public_prefix}/{filename}"

    def save_base64(self, data: str, mime_type: str | None = None) -> str:
        content = base64.b64decode(data)
        suffix = mimetypes.guess_extension(mime_type or "image/png") or ".png"
        return self.save(content, suffix)


def _error_message(response: httpx.Response) -> str:
    """把供应商错误体压成一行可读文案，优先取 message / code 字段。"""
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "").strip()[:300] or "未知错误"
    if isinstance(payload, dict):
        for container in (payload, payload.get("output") or {}, payload.get("error") or {}):
            if not isinstance(container, dict):
                continue
            message = container.get("message") or container.get("msg")
            code = container.get("code")
            if message and code:
                return f"{code}: {message}"[:300]
            if message:
                return str(message)[:300]
    return str(payload)[:300]


class ImageProvider(Protocol):
    def generate_image(
        self,
        *,
        prompt: str,
        aspect_ratio: str = "9:16",
        reference_image: bytes | None = None,
        reference_mime: str | None = None,
    ) -> dict[str, Any]: ...


class VideoProvider(Protocol):
    @property
    def ready(self) -> bool: ...

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]: ...


class AudioProvider(Protocol):
    def generate_speech(self, *, text: str, voice: str | None = None) -> dict[str, Any]: ...

    def transcribe(self, *, filename: str, content: bytes) -> str: ...


class UnconfiguredVideoProvider:
    @property
    def ready(self) -> bool:
        return False

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        raise MediaProviderError("No video generation provider is configured")


class OpenAICompatibleImageProvider:
    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore,
        *,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))
        self._sleep = sleep

    @property
    def supports_reference_image(self) -> bool:
        """Agnes 图片接口实测支持 `image` 入参（data URL），产物走 /i2i/ 路径。"""
        return self.profile.adapter == "agnes_image"

    def generate_image(
        self,
        *,
        prompt: str,
        aspect_ratio: str = "9:16",
        reference_image: bytes | None = None,
        reference_mime: str | None = None,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("图像模型缺少 API Key，请在模型配置中填写。")
        if reference_image and not self.supports_reference_image:
            raise MediaProviderError(
                "当前图像模型不支持参考图（图生图），请换用 Agnes 图像模型，或去掉参考图。"
            )
        params = dict(self.profile.params)
        body: dict[str, Any] = {
            "model": self.profile.model_id,
            "prompt": prompt,
            **{key: value for key, value in params.items() if key != "extra_body"},
        }
        if self.profile.adapter == "agnes_image":
            body["ratio"] = aspect_ratio or params.get("ratio", "1:1")
            body["extra_body"] = dict(params.get("extra_body", {"response_format": "url"}))
        else:
            body.setdefault("size", params.get("size", "1024x1024"))
            if params.get("quality"):
                body["quality"] = params["quality"]
        if reference_image:
            mime = reference_mime or "image/png"
            body["image"] = (
                f"data:{mime};base64,{base64.b64encode(reference_image).decode('ascii')}"
            )
        response = self._post_with_retry(
            f"{self.profile.base_url.rstrip('/')}/images/generations", body
        )
        if response.status_code == 408 or response.status_code >= 500:
            raise ImageSubmissionUncertainError(
                f"图像服务返回 HTTP {response.status_code}；请求可能已被接受，未自动重试。"
            )
        self._raise_for_response(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ImageSubmissionUncertainError(
                "图像服务已响应，但返回内容无法解析；请求结果不确定，未自动重试。"
            ) from exc
        items = payload.get("data") if isinstance(payload, dict) else None
        data = items[0] if isinstance(items, list) and items else None
        if not isinstance(data, dict):
            raise ImageSubmissionUncertainError(
                "图像服务已响应，但没有可用图片数据；请求结果不确定，未自动重试。"
            )
        if data.get("url"):
            mime_type = data.get("mime_type", "image/png")
            return {
                "asset_url": self._localize(data["url"]),
                "mime_type": mime_type,
                "remote_url": data["url"],
            }
        if data.get("b64_json"):
            try:
                url = self.assets.save_base64(data["b64_json"], data.get("mime_type", "image/png"))
            except (OSError, ValueError) as exc:
                raise ImageSubmissionUncertainError(
                    f"图像服务已返回图片，但保存到本地失败；未自动重新生成：{exc}"
                ) from exc
            return {"asset_url": url, "mime_type": data.get("mime_type", "image/png")}
        raise ImageSubmissionUncertainError(
            "图像服务已响应，但没有图片 URL 或 Base64 数据；请求结果不确定，未自动重试。"
        )

    def _post_with_retry(self, url: str, body: dict[str, Any], *, attempts: int = 3) -> httpx.Response:
        """只重试「肯定没开始生成」的失败：连接失败与 429；5xx/超时不重试，避免重复扣费。"""
        last_error = ""
        for attempt in range(attempts):
            try:
                response = self.client.post(
                    url,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = str(exc)
                if attempt + 1 >= attempts:
                    break
                self._sleep(1.5 * (attempt + 1))
                continue
            except httpx.HTTPError as exc:
                raise ImageSubmissionUncertainError(
                    f"图像服务请求中断；供应商可能已接受请求，未自动重试：{exc}"
                ) from exc
            if response.status_code == 429 and attempt + 1 < attempts:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(float(retry_after), 10.0) if retry_after else 2.0
                except ValueError:
                    delay = 2.0
                self._sleep(max(0.5, delay))
                continue
            return response
        raise MediaProviderError(f"图像服务连接失败：{last_error or '多次重试仍未成功'}")

    def _localize(self, url: str) -> str:
        """远端临时链接必须立刻落进本机媒体库。

        关键帧后面要在本机审核、确认、送去合成，远端链接既会过期，也让
        “本机视频只接受平台媒体目录中的关键帧”无法成立。
        """
        try:
            response = self.client.get(
                url,
                timeout=httpx.Timeout(180.0, connect=20.0),
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但下载到本机媒体库失败；未自动重新生成：{exc}"
            ) from exc
        if response.status_code >= 400:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但下载失败（HTTP {response.status_code}）；未自动重新生成。"
            )
        content = response.content
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif content.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            suffix = ".webp"
        else:
            raise ImageSubmissionUncertainError(
                "供应商已响应，但返回内容不是有效图片；结果不确定，未自动重新生成。"
            )
        try:
            return self.assets.save(content, suffix)
        except OSError as exc:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但写入本地媒体库失败；未自动重新生成：{exc}"
            ) from exc

    @staticmethod
    def _raise_for_response(response: httpx.Response) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MediaProviderError(
                f"图像服务返回 HTTP {exc.response.status_code}: {exc.response.text[:1000]}"
            ) from exc


class AgnesVideoProvider:
    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        *,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.profile = profile
        self.api_key = api_key
        self.client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=15.0))
        self.sleep = sleep

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _video_request_body(self, project: dict[str, Any]) -> dict[str, Any]:
        brief = project.get("brief", {})
        params = dict(self.profile.params)
        requested_seconds = int(brief.get("duration_seconds", params.get("seconds", 5)))
        # 计划时长可能短于供应商下限；按供应商允许范围夹取，差额由剪辑/补帧补齐
        requested_seconds = min(12, max(4, requested_seconds))
        scenes = project.get("workflow", {}).get("scenes", {})
        prompt = project.get("video_prompt") or scenes.get("content") or brief.get("product")
        if not prompt:
            raise MediaProviderError("视频生成缺少提示词。")
        images = project.get("reference_images") or []
        mode = "reference" if images else params.get("mode", "text")
        body: dict[str, Any] = {
            "model": self.profile.model_id,
            "prompt": prompt,
            "seconds": str(requested_seconds),
            "mode": mode,
            "size": params.get("size", "720P"),
            "aspect_ratio": project.get("aspect_ratio") or params.get("aspect_ratio", "16:9"),
        }
        if images:
            body["images"] = images[:5]
        return body

    def submit_video(self, *, project: dict[str, Any]) -> dict[str, str]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        body = self._video_request_body(project)
        try:
            created = self.client.post(
                f"{self.profile.base_url.rstrip('/')}/videos",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise VideoSubmissionUncertainError(
                "视频任务提交请求异常，供应商是否已受理未知。请先核对供应商任务，再决定是否重试。"
            ) from exc
        self._raise_for_response(created, "创建视频任务", uncertain_submission=True)
        try:
            task = created.json()
        except ValueError as exc:
            raise VideoSubmissionUncertainError(
                "供应商已响应，但返回内容无法识别，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            ) from exc
        if not isinstance(task, dict) or not task.get("video_id"):
            raise VideoSubmissionUncertainError(
                "Agnes 响应中没有 video_id，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            )
        video_id = str(task["video_id"])
        return {
            "provider_task_id": video_id,
            "task_id": str(task.get("id") or video_id),
        }

    def poll_video(self, *, provider_task_id: str) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        root_url = self.profile.base_url.rstrip("/")
        if root_url.endswith("/v1"):
            root_url = root_url[:-3]
        try:
            response = self.client.get(
                f"{root_url}/agnesapi",
                params={"video_id": provider_task_id, "model_name": self.profile.model_id},
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except httpx.HTTPError as exc:
            raise MediaProviderError("查询 Agnes 视频任务暂时失败。") from exc
        self._raise_for_response(response, "查询视频任务")
        try:
            payload = response.json()
        except ValueError as exc:
            raise MediaProviderError("Agnes 视频任务状态响应无法识别。") from exc
        if not isinstance(payload, dict):
            raise MediaProviderError("Agnes 视频任务状态响应格式无效。")
        raw_status = str(payload.get("status") or "processing")
        normalized_status = raw_status.lower()
        if normalized_status in {"completed", "complete", "success", "succeeded"}:
            url = payload.get("url")
            if not url:
                raise VideoLocalizationError(
                    "Agnes 已确认视频任务完成，但响应中没有成片 URL；本地未重新提交，请稍后核对供应商任务。",
                    provider_task_id=provider_task_id,
                    provider_status=raw_status,
                )
            return {"status": "completed", "provider_status": raw_status, "asset_url": url}
        if normalized_status in {"failed", "error", "cancelled", "canceled"}:
            return {
                "status": "failed",
                "provider_status": raw_status,
                "error": str(payload.get("error") or "未知错误")[:1000],
            }
        if normalized_status in {"queued", "pending", "created", "waiting"}:
            status = "queued"
        else:
            status = "processing"
        return {"status": status, "provider_status": raw_status}

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        task = self.submit_video(project=project)
        timeout = int(self.profile.params.get("timeout_seconds", 300))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = _poll_video_after_submission(self, task["provider_task_id"])
            if status["status"] == "completed":
                return {
                    "asset_url": status["asset_url"],
                    "summary": "Agnes 视频生成完成",
                    "task_id": task["task_id"],
                }
            if status["status"] == "failed":
                raise MediaProviderError(f"Agnes 视频任务失败：{status.get('error') or '未知错误'}")
            self.sleep(3.0)
        raise VideoSubmissionUncertainError(
            f"Agnes 视频生成超过 {timeout} 秒仍未完成，供应商任务 ID：{task['provider_task_id']}。"
            "供应商任务可能仍在运行；请先核对状态和费用，再决定是否重试。",
            provider_task_id=task["provider_task_id"],
        )

    @staticmethod
    def _raise_for_response(
        response: httpx.Response,
        action: str,
        *,
        uncertain_submission: bool = False,
    ) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            try:
                payload = exc.response.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            nested_error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            code = payload.get("code") or nested_error.get("code")
            message = payload.get("message") or nested_error.get("message") or ""
            message = str(message)
            request_id = (
                payload.get("request_id")
                or payload.get("requestId")
                or exc.response.headers.get("x-request-id")
                or exc.response.headers.get("request-id")
            )
            if not request_id and message:
                match = re.search(r"\brequest\s*id\s*[:=]\s*([A-Za-z0-9._-]+)", message, re.IGNORECASE)
                request_id = match.group(1) if match else None
            if code == "video_queue_full":
                detail = (
                    "Agnes 视频生成队列已满，供应商暂时无法受理新任务。"
                    "请稍后手动重试；平台不会自动重复提交。"
                )
                if request_id:
                    detail += f" 请求 ID：{request_id}。"
                raise MediaProviderError(detail) from exc

            detail = f"{code}: {message}" if code and message else message or exc.response.text[:1000]
            if request_id and str(request_id) not in detail:
                detail += f"（请求 ID：{request_id}）"
            status_code = exc.response.status_code
            if uncertain_submission and (status_code == 408 or status_code >= 500):
                raise VideoSubmissionUncertainError(
                    f"{action}返回 HTTP {status_code}，供应商是否已受理未知：{detail} "
                    "请先核对供应商任务，再决定是否重试。"
                ) from exc
            raise MediaProviderError(
                f"{action}失败（HTTP {status_code}）：{detail}"
            ) from exc


class OpenAICompatibleAudioProvider:
    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore,
        *,
        client: httpx.Client | None = None,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))

    def generate_speech(self, *, text: str, voice: str | None = None) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("音频模型缺少 API Key，请在模型配置中填写。")
        params = self.profile.params
        if params.get("operation", "speech") != "speech":
            raise MediaProviderError("所选音频模型配置为转写模型，不能用于语音生成。")
        try:
            response = self.client.post(
                f"{self.profile.base_url.rstrip('/')}/audio/speech",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.profile.model_id,
                    "input": text,
                    "voice": voice or params.get("voice", "alloy"),
                    "response_format": params.get("format", "mp3"),
                },
            )
        except httpx.HTTPError as exc:
            raise AudioSubmissionUncertainError(
                "语音生成请求连接中断，供应商是否已接受任务无法确认；请核对供应商任务和账单后再决定是否重试。"
            ) from exc

        request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 408 or status_code >= 500:
                raise AudioSubmissionUncertainError(
                    f"音频服务返回 HTTP {status_code}，生成结果未知；请核对供应商任务和账单后再决定是否重试。",
                    provider_status_code=status_code,
                    provider_request_id=request_id,
                ) from exc
            raise MediaProviderError(
                f"音频服务返回 HTTP {status_code}: {exc.response.text[:1000]}"
            ) from exc

        content_type = response.headers.get("content-type", "audio/mpeg").lower()
        if not response.content or content_type.startswith(("application/json", "text/")):
            raise AudioSubmissionUncertainError(
                "音频服务返回空内容或非音频响应，提交结果无法确认；请先核对供应商任务和账单，不要盲目重试。",
                provider_request_id=request_id,
            )
        suffix = "." + str(params.get("format", "mp3"))
        try:
            asset_url = self.assets.save(response.content, suffix)
        except Exception as exc:
            raise AudioSubmissionUncertainError(
                "语音可能已生成，但保存到本地媒体库失败；请检查本地存储并核对供应商账单，不要重新提交。",
                provider_request_id=request_id,
                error_category="localization_error",
            ) from exc
        return {"asset_url": asset_url, "mime_type": response.headers.get("content-type", "audio/mpeg")}

    def transcribe(self, *, filename: str, content: bytes) -> str:
        if not self.api_key:
            raise MediaProviderError("音频模型缺少 API Key，请在模型配置中填写。")
        if self.profile.params.get("operation") != "transcription":
            raise MediaProviderError("所选音频模型配置为语音生成模型，不能用于转写。")
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            response = self.client.post(
                f"{self.profile.base_url.rstrip('/')}/audio/transcriptions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                data={"model": self.profile.model_id},
                files={"file": (Path(filename).name, content, mime_type)},
            )
        except httpx.HTTPError as exc:
            raise AudioSubmissionUncertainError(
                "音频转写请求连接中断，供应商是否已接受请求无法确认；请核对供应商任务和账单后再决定是否重试。"
            ) from exc

        request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 408 or status_code >= 500:
                raise AudioSubmissionUncertainError(
                    f"音频转写服务返回 HTTP {status_code}，供应商是否已处理请求无法确认；"
                    "请核对供应商任务和账单后再决定是否重试。",
                    provider_status_code=status_code,
                    provider_request_id=request_id,
                ) from exc
            raise MediaProviderError(
                f"音频服务返回 HTTP {status_code}: {exc.response.text[:1000]}"
            ) from exc

        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            raise AudioSubmissionUncertainError(
                "音频转写服务返回无法解析的响应，结果无法确认；请核对供应商任务和账单后再决定是否重试。",
                provider_request_id=request_id,
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            raise AudioSubmissionUncertainError(
                "音频转写服务响应未包含有效转写文本，结果无法确认；请核对供应商任务和账单后再决定是否重试。",
                provider_request_id=request_id,
            )
        return payload["text"]

    @staticmethod
    def _raise_for_response(response: httpx.Response) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MediaProviderError(
                f"音频服务返回 HTTP {exc.response.status_code}: {exc.response.text[:1000]}"
            ) from exc


class DashScopeImageProvider:
    """阿里云百炼文生图（qwen-image 系列走 multimodal-generation 原生接口）。

    这条接口同步返回、秒级出图，画幅用 `宽*高` 形式且受模型像素范围约束
    （实测 928*1664 有效）。返回的是带签名的临时 OSS 链接，必须立刻下载进平台
    媒体库，否则审阅、合成、交付阶段会拿到过期地址。
    """

    GENERATE_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
    ASPECT_SIZES = {
        "9:16": "928*1664",
        "2:3": "1024*1536",
        "3:4": "1104*1472",
        "1:1": "1328*1328",
        "4:3": "1472*1104",
        "16:9": "1664*928",
        "21:9": "1664*714",
    }

    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore,
        *,
        client: httpx.Client | None = None,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(180.0, connect=15.0))

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _endpoint_root(self) -> str:
        base = self.profile.base_url.rstrip("/")
        for suffix in ("/compatible-mode/v1", "/api/v1", "/v1"):
            if base.endswith(suffix):
                return base[: -len(suffix)]
        return base

    def _size(self, aspect_ratio: str) -> str:
        params = dict(self.profile.params)
        configured = str(params.get("size") or "").strip()
        if configured:
            return configured
        return self.ASPECT_SIZES.get(aspect_ratio or "", self.ASPECT_SIZES["9:16"])

    def generate_image(self, *, prompt: str, aspect_ratio: str = "9:16") -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("图像模型缺少 API Key，请在模型配置中填写。")
        text = str(prompt or "").strip()
        if not text:
            raise MediaProviderError("图像生成缺少提示词。")
        params = dict(self.profile.params)
        body = {
            "model": self.profile.model_id,
            "input": {"messages": [{"role": "user", "content": [{"text": text}]}]},
            "parameters": {
                "size": self._size(aspect_ratio),
                "n": 1,
                "prompt_extend": bool(params.get("prompt_extend", False)),
                "watermark": bool(params.get("watermark", False)),
            },
        }
        try:
            response = self.client.post(
                f"{self._endpoint_root()}{self.GENERATE_PATH}",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise ImageSubmissionUncertainError(
                f"图像服务请求中断；供应商可能已接受请求，未自动重试：{exc}"
            ) from exc
        if response.status_code == 408 or response.status_code >= 500:
            raise ImageSubmissionUncertainError(
                f"图像服务返回 HTTP {response.status_code}；请求可能已被接受，未自动重试。"
            )
        if response.status_code >= 400:
            raise MediaProviderError(f"图像服务返回 {response.status_code}：{_error_message(response)}")
        remote_url = self._image_url(response)
        try:
            download = self.client.get(remote_url)
        except httpx.HTTPError as exc:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但下载到本机媒体库失败；未自动重新生成：{exc}"
            ) from exc
        if download.status_code >= 400:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但下载失败（HTTP {download.status_code}）；未自动重新生成。"
            )
        content = download.content
        if not content:
            raise ImageSubmissionUncertainError(
                "图像服务已生成响应，但下载到空图片；未自动重新生成。"
            )
        try:
            asset_url = self.assets.save(content, ".png")
        except OSError as exc:
            raise ImageSubmissionUncertainError(
                f"图片已生成，但保存到本地媒体库失败；未自动重新生成：{exc}"
            ) from exc
        return {"asset_url": asset_url, "mime_type": "image/png", "size_bytes": len(content)}

    @staticmethod
    def _image_url(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError as exc:
            raise ImageSubmissionUncertainError(
                "图像服务已响应，但内容无法解析；请求结果不确定，未自动重试。"
            ) from exc
        output = payload.get("output") if isinstance(payload, dict) else None
        choices = output.get("choices") if isinstance(output, dict) else None
        if not isinstance(choices, list):
            choices = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                url = item.get("image") or item.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return url
        raise ImageSubmissionUncertainError(
            "图像服务已响应，但没有图片地址；请求结果不确定，未自动重试。"
        )


def create_image_provider(profile: ModelProfile, api_key: str, assets: AssetStore) -> ImageProvider:
    if profile.adapter == "dashscope_image":
        return DashScopeImageProvider(profile, api_key, assets)
    if profile.adapter in {"agnes_image", "openai_images"}:
        return OpenAICompatibleImageProvider(profile, api_key, assets)
    raise MediaProviderError(f"图像模型适配器未实现：{profile.adapter}")


class ComfyUILTXVideoProvider:
    """Local-only LTX image-to-video adapter backed by ComfyUI's prompt API."""

    LABEL = "本地 LTX"

    MAX_IMAGE_BYTES = 20 * 1024 * 1024
    MAX_VIDEO_BYTES = 256 * 1024 * 1024
    LOST_TASK_GRACE_SECONDS = 120.0
    # 448×768 是 LTX 0.9.1 在当前 24 GB 机器上能保住细节的实用上限。
    MAX_PIXELS = 448 * 768
    # ComfyUI 0.45 的 SaveVideo 把结果写进 outputs[*]["images"]，旧版本用 "videos"/"gifs"。
    VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov", ".mkv", ".gif"})

    def __init__(
        self,
        profile: ModelProfile,
        assets: AssetStore,
        *,
        client: httpx.Client | None = None,
    ):
        self.profile = profile
        self.assets = assets
        # ComfyUI 偶尔会在成片已写入、历史记录尚未落库的短暂窗口内返回空历史。
        # 记录首次“队列和历史都查不到”的时间，只在宽限期过后才判定任务丢失。
        self._missing_since: dict[str, float] = {}
        parsed = urlparse(profile.base_url)
        hostname = (parsed.hostname or "").lower()
        is_loopback = hostname == "localhost" or hostname.endswith(".localhost")
        if not is_loopback:
            try:
                import ipaddress

                is_loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                is_loopback = False
        if (
            parsed.scheme != "http"
            or not is_loopback
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise MediaProviderError("ComfyUI 仅允许配置为本机 HTTP 地址（localhost / loopback IP）。")
        self.base_url = profile.base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=3.0))

    @property
    def ready(self) -> bool:
        try:
            response = self.client.get(f"{self.base_url}/system_stats", timeout=2.0)
            return response.is_success
        except httpx.HTTPError:
            return False

    def _local_asset_path(self, asset_url: str) -> Path:
        parsed = urlparse(asset_url)
        prefix = f"{self.assets.public_prefix}/"
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or not parsed.path.startswith(prefix):
            raise MediaProviderError(f"{self.LABEL} 只接受平台媒体目录中的关键帧，不会抓取远程图片。")
        name = unquote(parsed.path[len(prefix):])
        if not name or Path(name).name != name or name in {".", ".."} or "\\" in name:
            raise MediaProviderError("本地关键帧路径无效。")
        root = self.assets.directory.resolve()
        candidate = (root / name).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError as error:
            raise MediaProviderError("本地关键帧路径越界。") from error
        if not candidate.is_file():
            raise MediaProviderError("本地关键帧文件不存在；请重新导入并确认该镜头图片。")
        if candidate.stat().st_size > self.MAX_IMAGE_BYTES:
            raise MediaProviderError("关键帧超过 20 MiB，ComfyUI 本地适配器拒绝上传。")
        return candidate

    @staticmethod
    def _http_error(action: str, response: httpx.Response) -> MediaProviderError:
        detail = response.text[:1200]
        return MediaProviderError(f"ComfyUI {action}失败（HTTP {response.status_code}）：{detail}")

    def _upload_reference_image(self, asset_url: str) -> str:
        image_path = self._local_asset_path(asset_url)
        mime_type = mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
        try:
            response = self.client.post(
                f"{self.base_url}/upload/image",
                data={"type": "input", "overwrite": "true"},
                files={"image": (image_path.name, image_path.read_bytes(), mime_type)},
            )
        except httpx.HTTPError as error:
            raise MediaProviderError(f"连接本机 ComfyUI 上传参考帧失败：{error}") from error
        if not response.is_success:
            raise self._http_error("参考帧上传", response)
        try:
            payload = response.json()
        except ValueError as error:
            raise MediaProviderError("ComfyUI 参考帧上传响应不是有效 JSON。") from error
        name = str(payload.get("name") or "")
        subfolder = str(payload.get("subfolder") or "")
        if not name or Path(name).name != name or "\\" in name or ".." in name:
            raise MediaProviderError("ComfyUI 返回的参考帧名称无效。")
        if subfolder and (Path(subfolder).is_absolute() or ".." in Path(subfolder).parts or "\\" in subfolder):
            raise MediaProviderError("ComfyUI 返回的参考帧目录无效。")
        return f"{subfolder}/{name}" if subfolder else name

    def _validated_params(self) -> dict[str, Any]:
        params = self.profile.params
        width = int(params.get("width", 448))
        height = int(params.get("height", 768))
        frame_count = int(params.get("frame_count", 65))
        steps = int(params.get("steps", 25))
        fps = float(params.get("fps", 25))
        if (
            width < 64 or height < 64 or width > 1024 or height > 1024
            or width % 32 or height % 32
        ):
            raise MediaProviderError("本地 LTX 画面尺寸需为 64–1024 且为 32 的倍数。")
        if width * height > self.MAX_PIXELS:
            raise MediaProviderError(
                f"本地 LTX 单帧像素上限为 {self.MAX_PIXELS}（约 448×768）；再高会超出 24 GB 内存预算。"
            )
        if frame_count < 9 or frame_count > 121 or (frame_count - 1) % 8:
            raise MediaProviderError("本地 LTX 帧数需为 9–121 且满足 8n+1（121 帧 = 4.84 秒）。")
        if steps < 1 or steps > 40 or fps <= 0 or fps > 30:
            raise MediaProviderError("本地 LTX 帧率需在 1–30，采样步数需在 1–40。")
        return {"width": width, "height": height, "frame_count": frame_count, "steps": steps, "fps": fps}

    def _prompt_graph(self, project: dict[str, Any], image_name: str) -> dict[str, Any]:
        params = self.profile.params
        checked = self._validated_params()
        width = checked["width"]
        height = checked["height"]
        frame_count = checked["frame_count"]
        steps = checked["steps"]
        fps = checked["fps"]
        seed = uuid4().int % (2**32)
        video_prompt = str(project.get("video_prompt") or "").strip()
        if not video_prompt:
            raise MediaProviderError("本地视频生成缺少镜头提示词。")
        negative_prompt = str(project.get("negative_prompt") or "")
        prefix = f"agent-platform/{uuid4().hex}"
        return {
            "1": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": str(params.get("unet_name", "ltx-video-2b-v0.9.1-Q8_0.gguf"))}},
            "2": {"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": str(params.get("clip_name", "t5-v1_1-xxl-encoder-Q3_K_S.gguf")), "type": "ltxv"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": str(params.get("vae_name", "ltx-video-0.9.1-vae-comfy.safetensors"))}},
            "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": video_prompt[:5000], "clip": ["2", 0]}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt[:2000], "clip": ["2", 0]}},
            "7": {"class_type": "LTXVConditioning", "inputs": {"positive": ["5", 0], "negative": ["6", 0], "frame_rate": fps}},
            "8": {"class_type": "LTXVImgToVideo", "inputs": {"positive": ["7", 0], "negative": ["7", 1], "vae": ["3", 0], "image": ["4", 0], "width": width, "height": height, "length": frame_count, "batch_size": 1, "strength": float(params.get("strength", 1.0))}},
            "9": {"class_type": "ModelSamplingLTXV", "inputs": {"model": ["1", 0], "max_shift": float(params.get("max_shift", 2.05)), "base_shift": float(params.get("base_shift", 0.95)), "latent": ["8", 2]}},
            "10": {"class_type": "KSampler", "inputs": {"model": ["9", 0], "seed": seed, "steps": steps, "cfg": float(params.get("cfg", 3.0)), "sampler_name": str(params.get("sampler_name", "euler")), "scheduler": str(params.get("scheduler", "sgm_uniform")), "positive": ["8", 0], "negative": ["8", 1], "latent_image": ["8", 2], "denoise": 1.0}},
            "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]}},
            "12": {"class_type": "CreateVideo", "inputs": {"images": ["11", 0], "fps": fps}},
            "13": {"class_type": "SaveVideo", "inputs": {"video": ["12", 0], "filename_prefix": prefix, "format": "mp4", "format.codec": "h264"}},
        }

    def submit_video(self, *, project: dict[str, Any]) -> dict[str, str]:
        self._validated_params()
        references = project.get("reference_images") or []
        if len(references) != 1:
            raise MediaProviderError(f"{self.LABEL} 图生视频必须先导入并人工确认一张当前镜头关键帧。")
        image_name = self._upload_reference_image(str(references[0]))
        graph = self._prompt_graph(project, image_name)
        try:
            response = self.client.post(
                f"{self.base_url}/prompt",
                json={"prompt": graph, "client_id": f"agent-platform-{uuid4().hex}"},
            )
        except httpx.HTTPError as error:
            raise MediaProviderError(f"连接本机 ComfyUI 提交视频任务失败：{error}") from error
        if not response.is_success:
            raise self._http_error("视频任务提交", response)
        try:
            payload = response.json()
        except ValueError as error:
            raise MediaProviderError("ComfyUI 任务提交响应不是有效 JSON。") from error
        prompt_id = str(payload.get("prompt_id") or "")
        if not prompt_id:
            errors = json.dumps(payload.get("node_errors") or payload, ensure_ascii=False)[:1200]
            raise MediaProviderError(f"ComfyUI 未接受任务：{errors}")
        return {"provider_task_id": prompt_id, "task_id": prompt_id}

    def _queued_status(self, prompt_id: str) -> dict[str, str]:
        try:
            response = self.client.get(f"{self.base_url}/queue", timeout=5.0)
            if not response.is_success:
                return {"status": "processing", "provider_status": "等待 ComfyUI 历史结果"}
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return {"status": "processing", "provider_status": "等待 ComfyUI 历史结果"}
        for key, label in (("queue_pending", "queued"), ("queue_running", "processing")):
            for task in payload.get(key, []):
                if isinstance(task, (list, tuple)) and len(task) > 1 and str(task[1]) == prompt_id:
                    self._missing_since.pop(prompt_id, None)
                    return {"status": label, "provider_status": f"ComfyUI {label}"}
        missing_since = self._missing_since.setdefault(prompt_id, time.monotonic())
        if time.monotonic() - missing_since < self.LOST_TASK_GRACE_SECONDS:
            return {"status": "processing", "provider_status": "ComfyUI 已完成，等待历史记录写入"}
        return {"status": "failed", "error": "ComfyUI 历史中找不到此任务；任务可能因服务重启而丢失。"}

    @staticmethod
    def _video_output(outputs: Any) -> dict[str, str] | None:
        if not isinstance(outputs, dict):
            return None
        for node_output in outputs.values():
            if not isinstance(node_output, dict):
                continue
            files = []
            for key in ("videos", "gifs", "images"):
                items = node_output.get(key)
                if isinstance(items, list):
                    files.extend(items)
            for item in files:
                if not isinstance(item, dict):
                    continue
                filename = str(item.get("filename") or "")
                subfolder = str(item.get("subfolder") or "")
                if Path(filename).suffix.lower() not in ComfyUILTXVideoProvider.VIDEO_SUFFIXES:
                    continue
                if (
                    not filename
                    or Path(filename).name != filename
                    or "\\" in filename
                    or Path(subfolder).is_absolute()
                    or ".." in Path(subfolder).parts
                    or "\\" in subfolder
                ):
                    continue
                return {"filename": filename, "subfolder": subfolder, "type": str(item.get("type") or "output")}
        return None

    def poll_video(self, *, provider_task_id: str) -> dict[str, Any]:
        prompt_id = str(provider_task_id)
        if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", prompt_id):
            return {"status": "failed", "error": "ComfyUI 任务 ID 格式无效。"}
        try:
            response = self.client.get(f"{self.base_url}/history/{prompt_id}", timeout=10.0)
        except httpx.HTTPError as error:
            raise MediaProviderError(f"查询本机 ComfyUI 任务失败：{error}") from error
        if not response.is_success:
            raise self._http_error("任务查询", response)
        try:
            payload = response.json()
        except ValueError as error:
            raise MediaProviderError("ComfyUI 任务状态响应不是有效 JSON。") from error
        entry = payload.get(prompt_id) if isinstance(payload, dict) else None
        if not isinstance(entry, dict):
            return self._queued_status(prompt_id)
        status_info = entry.get("status") if isinstance(entry.get("status"), dict) else {}
        status_text = str(status_info.get("status_str") or "").lower()
        messages = status_info.get("messages") or []
        if status_text in {"error", "failed"}:
            detail = json.dumps(messages, ensure_ascii=False)[:1200]
            return {"status": "failed", "provider_status": status_text, "error": detail or "ComfyUI 执行失败。"}
        output = self._video_output(entry.get("outputs"))
        if not (status_info.get("completed") or status_text in {"success", "completed"}) or not output:
            return self._queued_status(prompt_id)
        try:
            response = self.client.get(
                f"{self.base_url}/view",
                params={"filename": output["filename"], "subfolder": output["subfolder"], "type": output["type"]},
                timeout=30.0,
            )
        except httpx.HTTPError as error:
            raise MediaProviderError(f"从本机 ComfyUI 取回成片失败：{error}") from error
        if not response.is_success:
            raise self._http_error("成片下载", response)
        content = response.content
        if not content or len(content) > self.MAX_VIDEO_BYTES:
            return {"status": "failed", "error": "ComfyUI 成片为空或超过本地 256 MiB 安全上限。"}
        if len(content) < 12 or content[4:8] != b"ftyp":
            return {"status": "failed", "error": "ComfyUI 返回的成片不是有效 MP4。"}
        asset_url = self.assets.save(content, ".mp4")
        return {
            "status": "completed",
            "provider_status": status_text or "success",
            "asset_url": asset_url,
            "summary": f"本机 ComfyUI / {self.LABEL} 图生视频完成（研究测试配置）。",
        }

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        task = self.submit_video(project=project)
        timeout = int(self.profile.params.get("timeout_seconds", 300))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.poll_video(provider_task_id=task["provider_task_id"])
            if result.get("status") == "completed":
                return {key: result[key] for key in ("asset_url", "summary") if key in result} | {"task_id": task["task_id"]}
            if result.get("status") == "failed":
                raise MediaProviderError(str(result.get("error") or "ComfyUI 视频任务失败。"))
            time.sleep(1.0)
        raise MediaProviderError(f"本机 ComfyUI 视频任务超过 {timeout} 秒仍未完成；任务 ID：{task['task_id']}")


class ComfyUIWanVideoProvider(ComfyUILTXVideoProvider):
    """Local-only Wan2.2 TI2V-5B adapter.

    2B 的 LTX 在整帧尺度上编排不出人物动作；Wan2.2 5B 是 24 GB 统一内存里
    能跑出连贯动作的最小可用模型，代价是单镜头要十几分钟。
    """

    LABEL = "本地 Wan2.2"
    MAX_PIXELS = 480 * 832

    def _validated_params(self) -> dict[str, Any]:
        params = self.profile.params
        width = int(params.get("width", 480))
        height = int(params.get("height", 832))
        frame_count = int(params.get("frame_count", 121))
        steps = int(params.get("steps", 20))
        fps = float(params.get("fps", 24))
        if (
            width < 64 or height < 64 or width > 1024 or height > 1024
            or width % 32 or height % 32
        ):
            raise MediaProviderError("本地 Wan2.2 画面尺寸需为 64–1024 且为 32 的倍数。")
        if width * height > self.MAX_PIXELS:
            raise MediaProviderError(
                f"本地 Wan2.2 单帧像素上限为 {self.MAX_PIXELS}（480×832）；再高会超出 24 GB 内存预算。"
            )
        if frame_count < 9 or frame_count > 161 or frame_count % 4 != 1:
            raise MediaProviderError("本地 Wan2.2 帧数需为 9–161 且满足 4n+1（121 帧 = 5.04 秒）。")
        if steps < 1 or steps > 50 or fps <= 0 or fps > 30:
            raise MediaProviderError("本地 Wan2.2 帧率需在 1–30，采样步数需在 1–50。")
        return {"width": width, "height": height, "frame_count": frame_count, "steps": steps, "fps": fps}

    def _prompt_graph(self, project: dict[str, Any], image_name: str) -> dict[str, Any]:
        params = self.profile.params
        checked = self._validated_params()
        video_prompt = str(project.get("video_prompt") or "").strip()
        if not video_prompt:
            raise MediaProviderError("本地视频生成缺少镜头提示词。")
        negative_prompt = str(project.get("negative_prompt") or "")
        seed = uuid4().int % (2**32)
        prefix = f"agent-platform/{uuid4().hex}"
        return {
            "1": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": str(params.get("unet_name", "Wan2.2-TI2V-5B-Q5_K_M.gguf"))}},
            "2": {"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": str(params.get("clip_name", "umt5-xxl-encoder-Q5_K_M.gguf")), "type": "wan"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": str(params.get("vae_name", "wan2.2_vae.safetensors"))}},
            "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": video_prompt[:5000], "clip": ["2", 0]}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt[:2000], "clip": ["2", 0]}},
            "7": {"class_type": "Wan22ImageToVideoLatent", "inputs": {"vae": ["3", 0], "width": checked["width"], "height": checked["height"], "length": checked["frame_count"], "batch_size": 1, "start_image": ["4", 0]}},
            "8": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["1", 0], "shift": float(params.get("shift", 8.0))}},
            "9": {"class_type": "KSampler", "inputs": {"model": ["8", 0], "seed": seed, "steps": checked["steps"], "cfg": float(params.get("cfg", 5.0)), "sampler_name": str(params.get("sampler", "euler")), "scheduler": str(params.get("scheduler", "simple")), "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["7", 0], "denoise": 1.0}},
            "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["3", 0]}},
            "11": {"class_type": "CreateVideo", "inputs": {"images": ["10", 0], "fps": checked["fps"]}},
            "12": {"class_type": "SaveVideo", "inputs": {"video": ["11", 0], "filename_prefix": prefix, "format": "mp4", "format.codec": "h264"}},
        }


# 该服务用 ratio + resolution 控制画幅；实测 size 会被静默忽略（999*999 也照收）。
DASHSCOPE_RATIOS = frozenset({"16:9", "9:16", "1:1", "4:3", "3:4", "21:9"})
DASHSCOPE_RESOLUTIONS = frozenset({"480P", "720P", "1080P"})


class DashScopeVideoProvider:
    """阿里云百炼 / MaaS 的 DashScope 异步视频合成接口。

    该服务不是 OpenAI 兼容路径：提交走 /api/v1/services/aigc/video-generation/video-synthesis，
    轮询走 /api/v1/tasks/{task_id}，必须带 X-DashScope-Async: enable。
    成片地址会被下载进平台媒体库，保证合成、交付、元数据探测都能用本地文件。
    """

    LABEL = "Wan 3.0"
    CREATE_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
    TASK_PATH = "/api/v1/tasks/{task_id}"

    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore | None = None,
        *,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))
        self.sleep = sleep

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _endpoint_root(self) -> str:
        base = self.profile.base_url.rstrip("/")
        for suffix in ("/compatible-mode/v1", "/api/v1", "/v1"):
            if base.endswith(suffix):
                return base[: -len(suffix)]
        return base

    def _headers(self, *, asynchronous: bool = False) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if asynchronous:
            headers["X-DashScope-Async"] = "enable"
        return headers

    def _video_request_body(self, project: dict[str, Any]) -> dict[str, Any]:
        prompt = str(project.get("video_prompt") or "").strip()
        if not prompt:
            raise MediaProviderError("视频生成缺少提示词。")
        params = dict(self.profile.params)
        durations = [int(item) for item in (params.get("durations") or [5])]
        try:
            requested = int(round(float((project.get("brief") or {}).get("duration_seconds") or params.get("duration") or durations[0])))
        except (TypeError, ValueError):
            requested = durations[0]
        # 供应商只接受固定档位；向上取最近的可用档位，不足部分由剪辑补足
        chosen = next((value for value in sorted(durations) if value >= requested), max(durations))
        aspect = str(project.get("aspect_ratio") or params.get("ratio") or "16:9")
        if aspect not in DASHSCOPE_RATIOS:
            raise MediaProviderError(f"Wan 3.0 不支持画幅 {aspect}；可选：{'、'.join(sorted(DASHSCOPE_RATIOS))}。")
        resolution = str(params.get("resolution") or "1080P").upper()
        if resolution not in DASHSCOPE_RESOLUTIONS:
            raise MediaProviderError(f"Wan 3.0 不支持分辨率 {resolution}；可选：{'、'.join(sorted(DASHSCOPE_RESOLUTIONS))}。")
        body: dict[str, Any] = {
            "model": self.profile.model_id,
            "input": {"prompt": prompt},
            "parameters": {"ratio": aspect, "resolution": resolution, "duration": chosen},
        }
        negative = str(project.get("negative_prompt") or "").strip()
        if negative:
            body["input"]["negative_prompt"] = negative
        images = [str(url) for url in (project.get("reference_images") or []) if str(url).strip()]
        if images:
            # 实测：该部署收到 img_url 也照常出片，但画面与参考图无关（红蓝分屏首帧未生效），
            # 连 not-a-url 都会被接受。因此宁可显式拒绝，也不产出"看起来用了关键帧"的假象。
            if not params.get("supports_reference_image", False):
                raise MediaProviderError(
                    "Wan 3.0 不支持图生视频：供应商会静默忽略参考图，关键帧不会参与生成。"
                    "请改用本机 Wan2.2 TI2V（支持首帧条件）或其它图生视频模型。"
                )
            body["input"]["img_url"] = images[0]
        return body

    def submit_video(self, *, project: dict[str, Any]) -> dict[str, str]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        body = self._video_request_body(project)
        try:
            response = self.client.post(
                f"{self._endpoint_root()}{self.CREATE_PATH}",
                headers=self._headers(asynchronous=True),
                json=body,
            )
        except httpx.HTTPError as exc:
            raise VideoSubmissionUncertainError(
                "视频任务提交请求异常，供应商是否已受理未知。请先核对供应商任务，再决定是否重试。"
            ) from exc
        self._raise_for_response(response, "创建视频任务", uncertain_submission=True)
        try:
            payload = response.json()
        except ValueError as exc:
            raise VideoSubmissionUncertainError(
                "供应商已响应，但返回内容无法识别，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            ) from exc
        output = payload.get("output") if isinstance(payload, dict) else None
        task_id = str((output or {}).get("task_id") or "").strip()
        if not task_id:
            raise VideoSubmissionUncertainError(
                "响应中没有 task_id，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            )
        return {"provider_task_id": task_id, "task_id": task_id}

    def poll_video(self, *, provider_task_id: str) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        try:
            response = self.client.get(
                f"{self._endpoint_root()}{self.TASK_PATH.format(task_id=provider_task_id)}",
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise MediaProviderError("查询视频任务暂时失败。") from exc
        self._raise_for_response(response, "查询视频任务")
        try:
            payload = response.json()
        except ValueError as exc:
            raise MediaProviderError("视频任务状态响应无法识别。") from exc
        if not isinstance(payload, dict):
            raise MediaProviderError("视频任务状态响应格式无效。")
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        raw_status = str(output.get("task_status") or payload.get("task_status") or "").upper()
        if raw_status in {"SUCCEEDED", "SUCCESS", "COMPLETED"}:
            remote_url = self._video_url(output)
            if not remote_url:
                raise VideoLocalizationError(
                    "视频任务已完成，但响应没有成片地址；保留供应商任务 ID 以便再次核对。",
                    provider_task_id=provider_task_id,
                    provider_status=raw_status,
                )
            try:
                asset_url = self._localise(remote_url)
            except Exception as exc:
                raise VideoLocalizationError(
                    f"视频任务已完成，但成片下载或本地保存失败：{exc}",
                    provider_task_id=provider_task_id,
                    provider_status=raw_status,
                ) from exc
            return {"status": "completed", "provider_status": raw_status, "asset_url": asset_url}
        if raw_status in {"FAILED", "CANCELED", "CANCELLED", "UNKNOWN"}:
            message = output.get("message") or payload.get("message") or output.get("code") or "未知错误"
            return {"status": "failed", "provider_status": raw_status, "error": str(message)[:1000]}
        status = "queued" if raw_status in {"PENDING", "QUEUED", "CREATED", "WAITING"} else "processing"
        return {"status": status, "provider_status": raw_status or "UNKNOWN"}

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        task = self.submit_video(project=project)
        timeout = int(self.profile.params.get("timeout_seconds", 900))
        interval = float(self.profile.params.get("poll_interval_seconds", 5))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = _poll_video_after_submission(self, task["provider_task_id"])
            if status["status"] == "completed":
                return {
                    "asset_url": status["asset_url"],
                    "summary": f"{self.LABEL} 视频生成完成",
                    "task_id": task["task_id"],
                }
            if status["status"] == "failed":
                raise MediaProviderError(f"{self.LABEL} 视频任务失败：{status.get('error') or '未知错误'}")
            self.sleep(interval)
        raise VideoSubmissionUncertainError(
            f"{self.LABEL} 视频生成超过 {timeout} 秒仍未完成，供应商任务 ID：{task['provider_task_id']}。"
            "供应商任务可能仍在运行；请先核对状态和费用，再决定是否重试。",
            provider_task_id=task["provider_task_id"],
        )

    @staticmethod
    def _video_url(output: dict[str, Any]) -> str:
        for key in ("video_url", "output_video_url", "url"):
            value = output.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        for key in ("video_urls", "results"):
            items = output.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.startswith(("http://", "https://")):
                        return item
                    if isinstance(item, dict):
                        for nested in ("video_url", "url"):
                            value = item.get(nested)
                            if isinstance(value, str) and value.startswith(("http://", "https://")):
                                return value
        return ""

    def _localise(self, remote_url: str) -> str:
        if self.assets is None:
            return remote_url
        try:
            response = self.client.get(remote_url, timeout=httpx.Timeout(300.0, connect=30.0))
        except httpx.HTTPError as exc:
            raise MediaProviderError("成片已生成，但下载到本机媒体库失败；请确认网络后重试。") from exc
        if response.status_code >= 400:
            raise MediaProviderError(f"成片已生成，但下载被拒绝（HTTP {response.status_code}）。")
        ensure_video_bytes(response.content, source="成片下载")
        return self.assets.save(response.content, ".mp4")

    def _raise_for_response(self, response: httpx.Response, action: str, *, uncertain_submission: bool = False) -> None:
        if 200 <= response.status_code < 300:
            return
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("message") or (payload.get("error") or {}).get("message") or payload.get("code") or "")
        detail = f"（HTTP {response.status_code}）{message[:300]}"
        if uncertain_submission and response.status_code >= 500:
            raise VideoSubmissionUncertainError(
                f"{action}时供应商返回服务端错误{detail}，任务是否已受理未知。请先核对供应商任务，再决定是否重试。"
            )
        raise MediaProviderError(f"{action}失败{detail}")


class DashScopeVideoTransformProvider(DashScopeVideoProvider):
    """视频风格转换：拿平台里已有的片段 + 风格提示词，重绘成新片段。

    与文生视频 provider 的差别（都来自实测，不是猜的）：
    - 输入是现成片段，提交时报 input.video_url；只给 prompt 会报 parse input json error；
    - 供应商只能下载公网可读地址，oss:// 私有对象一律 oss download error，因此先
      POST /api/v1/files 上传，再取 GET /api/v1/files/{id} 里的预签名直链；
    - 体积 <1 MB 时会被按整 MB 取整判成 0 MB 并报"体积越界"，所以不足 1 MB 时
      用无损放大重编码把体积顶上去；
    - 输入片段时长上限 30 秒；
    - 成功结果的地址字段是 output_video_url。
    """

    LABEL = "Video Style Transform"
    FILES_PATH = "/api/v1/files"
    MIN_UPLOAD_BYTES = 1024 * 1024
    MAX_INPUT_SECONDS = 30.0

    def _source_path(self, project: dict[str, Any]) -> Path:
        url = str(project.get("source_video") or "").strip()
        if not url:
            raise MediaProviderError("视频风格转换需要输入片段，但本次任务没有提供源视频。")
        if self.assets is None:
            raise MediaProviderError("未配置媒体库，视频风格转换无法读取输入片段。")
        prefix = f"{self.assets.public_prefix}/"
        if not url.startswith(prefix):
            raise MediaProviderError("视频风格转换的输入片段必须来自平台本机媒体库。")
        path = self.assets.directory / url[len(prefix) :]
        if not path.is_file():
            raise MediaProviderError("输入片段已不在本机媒体库中，请先重新生成该镜头。")
        return path

    @staticmethod
    def _ffmpeg() -> str:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()

    def _ensure_uploadable(self, path: Path) -> Path:
        if path.stat().st_size >= self.MIN_UPLOAD_BYTES:
            return path
        target = path.with_name(f"{path.stem}-uplift{path.suffix}")
        for scale in (1, 2, 3):
            command = [self._ffmpeg(), "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(path)]
            if scale > 1:
                command += ["-vf", f"scale=iw*{scale}:ih*{scale}"]
            command += [
                "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-an", str(target),
            ]
            try:
                subprocess.run(command, check=True, capture_output=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise MediaProviderError("输入片段重编码失败，无法上传给风格转换服务。") from exc
            if target.stat().st_size >= self.MIN_UPLOAD_BYTES:
                break
        return target

    def _upload_and_sign(self, path: Path) -> str:
        auth = {"Authorization": f"Bearer {self.api_key}"}
        root = self._endpoint_root()
        try:
            upload = self.client.post(
                f"{root}{self.FILES_PATH}",
                headers=auth,
                files={"file": (path.name, path.read_bytes(), "video/mp4")},
                timeout=httpx.Timeout(300.0, connect=30.0),
            )
        except httpx.HTTPError as exc:
            raise VideoSubmissionUncertainError("上传输入片段时网络异常，供应商是否已受理未知。") from exc
        self._raise_for_response(upload, "上传输入片段")
        try:
            payload = upload.json()
            uploaded = ((payload.get("data") or {}).get("uploaded_files") or [])[0]
            file_id = str(uploaded.get("file_id") or "").strip()
        except (ValueError, IndexError, TypeError, AttributeError) as exc:
            raise VideoSubmissionUncertainError("上传输入片段后未能取得文件标识，任务是否已受理未知。") from exc
        if not file_id:
            raise VideoSubmissionUncertainError("上传输入片段后未能取得文件标识，任务是否已受理未知。")
        detail = self.client.get(f"{root}{self.FILES_PATH}/{file_id}", headers=auth)
        self._raise_for_response(detail, "获取输入片段地址")
        try:
            url = str(((detail.json().get("data") or {}).get("url")) or "").strip()
        except (ValueError, AttributeError) as exc:
            raise MediaProviderError("输入片段地址响应无法识别。") from exc
        if not url.startswith(("http://", "https://")):
            raise MediaProviderError("供应商没有返回可下载的输入片段地址。")
        return url

    def _video_request_body(self, project: dict[str, Any]) -> dict[str, Any]:
        prompt = str(self.profile.params.get("style_prompt") or project.get("video_prompt") or "").strip()
        if not prompt:
            raise MediaProviderError("视频风格转换缺少风格提示词。")
        path = self._source_path(project)
        uploadable = self._ensure_uploadable(path)
        try:
            video_url = self._upload_and_sign(uploadable)
        finally:
            if uploadable != path:
                uploadable.unlink(missing_ok=True)
        return {"model": self.profile.model_id, "input": {"video_url": video_url, "prompt": prompt}}


AIXINGHUO_ASPECTS = frozenset({"1:1", "16:9", "9:16"})
AIXINGHUO_RESOLUTIONS = frozenset({"480p", "720p"})
AIXINGHUO_MIN_DURATION = 5
AIXINGHUO_MAX_DURATION = 15
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


class AixinghuoGrokVideoProvider:
    """AI星火（aixinghuo.net）中转站的 Grok 视频接口。

    端点以线上实测为准（文档里的 `/v1/video/create`、`/v1/video/query`、`/api/upload`
    在该域名上返回 404 Invalid URL，不可用）：

    提交：POST {root}/v1/videos/generations   -> {id | request_id, ...}
    轮询：GET  {root}/v1/videos/{request_id}  -> {status, video_url | url, ...}
    兜底：GET  {root}/v1/videos/{request_id}/content -> 直接返回视频字节
    图床：POST {root}/v1/files（multipart），拿公网地址给 image.url 用

    官方格式契约（文档 api-496840139）：
    - aspect_ratio 只接受 1:1 / 16:9 / 9:16
    - resolution 只接受 480p / 720p
    - duration 取值 [1, 15]
    - image（单图）与 reference_images（多图）互斥

    三处都不做静默夹取：不支持的画幅/分辨率/时长一律显式报错。
    本机关键帧（/media/...）在 127.0.0.1 上，供应商取不到，必须先换公网地址；
    换不到就报错，绝不静默丢掉关键帧再假装是图生视频。
    """

    LABEL = "Grok 视频"
    # data URL 兜底时把关键帧缩到这个宽度以内；实测 720 宽 JPEG 约 88 KB，够用。
    MAX_REFERENCE_SIDE = 720
    QUERY_PATH = "/v1/videos"
    CONTENT_SUFFIX = "/content"
    UPLOAD_PATH = "/v1/files"
    # 线上实测：文档里的 /v1/video/create 与 /v1/video/query 返回 404 Invalid URL，
    # 真正可以打到的是下面三种提交形态，查询统一是 GET /v1/videos/{id}。
    # 默认按顺序尝试，只有“路由不存在”的回 404 才换下一种，并把实际用的形态写进结果。
    CREATE_SHAPES: dict[str, tuple[str, str]] = {
        "official": ("/v1/videos/generations", "json"),
        "xai": ("/v1/video/generations", "json"),
        "openai": ("/v1/videos", "multipart"),
    }

    COMPLETED_STATUSES = frozenset(
        {
            "completed",
            "complete",
            "done",
            "finished",
            "succeeded",
            "success",
            "video_generation_completed",
            "video_upsampling_completed",
        }
    )
    FAILED_STATUSES = frozenset(
        {
            "failed",
            "failure",
            "error",
            "cancelled",
            "canceled",
            "expired",
            "video_generation_failed",
            "video_upsampling_failed",
        }
    )
    QUEUED_STATUSES = frozenset({"pending", "queued", "created", "waiting", "submitted"})

    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore | None = None,
        *,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))
        self.sleep = sleep

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _root(self) -> str:
        base = self.profile.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        return base

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    @staticmethod
    def _aspect_for(aspect: Any) -> str:
        value = str(aspect or "").strip()
        if value not in AIXINGHUO_ASPECTS:
            raise MediaProviderError(
                f"Grok 视频不支持画幅 {value or '（空）'}；官方格式只接受 "
                f"{'、'.join(sorted(AIXINGHUO_ASPECTS))}。请改项目画幅后重试。"
            )
        return value

    def _resolution(self) -> str:
        raw = self.profile.params.get("resolution") or self.profile.params.get("size") or "720p"
        value = str(raw).strip().lower()
        if value not in AIXINGHUO_RESOLUTIONS:
            raise MediaProviderError(
                f"Grok 视频分辨率只支持 480p / 720p，当前配置为 {raw}。"
                "请把模型参数里的 resolution 改成 720p 再重试。"
            )
        return value

    def _duration(self, project: dict[str, Any]) -> int:
        brief = project.get("brief") if isinstance(project.get("brief"), dict) else {}
        raw = (
            project.get("duration_seconds")
            or brief.get("duration_seconds")
            or self.profile.params.get("duration")
            or 5
        )
        try:
            seconds = int(round(float(raw)))
        except (TypeError, ValueError) as exc:
            raise MediaProviderError(f"Grok 视频时长无法解析：{raw!r}。") from exc
        if not AIXINGHUO_MIN_DURATION <= seconds <= AIXINGHUO_MAX_DURATION:
            raise MediaProviderError(
                f"Grok 视频时长必须是 {AIXINGHUO_MIN_DURATION}–{AIXINGHUO_MAX_DURATION} 秒整数"
                f"（上游原文：seconds must be an integer from {AIXINGHUO_MIN_DURATION} to "
                f"{AIXINGHUO_MAX_DURATION}），当前为 {seconds} 秒。"
                "更短的镜头请在合成阶段裁切，不要指望模型生成。"
            )
        return seconds

    def _local_file(self, url: str) -> Path | None:
        """把平台的本地媒体地址还原成磁盘文件；外网地址返回 None。"""
        if self.assets is None:
            return None
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme and host and host not in LOOPBACK_HOSTS:
            return None
        path = parsed.path if parsed.scheme else url
        if not path.startswith(self.assets.public_prefix):
            return None
        candidate = self.assets.directory / Path(path).name
        return candidate if candidate.is_file() else None

    def _upload_reference(self, url: str) -> str:
        """把本机关键帧换成供应商能取到的引用。

        实测（2026-11-16）：中转站的 /v1/files 无论把 model 放在 form、query 还是
        header 上都回 400「Model name not specified」，换不到公网地址；但 image.url
        直接收 data URL 并成功出片（task_ntl2dMk...）。因此这里先试图床，拿不到
        公网地址就退回内嵌 data URL。两条都不通才报错——绝不静默丢掉关键帧。
        """
        path = self._local_file(url)
        if path is None:
            return url
        public = self._try_upload_reference(path)
        if public:
            return public
        return self._reference_data_url(path)

    def _try_upload_reference(self, path: Path) -> str:
        """尝试走图床换公网地址；任何失败都返回空串交给 data URL 兜底。"""
        try:
            content = path.read_bytes()
        except OSError:
            return ""
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        try:
            response = self.client.post(
                f"{self._root()}{self.UPLOAD_PATH}",
                headers={"Authorization": f"Bearer {self.api_key}"},
                files={"file": (path.name, content, mime)},
                data={"model": self.profile.model_id},
            )
        except httpx.HTTPError:
            return ""
        if response.status_code >= 400:
            return ""
        try:
            return self._find_public_url(response.json())
        except ValueError:
            return ""

    def _reference_data_url(self, path: Path) -> str:
        """把关键帧压成 JPEG data URL 内嵌进 image.url。"""
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        target = path.with_name(f"{path.stem}-grok.jpg")
        try:
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error",
                    "-i", str(path),
                    "-vf", f"scale='min({self.MAX_REFERENCE_SIDE},iw)':-2",
                    "-q:v", "4", str(target),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            raw = target.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaProviderError(
                f"关键帧 {path.name} 转 JPEG 失败，垫图没生效。"
            ) from exc
        finally:
            target.unlink(missing_ok=True)
        if not raw:
            raise MediaProviderError(f"关键帧 {path.name} 转 JPEG 后没有内容，垫图没生效。")
        return "data:image/jpeg;base64," + base64.b64encode(raw).decode()

    @classmethod
    def _find_public_url(cls, payload: Any) -> str:
        if isinstance(payload, str):
            return payload if payload.startswith(("http://", "https://")) else ""
        if isinstance(payload, dict):
            for key in ("url", "image_url", "imageUrl", "src", "link", "file_url"):
                value = payload.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
            for value in payload.values():
                found = cls._find_public_url(value)
                if found:
                    return found
        if isinstance(payload, list):
            for item in payload:
                found = cls._find_public_url(item)
                if found:
                    return found
        return ""

    def reference_urls(self, project: dict[str, Any]) -> list[str]:
        """项目里的参考图换成供应商可用的公网地址（本机图会先上传）。"""
        return [
            self._upload_reference(str(url))
            for url in (project.get("reference_images") or [])
            if str(url).strip()
        ]

    def _video_request_body(self, project: dict[str, Any]) -> dict[str, Any]:
        prompt = self._prompt_with_native_media(project)
        if not prompt:
            raise MediaProviderError("视频生成缺少提示词。")
        body: dict[str, Any] = {
            "model": self.profile.model_id,
            "prompt": prompt,
            "resolution": self._resolution(),
            "aspect_ratio": self._aspect_for(project.get("aspect_ratio") or "16:9"),
            "duration": self._duration(project),
        }
        references = self.reference_urls(project)
        if len(references) == 1:
            body["image"] = {"url": references[0]}
        elif references:
            # 文档：image 与 reference_images 不能一起用，多图只走 reference_images
            body["reference_images"] = [{"url": url} for url in references]
        return body

    @staticmethod
    def _prompt_with_native_media(project: dict[str, Any]) -> str:
        """Append only user-approved spoken/caption content to the native prompt.

        Grok can produce an audio track and in-frame captions. Keeping this as
        prompt guidance avoids a second TTS/subtitle pass and prevents the model
        from inventing dialogue when the shot has no authored lines.
        """
        base = str(project.get("video_prompt") or "").strip()
        native_audio = project.get("native_audio") is True
        native_subtitles = project.get("native_subtitles") is True
        dialogue = str(project.get("dialogue") or "").strip()
        voiceover = str(project.get("voiceover") or "").strip()
        screen_text = str(project.get("screen_text") or "").strip()
        sound_design = str(project.get("sound_design") or "").strip()
        if not (native_audio or native_subtitles):
            return base

        guidance: list[str] = []
        if native_audio:
            spoken: list[str] = []
            if dialogue:
                spoken.append(f"角色台词：「{dialogue}」")
            if voiceover:
                spoken.append(f"画外旁白：「{voiceover}」")
            if spoken:
                guidance.append(
                    "生成原生音轨，使用与画面同步的清晰人声：" + "；".join(spoken)
                )
            else:
                guidance.append("生成原生环境音轨，不添加旁白或角色对白")
            if sound_design:
                guidance.append(f"声音设计：{sound_design}")
        if native_subtitles and screen_text:
            guidance.append(
                f"画面内烧录字幕「{screen_text}」，字体清晰、位于安全区、不得遮挡主体；字幕文字必须逐字一致"
            )
        return base + ("\n\n原生媒体要求：" + "。".join(guidance) + "。" if guidance else "")

    def _create_order(self) -> list[str]:
        forced = str(self.profile.params.get("format") or "").strip().lower()
        if forced:
            if forced not in self.CREATE_SHAPES:
                raise MediaProviderError(
                    f"未知的提交形态 format={forced}；可选：{'、'.join(self.CREATE_SHAPES)}。"
                )
            return [forced]
        return list(self.CREATE_SHAPES)

    @staticmethod
    def _missing_route(response: httpx.Response) -> bool:
        """中转站对不存在的路由固定返回 404 + Invalid URL；只有这种才换下一种形态。"""
        if response.status_code != 404:
            return False
        try:
            payload = response.json()
        except ValueError:
            return "invalid url" in response.text.lower()
        message = AixinghuoGrokVideoProvider._error_message(payload)
        return "invalid url" in message.lower()

    def _post_create(self, shape: str, body: dict[str, Any]) -> httpx.Response:
        path, style = self.CREATE_SHAPES[shape]
        url = f"{self._root()}{path}"
        if style == "json":
            return self.client.post(url, headers=self._headers(), json=body)
        # openai 形态是 multipart，字段名也不同（seconds / size / input_reference）
        image = body.get("image") if isinstance(body.get("image"), dict) else {}
        fields = {
            "model": str(body["model"]),
            "prompt": str(body["prompt"]),
            "seconds": str(body["duration"]),
            "size": str(body["aspect_ratio"]),
        }
        if image.get("url"):
            fields["input_reference"] = str(image["url"])
        # 只传 data= 时 httpx 会发 x-www-form-urlencoded；用 (None, value) 强制走 multipart
        return self.client.post(
            url,
            headers={"Authorization": f"Bearer {self.api_key}"},
            files={key: (None, value) for key, value in fields.items()},
        )

    def submit_video(self, *, project: dict[str, Any]) -> dict[str, str]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        body = self._video_request_body(project)
        order = self._create_order()
        response: httpx.Response | None = None
        used = order[0]
        skipped: list[str] = []
        for shape in order:
            used = shape
            try:
                response = self._post_create(shape, body)
            except httpx.HTTPError as exc:
                raise VideoSubmissionUncertainError(
                    "视频任务提交请求异常，供应商是否已受理未知。请先核对供应商任务，再决定是否重试。"
                ) from exc
            if self._missing_route(response) and shape != order[-1]:
                skipped.append(shape)
                continue
            break
        if response is None:  # pragma: no cover - order 恒非空
            raise VideoSubmissionUncertainError("视频任务没有真正提交出去。")
        self._raise_for_response(
            response,
            "创建视频任务" + (f"（已跳过不存在的形态：{'、'.join(skipped)}）" if skipped else ""),
            uncertain_submission=True,
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise VideoSubmissionUncertainError(
                "供应商已响应，但返回内容无法识别，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            ) from exc
        task_id = self._task_id(payload)
        if not task_id:
            raise VideoSubmissionUncertainError(
                "响应中没有任务 id，任务是否已受理未知。请核对供应商任务后再决定是否重试。"
            )
        return {"provider_task_id": task_id, "task_id": task_id, "create_format": used}

    @classmethod
    def _task_id(cls, payload: Any) -> str:
        if isinstance(payload, dict):
            for key in ("id", "request_id", "task_id", "video_id"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            for key in ("data", "result", "output", "response"):
                found = cls._task_id(payload.get(key))
                if found:
                    return found
        return ""

    def poll_video(self, *, provider_task_id: str) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("视频模型缺少 API Key，请在模型配置中填写。")
        url = f"{self._root()}{self.QUERY_PATH}/{quote(provider_task_id, safe='')}"
        try:
            response = self.client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise MediaProviderError("查询 Grok 视频任务暂时失败。") from exc
        self._raise_for_response(response, "查询视频任务")
        try:
            payload = response.json()
        except ValueError as exc:
            raise MediaProviderError("Grok 视频任务状态响应无法识别。") from exc
        if not isinstance(payload, dict):
            raise MediaProviderError("Grok 视频任务状态响应格式无效。")
        raw_status = str(payload.get("status") or "").strip()
        status = raw_status.lower()
        if status in self.COMPLETED_STATUSES:
            remote_url = self._video_url(payload)
            try:
                if remote_url:
                    asset_url = self._localise(remote_url)
                else:
                    # 响应字段没写进文档，先试 /content 直接取字节
                    asset_url = self._download_content(provider_task_id)
            except Exception as exc:
                raise VideoLocalizationError(
                    f"Grok 视频任务已完成，但成片下载或本地保存失败：{exc}",
                    provider_task_id=provider_task_id,
                    provider_status=raw_status,
                ) from exc
            return {"status": "completed", "provider_status": raw_status, "asset_url": asset_url}
        if status in self.FAILED_STATUSES:
            message = payload.get("error") or payload.get("message") or payload.get("fail_reason")
            if isinstance(message, dict):
                message = message.get("message") or json.dumps(message, ensure_ascii=False)
            return {
                "status": "failed",
                "provider_status": raw_status,
                "error": str(message or "未知错误")[:1000],
            }
        status_out = "queued" if status in self.QUEUED_STATUSES else "processing"
        return {"status": status_out, "provider_status": raw_status or "UNKNOWN"}

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        task = self.submit_video(project=project)
        timeout = int(self.profile.params.get("timeout_seconds", 900))
        interval = float(self.profile.params.get("poll_interval_seconds", 6))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = _poll_video_after_submission(self, task["provider_task_id"])
            if status["status"] == "completed":
                return {
                    "asset_url": status["asset_url"],
                    "summary": f"{self.LABEL} 生成完成",
                    "task_id": task["task_id"],
                }
            if status["status"] == "failed":
                raise MediaProviderError(f"{self.LABEL}任务失败：{status.get('error') or '未知错误'}")
            self.sleep(interval)
        raise VideoSubmissionUncertainError(
            f"{self.LABEL}生成超过 {timeout} 秒仍未完成，供应商任务 ID：{task['provider_task_id']}。"
            "供应商任务可能仍在运行；请先核对状态和费用，再决定是否重试。",
            provider_task_id=task["provider_task_id"],
        )

    @classmethod
    def _video_url(cls, payload: Any) -> str:
        """响应字段未写死，按「像视频地址」优先做容错取值。"""
        candidates: list[tuple[str, str]] = []

        def walk(node: Any, hint_path: str = "") -> None:
            if isinstance(node, str):
                if node.startswith(("http://", "https://")):
                    # 带上父级键：真实响应是 {"video": {"url": ...}}，只看内层键
                    # 会丢掉 “video” 这个关键信号；而且地址常没有 .mp4 后缀。
                    candidates.append((hint_path, node))
                return
            if isinstance(node, dict):
                for key, value in node.items():
                    child = f"{hint_path}.{key}".strip(".").lower()
                    walk(value, child)
                return
            if isinstance(node, list):
                for item in node:
                    walk(item, hint_path)

        walk(payload, "")
        if not candidates:
            return ""
        for hint, url in candidates:
            if "video" in hint and any(token in url.lower() for token in (".mp4", ".mov", ".webm", "/content")):
                return url
        for hint, url in candidates:
            if "video" in hint:
                return url
        for _hint, url in candidates:
            if any(token in url.lower() for token in (".mp4", ".mov", ".webm", "/video")):
                return url
        return ""

    def _download_content(self, provider_task_id: str) -> str:
        if self.assets is None:
            raise MediaProviderError("成片已生成，但本地媒体库不可用，无法落盘。")
        url = f"{self._root()}{self.QUERY_PATH}/{quote(provider_task_id, safe='')}{self.CONTENT_SUFFIX}"
        try:
            response = self.client.get(url, headers=self._headers(), timeout=httpx.Timeout(300.0, connect=30.0))
        except httpx.HTTPError as exc:
            raise MediaProviderError("成片已生成，但下载内容失败；请确认网络后重试。") from exc
        if response.status_code >= 400:
            raise MediaProviderError(
                f"视频任务已完成，但既没有返回成片地址，内容下载也失败（HTTP {response.status_code}）。"
            )
        if not response.content:
            raise MediaProviderError("视频任务已完成，但下载到的内容是空的。")
        ensure_video_bytes(response.content, source="视频任务已完成")
        return self.assets.save(response.content, ".mp4")

    def _localise(self, remote_url: str) -> str:
        if self.assets is None:
            return remote_url
        try:
            response = self.client.get(remote_url, timeout=httpx.Timeout(300.0, connect=30.0))
        except httpx.HTTPError as exc:
            raise MediaProviderError("成片已生成，但下载到本机媒体库失败；请确认网络后重试。") from exc
        if response.status_code >= 400:
            raise MediaProviderError(f"成片已生成，但下载被拒绝（HTTP {response.status_code}）。")
        ensure_video_bytes(response.content, source="成片下载")
        return self.assets.save(response.content, ".mp4")

    @staticmethod
    def _error_message(payload: Any) -> str:
        if isinstance(payload, str):
            return payload
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                return str(error.get("message") or error.get("code") or "")
            if isinstance(error, str) and error:
                return error
            return str(payload.get("message") or payload.get("msg") or payload.get("detail") or "")
        return ""

    def _raise_for_response(
        self, response: httpx.Response, action: str, *, uncertain_submission: bool = False
    ) -> None:
        if 200 <= response.status_code < 300:
            return
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        message = self._error_message(payload)
        detail = f"（HTTP {response.status_code}）{message[:300]}"
        if response.status_code == 401:
            raise MediaProviderError(
                f"{action}失败{detail} —— 中转站不认这个令牌。"
                "请到 aixinghuo.net 控制台「令牌」页重新复制以 sk- 开头的令牌。"
            )
        if response.status_code == 402 or "insufficient_credits" in message.lower():
            raise MediaProviderError(
                f"{action}失败{detail} —— 这是余额 / 积分不足，或当前令牌未加入该模型的分组，"
                "不是提示词或网络错误。请到 aixinghuo.net 控制台核对余额、令牌可用分组和模型权限后再提交；不要立即重试。"
            )
        if uncertain_submission and (response.status_code == 408 or response.status_code >= 500):
            raise VideoSubmissionUncertainError(
                f"{action}时供应商返回服务端错误{detail}，任务是否已受理未知。"
                "请先核对供应商任务，再决定是否重试。"
            )
        raise MediaProviderError(f"{action}失败{detail}")


class OmniHumanVideoProvider:
    """OmniHuman 类数字人出镜适配器：「人像 + 音频 → 说话视频」。

    端点形状对齐通用异步任务接口（hiapi.ai / apimodels 等 OmniHuman 聚合端点）：
    - 提交：POST {base_url}/tasks  body: {model, input:{image_url, audio_url, prompt}} -> {id|task_id}
    - 轮询：GET  {base_url}/tasks/{id}  -> {status, output|video_url|url}

    与文生视频不同，这里画面主体是固定人像，驱动信号是配音音频，因此必须同时具备
    ``image_url`` 与 ``audio_url``；缺失任一项都显式报错，绝不退化成凭空文生视频。
    """

    COMPLETED = frozenset({"completed", "complete", "succeeded", "success", "done", "finished"})
    FAILED = frozenset({"failed", "failure", "error", "cancelled", "canceled", "expired"})
    QUEUED = frozenset({"queued", "pending", "created", "waiting", "submitted"})

    def __init__(
        self,
        profile: ModelProfile,
        api_key: str,
        assets: AssetStore | None = None,
        *,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.profile = profile
        self.api_key = api_key
        self.assets = assets
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))
        self.sleep = sleep

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _base(self) -> str:
        return self.profile.base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _submit_body(self, project: dict[str, Any]) -> dict[str, Any]:
        image_url = str(project.get("portrait_url") or project.get("image_url") or "").strip()
        audio_url = str(project.get("audio_url") or project.get("narration_audio_url") or "").strip()
        if not image_url:
            raise MediaProviderError(
                "数字人出镜缺少人像图片。请先上传操盘人正脸照或确认关键帧后再生成。"
            )
        if not audio_url:
            raise MediaProviderError(
                "数字人出镜缺少配音音频。请先生成该段克隆音色旁白后再生成出镜片段。"
            )
        prompt = str(project.get("motion_prompt") or project.get("video_prompt") or "").strip()
        if not prompt:
            prompt = "自然讲解表情，轻微点头，偶尔用手势强调，镜头缓慢推近"
        return {
            "model": self.profile.model_id,
            "input": {
                "image_url": image_url,
                "audio_url": audio_url,
                "prompt": prompt,
            },
        }

    def submit_video(self, *, project: dict[str, Any]) -> dict[str, str]:
        if not self.api_key:
            raise MediaProviderError("数字人出镜模型缺少 API Key，请在模型配置中填写。")
        body = self._submit_body(project)
        try:
            created = self.client.post(f"{self._base()}/tasks", headers=self._headers(), json=body)
        except httpx.HTTPError as exc:
            raise VideoSubmissionUncertainError(
                "数字人任务提交请求异常，供应商是否已受理未知。请先核对供应商任务，再决定是否重试。"
            ) from exc
        if created.status_code >= 400:
            raise MediaProviderError(
                f"数字人任务提交失败（HTTP {created.status_code}）：{_error_message(created)}"
            )
        try:
            payload = created.json()
        except ValueError as exc:
            raise VideoSubmissionUncertainError(
                "数字人任务已响应，但返回内容无法识别，任务是否已受理未知。"
            ) from exc
        task_id = str(
            (payload or {}).get("id") or (payload or {}).get("task_id") or ""
        ).strip()
        if not task_id:
            raise VideoSubmissionUncertainError(
                "数字人响应中没有任务 id，任务是否已受理未知。"
            )
        return {"provider_task_id": task_id, "task_id": task_id}

    def poll_video(self, *, provider_task_id: str) -> dict[str, Any]:
        if not self.api_key:
            raise MediaProviderError("数字人出镜模型缺少 API Key，请在模型配置中填写。")
        try:
            response = self.client.get(
                f"{self._base()}/tasks/{provider_task_id}", headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise MediaProviderError("查询数字人任务暂时失败。") from exc
        if response.status_code >= 400:
            raise MediaProviderError(
                f"查询数字人任务失败（HTTP {response.status_code}）：{_error_message(response)}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise MediaProviderError("数字人任务状态响应无法识别。") from exc
        raw_status = str((payload or {}).get("status") or "processing")
        status = raw_status.lower()
        if status in self.COMPLETED:
            url = _omni_output_url(payload)
            if not url:
                raise VideoLocalizationError(
                    "数字人任务已完成，但响应中没有成片 URL；本地未重新提交，请稍后核对供应商任务。",
                    provider_task_id=provider_task_id,
                    provider_status=raw_status,
                )
            return {"status": "completed", "provider_status": raw_status, "asset_url": url}
        if status in self.FAILED:
            return {
                "status": "failed",
                "provider_status": raw_status,
                "error": _omni_error(payload) or "未知错误",
            }
        if status in self.QUEUED:
            return {"status": "queued", "provider_status": raw_status}
        return {"status": "processing", "provider_status": raw_status}

    def generate_video(self, *, project: dict[str, Any]) -> dict[str, Any]:
        task = self.submit_video(project=project)
        timeout = int(self.profile.params.get("timeout_seconds", 300))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = _poll_video_after_submission(self, task["provider_task_id"])
            if status["status"] == "completed":
                return {
                    "asset_url": status["asset_url"],
                    "summary": "数字人出镜视频生成完成",
                    "task_id": task["task_id"],
                }
            if status["status"] == "failed":
                raise MediaProviderError(f"数字人视频生成失败：{status.get('error') or '未知错误'}")
            self.sleep(5)
        raise MediaProviderError("数字人视频生成超时，请稍后核对供应商任务状态。")


def _omni_output_url(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("video_url", "url", "output_url"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    output = payload.get("output")
    if isinstance(output, str) and output:
        return output
    if isinstance(output, dict):
        for key in ("video_url", "url"):
            value = output.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _omni_error(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("error", "message", "msg", "detail"):
        value = payload.get(key)
        if value:
            if isinstance(value, dict):
                return str(value.get("message") or value.get("code") or "")[:500]
            return str(value)[:500]
    return ""


def create_video_provider(
    profile: ModelProfile,
    api_key: str = "",
    assets: AssetStore | None = None,
) -> VideoProvider:
    if profile.adapter == "agnes_video":
        return AgnesVideoProvider(profile, api_key)
    if profile.adapter == "omnihuman_video":
        return OmniHumanVideoProvider(profile, api_key, assets)
    if profile.adapter == "dashscope_async_video":
        return DashScopeVideoProvider(profile, api_key, assets)
    if profile.adapter == "dashscope_style_transform":
        return DashScopeVideoTransformProvider(profile, api_key, assets)
    if profile.adapter == "aixinghuo_grok_video":
        return AixinghuoGrokVideoProvider(profile, api_key, assets)
    if profile.adapter in {"comfyui_ltx_i2v", "comfyui_wan_i2v"}:
        if assets is None:
            raise MediaProviderError("ComfyUI 本地视频适配器缺少平台媒体存储。")
        if profile.adapter == "comfyui_wan_i2v":
            return ComfyUIWanVideoProvider(profile, assets)
        return ComfyUILTXVideoProvider(profile, assets)
    raise MediaProviderError(f"视频模型适配器未实现：{profile.adapter}")


def create_audio_provider(profile: ModelProfile, api_key: str, assets: AssetStore) -> AudioProvider:
    if profile.adapter == "openai_audio":
        return OpenAICompatibleAudioProvider(profile, api_key, assets)
    raise MediaProviderError(f"音频模型适配器未实现：{profile.adapter}")
