"""一键品牌片编排：按项目配置的视频模型逐镜生成品牌宣传片。

和 ``talking_head`` 的 native 路线同源，但画面主体是**产品 / 场景**而不是
固定出镜人：逐镜读取项目已确认的分镜任务（``scenes.shots``），把每镜的
``video_prompt`` / ``voiceover`` / ``screen_text`` 交给视频模型一次生成画面
与原生音轨，再烧字幕、按序拼接。不做 TTS、不做 Wav2Lip。
默认走视频台的默认模型（当前为 Agnes Agent Plan 限免通道），也支持按 profile_id
显式切换 AI 星火等已配置供应商。

严格事实门禁沿用品牌推广约定（用户选择「沿用严格校验」）：
- strict 模式下必须先补齐品牌资料包、已核实事实、受众、时长等开工条件；
- 包含 ``product_ui`` 镜头时必须有真实产品演示录屏，不让模型伪造产品界面；
- 结尾 CTA 只能来自 brief 的单一 CTA，不编造功效、数据或证言；
- 提交结果不确定（5xx / 超时）绝不自动重试付费任务；成功的切片进缓存。

设计上不接管 ``workflow`` 的五阶段流程：它读取流程的产出（已确认的场景与
镜头任务），把一键成片写到 ``workflow.video.brand_video``，原有逐镜素材、
审阅记录与发布门禁保持不变。
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.providers.media import AssetStore, VideoSubmissionUncertainError
from app.services.marketing import MarketingReadinessService
from app.services.talking_head import TalkingHeadService
from app.store import ProjectStore

BRAND_CACHE_VERSION = "brand-v3"
BRAND_MIN_SECONDS = 5
BRAND_MAX_SECONDS = 12
BRAND_CHARS_PER_SECOND = 4.5
BRAND_SUPPORTED_ADAPTERS = ("agnes_video", "aixinghuo_grok_video")
# 供应商未上报单价时的兜底参考值，实际扣费以供应商账单为准。
BRAND_REFERENCE_PRICE_PER_SECOND = 0.56

# 确定性事实风险规则：不调用模型，只做文本扫描，结果只作门禁与人工复核提示。
ABSOLUTE_CLAIM_PATTERNS = (
    # 「第一步 / 第一批 / 第一段」是步骤描述，不是功效承诺。
    r"第一(?!步|时间|批|次|版|轮|章|季|集|类|种|段)",
    "唯一", "最好", "最佳", "最强", "100%", "百分百", "保证", "根治",
    "彻底解决", "永久", "国家级", "顶级", "零风险", "绝对",
)
TESTIMONIAL_PATTERNS = ("用户评价", "客户评价", "用户说", "客户说", "口碑相传", "好评如潮")
# 规格/画幅/分辨率等数字不是事实主张，不当作未核实数据。
TECHNICAL_NUMBER_RE = re.compile(
    r"\b\d{2,4}[pP]\b|\b\d+\s*[:：]\s*\d+\b|\b\d+[kK]\b", re.UNICODE
)
CLAIM_NUMBER_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:%|％|倍|万|亿|家|人|元|天|小时|分钟|次))", re.UNICODE
)
URL_RE = re.compile(r"(?:https?://|www\.)[^\s，。；、）)]+", re.IGNORECASE)


class BrandVideoError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def scan_fact_risks(project: dict[str, Any], shots: list[dict[str, Any]]) -> list[dict[str, str]]:
    """扫描镜头文案里的未核实主张，返回可解释的风险条目。

    只做确定性字符串检查：绝对化承诺与未登记网址直接阻断；数字与证言措辞
    提示复核。已核实事实来自 brief.product_facts 与品牌快照 facts，缺失时
    任何数字主张都会提示，避免在资料不全时把臆造数据送进付费生成。
    """
    brief = project.get("brief") if isinstance(project.get("brief"), dict) else {}
    snapshot = (
        project.get("brand_kit_snapshot")
        if isinstance(project.get("brand_kit_snapshot"), dict) else {}
    )
    snapshot_facts = snapshot.get("facts")
    if isinstance(snapshot_facts, (list, tuple)):
        snapshot_facts = "；".join(str(item) for item in snapshot_facts)
    known = "；".join(
        str(value or "") for value in (
            brief.get("product_facts"), brief.get("product"), brief.get("business"),
            brief.get("audience"), brief.get("cta"), snapshot.get("name"),
            snapshot.get("positioning"), snapshot_facts,
        )
    )
    known_norm = _normalize(known)
    findings: list[dict[str, str]] = []

    def add(shot_id: str, code: str, severity: str, title: str, message: str, excerpt: str) -> None:
        findings.append({
            "shot_id": shot_id, "code": code, "severity": severity,
            "title": title, "message": message, "excerpt": excerpt[:120],
        })

    for shot in shots:
        shot_id = str(shot.get("shot_id") or "")
        text = " ".join(
            str(shot.get(key) or "")
            for key in ("voiceover", "dialogue", "screen_text", "video_prompt")
        ).strip()
        if not text:
            continue
        for pattern in ABSOLUTE_CLAIM_PATTERNS:
            matched = re.search(pattern, text)
            if matched:
                add(
                    shot_id, "absolute_claim", "blocking", "绝对化承诺",
                    f"文案含「{matched.group(0)}」，这类功效承诺必须有可追溯依据；请先从 brief 删除或补充已核实事实。",
                    text,
                )
                break
        known_urls = {_normalize(url) for url in URL_RE.findall(known)}
        for url in URL_RE.findall(text):
            if _normalize(url) not in known_urls:
                add(
                    shot_id, "unverified_url", "blocking", "未登记网址",
                    f"文案含未登记网址「{url}」；官网地址只能来自已确认的品牌资料。",
                    text,
                )
                break
        without_specs = TECHNICAL_NUMBER_RE.sub(" ", text)
        for number in CLAIM_NUMBER_RE.findall(without_specs):
            if _normalize(number) not in known_norm:
                add(
                    shot_id, "unverified_number", "warning", "数字待核实",
                    f"文案含「{number}」但已核实事实里没有对应数据，请人工复核后再发布。",
                    text,
                )
                break
        for pattern in TESTIMONIAL_PATTERNS:
            if pattern in text and "证言" not in known:
                add(
                    shot_id, "unverified_testimonial", "warning", "证言待核实",
                    f"文案含「{pattern}」但没有登记证言来源，不要让模型臆造用户评价。",
                    text,
                )
                break
    return findings


class BrandVideoService:
    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        provider: Any,
        *,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        cache_dir: Path | None = None,
        provider_resolver: Callable[[str | None], Any] | None = None,
    ):
        self.store = store
        self.assets = assets
        self.provider = provider
        self.provider_resolver = provider_resolver
        self.runner = runner
        database_path = Path(store.database_path)
        self.cache_dir = cache_dir or (
            database_path.parent / "brand-video-cache"
            if str(database_path) != ":memory:" else None
        )
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 供应商选择 ----------

    def resolve_provider(self, profile_id: str | None = None) -> Any:
        """按 profile_id 选择本次渲染用的视频供应商，未指定则用默认 provider。"""
        if profile_id and self.provider_resolver is not None:
            return self.provider_resolver(profile_id)
        return self.provider

    @staticmethod
    def _provider_profile(provider: Any) -> Any:
        return getattr(provider, "profile", None)

    @classmethod
    def _provider_params(cls, provider: Any) -> dict[str, Any]:
        return dict(getattr(cls._provider_profile(provider), "params", {}) or {})

    @classmethod
    def _provider_label(cls, provider: Any) -> str:
        profile = cls._provider_profile(provider)
        return str(getattr(profile, "name", None) or getattr(profile, "id", None) or "视频模型")

    @classmethod
    def _provider_adapter(cls, provider: Any) -> str:
        return str(getattr(cls._provider_profile(provider), "adapter", "") or "")

    # ---------- 门禁与切片 ----------

    @staticmethod
    def _shots(project: dict[str, Any]) -> list[dict[str, Any]]:
        workflow = project.get("workflow") if isinstance(project.get("workflow"), dict) else {}
        scenes = workflow.get("scenes") if isinstance(workflow.get("scenes"), dict) else {}
        video = workflow.get("video") if isinstance(workflow.get("video"), dict) else {}
        raw = video.get("shots")
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    @classmethod
    def gate(cls, project: dict[str, Any], *, provider: Any = None) -> dict[str, Any]:
        """生成前门禁：返回检查结果，不通过时 ``ready=False`` 并列出原因。"""
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            return {
                "ready": False,
                "blocking": ["not_marketing_workflow"],
                "warning": [],
            }
        readiness = MarketingReadinessService.readiness(project)
        blocking = list(readiness.get("blocking") or [])
        warning = list(readiness.get("warning") or [])
        scenes = ((project.get("workflow") or {}).get("scenes") or {})
        if scenes.get("status") != "approved":
            blocking.append("scenes_not_approved")
        shots = cls._shots(project)
        if not shots:
            blocking.append("no_shots")
        # 真实产品证据规则对所有模式生效（同 workflow._marketing_paid_gate）。
        product_ui = [
            shot for shot in shots
            if str(shot.get("asset_kind") or "") == "product_ui"
        ]
        if product_ui and not ((project.get("workflow") or {}).get("product_demo")):
            blocking.append("product_ui_missing_demo")
        # 事实门禁：未核实数字/网址/绝对化承诺不让进入付费生成。
        fact_risks = scan_fact_risks(project, shots)
        for risk in fact_risks:
            if risk["severity"] == "blocking":
                blocking.append(risk["code"])
            else:
                warning.append(
                    f"{risk['code']}（{risk['shot_id'] or '未编号镜头'}）：{risk['message']}"
                )
        return {
            "ready": not blocking,
            "blocking": list(dict.fromkeys(blocking)),
            "warning": warning,
            "readiness": readiness,
            "fact_risks": fact_risks,
            "estimate": cls.estimate(project, provider=provider),
        }

    @classmethod
    def estimate(cls, project: dict[str, Any], *, provider: Any = None) -> dict[str, Any]:
        """只读估算：与 render 使用同一套切片与时长规则，不调用供应商。"""
        segment_count = 0
        seconds = 0
        for shot in cls._shots(project):
            for spoken in cls._slice_shot(shot):
                segment_count += 1
                seconds += max(
                    BRAND_MIN_SECONDS,
                    min(BRAND_MAX_SECONDS, math.ceil(len(spoken) / BRAND_CHARS_PER_SECOND)),
                )
        params = cls._provider_params(provider) if provider is not None else {}
        raw_price = params.get("unit_price_cny_per_second")
        try:
            price = float(raw_price) if raw_price is not None else BRAND_REFERENCE_PRICE_PER_SECOND
        except (TypeError, ValueError):
            price = BRAND_REFERENCE_PRICE_PER_SECOND
        label = cls._provider_label(provider) if provider is not None else "默认视频模型"
        if price <= 0:
            note = f"参考价 ¥0.00/秒（{label} 限免或套餐 Credits 抵扣），以控制台账单为准"
        else:
            note = f"参考价 ¥{price:.2f}/秒（{label}），实际以供应商账单为准"
        return {
            "segment_count": segment_count,
            "estimated_seconds": seconds,
            "estimated_cost_cny": round(seconds * price, 2),
            "provider": label,
            "price_note": note,
        }

    @staticmethod
    def _slice_shot(shot: dict[str, Any]) -> list[str]:
        """把一镜台词切成模型单次能承载的 5–12 秒切片，标点优先。"""
        text = " ".join(
            str(shot.get("voiceover") or shot.get("dialogue") or "").split()
        )
        if not text:
            return []
        parts = [p.strip() for p in re.split(r"(?<=[。！？；!?;，,])", text) if p.strip()]
        limit = int(BRAND_MAX_SECONDS * BRAND_CHARS_PER_SECOND)
        chunks: list[str] = []
        for part in parts or [text]:
            while len(part) > limit:
                cut = part.rfind("，", 0, limit)
                if cut < limit // 2:
                    cut = limit
                else:
                    cut += 1
                chunks.append(part[:cut].strip())
                part = part[cut:].strip()
            if part:
                chunks.append(part)
        slices: list[str] = []
        current = ""
        for chunk in chunks:
            candidate = current + chunk
            if current and len(candidate) / BRAND_CHARS_PER_SECOND > BRAND_MAX_SECONDS:
                slices.append(current)
                current = chunk
            else:
                current = candidate
        if current:
            slices.append(current)
        return slices

    # ---------- 缓存 ----------

    def _provider_fingerprint(self, provider: Any = None) -> str:
        """同一提示词在不同供应商地址下不复用缓存片段。"""
        active = provider if provider is not None else self.provider
        profile = self._provider_profile(active)
        client = getattr(active, "client", None)
        base = (
            getattr(profile, "base_url", "")
            or getattr(active, "base_url", "")
            or getattr(client, "base_url", "")
        )
        return str(base or "")

    @staticmethod
    def _cache_key(
        portrait_hash: str, prompt: str, spoken: str, screen_text: str,
        seconds: int, model_id: str, aspect_ratio: str, provider_base: str,
    ) -> str:
        digest = hashlib.sha256()
        for part in (
            BRAND_CACHE_VERSION, portrait_hash, prompt, spoken, screen_text,
            str(seconds), model_id, aspect_ratio, provider_base,
        ):
            encoded = str(part).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    def _cached_clip(self, key: str) -> Path | None:
        if self.cache_dir is None:
            return None
        candidate = self.cache_dir / f"{key}.mp4"
        return candidate if candidate.is_file() and candidate.stat().st_size > 1024 else None

    def _remember_clip(self, key: str, clip: Path) -> None:
        if self.cache_dir is None:
            return
        try:
            (self.cache_dir / f"{key}.mp4").write_bytes(clip.read_bytes())
        except OSError:
            pass  # 缓存失败不影响本次出片

    # ---------- 生成 ----------

    @staticmethod
    def _prompt_for_shot(project: dict[str, Any], shot: dict[str, Any]) -> str:
        """产品 / 场景镜头提示词：品牌锚点 + 严格事实边界。"""
        snapshot = project.get("brand_kit_snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        brand_name = str(snapshot.get("name") or (project.get("brief") or {}).get("product") or "")
        visual = str(snapshot.get("visual_guidelines") or "").strip()
        positioning = str(snapshot.get("positioning") or "").strip()
        facts = str((project.get("brief") or {}).get("product_facts") or "").strip()
        base = str(shot.get("video_prompt") or "").strip()
        parts = [base or f"{brand_name} 的真实使用场景"]
        if brand_name:
            parts.append(f"品牌主体是「{brand_name}」，视觉与色彩遵循品牌识别")
        if positioning:
            parts.append(f"品牌定位：{positioning[:300]}")
        if visual:
            parts.append(f"视觉规范：{visual[:300]}")
        if facts:
            parts.append(f"只能使用这些已核实事实：{facts[:400]}")
        parts.append(
            "画面主体是真实产品、界面或实际使用场景；没有真实素材时用实物动作或文字卡片明确示意，"
            "不要臆造产品 UI、Logo、用户评价或未确认的数据与功效。"
            "镜头稳定、不切镜，主体动作可见、有真实状态变化，现代专业布光与电影质感。"
            "画面里不要出现任何文字、字幕、水印或图标。"
        )
        return "。".join(part.rstrip("。") for part in parts if part) + "。"

    def _materialize(self, url: str, target: Path, provider: Any = None) -> str | None:
        """把 provider 返回的视频地址落到本地；成功返回 None。"""
        active = provider if provider is not None else self.provider
        try:
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"}:
                import httpx

                response = active.client.get(
                    url, headers=getattr(active, "_headers", lambda: {})(),
                    timeout=httpx.Timeout(300.0, connect=30.0),
                )
                response.raise_for_status()
                target.write_bytes(response.content)
            else:
                source = Path(url)
                if not source.is_file():
                    return "地址无法映射到本地媒体文件"
                target.write_bytes(source.read_bytes())
        except Exception as exc:  # noqa: BLE001
            return f"下载失败：{exc}"
        if target.stat().st_size < 1024:
            return "文件为空或过小"
        return None

    @staticmethod
    def _find_ffmpeg() -> str:
        """优先项目自带 ffmpeg（有 drawtext），再退回系统。"""
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return candidate
        except (ImportError, RuntimeError, OSError):
            pass
        candidate = shutil.which("ffmpeg") or ""
        if candidate and Path(candidate).exists():
            return candidate
        raise BrandVideoError("本机没有可用的 ffmpeg，无法渲染品牌片。", 503)

    def _probe_duration(self, path: Path) -> float:
        ffmpeg = self._find_ffmpeg()
        ffprobe = str(Path(ffmpeg).with_name("ffprobe"))
        if not Path(ffprobe).exists():
            ffprobe = shutil.which("ffprobe") or ""
        if not ffprobe:
            return 0.0
        try:
            result = self.runner(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=nk=1:nw=1", str(path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            return round(float((result.stdout or "0").strip() or 0), 3)
        except (subprocess.SubprocessError, ValueError, OSError):
            return 0.0

    def _probe_dimensions(self, path: Path) -> tuple[int, int]:
        ffmpeg = self._find_ffmpeg()
        ffprobe = str(Path(ffmpeg).with_name("ffprobe"))
        if not Path(ffprobe).exists():
            ffprobe = shutil.which("ffprobe") or ""
        if not ffprobe:
            return 1080, 1920
        try:
            result = self.runner(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "csv=p=0:s=x", str(path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            width_text, height_text = (result.stdout or "").strip().split("x", 1)
            return max(320, int(width_text)), max(320, int(height_text))
        except (subprocess.SubprocessError, ValueError, OSError, AttributeError):
            return 1080, 1920

    def _burn_subtitles(
        self, clip: Path, spoken: str, screen_text: str, workdir: Path, index: int,
    ) -> Path:
        """顶部要点 + 底部逐句台词，一次转码；失败回原片段。"""
        duration = self._probe_duration(clip)
        width, height = self._probe_dimensions(clip)
        expressions: list[str] = []
        if screen_text:
            top = TalkingHeadService._drawtext_filter(screen_text, width, height, workdir)
            if top:
                expressions.append(top)
        bottom = TalkingHeadService._dialogue_subtitle_filter(
            spoken, duration, workdir, width=width, height=height,
            prefix=f"brand-{index:02d}",
        )
        if bottom:
            expressions.append(bottom)
        if not expressions:
            return clip
        output = workdir / f"brand-sub-{index:02d}.mp4"
        cmd = [
            self._find_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-i", str(clip),
            "-vf", ",".join(expressions),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
            "-pix_fmt", "yuv420p", "-c:a", "copy", str(output),
        ]
        try:
            result = self.runner(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (subprocess.SubprocessError, OSError):
            return clip
        if result.returncode != 0 or not output.exists() or output.stat().st_size == 0:
            return clip
        return output

    def _concat(self, clips: list[Path], output: Path, workdir: Path) -> None:
        listing = workdir / "concat.txt"
        listing.write_text(
            "\n".join(f"file '{clip.as_posix()}'" for clip in clips), encoding="utf-8"
        )
        cmd = [
            self._find_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(listing),
            "-c", "copy", str(output),
        ]
        try:
            result = self.runner(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            raise BrandVideoError(f"拼接口播片段失败：{exc}", 502) from exc
        if result.returncode != 0 or not output.exists() or output.stat().st_size == 0:
            raise BrandVideoError("拼接品牌片片段没有产出成片。", 502)

    def _render_one(
        self, project: dict[str, Any], shot: dict[str, Any], spoken: str,
        screen_text: str, seconds: int, workdir: Path, index: int,
        *, provider: Any = None,
    ) -> tuple[Path, bool]:
        """返回一个切片路径与「是否命中缓存」标记。"""
        active = provider if provider is not None else self.provider
        prompt = self._prompt_for_shot(project, shot)
        profile = self._provider_profile(active)
        model_id = str(getattr(profile, "model_id", "") or getattr(profile, "id", "") or "")
        key = self._cache_key(
            self._portrait_hash(project), prompt, spoken, screen_text, seconds, model_id,
            str(shot.get("aspect_ratio") or "9:16"), self._provider_fingerprint(active),
        )
        cached = self._cached_clip(key)
        if cached is not None:
            target = workdir / f"brand-{index:02d}.mp4"
            target.write_bytes(cached.read_bytes())
            target = self._burn_subtitles(target, spoken, screen_text, workdir, index)
            return target, True
        try:
            result = active.generate_video(project={
                "video_prompt": prompt,
                "dialogue": spoken,
                "voiceover": spoken,
                "screen_text": screen_text,
                "brief": {**(project.get("brief") or {}), "duration_seconds": seconds},
                "duration_seconds": seconds,
                "aspect_ratio": str(shot.get("aspect_ratio") or "9:16"),
                "native_audio": True,
                "native_subtitles": False,
            }) or {}
        except VideoSubmissionUncertainError as exc:
            raise BrandVideoError(
                f"第 {index} 个镜头提交结果不确定：{exc} "
                "为避免重复扣费，本次不自动重试，请核对供应商任务后再发起。", 502,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            detail = f"第 {index} 个镜头生成失败：{exc}"
            if "409" in str(exc):
                detail += (
                    "。这是供应商侧额度预留失败；建议先点『检查供应商状态』确认授权与额度，"
                    "不要重复提交付费任务。"
                )
            raise BrandVideoError(detail, 502) from exc
        url = str(result.get("asset_url") or "").strip()
        if not url:
            raise BrandVideoError(f"第 {index} 个镜头生成完成但没有返回视频地址。", 502)
        target = workdir / f"brand-{index:02d}.mp4"
        note = self._materialize(url, target, active)
        if note:
            raise BrandVideoError(f"第 {index} 个镜头{note}", 502)
        # 缓存未烧字幕的原始片段：字幕样式迭代时无需重跑付费生成。
        self._remember_clip(key, target)
        target = self._burn_subtitles(target, spoken, screen_text, workdir, index)
        return target, False

    @staticmethod
    def _portrait_hash(project: dict[str, Any]) -> str:
        """品牌片不用人像，用品牌资料快照作为视觉锚点的缓存指纹。"""
        snapshot = project.get("brand_kit_snapshot")
        if not isinstance(snapshot, dict):
            return "no-brand-kit"
        digest = hashlib.sha256()
        for key in ("name", "version", "updated_at", "visual_guidelines", "logo_asset"):
            digest.update(str(snapshot.get(key) or "").encode("utf-8"))
        return digest.hexdigest()[:16]

    # ---------- 主流程 ----------

    def render(self, project_id: str, profile_id: str | None = None) -> dict[str, Any]:
        provider = self.resolve_provider(profile_id)
        project = self.store.get(project_id)
        if not project:
            raise BrandVideoError("找不到这个创作项目。", 404)
        gate = self.gate(project, provider=provider)
        if not gate["ready"]:
            raise BrandVideoError(
                "品牌片尚未满足生成条件：" + "、".join(gate["blocking"])
                + "。请先补齐品牌资料与真实产品证据；本次未调用供应商。", 409,
            )
        if not getattr(provider, "ready", False):
            raise BrandVideoError(
                f"{self._provider_label(provider)} 尚未配置 API Key，请在模型配置中填写。", 503,
            )
        shots = self._shots(project)
        cta = str((project.get("brief") or {}).get("cta") or "").strip()
        # 先规划真正会生成切片的镜头：最后一镜可能没有台词，CTA 必须落到实际最后一镜。
        plan: list[tuple[dict[str, Any], list[str]]] = []
        for shot in shots:
            spoken_slices = self._slice_shot(shot)
            if spoken_slices:
                plan.append((shot, spoken_slices))
        if not plan:
            raise BrandVideoError("镜头计划没有可朗读的台词或旁白，无法生成品牌片。", 422)
        cta_shot_index = len(plan) - 1
        cta_slice_index = len(plan[-1][1]) - 1

        clips: list[Path] = []
        cached_segments = 0
        shot_count = 0
        with tempfile.TemporaryDirectory(prefix="brand-video-") as tmp:
            workdir = Path(tmp)
            index = 0
            for shot_index, (shot, spoken_slices) in enumerate(plan):
                shot_count += 1
                screen_text = str(shot.get("screen_text") or "").strip()
                for slice_index, spoken in enumerate(spoken_slices):
                    index += 1
                    seconds = max(
                        BRAND_MIN_SECONDS,
                        min(BRAND_MAX_SECONDS,
                            math.ceil(len(spoken) / BRAND_CHARS_PER_SECOND)),
                    )
                    headline = screen_text
                    if (
                        shot_index == cta_shot_index
                        and slice_index == cta_slice_index
                        and cta
                    ):
                        headline = f"{headline} · {cta}".strip(" ·") if headline else cta
                    clip, was_cached = self._render_one(
                        project, shot, spoken, headline, seconds, workdir, index,
                        provider=provider,
                    )
                    if was_cached:
                        cached_segments += 1
                    clips.append(clip)
            if not clips:
                raise BrandVideoError("镜头计划没有可朗读的台词或旁白，无法生成品牌片。", 422)
            final = workdir / "final.mp4"
            self._concat(clips, final, workdir)
            duration = self._probe_duration(final)
            asset_url = self.assets.save(final.read_bytes(), ".mp4")

        adapter = self._provider_adapter(provider)
        if adapter == "aixinghuo_grok_video":
            quality_note = (
                "画面、声音与口型由 AI 星火视频模型一次生成，无后期唇形贴图；"
                "只烧字幕并按镜头拼接。音色为模型原生音色，镜头间形象可能轻微漂移。"
            )
        elif adapter == "agnes_video":
            quality_note = (
                "画面与原生音轨由 Agnes 视频模型一次生成；只烧字幕并按镜头拼接。"
                "该通道不保证中文台词唇形同步，镜头间主体可能轻微漂移，请播放复核后再验收。"
            )
        else:
            quality_note = (
                "画面与音轨由视频模型一次生成，只烧字幕并按镜头拼接；"
                "镜头间形象可能轻微漂移，请播放复核后再验收。"
            )
        result = {
            "asset_url": asset_url,
            "mode": "brand_video",
            "provider": adapter or self._provider_label(provider),
            "provider_label": self._provider_label(provider),
            "provider_adapter": adapter,
            "profile_id": str(getattr(self._provider_profile(provider), "id", "") or ""),
            "shot_count": shot_count,
            "segment_count": len(clips),
            "cached_segments": cached_segments,
            "narration_seconds": duration,
            "cta": cta,
            "simulated": False,
            "quality_note": quality_note,
        }
        project = self.store.get(project_id)
        video = project.setdefault("workflow", {}).setdefault("video", {})
        video["brand_video"] = result
        project["updated_at"] = _now()
        self.store.save(project)
        return result


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
