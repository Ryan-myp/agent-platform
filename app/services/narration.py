from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.providers.media import AssetStore
from app.services.production import estimate_speech_seconds
from app.store import ProjectStore

DEFAULT_VOICE = "Tingting"
# 只有这些音色在本机实测能念中文；其余（尤其英文音色）会产出近无声 wav
VOICE_PRESETS = (
    ("Tingting", "Tingting · 普通话女声"),
    ("Eddy (中文（中国大陆）)", "Eddy · 普通话（中国大陆）"),
    ("Reed (中文（中国大陆）)", "Reed · 普通话（中国大陆）"),
    ("Sandy (中文（中国大陆）)", "Sandy · 普通话（中国大陆）"),
    ("Meijia", "Meijia · 台湾女声"),
    ("Sinji", "Sinji · 粤语女声"),
)
DEFAULT_RATE = 180
DEFAULT_MARKETING_VOICE = "Meijia"
DEFAULT_MARKETING_RATE = 170
MARKETING_AUDIO_PROFILE = "marketing_clear_v1"
MARKETING_VOICE_FILTER = (
    "highpass=f=85,equalizer=f=2800:t=q:w=1:g=0.9,treble=g=0.7:f=5200,"
    "acompressor=threshold=0.10:ratio=1.35:attack=12:release=120:makeup=1.05"
)
MIN_RATE = 90
MAX_RATE = 300
MAX_PREVIEW_CHARS = 200
MAX_NARRATION_SECONDS = 120.0
# 台词与旁白分段合成时中间的停顿；字幕按实测段时长对齐
SEGMENT_PAUSE = 0.12
# 低于这个长度基本等于没出声；通常说明音色念不了中文
MIN_NARRATION_SECONDS = 0.25
SFX_TAG = re.compile(r"\[[^\]]{0,40}\]")
SPEAKER_PREFIX = re.compile(
    r"^\s*[^：:（）()「」『』\s]{1,12}\s*(?:[（(][^）)]{0,30}[）)])?\s*[：:]\s*"
)
QUOTED = re.compile(r"[「『](.+?)[」』]")
NON_SPEECH_MARKERS = ("无对白", "无台词", "无旁白", "静默", "静音")


class NarrationError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_voice(voice: str | None) -> str:
    """校验音色名：空值回退默认，超长或带控制字符直接拒绝。"""
    candidate = str(voice or "").strip() or DEFAULT_VOICE
    if len(candidate) > 40 or any(ord(char) < 32 for char in candidate):
        raise NarrationError("音色名称不合法。", 422)
    return candidate


def normalize_rate(rate: Any) -> int:
    """语速按每分钟词数传入，超出可用区间直接拒绝而不是静默截断。"""
    if rate in (None, ""):
        return DEFAULT_RATE
    try:
        value = int(rate)
    except (TypeError, ValueError) as error:
        raise NarrationError("语速必须是整数。", 422) from error
    if not MIN_RATE <= value <= MAX_RATE:
        raise NarrationError(
            f"语速需在 {MIN_RATE}–{MAX_RATE} 之间，收到 {value}。", 422
        )
    return value


def installed_chinese_voices(say_path: str | None = None,
                             runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                             ) -> list[str]:
    """列出本机装好的中文音色，避免用户选到念不了中文的英文音色。"""
    say = say_path or shutil.which("say")
    if not say:
        return []
    try:
        result = runner([say, "-v", "?"], capture_output=True, text=True,
                        timeout=10, stdin=subprocess.DEVNULL, check=False)
    except (subprocess.SubprocessError, OSError):
        return []
    names: list[str] = []
    for line in (result.stdout or "").splitlines():
        if "zh_" not in line:
            continue
        name = line.split("zh_", 1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names


def speakable_text(voiceover: str) -> str:
    """从镜头旁白里抽出真正要念的句子。

    音效标记（``[SFX] …``）、舞台说明和“无对白”这类内容不朗读；
    对白只保留引号内的台词，说话人与语气提示会被剔除。
    """
    text = str(voiceover or "")
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        quoted = [item.strip() for item in QUOTED.findall(line) if item.strip()]
        if quoted:
            lines.extend(quoted)
            continue
        # 带音效标记的行、或“无对白”这类说明，都不是台词
        if SFX_TAG.search(line) or any(marker in line for marker in NON_SPEECH_MARKERS):
            continue
        cleaned = SPEAKER_PREFIX.sub("", SFX_TAG.sub(" ", line)).strip()
        if cleaned:
            lines.append(cleaned)
    return " ".join(lines).strip()


class NarrationService:
    """用本机语音合成镜头旁白，不调用任何在线语音服务。"""

    MAX_SHOTS = 24

    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        *,
        voice: str = DEFAULT_VOICE,
        rate: int = DEFAULT_RATE,
        say_path: str | None = None,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        synthesizer: Callable[[str, str, Path], None] | None = None,
        timeout_seconds: int = 120,
    ):
        self.store = store
        self.assets = assets
        self.voice = normalize_voice(voice)
        self.rate = normalize_rate(rate)
        self.say_path = say_path
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.synthesizer = synthesizer
        self.timeout_seconds = timeout_seconds

    def _get_project(self, project_id: str) -> dict[str, Any]:
        project = self.store.get(project_id)
        if not project:
            raise NarrationError("找不到这个创作项目。", 404)
        return project

    @staticmethod
    def _shots(project: dict[str, Any]) -> list[dict[str, Any]]:
        if project.get("mode") != "workflow":
            raise NarrationError("只有创作流程项目可以生成旁白。", 409)
        video = (project.get("workflow") or {}).get("video") or {}
        shots = video.get("shots") or []
        if not shots:
            raise NarrationError("项目还没有逐镜镜头任务。", 409)
        if len(shots) > NarrationService.MAX_SHOTS:
            raise NarrationError(f"一次最多生成 {NarrationService.MAX_SHOTS} 个镜头的旁白。", 413)
        return shots

    @staticmethod
    def _order(project: dict[str, Any], shots: list[dict[str, Any]]) -> list[str]:
        shot_ids = [str(shot.get("shot_id") or "") for shot in shots]
        video = (project.get("workflow") or {}).get("video") or {}
        for candidate in (video.get("render_order"), (video.get("edit_plan") or {}).get("sequence")):
            if (
                isinstance(candidate, list)
                and len(candidate) == len(shot_ids)
                and set(candidate) == set(shot_ids)
            ):
                return [str(item) for item in candidate]
        return shot_ids

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        found = shutil.which("ffmpeg")
        if found:
            return found
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if candidate and Path(candidate).is_file():
                return candidate
        except (ImportError, RuntimeError, OSError):
            pass
        raise NarrationError("本机未找到 FFmpeg，无法读取旁白时长。", 503)

    def _probe_duration(self, path: Path) -> float:
        ffmpeg = self._find_ffmpeg()
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=120,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as error:
            raise NarrationError(f"读取旁白音频失败：{error}", 502) from error
        diagnostic = result.stderr or ""
        match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", diagnostic)
        if not match:
            raise NarrationError("无法读取合成旁白的时长；原始片段未被修改。", 502)
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        if duration < MIN_NARRATION_SECONDS:
            raise NarrationError(
                f"合成旁白只有 {duration:.2f} 秒，几乎无声；音色 {self.voice} 可能不支持中文，请更换音色后重试。",
                502,
            )
        if duration > MAX_NARRATION_SECONDS:
            raise NarrationError(
                f"单镜旁白超过 {int(MAX_NARRATION_SECONDS)} 秒，请拆分台词后再生成。", 422
            )
        return duration

    def voice_available(self, voice: str) -> bool:
        """真实合成前先确认音色存在且是中文音色，避免产出近无声 wav。"""
        return voice in installed_chinese_voices(self.say_path, self.runner)

    def _synthesize(self, text: str, target: Path, voice: str, rate: int) -> None:
        if self.synthesizer is not None:
            self.synthesizer(text, voice, target)
            if not target.is_file():
                raise NarrationError("本机语音合成没有产生音频文件。", 502)
            return
        say = self.say_path or shutil.which("say")
        if not say:
            raise NarrationError(
                "本机未找到 macOS say 命令，无法生成旁白；请改用带语音能力的设备或配置音频模型。",
                503,
            )
        if not self.voice_available(voice):
            available = installed_chinese_voices(self.say_path, self.runner)
            hint = "、".join(available) if available else "未检测到中文音色"
            raise NarrationError(
                f"音色 {voice} 不支持中文朗读（会生成近乎无声的音频）。可选：{hint}", 422
            )
        try:
            result = self.runner(
                [say, "-v", voice, "-r", str(rate), "--data-format=LEI16@48000", "-o", str(target), text],
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as error:
            raise NarrationError(f"本机语音合成失败：{error}", 502) from error
        if result.returncode != 0 or not target.is_file():
            detail = ((result.stderr or "").strip() or f"退出码 {result.returncode}")[-300:]
            raise NarrationError(f"本机语音合成失败：{detail}", 502)

    def _concat_parts(self, parts: list[Path], target: Path, *, pause: float) -> None:
        """把分段旁白接成一条音频，段间插入固定停顿。"""
        ffmpeg = self._find_ffmpeg()
        command = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
        for part in parts:
            command.extend(("-i", str(part)))
        command.extend(("-f", "lavfi", "-t", f"{pause:.2f}", "-i", "anullsrc=r=48000:cl=stereo"))
        silence_index = len(parts)
        sequence = "".join(
            f"[{index}:a]" + (f"[{silence_index}:a]" if index < len(parts) - 1 else "")
            for index in range(len(parts))
        )
        command.extend((
            "-filter_complex", f"{sequence}concat=n={len(parts) * 2 - 1}:v=0:a=1[out]",
            "-map", "[out]", "-ar", "48000", "-ac", "2", str(target),
        ))
        try:
            result = self.runner(
                command, capture_output=True, text=True, timeout=120,
                stdin=subprocess.DEVNULL, check=False,
            )
        except (subprocess.SubprocessError, OSError) as error:
            raise NarrationError(f"拼接旁白音频失败：{error}", 502) from error
        if result.returncode != 0 or not target.is_file():
            raise NarrationError("拼接旁白音频失败；请检查 FFmpeg 是否可用。", 502)

    def generate(self, project_id: str, voice: str | None = None,
                 rate: int | None = None,
                 voice_map: dict[str, str] | None = None) -> dict[str, Any]:
        project = self._get_project(project_id)
        shots = self._shots(project)
        order = self._order(project, shots)
        by_id = {str(shot.get("shot_id")): shot for shot in shots}
        is_marketing = project.get("track") == "marketing"
        resolved_voice = normalize_voice(voice) if voice else (
            DEFAULT_MARKETING_VOICE if is_marketing else self.voice
        )
        resolved_rate = normalize_rate(rate) if rate is not None else (
            DEFAULT_MARKETING_RATE if is_marketing else self.rate
        )
        audio_profile = MARKETING_AUDIO_PROFILE if is_marketing else "neutral_v1"
        # 说话人 → 音色：没有映射时全部用默认音色，行为与旧版完全一致
        resolved_map: dict[str, str] = {}
        for speaker, mapped in (voice_map or {}).items():
            key = str(speaker or "").strip()
            if not key:
                continue
            candidate = normalize_voice(str(mapped or "").strip() or resolved_voice)
            if candidate != resolved_voice and not self.voice_available(candidate):
                available = "、".join(installed_chinese_voices(self.say_path, self.runner)) or "未检测到中文音色"
                raise NarrationError(
                    f"说话人「{key}」映射的音色 {candidate} 不支持中文朗读。可选：{available}", 422
                )
            resolved_map[key] = candidate
        narration: dict[str, Any] = {
            "status": "ready",
            "provider": "macos_say",
            "voice": resolved_voice,
            "rate": resolved_rate,
            "audio_profile": audio_profile,
            "voice_map": resolved_map,
            "generated_at": _utc_now(),
            "shots": {},
            "skipped": [],
            "overflow": [],
        }
        generated = 0
        for shot_id in order:
            shot = by_id.get(shot_id) or {}
            speaker = str(shot.get("speaker") or "").strip()
            shot_voice = resolved_map.get(speaker, resolved_voice)
            dialogue = speakable_text(shot.get("dialogue") or "")
            narration_text = speakable_text(shot.get("voiceover") or "")
            # 台词优先朗读；同一镜既有台词又有旁白时先念台词再念旁白，两者都不丢
            pieces: list[tuple[str, str]] = []
            if dialogue:
                pieces.append(("dialogue", dialogue))
            if narration_text:
                pieces.append(("voiceover", narration_text))
            text = " ".join(part for _, part in pieces)
            if not text:
                narration["skipped"].append(
                    {"shot_id": shot_id, "reason": "镜头没有可朗读的台词或旁白文本。"}
                )
                continue
            shot_rate = resolved_rate
            estimated = round(estimate_speech_seconds(text, shot_rate), 2)
            try:
                shot_budget = float(shot.get("duration_seconds") or 0)
            except (TypeError, ValueError):
                shot_budget = 0.0
            # 台词略长时先提语速，让声音装进镜头，而不是让画面硬撑（仍然绝不截断）
            if shot_budget > 0 and estimated > max(0.5, shot_budget - 0.15):
                budget = max(0.5, shot_budget - 0.15)
                shot_rate = min(MAX_RATE, max(shot_rate, int(math.ceil(shot_rate * estimated / budget))))
            with tempfile.TemporaryDirectory(prefix="agent-platform-narration-") as temporary:
                target = Path(temporary) / "narration.wav"
                segments: list[dict[str, Any]] = []
                if len(pieces) == 1:
                    kind, part = pieces[0]
                    self._synthesize(part, target, shot_voice, shot_rate)
                    if target.stat().st_size < 128:
                        raise NarrationError(f"镜头 {shot_id} 的旁白音频过短，可能合成失败。", 502)
                    part_seconds = round(self._probe_duration(target), 2)
                    segments.append({
                        "kind": kind, "text": part,
                        "start_seconds": 0.0, "duration_seconds": part_seconds,
                    })
                    duration = part_seconds
                else:
                    # 分段合成才能拿到每段真实时长，字幕就不必按字数估比例
                    rendered: list[tuple[str, str, Path, float]] = []
                    for position, (kind, part) in enumerate(pieces):
                        part_path = Path(temporary) / f"part-{position}.wav"
                        self._synthesize(part, part_path, shot_voice, shot_rate)
                        if part_path.stat().st_size < 128:
                            raise NarrationError(f"镜头 {shot_id} 的旁白音频过短，可能合成失败。", 502)
                        rendered.append((kind, part, part_path, round(self._probe_duration(part_path), 2)))
                    self._concat_parts([item[2] for item in rendered], target, pause=SEGMENT_PAUSE)
                    duration = round(self._probe_duration(target), 2)
                    offset = 0.0
                    for kind, part, _path, part_seconds in rendered:
                        segments.append({
                            "kind": kind, "text": part,
                            "start_seconds": round(offset, 2), "duration_seconds": part_seconds,
                        })
                        offset += part_seconds + SEGMENT_PAUSE
                payload = target.read_bytes()
            entry: dict[str, Any] = {
                "asset_url": self.assets.save(payload, ".wav"),
                "text": text,
                "voice": shot_voice,
                "rate": shot_rate,
                "audio_profile": audio_profile,
                "source": "macos_say",
                "duration_seconds": duration,
                "estimated_seconds": estimated,
                "segments": segments,
            }
            if shot_rate != resolved_rate:
                # 提速是自动兜底，记录原值方便解释与回退
                entry["rate_adapted"] = {"from": resolved_rate, "to": shot_rate}
            if speaker:
                entry["speaker"] = speaker
                entry["voice_mapped"] = shot_voice != resolved_voice
            if dialogue:
                entry["dialogue"] = dialogue
            if dialogue and narration_text:
                entry["mixed"] = True
            shot_seconds = shot.get("duration_seconds")
            try:
                planned = float(shot_seconds)
            except (TypeError, ValueError):
                planned = 0.0
            if planned > 0:
                entry["shot_seconds"] = round(planned, 2)
                if duration > planned + 0.05:
                    required = round(math.ceil(duration * 10) / 10, 2)
                    entry["required_shot_seconds"] = required
                    narration["overflow"].append({
                        "shot_id": shot_id,
                        "narration": duration,
                        "shot": round(planned, 2),
                        "required_shot_seconds": required,
                        "handled_by": "video_hold",
                    })
            narration["shots"][shot_id] = entry
            generated += 1
        if not generated:
            raise NarrationError(
                "所有镜头都没有可朗读的旁白文本；请先在镜头任务里填写旁白台词。", 422
            )
        narration["shot_count"] = generated
        project.setdefault("workflow", {})["narration"] = narration
        project["updated_at"] = _utc_now()
        return self.store.save(project)

    def preview(self, text: str, voice: str | None = None,
                rate: int | None = None) -> dict[str, Any]:
        """试听：只合成一小段音频放进媒体库，不写项目、不动已有旁白。"""
        spoken = speakable_text(text)
        if not spoken:
            raise NarrationError("试听文本里没有可朗读的内容。", 422)
        if len(spoken) > MAX_PREVIEW_CHARS:
            raise NarrationError(f"试听文本最多 {MAX_PREVIEW_CHARS} 个字符，请缩短后重试。", 422)
        resolved_voice = normalize_voice(voice) if voice else self.voice
        resolved_rate = normalize_rate(rate) if rate is not None else self.rate
        with tempfile.TemporaryDirectory(prefix="agent-platform-preview-") as temporary:
            target = Path(temporary) / "preview.wav"
            self._synthesize(spoken, target, resolved_voice, resolved_rate)
            if target.stat().st_size < 128:
                raise NarrationError("试听音频过短，可能合成失败。", 502)
            duration = round(self._probe_duration(target), 2)
            payload = target.read_bytes()
        return {
            "asset_url": self.assets.save(payload, ".wav"),
            "text": spoken,
            "voice": resolved_voice,
            "rate": resolved_rate,
            "duration_seconds": duration,
            "size_bytes": len(payload),
            "provider": "macos_say",
        }
