"""独立图片创作服务：把「一句需求」变成可直接投放的电商 / 广告图片。

与视频工作流解耦：不创建项目、不走阶段审批，产出直接进媒体库并可下载。
历史记录单独落盘，删除时只清理没有被引用的媒体文件。

设计约束：
- 每次供应商调用都记进用量账本，并遵守本地每日媒体生成上限（与视频同一套限制）。
- 同一时刻只允许一批生成在跑，避免连点导致重复计费。
- 远端供应商返回的临时链接必须立刻下载进本地媒体库，否则链接过期图片就失效。
"""

from __future__ import annotations

import json
import mimetypes
import re
import struct
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.providers.media import (
    AssetStore,
    ImageProvider,
    ImageSubmissionUncertainError,
    MediaProviderError,
    create_image_provider,
)
from app.services import media_checks
from app.services.usage import UsageLimitExceeded, UsageService, sanitize_error_detail, usage_error_fields


class ImageStudioError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


MIN_PROMPT_CHARS = 2
MAX_PROMPT_CHARS = 1200
MAX_BATCH = 4
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
THUMB_MAX_EDGE = 480
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WS_RUN = re.compile(r"\s+")

# 电商/广告常用出图场景：每个预设自带默认画幅与场景约束词。
PRESETS: dict[str, dict[str, Any]] = {
    "product_main": {
        "label": "电商主图",
        "description": "平台主图位，主体完整居中，可直出上架",
        "aspect_ratio": "1:1",
        "hint": "电商平台主图：主体完整居中、占据画面主要位置，浅色干净背景，柔和均匀的商业棚拍布光，"
        "材质与细节清晰，画面内不出现任何文字、水印、边框或拼接",
    },
    "product_scene": {
        "label": "场景种草图",
        "description": "带使用场景与氛围的种草图",
        "aspect_ratio": "3:4",
        "hint": "生活场景种草图：真实使用环境，自然光，道具与场景呼应产品调性，构图在上方或下方留出文字安全区",
    },
    "poster": {
        "label": "广告海报",
        "description": "竖版海报，留好标题与按钮安全区",
        "aspect_ratio": "9:16",
        "hint": "竖版广告海报构图：主体居中或三分法，背景有层次和光影氛围，顶部与底部留出标题、卖点、按钮的安全区，"
        "画面中不出现真实文字",
    },
    "social": {
        "label": "社媒配图",
        "description": "小红书 / 朋友圈方图",
        "aspect_ratio": "1:1",
        "hint": "社媒方图：视觉冲击力强，配色干净，主体突出，适合信息流中快速抓住注意力",
    },
    "banner": {
        "label": "横版 Banner",
        "description": "首页 / 活动页横幅",
        "aspect_ratio": "16:9",
        "hint": "横版 Banner 构图：宽画幅，主体置于一侧，另一侧留出大面积干净区域用于文案排版",
    },
    "detail": {
        "label": "详情页长图",
        "description": "详情页视觉段落",
        "aspect_ratio": "2:3",
        "hint": "详情页视觉段落：竖向叙事构图，质感细节突出，背景简洁有高级感，适合承接卖点说明",
    },
}

STYLES: dict[str, dict[str, str]] = {
    "photoreal": {"label": "商业摄影", "hint": "真实商业摄影质感，85mm 镜头，浅景深，精致布光"},
    "clean": {"label": "极简白底", "hint": "纯色或浅渐变背景，极简构图，无杂乱元素"},
    "lifestyle": {"label": "生活氛围", "hint": "自然生活场景，温暖光线，真实细节，轻微胶片颗粒"},
    "c4d": {"label": "3D 质感", "hint": "C4D 三维渲染质感，柔和棚拍光，细腻材质与柔和阴影"},
    "ink": {"label": "国风水墨", "hint": "国风水墨意境，宣纸质感，青灰与暖金色调，留白构图"},
    "flat": {"label": "扁平插画", "hint": "现代扁平插画，几何色块，品牌色系，干净利落"},
}

ASPECT_RATIOS = ("1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2")

# 空状态示例：降低「不知道能写什么」的门槛。
EXAMPLES = (
    ("咖啡杯", "白色陶瓷咖啡杯放在大理石台面，散落几颗咖啡豆，柔和侧光"),
    ("防晒霜", "一支防晒霜立在浅色沙地上，背景是虚化的海浪与阳光"),
    ("运动鞋", "白色运动鞋悬空在纯色背景前，鞋底朝向镜头，硬朗侧光"),
)


def normalize_prompt(raw: str) -> str:
    """清掉控制字符和多余空白；只有标点的输入不算有效提示词。"""
    text = CONTROL_CHARS.sub(" ", str(raw or ""))
    return WS_RUN.sub(" ", text).strip()


def prompt_is_meaningful(text: str) -> bool:
    return any(char.isalnum() or "\u4e00" <= char <= "\u9fff" for char in text)


def probe_image_size(content: bytes) -> tuple[int | None, int | None]:
    """从文件头读出真实像素尺寸，避免为了拿宽高去调外部探测工具。"""
    try:
        if content[:8] == b"\x89PNG\r\n\x1a\n" and content[12:16] == b"IHDR":
            width, height = struct.unpack(">II", content[16:24])
            return int(width), int(height)
        if content[:2] == b"\xff\xd8":
            index = 2
            while index + 9 < len(content):
                if content[index] != 0xFF:
                    index += 1
                    continue
                marker = content[index + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height, width = struct.unpack(">HH", content[index + 5 : index + 9])
                    return int(width), int(height)
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    index += 2
                    continue
                length = struct.unpack(">H", content[index + 2 : index + 4])[0]
                index += 2 + length
            return None, None
        if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            chunk = content[12:16]
            if chunk == b"VP8X":
                width = int.from_bytes(content[24:27], "little") + 1
                height = int.from_bytes(content[27:30], "little") + 1
                return width, height
            if chunk == b"VP8 ":
                width = int.from_bytes(content[26:28], "little") & 0x3FFF
                height = int.from_bytes(content[28:30], "little") & 0x3FFF
                return width, height
            if chunk == b"VP8L":
                bits = int.from_bytes(content[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    except (struct.error, IndexError, ValueError):
        return None, None
    return None, None


class ImageStudioService:
    """生成、浏览、删除独立图片素材。"""

    def __init__(
        self,
        *,
        settings: Any,
        assets: AssetStore,
        provider: ImageProvider | None = None,
        storage_path: Path | None = None,
        usage: UsageService | None = None,
    ):
        self.settings = settings
        self.assets = assets
        self.provider_override = provider
        self.storage_path = storage_path or Path(settings.database_path).parent / "image-studio.json"
        self.usage = usage
        self._lock = threading.Lock()
        self._generation_lock = threading.Lock()

    # ---------- 描述信息 ----------

    def describe(self) -> dict[str, Any]:
        profile = self._default_profile(required=False)
        ready = bool(profile) and self.settings.profile_is_configured(profile)
        return {
            "presets": [
                {
                    "id": key,
                    "label": value["label"],
                    "description": value["description"],
                    "aspect_ratio": value["aspect_ratio"],
                }
                for key, value in PRESETS.items()
            ],
            "styles": [{"id": key, "label": value["label"]} for key, value in STYLES.items()],
            "aspect_ratios": list(ASPECT_RATIOS),
            "examples": [{"title": title, "prompt": prompt} for title, prompt in EXAMPLES],
            "provider": {
                "ready": ready,
                "profile_id": profile.id if profile else None,
                "label": profile.name if profile else None,
                "model_id": profile.model_id if profile else None,
            },
            "max_prompt_chars": MAX_PROMPT_CHARS,
            "max_batch": MAX_BATCH,
            "daily_media_limit": getattr(self.usage, "daily_media_limit", 0) or 0,
            "uncertain_submission_pending": bool(self._load().get("pending_uncertain")),
        }

    # ---------- 生成 ----------

    def generate(
        self,
        *,
        prompt: str,
        preset: str = "product_main",
        style: str = "photoreal",
        aspect_ratio: str | None = None,
        count: int = 1,
        reference_url: str | None = None,
        confirm_uncertain: bool = False,
    ) -> dict[str, Any]:
        if not self._generation_lock.acquire(blocking=False):
            raise ImageStudioError("上一批图片还在生成中，请等它完成再提交。", 409)
        try:
            with self._lock:
                pending = self._load().get("pending_uncertain") or []
                if pending and not confirm_uncertain:
                    raise ImageStudioError(
                        "上一次图片生成状态不确定，平台已阻止新的供应商请求。请先核对供应商任务与账单；"
                        "核对后可明确确认重试，或标记已核对且不再重试。",
                        409,
                    )
            return self._generate(prompt=prompt, preset=preset, style=style,
                                  aspect_ratio=aspect_ratio, count=count,
                                  reference_url=reference_url,
                                  confirm_uncertain=confirm_uncertain)
        finally:
            self._generation_lock.release()

    def _acknowledge_pending_retry(self) -> None:
        """Record an explicit retry only after a provider returns a usable image result."""
        with self._lock:
            state = self._load()
            pending = state.get("pending_uncertain") or []
            if not pending:
                return
            resolved_at = datetime.now(timezone.utc).isoformat()
            history = state.get("uncertain_history") or []
            state["uncertain_history"] = [
                {**item, "resolution": "explicit_retry", "resolved_at": resolved_at}
                for item in pending
            ] + history
            state["uncertain_history"] = state["uncertain_history"][:100]
            state["pending_uncertain"] = []
            self._save(state)

    def resolve_uncertain_submission(self) -> dict[str, Any]:
        """Clear a provider-uncertain gate after the user verified it without retrying."""
        if not self._generation_lock.acquire(blocking=False):
            raise ImageStudioError("图片仍在生成中，暂不能处理不确定状态。", 409)
        try:
            with self._lock:
                state = self._load()
                pending = state.get("pending_uncertain") or []
                if not pending:
                    return {"resolved": False, "uncertain_submission_pending": False}
                resolved_at = datetime.now(timezone.utc).isoformat()
                history = state.get("uncertain_history") or []
                state["uncertain_history"] = [
                    {**item, "resolution": "verified_no_retry", "resolved_at": resolved_at}
                    for item in pending
                ] + history
                state["uncertain_history"] = state["uncertain_history"][:100]
                state["pending_uncertain"] = []
                self._save(state)
            return {"resolved": True, "uncertain_submission_pending": False}
        finally:
            self._generation_lock.release()

    def _generate(
        self,
        *,
        prompt: str,
        preset: str,
        style: str,
        aspect_ratio: str | None,
        count: int,
        reference_url: str | None = None,
        confirm_uncertain: bool = False,
    ) -> dict[str, Any]:
        text = normalize_prompt(prompt)
        if len(text) < MIN_PROMPT_CHARS or not prompt_is_meaningful(text):
            raise ImageStudioError("请先写下要生成什么，至少两个字。")
        if len(text) > MAX_PROMPT_CHARS:
            raise ImageStudioError(f"提示词最多 {MAX_PROMPT_CHARS} 字，请精简后再生成。")
        preset_key = str(preset or "").strip() or "product_main"
        if preset_key not in PRESETS:
            raise ImageStudioError(
                f"未知的投放场景：{preset_key}。可用：" + "、".join(PRESETS)
            )
        preset_spec = PRESETS[preset_key]
        style_key = str(style or "").strip() or "photoreal"
        if style_key not in STYLES:
            raise ImageStudioError(
                f"未知的风格：{style_key}。可用：" + "、".join(STYLES)
            )
        ratio_value = str(aspect_ratio or "").strip()
        if ratio_value:
            if ratio_value not in ASPECT_RATIOS:
                raise ImageStudioError(
                    f"不支持的画幅：{ratio_value}。可用：" + "、".join(ASPECT_RATIOS)
                )
            ratio = ratio_value
        else:
            ratio = preset_spec["aspect_ratio"]
        try:
            batch = int(count)
        except (TypeError, ValueError):
            batch = 1
        batch = max(1, min(MAX_BATCH, batch))

        provider = self._provider()
        final_prompt = self.compose_prompt(text, preset_key, style_key)
        reference = None
        reference_bytes: bytes | None = None
        reference_mime: str | None = None
        if reference_url:
            reference = self.analyze_reference(str(reference_url))
            if getattr(provider, "supports_reference_image", False):
                path = self._media_path(str(reference_url))
                if path is not None and path.is_file():
                    try:
                        reference_bytes = path.read_bytes()
                        reference_mime = mimetypes.guess_type(path.name)[0] or "image/png"
                    except OSError:
                        reference_bytes = None
            reference["uploaded_to_provider"] = bool(reference_bytes)
            final_prompt = (
                f"{final_prompt}。"
                f"{self._reference_hint(reference, uploaded=bool(reference_bytes))}"
            )
        model_id = self._default_profile(required=False)

        created: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        fatal: ImageStudioError | None = None
        uncertain_error: ImageSubmissionUncertainError | None = None
        for index in range(batch):
            try:
                event = self._begin_usage(model_id)
            except ImageStudioError as exc:
                fatal = exc
                failures.append({"index": index + 1, "error": str(exc)})
                break
            started = time.perf_counter()
            try:
                call_kwargs: dict[str, Any] = {"prompt": final_prompt, "aspect_ratio": ratio}
                if reference_bytes:
                    call_kwargs["reference_image"] = reference_bytes
                    call_kwargs["reference_mime"] = reference_mime
                result = provider.generate_image(**call_kwargs)
                if not isinstance(result, dict) or not isinstance(result.get("asset_url"), str) or not result["asset_url"].strip():
                    raise ImageSubmissionUncertainError(
                        "图像服务已返回结果，但没有可用图片地址；请求结果不确定，未自动重试。"
                    )
                if confirm_uncertain:
                    self._acknowledge_pending_retry()
            except ImageSubmissionUncertainError as exc:
                self._record_usage(
                    model_id, event, "uncertain", started,
                    error_category="submission_uncertain", error=exc,
                )
                failures.append({"index": index + 1, "error": str(exc), "uncertain": True})
                uncertain_error = exc
                break
            except MediaProviderError as exc:
                self._record_usage(model_id, event, "failed", started, error_category="provider_error", error=exc)
                failures.append({"index": index + 1, "error": str(exc)})
                continue
            asset_url = str(result.get("asset_url") or "")
            if not asset_url:
                self._record_usage(model_id, event, "failed", started, error_category="invalid_provider_response")
                failures.append({"index": index + 1, "error": "供应商没有返回图片地址。"})
                continue
            try:
                asset_url, storage, width, height, localization_warning = self._localize(
                    asset_url, result.get("mime_type")
                )
            except Exception as exc:  # noqa: BLE001 - 供应商结果已知，保存异常不能触发付费重试
                storage = "remote" if asset_url.startswith(("http://", "https://")) else "unavailable"
                width = height = None
                localization_warning = (
                    f"本地化失败（{sanitize_error_detail(exc) or '未知错误'}）；"
                    "保留供应商结果地址，不会自动重新生成。"
                )
            thumb_url = self._make_thumb(asset_url) if storage == "local" else None
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            self._record_usage(
                model_id,
                event,
                "succeeded",
                started,
                error_category="localization_error" if localization_warning else None,
            )
            created.append(
                self._record(
                    prompt=text, final_prompt=final_prompt, preset=preset_key, style=style_key,
                    reference=reference,
                    ratio=ratio, asset_url=asset_url, storage=storage, width=width, height=height,
                    thumb_url=thumb_url, duration_ms=elapsed_ms,
                    localization_warning=localization_warning,
                )
            )

        if created or uncertain_error is not None:
            with self._lock:
                state = self._load()
                if created:
                    state["images"] = created + state["images"]
                if uncertain_error is not None:
                    pending = state.get("pending_uncertain") or []
                    pending.append({
                        "id": str(uuid4()),
                        "event_id": (event or {}).get("id"),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "model_id": getattr(model_id, "id", None),
                        "prompt": text,
                        "error": str(uncertain_error)[:600],
                    })
                    state["pending_uncertain"] = pending[-100:]
                self._save(state)
        if fatal is not None:
            # 日限/额度类错误必须原样上抛；已成功的图片先入库，不能丢。
            raise fatal
        if uncertain_error is not None and not created:
            raise ImageStudioError(
                "图片生成状态不确定，平台已暂停后续请求。请先核对供应商任务与账单；不要盲目重试。",
                409,
            )
        if not created:
            detail = failures[0]["error"] if failures else "未知原因"
            raise ImageStudioError(f"图片生成失败：{detail}", 502)
        payload: dict[str, Any] = {"images": created, "count": len(created)}
        if failures:
            payload["failures"] = failures
            payload["partial"] = True
        payload["uncertain_submission_pending"] = uncertain_error is not None
        return payload

    REFERENCE_TILE = 8

    def analyze_reference(self, asset_url: str) -> dict[str, Any]:
        """参考图的本地分析（取色 / 量画幅）。是否上传供应商由调用方按能力决定。"""
        url = str(asset_url or "").strip()
        if not url.startswith("/media/"):
            raise ImageStudioError("参考图必须是本机媒体库里的图片（/media/...）。", 409)
        path = self._media_path(url)
        if path is None or not path.is_file():
            raise ImageStudioError("参考图文件已不存在，请重新选择。", 404)
        pixels = self._sample_pixels(path)
        if len(pixels) < 3:
            raise ImageStudioError("读取参考图失败，无法做配色分析。", 502)
        try:
            width, height = probe_image_size(path.read_bytes())
        except OSError as exc:
            raise ImageStudioError(f"读取参考图失败：{exc}", 500) from exc
        palette = self._palette(pixels)
        brightness = round(sum(pixels) / len(pixels))
        return {
            "asset_url": url,
            "width": width,
            "height": height,
            "palette": palette,
            "dominant": palette[0] if palette else None,
            "brightness": brightness,
            "brightness_label": "偏暗" if brightness < 80 else ("偏亮" if brightness > 175 else "中间调"),
            "sampled_pixels": len(pixels) // 3,
            "uploaded_to_provider": False,
        }

    def _sample_pixels(self, path: Path) -> bytes:
        """缩到 8x8 读原始 RGB，够判断主色与明暗，又不必引入图像库。"""
        ffmpeg = self._ffmpeg()
        tile = self.REFERENCE_TILE
        command = [
            ffmpeg, "-v", "error", "-i", str(path),
            "-vf", f"scale={tile}:{tile}:flags=area",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
        try:
            result = subprocess.run(command, capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return b""
        if getattr(result, "returncode", 1) != 0:
            return b""
        return bytes(getattr(result, "stdout", b"") or b"")

    @staticmethod
    def _palette(pixels: bytes, limit: int = 3) -> list[str]:
        buckets: dict[tuple[int, int, int], int] = {}
        for index in range(0, len(pixels) - 2, 3):
            key = tuple(min(255, round(pixels[index + offset] / 32) * 32) for offset in range(3))
            buckets[key] = buckets.get(key, 0) + 1  # type: ignore[index]
        ordered = sorted(buckets.items(), key=lambda item: item[1], reverse=True)[:limit]
        return ["#%02x%02x%02x" % key for key, _ in ordered]

    @staticmethod
    def _reference_hint(analysis: dict[str, Any], *, uploaded: bool = False) -> str:
        colors = "、".join(analysis.get("palette") or [])
        size = ""
        if analysis.get("width") and analysis.get("height"):
            size = f"，画幅参照 {analysis['width']}x{analysis['height']}"
        note = "已作为图像输入一并发给供应商" if uploaded else "未上传供应商"
        return (f"配色参考（{note}）：主色 {colors}，整体{analysis.get('brightness_label')}"
                f"{size}，请让新图沿用这套配色与影调")

    @staticmethod
    def compose_prompt(prompt: str, preset: str, style: str) -> str:
        """把用户原话 + 场景约束 + 风格词拼成最终提示词。"""
        parts = [prompt.strip().rstrip("。，,. ")]
        preset_hint = (PRESETS.get(preset) or {}).get("hint")
        style_hint = (STYLES.get(style) or {}).get("hint")
        if preset_hint:
            parts.append(preset_hint)
        if style_hint:
            parts.append(style_hint)
        return "。".join(parts)

    # ---------- 用量 ----------

    def _begin_usage(self, profile) -> dict[str, Any] | None:
        if self.usage is None:
            return None
        try:
            return self.usage.begin_media_call(
                project_id=None,
                modality="image",
                model_id=profile.id if profile else None,
                operation="image_studio.generate",
            )
        except UsageLimitExceeded as exc:
            raise ImageStudioError(str(exc), 429) from exc

    def _record_usage(self, profile, event, status: str, started: float,
                      *, error_category: str | None = None, error: BaseException | None = None) -> None:
        if self.usage is None:
            return
        self.usage.record(
            project_id=None,
            modality="image",
            model_id=profile.id if profile else None,
            operation="image_studio.generate",
            status=status,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error_category=error_category,
            **(usage_error_fields(error) if error is not None else {}),
            event_id=(event or {}).get("id"),
            created_at=(event or {}).get("created_at"),
        )

    # ---------- 浏览 / 删除 ----------

    def list_images(self, *, limit: int = DEFAULT_LIMIT, offset: int = 0,
                    preset: str | None = None, query: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = self._load()
        everything = state["images"]
        images = everything
        if preset and preset in PRESETS:
            images = [item for item in images if item.get("preset") == preset]
        needle = str(query or "").strip().lower()
        if needle:
            images = [
                item for item in images
                if needle in str(item.get("prompt", "")).lower()
                or needle in str(item.get("preset_label", "")).lower()
                or needle in str(item.get("style_label", "")).lower()
            ]
        try:
            size = max(1, min(MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            size = DEFAULT_LIMIT
        try:
            start = max(0, int(offset))
        except (TypeError, ValueError):
            start = 0
        window = images[start : start + size]
        with self._lock:
            if self._backfill_dimensions(window):
                self._save(state)
        counts = {key: 0 for key in PRESETS}
        for item in everything:
            key = item.get("preset")
            if key in counts:
                counts[key] += 1
        return {
            "images": window,
            "total": len(images),
            "total_all": len(everything),
            "counts": counts,
            "offset": start,
            "next_offset": start + len(window) if start + len(window) < len(images) else None,
        }

    def get_image(self, image_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load()
        record = next((item for item in state["images"] if item.get("id") == image_id), None)
        if record is None:
            raise ImageStudioError("找不到这张图片，可能已被删除。", 404)
        return record

    def read_local(self, image_id: str) -> tuple[bytes, str]:
        """把作品集里的本地图片读成字节，供导入镜头关键帧复用。"""
        record = self.get_image(image_id)
        if record.get("storage") == "unavailable":
            raise ImageStudioError("这张图片的本地文件不可用，无法复用；请检查存储状态。", 404)
        if record.get("storage") != "local":
            raise ImageStudioError("这张图只保存在远端临时链接上，请先下载到本地再使用。", 409)
        path = self._media_path(str(record.get("asset_url") or ""))
        if path is None or not path.is_file():
            raise ImageStudioError("本地图片文件已不存在，请重新生成。", 404)
        try:
            return path.read_bytes(), path.name
        except OSError as exc:
            raise ImageStudioError(f"读取本地图片失败：{exc}", 500) from exc

    def delete_image(self, image_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load()
            target = next((item for item in state["images"] if item.get("id") == image_id), None)
            if target is None:
                raise ImageStudioError("这张图片已经不在作品集里了。", 404)
            state["images"] = [item for item in state["images"] if item.get("id") != image_id]
            still_used = any(item.get("asset_url") == target.get("asset_url") for item in state["images"])
            self._save(state)
        if not still_used:
            self._remove_media(str(target.get("asset_url") or ""))
        return {"deleted": image_id, "removed_media": not still_used}

    # ---------- 内部 ----------

    def _default_profile(self, *, required: bool = True):
        profile_id = (self.settings.model_catalog.defaults or {}).get("image")
        if not profile_id:
            if required:
                raise ImageStudioError("尚未配置默认图像模型，请编辑 config/models.json。", 503)
            return None
        profile = self.settings.model_catalog.resolve(profile_id, "image")
        if profile is None and required:
            raise ImageStudioError("默认图像模型不存在，请检查模型配置。", 503)
        return profile

    def _provider(self) -> ImageProvider:
        if self.provider_override is not None:
            return self.provider_override
        profile = self._default_profile()
        if not self.settings.profile_is_configured(profile):
            raise ImageStudioError(f"图像模型 {profile.name} 未配置 API Key，请在模型配置中填写。", 503)
        try:
            return create_image_provider(profile, self.settings.api_key_for(profile), self.assets)
        except MediaProviderError as exc:
            raise ImageStudioError(str(exc), 501) from exc

    def _record(self, *, prompt: str, final_prompt: str, preset: str, style: str,
                ratio: str, asset_url: str, storage: str = "local",
                width: int | None = None, height: int | None = None,
                thumb_url: str | None = None, duration_ms: int | None = None,
                localization_warning: str | None = None,
                reference: dict[str, Any] | None = None) -> dict[str, Any]:
        profile = None
        try:
            profile = self._default_profile(required=False)
        except ImageStudioError:
            profile = None
        quality_warnings: list[str] = []
        if asset_url.startswith("/media/"):
            try:
                quality_warnings = media_checks.image_warnings(
                    Path(self.assets.directory) / asset_url.rsplit("/", 1)[-1]
                )
            except Exception:  # noqa: BLE001 - 质检失败不能影响出图
                quality_warnings = []
        return {
            "id": uuid4().hex,
            "asset_url": asset_url,
            "thumb_url": thumb_url,
            "prompt": prompt,
            "final_prompt": final_prompt,
            "preset": preset,
            "preset_label": (PRESETS.get(preset) or {}).get("label", preset),
            "style": style,
            "style_label": (STYLES.get(style) or {}).get("label", style),
            "aspect_ratio": ratio,
            "width": width,
            "height": height,
            "storage": storage,
            "size_bytes": self._size_bytes(asset_url),
            "duration_ms": duration_ms,
            "quality_warnings": quality_warnings,
            "localization_warning": localization_warning,
            "reference": reference,
            "provider": profile.id if profile else None,
            "provider_label": profile.name if profile else None,
            "model_id": profile.model_id if profile else None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

    def _localize(
        self, asset_url: str, mime_type: str | None
    ) -> tuple[str, str, int | None, int | None, str | None]:
        """尽力下载远端结果；本地化失败时保留已知供应商结果，不重新发起生成。"""
        if asset_url.startswith("/media/"):
            path = self._media_path(asset_url)
            if path is None:
                return asset_url, "unavailable", None, None, "供应商返回的本地媒体地址无效。"
            try:
                content = path.read_bytes()
            except OSError as exc:
                detail = sanitize_error_detail(exc) or "文件不可读取"
                return asset_url, "unavailable", None, None, f"本地媒体文件不可用（{detail}）。"
            width, height = probe_image_size(content)
            return asset_url, "local", width, height, None
        if not asset_url.startswith(("http://", "https://")):
            return asset_url, "remote", None, None, "供应商返回的图片地址不是 HTTP 链接，未能保存到本地。"
        try:
            content = self._download(asset_url)
        except Exception as exc:  # noqa: BLE001 - 保留已知结果地址，避免重复付费生成
            detail = sanitize_error_detail(exc) or "未知错误"
            return (
                asset_url,
                "remote",
                None,
                None,
                f"本地下载失败（{detail}）；已保留供应商远端链接，该链接可能过期。",
            )
        suffix = mimetypes.guess_extension(mime_type or "") or Path(asset_url.split("?")[0]).suffix or ".png"
        if suffix == ".jpe":
            suffix = ".jpg"
        width, height = probe_image_size(content)
        try:
            localized_url = self.assets.save(content, suffix)
        except Exception as exc:  # noqa: BLE001 - 供应商结果已知，落盘错误不应冒充生成失败
            detail = sanitize_error_detail(exc) or "未知错误"
            return (
                asset_url,
                "remote",
                None,
                None,
                f"本地保存失败（{detail}）；已保留供应商远端链接，该链接可能过期。",
            )
        return localized_url, "local", width, height, None

    @staticmethod
    def _download(url: str) -> bytes:
        response = httpx.get(url, timeout=httpx.Timeout(90.0, connect=15.0), follow_redirects=True)
        response.raise_for_status()
        if not response.content:
            raise ValueError("图片内容为空")
        return response.content

    def _ffmpeg(self) -> str | None:
        """用 venv 里的 imageio_ffmpeg 二进制，缺了就降级用原图。"""
        try:
            import imageio_ffmpeg

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001 - 缩略图只是优化，不能阻断出图
            return None

    def _make_thumb(self, asset_url: str) -> str | None:
        """生成 480px WebP 缩略图；画廊首屏不再加载 2–3 MB 原图。"""
        path = self._media_path(asset_url)
        if path is None or not path.is_file():
            return None
        target = path.with_name(f"{path.stem}-thumb.webp")
        try:
            if target.is_file() and target.stat().st_mtime >= path.stat().st_mtime:
                return f"{self.assets.public_prefix}/{target.name}"
            ffmpeg = self._ffmpeg()
            if not ffmpeg:
                return None
            result = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(path),
                    "-vf", f"scale='min({THUMB_MAX_EDGE},iw)':-2",
                    "-frames:v", "1", "-c:v", "libwebp", "-quality", "80",
                    str(target),
                ],
                capture_output=True, text=True, timeout=120,
                stdin=subprocess.DEVNULL, check=False,
            )
            if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
                target.unlink(missing_ok=True)
                return None
        except (OSError, subprocess.SubprocessError):
            target.unlink(missing_ok=True)
            return None
        return f"{self.assets.public_prefix}/{target.name}"

    def _media_path(self, asset_url: str) -> Path | None:
        if not str(asset_url or "").startswith("/media/"):
            return None
        name = str(asset_url).rsplit("/", 1)[-1]
        if not name or name in {".", ".."} or "/" in name or "\\" in name or "?" in name or "#" in name:
            return None
        directory = getattr(self.assets, "directory", None)
        if directory is None:
            return None
        return Path(directory) / name

    def _backfill_dimensions(self, records: list[dict[str, Any]]) -> bool:
        """早期记录缺像素尺寸或缩略图：按需补一次并回写，避免卡片缺信息。"""
        changed = False
        for record in records:
            if record.get("storage") != "local":
                continue
            path = self._media_path(record.get("asset_url"))
            if path is None or not path.is_file():
                record["storage"] = "unavailable"
                warning = "本地媒体文件不可用（文件已不存在），无法预览、下载或复用；请检查本地媒体存储。"
                existing_warning = str(record.get("localization_warning") or "").strip()
                if warning not in existing_warning:
                    record["localization_warning"] = (
                        f"{existing_warning}；{warning}" if existing_warning else warning
                    )
                changed = True
                continue
            if not (record.get("width") and record.get("height")):
                try:
                    content = path.read_bytes()
                except OSError:
                    content = b""
                width, height = probe_image_size(content)
                if width and height:
                    record["width"], record["height"] = width, height
                    if not record.get("size_bytes"):
                        record["size_bytes"] = len(content)
                    changed = True
            if not record.get("thumb_url"):
                thumb = self._make_thumb(str(record.get("asset_url") or ""))
                if thumb:
                    record["thumb_url"] = thumb
                    changed = True
        return changed

    def _size_bytes(self, asset_url: str) -> int | None:
        if not asset_url.startswith("/media/"):
            return None
        name = asset_url.rsplit("/", 1)[-1]
        try:
            return int((Path(self.assets.directory) / name).stat().st_size)
        except OSError:
            return None

    def _remove_media(self, asset_url: str) -> None:
        if not asset_url.startswith("/media/"):
            return
        name = asset_url.rsplit("/", 1)[-1]
        directory = getattr(self.assets, "directory", None)
        if directory is None:
            return
        path = Path(directory) / name
        for target in (path, path.with_name(f"{path.stem}-thumb.webp")):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

    def _load(self) -> dict[str, Any]:
        empty = {"images": [], "pending_uncertain": [], "uncertain_history": []}
        if not self.storage_path.exists():
            return empty
        try:
            payload = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return empty
        if not isinstance(payload, dict):
            return empty
        images = payload.get("images")
        pending = payload.get("pending_uncertain")
        history = payload.get("uncertain_history")
        return {
            "images": images if isinstance(images, list) else [],
            "pending_uncertain": pending if isinstance(pending, list) else [],
            "uncertain_history": history if isinstance(history, list) else [],
        }

    def _save(self, state: dict[str, Any]) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.storage_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.storage_path)
