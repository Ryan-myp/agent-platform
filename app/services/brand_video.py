"""一键品牌片编排：用 AI 星火（Grok）原生画面 + 音轨生成品牌宣传片。

和 ``talking_head`` 的 native 路线同源，但画面主体是**产品 / 场景**而不是
固定出镜人：逐镜读取项目已确认的分镜任务（``scenes.shots``），把每镜的
``video_prompt`` / ``voiceover`` / ``screen_text`` 交给视频模型一次生成画面、
原生音轨与口型，再烧字幕、按序拼接。不做 TTS、不做 Wav2Lip。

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

BRAND_CACHE_VERSION = "brand-v1"
BRAND_MIN_SECONDS = 5
BRAND_MAX_SECONDS = 12
BRAND_CHARS_PER_SECOND = 4.5
BRAND_ADAPTER = "aixinghuo_grok_video"


class BrandVideoError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class BrandVideoService:
    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        provider: Any,
        *,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        cache_dir: Path | None = None,
    ):
        self.store = store
        self.assets = assets
        self.provider = provider
        self.runner = runner
        database_path = Path(store.database_path)
        self.cache_dir = cache_dir or (
            database_path.parent / "brand-video-cache"
            if str(database_path) != ":memory:" else None
        )
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 门禁与切片 ----------

    @staticmethod
    def _shots(project: dict[str, Any]) -> list[dict[str, Any]]:
        workflow = project.get("workflow") if isinstance(project.get("workflow"), dict) else {}
        scenes = workflow.get("scenes") if isinstance(workflow.get("scenes"), dict) else {}
        video = workflow.get("video") if isinstance(workflow.get("video"), dict) else {}
        raw = video.get("shots")
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    @classmethod
    def gate(cls, project: dict[str, Any]) -> dict[str, Any]:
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
        return {
            "ready": not blocking,
            "blocking": list(dict.fromkeys(blocking)),
            "warning": warning,
            "readiness": readiness,
        }

    @staticmethod
    def _slice_shot(shot: dict[str, Any]) -> list[str]:
        """把一镜台词切成模型单次能承载的 5–12 秒切片，标点优先。"""
        import re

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

    @staticmethod
    def _cache_key(
        portrait_hash: str, prompt: str, spoken: str, screen_text: str,
        seconds: int, model_id: str,
    ) -> str:
        digest = hashlib.sha256()
        for part in (
            BRAND_CACHE_VERSION, portrait_hash, prompt, spoken, screen_text,
            str(seconds), model_id,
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

    def _materialize(self, url: str, target: Path) -> str | None:
        """把 provider 返回的视频地址落到本地；成功返回 None。"""
        try:
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"}:
                import httpx

                response = self.provider.client.get(
                    url, headers=getattr(self.provider, "_headers", lambda: {})(),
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

    def _burn_subtitles(
        self, clip: Path, spoken: str, screen_text: str, workdir: Path, index: int,
    ) -> Path:
        """顶部要点 + 底部逐句台词，一次转码；失败回原片段。"""
        duration = self._probe_duration(clip)
        expressions: list[str] = []
        if screen_text:
            top = TalkingHeadService._drawtext_filter(screen_text, 1080, 1920, workdir)
            if top:
                expressions.append(top)
        bottom = TalkingHeadService._dialogue_subtitle_filter(
            spoken, duration, workdir, prefix=f"brand-{index:02d}"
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
    ) -> tuple[Path, bool]:
        """返回一个切片路径与「是否命中缓存」标记。"""
        prompt = self._prompt_for_shot(project, shot)
        profile = getattr(self.provider, "profile", None)
        model_id = str(getattr(profile, "model_id", "") or getattr(profile, "id", "") or "")
        key = self._cache_key(
            self._portrait_hash(project), prompt, spoken, screen_text, seconds, model_id
        )
        cached = self._cached_clip(key)
        if cached is not None:
            target = workdir / f"brand-{index:02d}.mp4"
            target.write_bytes(cached.read_bytes())
            return target, True
        try:
            result = self.provider.generate_video(project={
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
            raise BrandVideoError(f"第 {index} 个镜头生成失败：{exc}", 502) from exc
        url = str(result.get("asset_url") or "").strip()
        if not url:
            raise BrandVideoError(f"第 {index} 个镜头生成完成但没有返回视频地址。", 502)
        target = workdir / f"brand-{index:02d}.mp4"
        note = self._materialize(url, target)
        if note:
            raise BrandVideoError(f"第 {index} 个镜头{note}", 502)
        target = self._burn_subtitles(target, spoken, screen_text, workdir, index)
        self._remember_clip(key, target)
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

    def render(self, project_id: str) -> dict[str, Any]:
        project = self.store.get(project_id)
        if not project:
            raise BrandVideoError("找不到这个创作项目。", 404)
        gate = self.gate(project)
        if not gate["ready"]:
            raise BrandVideoError(
                "品牌片尚未满足生成条件：" + "、".join(gate["blocking"])
                + "。请先补齐品牌资料与真实产品证据；本次未调用供应商。", 409,
            )
        if not getattr(self.provider, "ready", False):
            raise BrandVideoError(
                "AI 星火视频模型尚未配置 API Key，请在模型配置中填写。", 503,
            )
        shots = self._shots(project)
        cta = str((project.get("brief") or {}).get("cta") or "").strip()
        clips: list[Path] = []
        cached_segments = 0
        shot_count = 0
        with tempfile.TemporaryDirectory(prefix="brand-video-") as tmp:
            workdir = Path(tmp)
            index = 0
            for shot in shots:
                spoken_slices = self._slice_shot(shot)
                if not spoken_slices:
                    continue
                shot_count += 1
                screen_text = str(shot.get("screen_text") or "").strip()
                # 只有最后一镜的最后一个切片落 CTA，保证成片只有一个下一步。
                is_last_shot = shot is shots[-1]
                for slice_index, spoken in enumerate(spoken_slices):
                    index += 1
                    seconds = max(
                        BRAND_MIN_SECONDS,
                        min(BRAND_MAX_SECONDS,
                            math.ceil(len(spoken) / BRAND_CHARS_PER_SECOND)),
                    )
                    headline = screen_text
                    if is_last_shot and slice_index == len(spoken_slices) - 1 and cta:
                        headline = f"{headline} · {cta}".strip(" ·") if headline else cta
                    clip, was_cached = self._render_one(
                        project, shot, spoken, headline, seconds, workdir, index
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

        result = {
            "asset_url": asset_url,
            "mode": "brand_video",
            "provider": "aixinghuo_grok_video",
            "shot_count": shot_count,
            "segment_count": len(clips),
            "cached_segments": cached_segments,
            "narration_seconds": duration,
            "cta": cta,
            "simulated": False,
            "quality_note": (
                "画面、声音与口型由 AI 星火视频模型一次生成，无后期唇形贴图；"
                "只烧字幕并按镜头拼接。音色为模型原生音色，镜头间形象可能轻微漂移。"
            ),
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
