"""口播智能体编排：把口播稿变成「真人出镜讲解」视频。

两条出片路线（``mode``）：
- ``native``（工作台默认）：**纯文生视频**。按语义把每段台词切成 5–15 秒子切片，
  每段用「参考人像 + 该片台词」让视频模型一次生成画面与原生音轨，口型由模型
  原生渲染，不经任何后期唇形贴图；只烧字幕、按顺序拼接。清晰度等于模型输出，
  代价是音色为模型原生音色（非克隆音色），且多段之间形象可能有轻微漂移。
- ``hybrid``：先克隆音色 TTS，再按四级优先级出镜
  （OmniHuman > 半身底片 + Wav2Lip > 静图 + Wav2Lip > 静图推近）。

两条路线共用「逐段生成 → 拼接 → 字幕」链路，差别只在每段用什么生成、要不要
后期驱动口型。``native`` 失败时明确报错，不静默退回 ``hybrid``——后者会把嘴
重新糊一遍，不是用户想要的结果。

设计取舍：
- ``hybrid`` 里只有 OmniHuman 会连人带动；本地唇形是「脸活、身体不动」，
  结果里用 ``omnihuman_segments`` / ``lipsync_segments`` 分开计数。
- 真实数字人路径需要供应商能访问到人像与音频的公网地址；本机 ``/media/...``
  供应商取不到，因此需配置 ``media_url_resolver``，否则明确跳过并降级。
- ``hybrid`` 的本地唇形失败不抛错，只记录 ``lipsync_notes`` 后降级——
  一段渲染失败不该毁掉整条片子。
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.providers.media import AssetStore, VideoSubmissionUncertainError
from app.providers.voice_clone import VoiceCloneError, VoiceCloneProvider
from app.store import ProjectStore

NATIVE_MIN_SECONDS = 5
NATIVE_MAX_SECONDS = 15
NATIVE_CHARS_PER_SECOND = 4.5
# 字幕排版逻辑变更时递增，让旧缓存片段（没有逐句台词字幕）自动失效。
NATIVE_CACHE_VERSION = "sub-v2"
NATIVE_SUBTITLE_MAX_CHARS = 18


class TalkingHeadError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class Segment:
    shot_id: str
    text: str
    duration_seconds: float
    screen_text: str


@dataclass
class LipSyncConfig:
    """本地唇形同步的运行参数。

    重依赖（torch 等）装在独立 venv 里，本服务只通过子进程调用，
    因此没装环境时这条路径自然不可用，不影响主进程依赖。
    """

    python: Path
    script: Path
    root: Path
    checkpoint: Path
    size: str = "1080x1920"
    timeout_seconds: int = 1800

    @classmethod
    def from_env(cls) -> "LipSyncConfig":
        import os

        project_root = Path(__file__).resolve().parents[2]
        cache = Path(os.getenv("LIPSYNC_CACHE_DIR") or (Path.home() / ".cache" / "lipsync"))
        return cls(
            python=Path(os.getenv("LIPSYNC_PYTHON") or project_root / ".venv-lipsync" / "bin" / "python"),
            script=Path(os.getenv("LIPSYNC_SCRIPT") or project_root / "tools" / "lipsync" / "wav2lip_cli.py"),
            root=Path(os.getenv("LIPSYNC_ROOT") or cache / "Wav2Lip"),
            checkpoint=Path(os.getenv("LIPSYNC_CHECKPOINT") or cache / "wav2lip_gan.pth"),
            size=os.getenv("LIPSYNC_SIZE") or "1080x1920",
            timeout_seconds=int(os.getenv("LIPSYNC_TIMEOUT") or 1800),
        )


class LocalLipSyncRenderer:
    """静图 + 音频 → 真唇形视频，走独立的 Wav2Lip 环境。

    为什么要独立环境：torch 会带来 numpy/opencv 版本约束，
    装进主进程 venv 会污染 API 服务的依赖树，也会让镜像变大几十倍。
    """

    def __init__(self, config: LipSyncConfig, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.config = config
        self.runner = runner

    def missing_reason(self) -> str | None:
        missing = [
            label
            for label, path in (
                ("python", self.config.python),
                ("脚本", self.config.script),
                ("Wav2Lip 仓库", self.config.root),
                ("模型权重", self.config.checkpoint),
            )
            if not path.exists()
        ]
        if not missing:
            return None
        return "本地唇形环境缺：" + "、".join(missing)

    @property
    def available(self) -> bool:
        return self.missing_reason() is None

    def render(
        self, portrait: bytes, portrait_suffix: str, audio_path: Path,
        workdir: Path, index: int, ffmpeg: str,
        *, screen_text: str = "", font: str | None = None,
        video_path: Path | None = None,
    ) -> tuple[Path | None, str | None]:
        """渲染一段；失败返回 (None, 原因)，由调用方降级，不中断整条链路。"""
        if not self.available:
            return None, self.missing_reason()
        portrait_path = workdir / f"portrait{portrait_suffix or '.png'}"
        if not portrait_path.exists():
            portrait_path.write_bytes(portrait)
        clip = workdir / f"lipsync-{index:02d}.mp4"
        cmd = [
            str(self.config.python), str(self.config.script),
            "--root", str(self.config.root),
            "--checkpoint", str(self.config.checkpoint),
            "--face", str(portrait_path),
            "--audio", str(audio_path),
            "--out", str(clip),
            "--ffmpeg", ffmpeg,
            "--size", self.config.size,
        ]
        if screen_text:
            cmd += ["--subtitle", screen_text]
        if font:
            cmd += ["--font", font]
        if video_path is not None:
            cmd += ["--video", str(video_path)]
        try:
            completed = self.runner(
                cmd, capture_output=True, text=True,
                timeout=self.config.timeout_seconds, check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            return None, f"本地唇形渲染异常：{exc}"
        if completed.returncode != 0 or not clip.exists() or clip.stat().st_size == 0:
            detail = (completed.stdout or completed.stderr or "").strip().splitlines()
            return None, f"本地唇形渲染失败：{detail[-1] if detail else '无输出'}"
        return clip, None



class TalkingHeadService:
    """口播视频编排服务。"""

    MAX_SEGMENTS = 24
    MAX_SEGMENT_SECONDS = 60.0

    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        voice_provider: VoiceCloneProvider,
        *,
        video_provider: Any | None = None,
        performance_provider: Any | None = None,
        media_url_resolver: Callable[[str], str | None] | None = None,
        lipsync: LocalLipSyncRenderer | None = None,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        default_mode: str = "hybrid",
        native_cache_dir: Path | None = None,
    ):
        self.store = store
        self.assets = assets
        self.voice_provider = voice_provider
        self.video_provider = video_provider
        self.performance_provider = performance_provider
        self.resolve_media_url = media_url_resolver
        self.lipsync = lipsync
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.default_mode = default_mode if default_mode in {"native", "hybrid"} else "hybrid"
        # 原生切片是付费任务：缓存已成功的片段，后面某段失败时重跑不会重复扣费。
        database_path = Path(store.database_path)
        self.native_cache_dir = native_cache_dir or (
            database_path.parent / "talking-head-cache"
            if str(database_path) != ":memory:" else None
        )
        if self.native_cache_dir is not None:
            self.native_cache_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _native_cache_key(portrait: bytes, spoken: str, screen_text: str,
                          seconds: int, model_id: str = "") -> str:
        """同一人像、台词、字幕、时长与模型 → 同一个可复用片段。"""
        digest = hashlib.sha256()
        digest.update(hashlib.sha256(portrait).digest())
        for part in (NATIVE_CACHE_VERSION, spoken, screen_text, str(seconds), model_id):
            encoded = part.encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    def _native_cached_clip(self, key: str) -> Path | None:
        if self.native_cache_dir is None:
            return None
        candidate = self.native_cache_dir / f"{key}.mp4"
        return candidate if candidate.is_file() and candidate.stat().st_size > 1024 else None

    def _remember_native_clip(self, key: str, clip: Path) -> None:
        if self.native_cache_dir is None:
            return
        target = self.native_cache_dir / f"{key}.mp4"
        try:
            target.write_bytes(clip.read_bytes())
        except OSError:
            pass  # 缓存失败不影响本次出片

    # ---------- 读取与校验 ----------

    def _get_project(self, project_id: str) -> dict[str, Any]:
        project = self.store.get(project_id)
        if not project:
            raise TalkingHeadError("找不到这个创作项目。", 404)
        return project

    @staticmethod
    def _segments(project: dict[str, Any]) -> list[Segment]:
        if project.get("track") != "talking_head":
            raise TalkingHeadError("只有 AI 口播项目可以生成口播视频。", 409)
        if project.get("mode") != "workflow":
            raise TalkingHeadError("口播视频需要创作流程项目。", 409)
        video = (project.get("workflow") or {}).get("video") or {}
        shots = video.get("shots") or []
        if not shots:
            raise TalkingHeadError(
                "还没有逐段口播任务。请先确认镜头任务（scenes）阶段，再生成口播视频。", 409
            )
        if len(shots) > TalkingHeadService.MAX_SEGMENTS:
            raise TalkingHeadError(
                f"一次最多生成 {TalkingHeadService.MAX_SEGMENTS} 段口播，当前有 {len(shots)} 段。", 413
            )
        segments: list[Segment] = []
        for shot in shots:
            shot_id = str(shot.get("shot_id") or "").strip()
            text = str(shot.get("voiceover") or "").strip()
            if not shot_id:
                raise TalkingHeadError("有镜头缺少 shot_id，请先回到镜头任务阶段修正。", 422)
            if not text:
                raise TalkingHeadError(
                    f"镜头 {shot_id} 没有口播台词，无法配音。请补全该段 voiceover 后重试。", 422
                )
            duration = float(shot.get("duration_seconds") or 0) or 0.0
            if duration <= 0:
                duration = max(3.0, min(TalkingHeadService.MAX_SEGMENT_SECONDS, len(text) / 4.5))
            segments.append(
                Segment(
                    shot_id=shot_id,
                    text=text,
                    duration_seconds=min(duration, TalkingHeadService.MAX_SEGMENT_SECONDS),
                    screen_text=str(shot.get("screen_text") or "").strip(),
                )
            )
        return segments

    # ---------- ffmpeg 定位 ----------

    def _find_ffmpeg(self) -> str:
        """优先用项目自带的 imageio-ffmpeg：它编了 libass/drawtext，能烧中文字幕。

        系统 ffmpeg 常常缺字幕滤镜，此时字幕会静默丢失，因此把它放第二顺位。
        """
        if self.ffmpeg_path and Path(self.ffmpeg_path).exists():
            return str(self.ffmpeg_path)
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return str(candidate)
        except (ImportError, RuntimeError, OSError):
            pass
        candidate = shutil.which("ffmpeg")
        if candidate and Path(candidate).exists():
            return candidate
        raise TalkingHeadError("本机没有可用的 ffmpeg，无法渲染口播视频。", 503)

    @staticmethod
    def _font_path() -> str | None:
        for candidate in (
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/PingFang.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ):
            if Path(candidate).is_file():
                return candidate
        return None

    @classmethod
    def _drawtext_filter(cls, text: str, width: int, height: int, workdir: Path) -> str | None:
        """屏幕文字走 textfile，避免中文与标点在 drawtext 里被转义吃掉。

        按画幅宽度自动折行（最多两行，必要时缩字号），避免竖屏/横屏长要点被裁切。
        """
        clean = " ".join((text or "").split())
        font = cls._font_path()
        if not clean or not font:
            return None

        def visual_width(value: str) -> float:
            return sum(1.0 if ord(char) > 127 else 0.55 for char in value)

        size = max(28, min(88, round(height * 0.032 / 2) * 2))
        usable = max(120.0, width * 0.86)
        lines = [clean]
        for _ in range(3):
            capacity = max(6.0, usable / size)
            if visual_width(clean) <= capacity * 2:
                break
            size = max(20, int(size * min(1.0, (capacity * 2) / max(1.0, visual_width(clean)))))
        capacity = max(6.0, usable / size)
        if visual_width(clean) > capacity:
            lines = []
            current = ""
            for char in clean:
                if current and visual_width(current + char) > capacity:
                    lines.append(current.strip())
                    current = char
                else:
                    current += char
            if current.strip():
                lines.append(current.strip())
        else:
            lines = [clean]
        handle = workdir / "screen-text.txt"
        handle.write_text("\n".join(lines), encoding="utf-8")

        def esc(value: str) -> str:
            return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "")

        border = max(6, size // 4)
        spacing = round(size * 0.25)
        return (
            f"drawtext=fontfile='{esc(font)}':textfile='{esc(str(handle))}':"
            f"fontcolor=white:fontsize={size}:line_spacing={spacing}:"
            f"x=(w-text_w)/2:y=h*0.10:"
            f"box=1:boxcolor=black@0.45:boxborderw={border}"
        )

    @staticmethod
    def _split_dialogue_lines(text: str) -> list[str]:
        """把台词切成适合逐句上屏的短行：先按句读，再按字数上限切。

        中文阅读习惯是每行不超过约 16 字，太长会挤在竖屏底部看不清；
        按标点优先切，能让字幕落在自然停顿处。
        """
        import re

        clean = " ".join((text or "").split())
        if not clean:
            return []
        parts = [p.strip() for p in re.split(r"(?<=[。！？；!?;，,、])", clean) if p.strip()]
        lines: list[str] = []
        for part in parts:
            while len(part) > NATIVE_SUBTITLE_MAX_CHARS:
                limit = NATIVE_SUBTITLE_MAX_CHARS
                # 优先在窗口靠后的标点断行；没有标点时把剩余长度摊匀，
                # 避免留下「楚。」这种两三个字的碎尾行。
                punct = max(
                    (part.rfind(mark, 0, limit + 1) for mark in "，、；"),
                    default=-1,
                )
                if punct >= limit // 2:
                    cut = punct + 1
                else:
                    cut = limit
                    # 没有标点时，优先在「把/的/是/在/和」等虚词之后断，
                    # 读起来比硬劈一个双音节词自然；否则再摊匀避免碎尾行。
                    natural = max(
                        (part.rfind(mark, 0, limit) for mark in "把的是在和让向从对"),
                        default=-1,
                    )
                    if natural >= limit // 2:
                        cut = natural + 1
                    else:
                        remainder = len(part) - cut
                        if remainder < limit // 2:
                            cut = math.ceil(len(part) / 2)
                lines.append(part[:cut].strip())
                part = part[cut:].strip()
            if part:
                lines.append(part)
        return lines

    @classmethod
    def _dialogue_subtitle_filter(
        cls, text: str, duration: float, workdir: Path, *, width: int = 1080,
        height: int = 1920, prefix: str = "dialogue",
    ) -> str | None:
        """按字数比例把逐句字幕铺到片段时长上，返回 drawtext 滤镜链。

        每句按自身字数占比分配显示区间，并用 enable='between(t,...)' 只在
        该区间出现。时长用片段真实时长（不是请求的秒数），因为模型实际
        生成长度可能超过请求值；没有台词或字体时返回 None，不影响出片。
        """
        lines = cls._split_dialogue_lines(text)
        font = cls._font_path()
        if not lines or not font or duration <= 0:
            return None

        weights = [max(1, len(line)) for line in lines]
        total = sum(weights)
        size = max(28, min(42, round(height * 0.020 / 2) * 2))
        border = max(5, size // 6)

        def esc(value: str) -> str:
            return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "")

        filters: list[str] = []
        cursor = 0.0
        for index, (line, weight) in enumerate(zip(lines, weights)):
            span = duration * weight / total
            start = cursor
            end = min(duration, cursor + span)
            cursor = end
            handle = workdir / f"{prefix}-{index:02d}.txt"
            handle.write_text(line, encoding="utf-8")
            filters.append(
                f"drawtext=fontfile='{esc(font)}':textfile='{esc(str(handle))}':"
                f"fontcolor=white:fontsize={size}:"
                f"x=(w-text_w)/2:y=h*0.80:"
                f"box=1:boxcolor=black@0.5:boxborderw={border}:"
                f"enable='between(t,{start:.3f},{end:.3f})'"
            )
        return ",".join(filters)

    def _burn_native_subtitles(
        self, clip: Path, spoken: str, workdir: Path, index: int,
        *, headline: str = "", crf: int = 16,
    ) -> Path:
        """native 片段烧字幕：顶部要点 + 底部逐句台词，一次转码。

        台词字幕按片段真实时长铺开；要点字幕沿用原样。字幕是增强项，
        失败时返回原片段，不让已付费生成的片段作废。
        """
        duration = self._probe_duration(clip)
        expressions: list[str] = []
        if headline:
            top = self._drawtext_filter(headline, 1080, 1920, workdir)
            if top:
                expressions.append(top)
        bottom = self._dialogue_subtitle_filter(
            spoken, duration, workdir, prefix=f"dialogue-{index:02d}"
        )
        if bottom:
            expressions.append(bottom)
        if not expressions:
            return clip
        output = workdir / f"native-sub-{index:02d}.mp4"
        cmd = [
            self._find_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-i", str(clip),
            "-vf", ",".join(expressions),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-c:a", "copy", str(output),
        ]
        try:
            result = self.runner(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (subprocess.SubprocessError, OSError):
            return clip
        if result.returncode != 0 or not output.exists() or output.stat().st_size == 0:
            return clip
        return output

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

    # ---------- 人像解析 ----------

    def _resolve_portrait_bytes(self, project: dict[str, Any]) -> tuple[bytes, str]:
        """取人像：优先项目出镜人像，其次第一段镜头的关键帧。"""
        candidates = [
            project.get("portrait_asset_url"),
            (project.get("brief") or {}).get("portrait_asset_url"),
        ]
        video = (project.get("workflow") or {}).get("video") or {}
        for shot in video.get("shots") or []:
            image = shot.get("image") or {}
            if image.get("status") == "ready" and image.get("asset_url"):
                candidates.append(image.get("asset_url"))
                break
        for url in candidates:
            if not isinstance(url, str) or not url:
                continue
            parsed = urlparse(url)
            if parsed.scheme or parsed.netloc:
                continue
            prefix = f"{self.assets.public_prefix}/"
            if not parsed.path.startswith(prefix):
                continue
            name = parsed.path[len(prefix):]
            if not name or Path(name).name != name:
                continue
            path = (self.assets.directory / name)
            if path.is_file():
                suffix = path.suffix or ".png"
                return path.read_bytes(), suffix
        raise TalkingHeadError(
            "口播视频需要一张出镜人像。请先上传操盘人正脸照，或先生成/导入第一段镜头关键帧。", 422
        )

    # ---------- 配音 ----------

    def synthesize_segments(self, project_id: str, voice_id: str) -> dict[str, Any]:
        """逐段用克隆音色合成配音，返回每段音频的本地地址与实测时长。"""
        project = self._get_project(project_id)
        segments = self._segments(project)
        if not voice_id:
            raise TalkingHeadError("缺少音色标识，请先选择或克隆音色。", 422)
        narration: dict[str, Any] = {"voice_id": voice_id, "shots": {}, "total_seconds": 0.0}
        total = 0.0
        for segment in segments:
            try:
                audio = self.voice_provider.synthesize(text=segment.text, voice_id=voice_id)
            except VoiceCloneError as exc:
                raise TalkingHeadError(f"第 {segment.shot_id} 段配音失败：{exc}", exc.status_code) from exc
            asset_url = self.assets.save(audio, ".wav")
            duration = self._probe_duration(self._local_path(asset_url)) or segment.duration_seconds
            narration["shots"][segment.shot_id] = {
                "asset_url": asset_url,
                "duration_seconds": round(duration, 3),
                "text": segment.text,
            }
            total += duration
        narration["total_seconds"] = round(total, 3)
        project.setdefault("workflow", {})["talking_head_narration"] = narration
        self.store.save(project)
        return narration

    def _local_path(self, asset_url: str) -> Path:
        parsed = urlparse(asset_url)
        prefix = f"{self.assets.public_prefix}/"
        name = parsed.path[len(prefix):]
        return self.assets.directory / name

    # ---------- 出镜片段 ----------

    def _materialize_video(self, url: str, target: Path) -> str | None:
        """把 provider 返回的视频地址落到本地；成功返回 None，失败返回原因短语。

        原因文案刻意写成可直接拼接的形式（``半身底片`` + 原因），
        hybrid 的降级提示和 native 的报错能复用同一段逻辑。
        """
        try:
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"}:
                self._download(url, target)
            else:
                source = self._local_path(url)
                if not source.is_file():
                    return "地址无法映射到本地媒体文件"
                target.write_bytes(source.read_bytes())
        except Exception as exc:  # noqa: BLE001
            return f"下载失败：{exc}"
        if target.stat().st_size < 1024:
            return "文件为空或过小"
        return None

    def _render_segment_clip(
        self, portrait: bytes, portrait_suffix: str, audio_path: Path,
        duration: float, screen_text: str, workdir: Path, index: int,
    ) -> Path:
        """本地兜底渲染：静态人像 + 配音 + 轻微推近 + 屏幕文字，产出可播放 mp4。"""
        ffmpeg = self._find_ffmpeg()
        portrait_path = workdir / f"portrait{portrait_suffix or '.png'}"
        portrait_path.write_bytes(portrait)
        clip = workdir / f"clip-{index:02d}.mp4"
        # zoompan 做极轻推近，避免整片完全静止；帧率固定 25。
        zoom = (
            "scale=1080:-2,zoompan=z='min(zoom+0.0006,1.06)':"
            "d=1:s=1080x1920:fps=25"
        )
        subtitle = self._drawtext_filter(screen_text, 1080, 1920, workdir)
        video_filter = f"{zoom},{subtitle}" if subtitle else zoom
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(portrait_path),
            "-i", str(audio_path),
            "-filter_complex", f"[0:v]{video_filter}[v]",
            "-map", "[v]", "-map", "1:a",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-t", f"{max(duration, 0.5):.2f}",
            str(clip),
        ]
        try:
            self.runner(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            raise TalkingHeadError(f"本地渲染第 {index} 段失败：{exc}", 502) from exc
        if not clip.exists() or clip.stat().st_size == 0:
            raise TalkingHeadError(f"本地渲染第 {index} 段没有产出视频。", 502)
        return clip

    def _render_segment_performance(
        self, portrait: bytes, portrait_suffix: str, duration: float,
        workdir: Path, index: int,
    ) -> tuple[Path | None, str | None]:
        """用视频模型生成半身手势底片；失败只记录原因，转静态唇形降级。"""
        provider = self.performance_provider
        if provider is None or not getattr(provider, "ready", False):
            return None, None
        portrait_url = self.assets.save(portrait, portrait_suffix or ".png")
        seconds = max(5, min(15, int(math.ceil(duration))))
        prompt = (
            "以参考图中的同一位人物为主角，生成一段竖屏 9:16 的半身出镜讲解表演。"
            "腰部以上构图，人物正对镜头，眼神自然交流，头部有轻微点头和表情变化，"
            "双手配合讲解做自然、清晰、不过度的手势，身体有真实微动，镜头稳定。"
            "现代简洁的书房或摄影棚背景，柔和专业布光，真实电影质感。"
            "这是无声表演底片：不要字幕、不要文字、不要旁白，不要出现口型对白，"
            "不要换人、不要换服装、不要切镜。"
        )
        try:
            result = provider.generate_video(project={
                "video_prompt": prompt,
                "reference_images": [portrait_url],
                "brief": {"duration_seconds": seconds},
                "duration_seconds": seconds,
                "aspect_ratio": "9:16",
                "native_audio": False,
                "native_subtitles": False,
            }) or {}
        except Exception as exc:  # noqa: BLE001 - 视频模型失败不应毁掉整条口播
            return None, f"半身底片生成失败：{exc}"
        url = str(result.get("asset_url") or "").strip()
        if not url:
            return None, "半身底片生成完成，但没有返回视频地址"
        target = workdir / f"performance-{index:02d}.mp4"
        note = self._materialize_video(url, target)
        if note:
            return None, f"半身底片{note}"
        return target, None

    @staticmethod
    def _native_slices(segment: Segment) -> list[str]:
        """把一段台词切成视频模型单次能承载的 5–15 秒切片。

        先按句读标点切，再按 4.5 字/秒贪心合并；没有标点的长句按字数硬切，
        避免模型受时长上限限制把台词截断、漏读。字幕仍按原段统一烧录。
        """
        import re

        text = " ".join((segment.text or "").split())
        if not text:
            return []
        parts = [p.strip() for p in re.split(r"(?<=[。！？；!?;，,])", text) if p.strip()]
        if not parts:
            parts = [text]
        limit = int(NATIVE_MAX_SECONDS * NATIVE_CHARS_PER_SECOND)
        chunks: list[str] = []
        for part in parts:
            while len(part) > limit:
                cut = part.rfind("，", 0, limit)
                if cut < limit // 2:
                    cut = limit
                chunks.append(part[:cut].strip())
                part = part[cut:].strip()
            if part:
                chunks.append(part)
        slices: list[str] = []
        current = ""
        for chunk in chunks:
            candidate = current + chunk
            if current and len(candidate) / NATIVE_CHARS_PER_SECOND > NATIVE_MAX_SECONDS:
                slices.append(current)
                current = chunk
            else:
                current = candidate
        if current:
            slices.append(current)
        return slices

    def _render_segment_native(
        self, portrait: bytes, portrait_suffix: str, spoken: str,
        screen_text: str, seconds: int, workdir: Path, index: int,
    ) -> Path:
        """纯文生视频：参考人像 + 台词 → 画面与原生音轨一次成型。

        不做 TTS、不做 Wav2Lip；台词通过 ``dialogue`` 交给模型的原生音轨，
        口型由模型自己渲染，清晰度等于视频模型输出。
        """
        provider = self.performance_provider
        if provider is None or not getattr(provider, "ready", False):
            raise TalkingHeadError(
                "纯文生视频模式需要可用的视频模型凭据，请先配置默认视频模型的 API Key。", 503
            )
        portrait_url = self.assets.save(portrait, portrait_suffix or ".png")
        prompt = (
            "以参考图中的同一位人物为主角，生成一段竖屏 9:16 的半身出镜口播讲解。"
            "人物正对镜头，用自然的中文口语把台词完整讲出来，口型与声音严格同步，"
            "眼神与观众交流，头部有轻微点头，双手配合讲解做自然手势，身体有真实微动，"
            "镜头稳定、不切镜、不推拉。"
            "形象必须全程保持一致：同一张脸、同一发型、同一件衣服、同一个背景与布光，"
            "不要换人、不要换服装、不要换场景、不要出现第二个人。"
            "现代简洁书房或摄影棚背景，柔和专业布光，真实电影质感。"
            "画面里不要出现任何文字、字幕、水印或图标。"
        )
        try:
            result = provider.generate_video(project={
                "video_prompt": prompt,
                "reference_images": [portrait_url],
                "dialogue": spoken,
                "screen_text": screen_text,
                "brief": {"duration_seconds": seconds},
                "duration_seconds": seconds,
                "aspect_ratio": "9:16",
                "native_audio": True,
                "native_subtitles": False,
            }) or {}
        except VideoSubmissionUncertainError as exc:
            # 供应商 5xx 时任务可能已被受理，按项目约定绝不自动重试，
            # 否则会重复扣费；把「先核对任务」的指引原样交给上层。
            raise TalkingHeadError(
                f"第 {index} 个切片提交结果不确定：{exc} "
                "为避免重复扣费，本次不自动重试，请核对供应商任务后再发起。", 502
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 付费任务失败要带出原因
            raise TalkingHeadError(f"第 {index} 个切片生成失败：{exc}", 502) from exc
        url = str(result.get("asset_url") or "").strip()
        if not url:
            raise TalkingHeadError(f"第 {index} 个切片生成完成但没有返回视频地址。", 502)
        target = workdir / f"native-{index:02d}.mp4"
        note = self._materialize_video(url, target)
        if note:
            raise TalkingHeadError(f"第 {index} 个切片{note}", 502)
        return target

    def _render_segment_omnihuman(
        self, portrait: bytes, portrait_suffix: str, audio_path: Path, segment: Segment
    ) -> str | None:
        """走数字人真实出镜；媒体需公网可访问，否则返回 None 让上层降级。"""
        if self.video_provider is None or not getattr(self.video_provider, "ready", False):
            return None
        if self.resolve_media_url is None:
            return None
        portrait_url = self.assets.save(portrait, portrait_suffix or ".png")
        audio_url = self.assets.save(audio_path.read_bytes(), ".wav")
        resolved_portrait = self.resolve_media_url(portrait_url)
        resolved_audio = self.resolve_media_url(audio_url)
        if not resolved_portrait or not resolved_audio:
            return None
        try:
            result = self.video_provider.generate_video(
                project={
                    "portrait_url": resolved_portrait,
                    "audio_url": resolved_audio,
                    "motion_prompt": "自然讲解表情，轻微点头，偶尔用手势强调，镜头缓慢推近",
                }
            )
        except Exception:
            return None
        url = (result or {}).get("asset_url")
        return str(url) if url else None

    # ---------- 拼接 ----------

    def _burn_remote_subtitle(
        self, clip: Path, screen_text: str, workdir: Path, index: int,
        *, crf: int = 20,
    ) -> Path:
        """数字人片段是远端成片，字幕只能二次转码烧入。

        失败时返回原片段：字幕是增强项，不该让已经付费生成的数字人片段作废。
        """
        expression = self._drawtext_filter(screen_text, 1080, 1920, workdir)
        if not expression:
            return clip
        output = workdir / f"remote-sub-{index:02d}.mp4"
        cmd = [
            self._find_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-i", str(clip),
            "-vf", expression,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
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
        ffmpeg = self._find_ffmpeg()
        listing = workdir / "concat.txt"
        listing.write_text(
            "\n".join(f"file '{clip.as_posix()}'" for clip in clips), encoding="utf-8"
        )
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(listing),
            "-c", "copy", str(output),
        ]
        try:
            self.runner(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (subprocess.SubprocessError, OSError) as exc:
            raise TalkingHeadError(f"拼接口播片段失败：{exc}", 502) from exc
        if not output.exists() or output.stat().st_size == 0:
            raise TalkingHeadError("拼接口播片段没有产出成片。", 502)

    # ---------- 主流程 ----------

    def _render_native(
        self, project: dict[str, Any], segments: list[Segment],
        portrait: bytes, portrait_suffix: str,
    ) -> dict[str, Any]:
        """纯文生视频：逐切片生成原生口播片段，只烧字幕并拼接。"""
        provider = self.performance_provider
        if provider is None or not getattr(provider, "ready", False):
            raise TalkingHeadError(
                "纯文生视频模式需要可用的视频模型凭据；如需克隆音色与本地唇形，"
                "请改用 mode=hybrid。", 503
            )
        clips: list[Path] = []
        burned_subtitles = False
        cached_segments = 0
        profile = getattr(provider, "profile", None)
        model_id = str(getattr(profile, "model_id", "") or "")
        with tempfile.TemporaryDirectory(prefix="talking-head-native-") as tmp:
            workdir = Path(tmp)
            index = 0
            for segment in segments:
                for spoken in self._native_slices(segment):
                    index += 1
                    seconds = max(
                        NATIVE_MIN_SECONDS,
                        min(NATIVE_MAX_SECONDS,
                            math.ceil(len(spoken) / NATIVE_CHARS_PER_SECOND)),
                    )
                    key = self._native_cache_key(
                        portrait, spoken, segment.screen_text, seconds, model_id
                    )
                    cached = self._native_cached_clip(key)
                    if cached is not None:
                        clip = workdir / f"native-{index:02d}.mp4"
                        clip.write_bytes(cached.read_bytes())
                        cached_segments += 1
                        burned_subtitles = True
                        clips.append(clip)
                        continue
                    clip = self._render_segment_native(
                        portrait, portrait_suffix, spoken, segment.screen_text,
                        seconds, workdir, index,
                    )
                    # 字幕是文字层，不碰人脸；高码率转码尽量保住原生清晰度。
                    clip = self._burn_native_subtitles(
                        clip, spoken, workdir, index,
                        headline=segment.screen_text, crf=16,
                    )
                    burned_subtitles = True
                    self._remember_native_clip(key, clip)
                    clips.append(clip)
            if not clips:
                raise TalkingHeadError("没有可生成的口播切片。", 422)
            final = workdir / "final.mp4"
            self._concat(clips, final, workdir)
            duration = self._probe_duration(final)
            asset_url = self.assets.save(final.read_bytes(), ".mp4")

        result = {
            "asset_url": asset_url,
            "mode": "native",
            "segment_count": len(segments),
            "native_segments": len(clips),
            "native_cached_segments": cached_segments,
            "lip_sync": True,
            "simulated": False,
            "omnihuman_segments": 0,
            "lipsync_segments": 0,
            "performance_segments": 0,
            "native_subtitles_burned": burned_subtitles,
            "native_notes": [],
            "voice_id": None,
            "narration_seconds": duration,
            "quality_note": (
                "画面、声音、口型均由视频模型一次生成，无后期唇形贴图；"
                "音色为模型原生音色（非克隆音色），多段之间人物形象可能轻微漂移。"
            ),
        }
        project = self._get_project(project["id"])
        video = project.setdefault("workflow", {}).setdefault("video", {})
        video["talking_head_output"] = result
        self.store.save(project)
        return result

    def render(self, project_id: str, voice_id: str | None = None,
               *, mode: str | None = None) -> dict[str, Any]:
        selected = (mode or self.default_mode or "hybrid").strip().lower()
        if selected not in {"native", "hybrid"}:
            raise TalkingHeadError(f"未知的口播出片模式：{selected}", 422)
        project = self._get_project(project_id)
        segments = self._segments(project)
        portrait, portrait_suffix = self._resolve_portrait_bytes(project)
        if selected == "native":
            return self._render_native(project, segments, portrait, portrait_suffix)

        narration = self.synthesize_segments(project_id, voice_id or "")
        project = self._get_project(project_id)

        clips: list[Path] = []
        used_omnihuman = 0
        used_lipsync = 0
        used_performance = 0
        lipsync_notes: list[str] = []
        performance_notes: list[str] = []
        with tempfile.TemporaryDirectory(prefix="talking-head-") as tmp:
            workdir = Path(tmp)
            for index, segment in enumerate(segments, start=1):
                shot_audio = (narration["shots"].get(segment.shot_id) or {})
                asset_url = shot_audio.get("asset_url")
                if not asset_url:
                    raise TalkingHeadError(f"第 {segment.shot_id} 段缺少配音，无法出镜。", 500)
                audio_path = self._local_path(asset_url)
                duration = float(shot_audio.get("duration_seconds") or segment.duration_seconds)

                remote_url = self._render_segment_omnihuman(
                    portrait, portrait_suffix, audio_path, segment
                )
                if remote_url:
                    used_omnihuman += 1
                    local = workdir / f"remote-{index:02d}.mp4"
                    self._download(remote_url, local)
                    clips.append(self._burn_remote_subtitle(
                        local, segment.screen_text, workdir, index
                    ))
                    continue

                # 没有数字人凭据时，优先生成「半身 + 手势」底片，再逐帧对齐唇形。
                # 底片生成或跟踪失败都不重试付费任务，自动退静态唇形。
                lip_clip, note = (None, None)
                if self.lipsync is not None and self.lipsync.available:
                    performance_clip, performance_note = self._render_segment_performance(
                        portrait, portrait_suffix, duration, workdir, index
                    )
                    if performance_note:
                        performance_notes.append(f"第 {segment.shot_id} 段：{performance_note}")
                    if performance_clip is not None:
                        lip_clip, note = self.lipsync.render(
                            portrait, portrait_suffix, audio_path, workdir, index,
                            self._find_ffmpeg(), screen_text=segment.screen_text,
                            font=self._font_path(), video_path=performance_clip,
                        )
                        if lip_clip is not None:
                            used_performance += 1
                        elif note:
                            performance_notes.append(f"第 {segment.shot_id} 段唇形跟踪失败：{note}")
                # 半身底片不可用时，退静图唇形；再失败才退静图推近。
                if lip_clip is None and self.lipsync is not None:
                    lip_clip, note = self.lipsync.render(
                        portrait, portrait_suffix, audio_path, workdir, index, self._find_ffmpeg(),
                        screen_text=segment.screen_text, font=self._font_path(),
                    )
                if lip_clip is not None:
                    used_lipsync += 1
                    clips.append(lip_clip)
                    continue
                if note:
                    lipsync_notes.append(f"第 {segment.shot_id} 段：{note}")
                clips.append(
                    self._render_segment_clip(
                        portrait, portrait_suffix, audio_path, duration,
                        segment.screen_text, workdir, index,
                    )
                )

            final = workdir / "final.mp4"
            self._concat(clips, final, workdir)
            asset_url = self.assets.save(final.read_bytes(), ".mp4")

        result = {
            "asset_url": asset_url,
            "mode": "hybrid",
            "segment_count": len(segments),
            "lip_sync": used_omnihuman + used_lipsync == len(segments),
            "simulated": used_omnihuman + used_lipsync == 0,
            "omnihuman_segments": used_omnihuman,
            "lipsync_segments": used_lipsync,
            "performance_segments": used_performance,
            "performance_notes": performance_notes[:5],
            "lipsync_notes": lipsync_notes[:5],
            "voice_id": voice_id,
            "narration_seconds": narration["total_seconds"],
        }
        project = self._get_project(project_id)
        video = project.setdefault("workflow", {}).setdefault("video", {})
        video["talking_head_output"] = result
        self.store.save(project)
        return result

    def _download(self, url: str, target: Path) -> None:
        import httpx

        try:
            response = httpx.get(url, timeout=120)
        except Exception as exc:  # noqa: BLE001
            raise TalkingHeadError(f"下载数字人成片失败：{exc}", 502) from exc
        if response.status_code >= 400 or not response.content:
            raise TalkingHeadError("下载数字人成片失败。", 502)
        target.write_bytes(response.content)
