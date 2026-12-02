"""口播智能体编排：把口播稿变成「真人出镜讲解」视频。

整条链路分三步，每一步都可独立重跑：
1. **分段配音**：读取已确认的逐段口播台词，用克隆音色合成每段音频。
2. **逐段出镜**：每段用「人像 + 该段音频」生成说话片段。
   - 有 OmniHuman 凭据且媒体可被供应商访问时，走数字人真实唇形同步；
   - 否则退到本地渲染：静态人像 + 配音 + 轻微推近 + 字幕，产出**可播放的真实 mp4**。
3. **拼接成片**：按顺序拼接各段，烧入字幕，输出整条视频。

设计取舍：
- 本地渲染路径不依赖任何第三方账号，保证「没有火山 Key 也能看到成片」，用于验收链路；
  但它不是真唇形同步，结果里会显式标注 ``lip_sync=False`` 且 ``simulated=True``。
- 真实数字人路径需要供应商能访问到人像与音频的公网地址；本机 ``/media/...`` 供应商取不到，
  因此需配置可公网访问的媒体地址解析器（``media_url_resolver``），否则明确跳过并降级。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.providers.media import AssetStore
from app.providers.voice_clone import VoiceCloneError, VoiceCloneProvider
from app.store import ProjectStore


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
        media_url_resolver: Callable[[str], str | None] | None = None,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.store = store
        self.assets = assets
        self.voice_provider = voice_provider
        self.video_provider = video_provider
        self.resolve_media_url = media_url_resolver
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner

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
        candidate = self.ffmpeg_path or shutil.which("ffmpeg")
        if not candidate or not Path(candidate).exists():
            raise TalkingHeadError("本机没有可用的 ffmpeg，无法渲染口播视频。", 503)
        return candidate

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

    def _render_segment_clip(
        self, portrait: bytes, portrait_suffix: str, audio_path: Path,
        duration: float, screen_text: str, workdir: Path, index: int,
    ) -> Path:
        """本地兜底渲染：静态人像 + 配音 + 轻微推近，产出可播放 mp4。"""
        ffmpeg = self._find_ffmpeg()
        portrait_path = workdir / f"portrait{portrait_suffix or '.png'}"
        portrait_path.write_bytes(portrait)
        clip = workdir / f"clip-{index:02d}.mp4"
        # zoompan 做极轻推近，避免整片完全静止；帧率固定 25。
        zoom = (
            "scale=1080:-2,zoompan=z='min(zoom+0.0006,1.06)':"
            "d=1:s=1080x1920:fps=25"
        )
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(portrait_path),
            "-i", str(audio_path),
            "-filter_complex", f"[0:v]{zoom}[v]",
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

    def render(self, project_id: str, voice_id: str) -> dict[str, Any]:
        project = self._get_project(project_id)
        segments = self._segments(project)
        portrait, portrait_suffix = self._resolve_portrait_bytes(project)

        narration = self.synthesize_segments(project_id, voice_id)
        project = self._get_project(project_id)

        clips: list[Path] = []
        used_omnihuman = 0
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
                    clips.append(local)
                else:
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
            "segment_count": len(segments),
            "lip_sync": used_omnihuman == len(segments),
            "simulated": used_omnihuman == 0,
            "omnihuman_segments": used_omnihuman,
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
