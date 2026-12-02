from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.services import screen_text as screen_text_rules

from typing import Any, Callable
from urllib.parse import urlparse
from uuid import uuid4

from app.providers.media import AssetStore
from app.services.narration import MARKETING_AUDIO_PROFILE, MARKETING_VOICE_FILTER
from app.services.production import ScenePlanError, estimate_speech_seconds, normalize_scene_plan
from app.store import ProjectStore

# 平台统一响度：流媒体常用 -16 LUFS、真峰 -1.5 dBTP。
# 单遍 loudnorm 是确定性的，同一批素材重跑结果一致。
LOUDNORM_CHAIN = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000"
LOUDNORM_TARGET_LUFS = -16.0
LOUDNORM_TRUE_PEAK_DB = -1.5
# 镜头级音效：铺在镜头起点、与人声共存，不参与闪避
SHOT_SFX_VOLUME = 0.45
# 字幕字号与边距按成片高度缩放，长句在标点处自动断行
SUBTITLE_FONT_RATIO = 0.052
SUBTITLE_MARGIN_RATIO = 0.06
SUBTITLE_BREAKS = "，。！？；：、…—,.!?;:"
SUBTITLE_CLOSING_PUNCTUATION = "，。！？；：、…,.!?;:)]}）】》」』〉’”"
MAX_ASSEMBLY_BYTES = 512 * 1024 * 1024
MAX_CLIPS = 24
MAX_TOTAL_SECONDS = 1800
TRANSITIONS = frozenset({"cut", "dissolve", "fadeblack"})
DEFAULT_TRANSITION_SECONDS = 0.4
MIN_TRANSITION_SECONDS = 0.12

OUTPUT_ASPECT_RATIOS = frozenset({"9:16", "16:9", "1:1", "4:3", "3:4", "2:3", "3:2", "21:9"})
OUTPUT_PRESETS = {
    "compact": {"max_edge": 1280, "crf": "25", "audio_bitrate": "128k"},
    "standard": {"max_edge": 1920, "crf": "20", "audio_bitrate": "160k"},
    "quality": {"max_edge": 2560, "crf": "18", "audio_bitrate": "192k"},
}


class VideoAssemblyError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class VideoAssemblyService:
    def __init__(
        self,
        store: ProjectStore,
        assets: AssetStore,
        *,
        ffmpeg_path: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout_seconds: int = 900,
        bgm_lookup: Callable[[str], Path | None] | None = None,
        sfx_lookup: Callable[[str], Path | None] | None = None,
        sfx_catalog: Callable[[], list[dict[str, Any]]] | None = None,
    ):
        self.store = store
        self.assets = assets
        self.bgm_lookup = bgm_lookup
        self.sfx_lookup = sfx_lookup
        self.sfx_catalog = sfx_catalog
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner
        self.timeout_seconds = timeout_seconds
        self._filter_cache: dict[str, bool] = {}

    def _supports_filter(self, ffmpeg: str, name: str) -> bool:
        """探测 FFmpeg 是否编进了某个滤镜；探测不出来时按支持处理，避免误伤。"""
        if ffmpeg in self._filter_cache:
            return self._filter_cache[ffmpeg]
        supported = True
        try:
            # 先用 -h filter=<name>：输出小、不依赖 -filters 排版，精简/打包构建也能判断
            probe = self.runner(
                [ffmpeg, "-hide_banner", "-h", f"filter={name}"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            detail = f"{getattr(probe, 'stdout', '') or ''}{getattr(probe, 'stderr', '') or ''}"
            lowered = detail.lower()
            if getattr(probe, "returncode", 0) == 0 and detail.strip():
                if "unknown filter" in lowered or "no such filter" in lowered:
                    self._filter_cache[ffmpeg] = False
                    return False
                if name.lower() in lowered:
                    self._filter_cache[ffmpeg] = True
                    return True
        except Exception:
            pass
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-filters"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            listing = f"{getattr(result, 'stdout', '') or ''}{getattr(result, 'stderr', '') or ''}"
            # 只有真正的滤镜清单才作数；假 runner / 其他输出一律视为探测不出来
            if getattr(result, "returncode", 0) == 0 and "Filters:" in listing:
                supported = f" {name} " in listing
        except Exception:
            # 假 runner / 受限环境探测不出来：不阻断
            supported = True
        self._filter_cache[ffmpeg] = supported
        return supported

    def _subtitle_capable_ffmpeg(self, current: str) -> str | None:
        """本机 ffmpeg 没编 libass 时，退到 imageio-ffmpeg 自带的构建（含 subtitles 滤镜）。"""
        try:
            import imageio_ffmpeg

            candidate = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return None
        if not candidate or candidate == current or not Path(candidate).is_file():
            return None
        return candidate if self._supports_filter(candidate, "subtitles") else None

    def _find_ffmpeg(self) -> str:
        if self.ffmpeg_path:
            candidate = Path(self.ffmpeg_path)
            if candidate.is_file():
                return str(candidate)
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
        raise VideoAssemblyError(
            "本机未找到 FFmpeg。请安装 FFmpeg 后重试；本地合成不会调用外部媒体供应商。", 503
        )

    def _get_project(self, project_id: str) -> dict[str, Any]:
        project = self.store.get(project_id)
        if not project:
            raise VideoAssemblyError("找不到这个创作项目。", 404)
        return project

    @staticmethod
    def _shots(project: dict[str, Any]) -> list[dict[str, Any]]:
        if project.get("mode") != "workflow":
            raise VideoAssemblyError("只有创作流程项目可以合成视频。", 409)
        scenes = (project.get("workflow") or {}).get("scenes") or {}
        if scenes.get("status") != "approved":
            raise VideoAssemblyError("请先确认镜头任务，再进行本地合成。", 409)
        shots = ((project.get("workflow") or {}).get("video") or {}).get("shots") or []
        if not shots:
            raise VideoAssemblyError("项目没有逐镜视频任务。", 409)
        if len(shots) > MAX_CLIPS:
            raise VideoAssemblyError(f"一次最多合成 {MAX_CLIPS} 个镜头片段。", 413)
        return shots

    @staticmethod
    def _order(project: dict[str, Any], shots: list[dict[str, Any]]) -> list[str]:
        shot_ids = [str(shot.get("shot_id") or "") for shot in shots]
        video = (project.get("workflow") or {}).get("video") or {}
        candidates = [video.get("render_order"), (video.get("edit_plan") or {}).get("sequence")]
        for candidate in candidates:
            if (
                isinstance(candidate, list)
                and len(candidate) == len(shot_ids)
                and len(set(candidate)) == len(shot_ids)
                and set(candidate) == set(shot_ids)
            ):
                return list(candidate)
        return shot_ids

    def _product_demo_clip(self, project: dict[str, Any]) -> dict[str, Any] | None:
        product_demo = (project.get("workflow") or {}).get("product_demo") or {}
        rendered = product_demo.get("rendered_timeline") if isinstance(product_demo, dict) else None
        if not isinstance(rendered, dict) or not rendered.get("asset_url"):
            return None
        path = self._local_media_path(rendered["asset_url"])
        probe = self._probe(self._find_ffmpeg(), path)
        if probe["duration"] <= 0:
            raise VideoAssemblyError("真实产品证据片段时长为 0，请重新生成。", 422)
        steps = [item for item in (rendered.get("steps") or []) if isinstance(item, dict)]
        return {
            "shot": {
                "shot_id": "DEMO",
                "asset_kind": "product_ui",
                "video": {"status": "ready", "asset_url": rendered["asset_url"]},
                "video_prompt": "真实产品操作证据",
                "duration_seconds": probe["duration"],
            },
            "probe": probe,
            "steps": steps,
        }

    @staticmethod
    def _product_demo_placement(project: dict[str, Any], order: list[str]) -> int:
        """Return the evidence/DEMO insertion index without mutating the cut."""
        video = (project.get("workflow") or {}).get("video") or {}
        edit_plan = video.get("edit_plan") or {}
        placement = str(edit_plan.get("product_demo_placement") or "auto")
        if placement == "start":
            return 0
        match = re.fullmatch(r"(before|after):([A-Za-z0-9_-]{1,40})", placement)
        if match and match.group(2) in order:
            index = order.index(match.group(2))
            return index if match.group(1) == "before" else index + 1
        # Auto: preserve the opening hook, then put the concrete proof after
        # the first problem/promise beat. Never default to a UI-only cold open.
        if len(order) <= 1:
            return 1
        return min(2, len(order))

    @staticmethod
    def _signature(project: dict[str, Any]) -> str:
        shots = VideoAssemblyService._shots(project)
        order = VideoAssemblyService._order(project, shots)
        by_id = {str(shot.get("shot_id")): shot for shot in shots}
        source = []
        for shot_id in order:
            shot = by_id.get(shot_id) or {}
            video = shot.get("video") or {}
            source.append({
                "shot_id": shot_id,
                "asset_url": video.get("asset_url"),
                "asset_status": video.get("status"),
                "asset_stale_reason": video.get("stale_reason"),
                "shot_stale": bool(shot.get("stale")),
                "asset_ids": sorted(str(item) for item in shot.get("asset_ids", [])),
                "video_prompt": shot.get("video_prompt"),
                "duration_seconds": shot.get("duration_seconds"),
                "aspect_ratio": shot.get("aspect_ratio"),
                "voiceover": shot.get("voiceover"),
                "screen_text": shot.get("screen_text"),
            })
        brief = project.get("brief") or {}
        source.append({"output_settings": {
            key: brief.get(key)
            for key in (
                "output_aspect_ratio", "output_frame_mode", "output_preset", "output_transition",
                "burn_subtitles",
                "bgm_id", "bgm_volume", "bgm_ducking",
                "sfx_id", "sfx_volume",
            )
        }})
        scenes = (project.get("workflow") or {}).get("scenes") or {}
        source.append({"approved_scene_content": scenes.get("content") if scenes.get("status") == "approved" else None})
        narration = (project.get("workflow") or {}).get("narration") or {}
        source.append({"narration": {
            "provider": narration.get("provider"),
            "voice": narration.get("voice"),
            "rate": narration.get("rate"),
            "audio_profile": narration.get("audio_profile"),
            "voice_map": narration.get("voice_map"),
            "shots": {
                str(key): (value or {}).get("asset_url")
                for key, value in (narration.get("shots") or {}).items()
                if isinstance(value, dict)
            },
        }})
        product_demo = (project.get("workflow") or {}).get("product_demo") or {}
        rendered = product_demo.get("rendered_timeline") if isinstance(product_demo, dict) else None
        if isinstance(rendered, dict):
            source.append({
                "product_demo_evidence": {
                    "asset_url": rendered.get("asset_url"),
                    "timeline_duration_seconds": rendered.get("timeline_duration_seconds"),
                    "steps": [
                        {
                            "label": item.get("label"),
                            "start": item.get("timeline_start"),
                            "end": item.get("timeline_end"),
                        }
                        for item in (rendered.get("steps") or [])
                        if isinstance(item, dict)
                    ],
                }
            })
        import json

        return hashlib.sha256(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()

    def decorate(self, project: dict[str, Any]) -> dict[str, Any]:
        video = ((project.get("workflow") or {}).get("video") or {})
        final_video = video.get("final_video")
        if isinstance(final_video, dict) and final_video.get("status") == "ready":
            try:
                if final_video.get("source_signature") != self._signature(project):
                    final_video["status"] = "stale"
                    final_video["stale_reason"] = "镜头片段或剪辑顺序已更改，请重新合成。"
            except VideoAssemblyError:
                final_video["status"] = "stale"
                final_video["stale_reason"] = "当前镜头素材不完整，请重新合成。"
        return project

    def set_order(self, project_id: str, shot_ids: list[str]) -> dict[str, Any]:
        project = self._get_project(project_id)
        shots = self._shots(project)
        current_ids = [str(shot.get("shot_id") or "") for shot in shots]
        if (
            len(shot_ids) != len(current_ids)
            or len(set(shot_ids)) != len(shot_ids)
            or set(shot_ids) != set(current_ids)
        ):
            raise VideoAssemblyError("剪辑顺序必须恰好包含每个镜头编号一次。", 422)
        video = project["workflow"].setdefault("video", {})
        video["render_order"] = list(shot_ids)
        project["updated_at"] = _utc_now()
        self.store.save(project)
        return self.decorate(project)

    def update_settings(
        self,
        project_id: str,
        *,
        output_aspect_ratio: str,
        output_frame_mode: str,
        output_preset: str,
        output_transition: str = "cut",
        bgm_id: str | None = None,
        bgm_volume: float = 0.25,
        bgm_ducking: bool = True,
        sfx_id: str | None = None,
        sfx_volume: float = 0.35,
        burn_subtitles: bool = True,
        audio_mode: str | None = None,
        product_demo_placement: str = "auto",
    ) -> dict[str, Any]:
        project = self._get_project(project_id)
        if output_aspect_ratio not in OUTPUT_ASPECT_RATIOS:
            raise VideoAssemblyError("不支持此输出画幅。", 422)
        if output_frame_mode not in {"pad", "crop"}:
            raise VideoAssemblyError("输出填充方式无效。", 422)
        if output_preset not in OUTPUT_PRESETS:
            raise VideoAssemblyError("不支持此合成预设。", 422)
        if output_transition not in TRANSITIONS:
            raise VideoAssemblyError(
                "不支持的转场：" + str(output_transition) + "。可用：" + "、".join(sorted(TRANSITIONS)), 422
            )
        if audio_mode is not None and audio_mode not in {"voiceover_music", "music_only", "silent"}:
            raise VideoAssemblyError("声音方案无效。", 422)
        if not re.fullmatch(
            r"(?:auto|start|(?:before|after):[A-Za-z0-9_-]{1,40})",
            product_demo_placement,
        ):
            raise VideoAssemblyError("产品证据位置无效。", 422)
        anchor = re.fullmatch(r"(?:before|after):([A-Za-z0-9_-]{1,40})", product_demo_placement)
        if anchor:
            shot_ids = {
                str(shot.get("shot_id") or "")
                for shot in (
                    ((project.get("workflow") or {}).get("video") or {}).get("shots") or []
                )
                if isinstance(shot, dict)
            }
            if anchor.group(1) not in shot_ids:
                raise VideoAssemblyError("产品证据位置引用了不存在的镜头。", 422)
        try:
            resolved_volume = float(bgm_volume)
        except (TypeError, ValueError) as error:
            raise VideoAssemblyError("背景音乐音量必须是 0–1 之间的小数。", 422) from error
        if not 0.0 <= resolved_volume <= 1.0:
            raise VideoAssemblyError("背景音乐音量必须在 0–1 之间。", 422)
        resolved_bgm = str(bgm_id or "").strip()
        if resolved_bgm:
            if resolved_volume <= 0:
                raise VideoAssemblyError("背景音乐音量为 0 等于没有声音；请调高音量或取消选择。", 422)
            if self.bgm_lookup is not None and self.bgm_lookup(resolved_bgm) is None:
                raise VideoAssemblyError("选中的背景音乐已不存在，请重新选择。", 409)
        try:
            resolved_sfx_volume = float(sfx_volume)
        except (TypeError, ValueError) as error:
            raise VideoAssemblyError("环境声音量必须是 0–1 之间的小数。", 422) from error
        if not 0.0 <= resolved_sfx_volume <= 1.0:
            raise VideoAssemblyError("环境声音量必须在 0–1 之间。", 422)
        resolved_sfx = str(sfx_id or "").strip()
        if resolved_sfx:
            if resolved_sfx_volume <= 0:
                raise VideoAssemblyError("环境声音量为 0 等于没有声音；请调高音量或取消选择。", 422)
            if self.sfx_lookup is not None and self.sfx_lookup(resolved_sfx) is None:
                raise VideoAssemblyError("选中的环境声已不存在，请重新选择。", 409)
        brief = project.setdefault("brief", {})
        values = {
            "output_aspect_ratio": output_aspect_ratio,
            "output_frame_mode": output_frame_mode,
            "output_preset": output_preset,
            "output_transition": output_transition,
            "bgm_id": resolved_bgm or None,
            "bgm_volume": round(resolved_volume, 3),
            "bgm_ducking": bool(bgm_ducking),
            "sfx_id": resolved_sfx or None,
            "sfx_volume": round(resolved_sfx_volume, 3),
            "burn_subtitles": bool(burn_subtitles),
        }
        edit_plan = project.setdefault("workflow", {}).setdefault("video", {}).setdefault("edit_plan", {})
        placement_changed = edit_plan.get("product_demo_placement") != product_demo_placement
        edit_plan["product_demo_placement"] = product_demo_placement
        if audio_mode is not None:
            values["audio_mode"] = audio_mode
        if placement_changed or any(brief.get(key) != value for key, value in values.items()):
            brief.update(values)
            project["updated_at"] = _utc_now()
            project = self.store.save(project)
        return self.decorate(project)

    @staticmethod
    def _screen_display_text(raw: str) -> tuple[str, str]:
        """把屏幕文字清洗成真正显示在画面上的字面文本（规则见 screen_text 模块）。"""
        return screen_text_rules.display_text(raw)

    @staticmethod
    def _text_core(text: str) -> str:
        """去掉标点、空白与表情后的纯文本，用来判断两条字幕是不是同一句话。"""
        return screen_text_rules.text_core(text)

    @classmethod
    def _subtitle_cues(
        cls, project: dict[str, Any], durations: dict[str, float] | None = None
    ) -> list[dict[str, Any]]:
        """只要字幕条目的兼容入口。"""
        return cls._subtitle_cues_with_notes(project, durations)[0]

    @classmethod
    def _subtitle_cues_with_notes(
        cls, project: dict[str, Any], durations: dict[str, float] | None = None
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """字幕时间轴优先用真实片段时长，避免计划时长与成片错位。

        返回 (字幕条目, 未烧录的屏幕文字说明)。
        """
        scenes = (project.get("workflow") or {}).get("scenes") or {}
        if scenes.get("status") != "approved":
            raise VideoAssemblyError("请先确认镜头任务，再生成字幕。", 409)
        content = scenes.get("content")
        if not isinstance(content, str) or not content.strip():
            raise VideoAssemblyError("已确认的镜头任务中没有可用内容。", 422)
        try:
            shots = normalize_scene_plan(content)["shots"]
        except ScenePlanError as error:
            raise VideoAssemblyError(f"无法从已确认的镜头任务生成字幕：{error}", 422) from error
        cues: list[dict[str, Any]] = []
        screen_notes: list[str] = []
        product_demo = (project.get("workflow") or {}).get("product_demo") or {}
        rendered_demo = (
            product_demo.get("rendered_timeline")
            if isinstance(product_demo, dict) else None
        )
        cursor = 0.0
        if isinstance(rendered_demo, dict) and rendered_demo.get("asset_url"):
            demo_duration = (durations or {}).get("DEMO")
            if not isinstance(demo_duration, (int, float)) or demo_duration <= 0:
                demo_duration = rendered_demo.get("timeline_duration_seconds", 0)
            if isinstance(demo_duration, (int, float)) and demo_duration > 0:
                for step in rendered_demo.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    label = str(step.get("label") or "").strip()
                    if not label:
                        continue
                    start = max(0.0, float(step.get("caption_start", step.get("timeline_start", 0.0)) or 0.0))
                    end = min(
                        float(demo_duration),
                        float(step.get("caption_end", step.get("timeline_end")) or demo_duration),
                    )
                    if end > start:
                        cues.append({
                            "start": start,
                            "end": end,
                            "text": label,
                            "speaker": "",
                            "kind": "screen",
                        })
                cursor = float(demo_duration)
        narration_shots = ((project.get("workflow") or {}).get("narration") or {}).get("shots") or {}
        for shot in shots:
            duration = float(shot["duration_seconds"])
            actual = (durations or {}).get(str(shot["shot_id"]))
            if isinstance(actual, (int, float)) and actual > 0:
                duration = float(actual)
            dialogue = str(shot.get("dialogue") or "").replace("\x00", "").strip()
            voiceover = str(shot.get("voiceover") or "").replace("\x00", "").strip()
            raw_screen = str(shot.get("screen_text") or "").replace("\x00", "").strip()
            screen_text, screen_skip = cls._screen_display_text(raw_screen)
            speaker = str(shot.get("speaker") or "").replace("\x00", "").strip()
            entry = narration_shots.get(str(shot["shot_id"])) or {}
            spoken = entry.get("duration_seconds")
            spoken_seconds = float(spoken) if isinstance(spoken, (int, float)) and spoken > 0 else None
            segments = [item for item in (entry.get("segments") or []) if isinstance(item, dict)]

            pieces: list[dict[str, Any]] = []
            if dialogue:
                # 台词带上说话人，多人对话时观众不用猜谁在说；旁白不标
                label = f"{speaker}：" if speaker and speaker != "旁白" else ""
                pieces.append({
                    "kind": "dialogue", "text": f"{label}{dialogue}",
                    "estimate": max(0.6, estimate_speech_seconds(dialogue)),
                })
            if voiceover:
                pieces.append({
                    "kind": "voiceover", "text": voiceover,
                    "estimate": max(0.6, estimate_speech_seconds(voiceover)),
                })
            if pieces:
                total_estimate = sum(piece["estimate"] for piece in pieces)
                # 没有实测旁白时长就铺满整镜：此时无法判断念到哪，按整镜算更安全
                window = spoken_seconds if spoken_seconds is not None else duration
                window = max(0.6, min(window, duration))
                if len(pieces) == 1:
                    # 声音念完就收字幕，避免整镜铺满、已经没声了字还挂着
                    end = min(cursor + duration, cursor + max(1.2, window + 0.6))
                    cues.append({
                        "start": cursor, "end": end, "text": pieces[0]["text"],
                        "speaker": speaker, "kind": pieces[0]["kind"],
                    })
                else:
                    # 旁白按段落合成时记录了每段实测起止，直接用它对齐；老项目再退回按字数估
                    aligned = {
                        piece["kind"]: next(
                            (item for item in segments if item.get("kind") == piece["kind"]), None
                        )
                        for piece in pieces
                    }
                    if segments and all(aligned[piece["kind"]] for piece in pieces):
                        for piece in pieces:
                            segment = aligned[piece["kind"]] or {}
                            start_at = cursor + max(0.0, float(segment.get("start_seconds") or 0.0))
                            seconds = max(0.3, float(segment.get("duration_seconds") or 0.0))
                            end_at = min(cursor + duration, start_at + max(0.8, seconds + 0.25))
                            cues.append({
                                "start": start_at, "end": end_at, "text": piece["text"],
                                "speaker": speaker, "kind": piece["kind"],
                            })
                    else:
                        offset = 0.0
                        for piece in pieces:
                            share = window * (piece["estimate"] / total_estimate)
                            start_at = cursor + offset
                            end_at = min(cursor + duration, start_at + max(0.8, share + 0.25))
                            cues.append({
                                "start": start_at, "end": end_at, "text": piece["text"],
                                "speaker": speaker, "kind": piece["kind"],
                            })
                            offset += share
            if raw_screen and not screen_text:
                screen_notes.append(f"{shot['shot_id']}：{screen_skip}")
            if screen_text:
                spoken_core = cls._text_core(f"{dialogue}{voiceover}")
                screen_core = cls._text_core(screen_text)
                if screen_core and spoken_core and screen_core in spoken_core:
                    # 和台词/旁白是同一句话：再叠一条只会在画面上重复同样的字
                    screen_notes.append(f"{shot['shot_id']}：屏幕文字与台词/旁白重复，已跳过")
                else:
                    # 屏幕文字属于画面内信息，独立一条铺满整镜
                    cues.append({
                        "start": cursor, "end": cursor + duration,
                        "text": screen_text, "speaker": speaker, "kind": "screen",
                    })
            cursor += duration
        cues.sort(key=lambda item: (item["start"], item["end"]))
        return cues, screen_notes

    @staticmethod
    def _planned_durations(project: dict[str, Any]) -> dict[str, float]:
        """镜头计划时长；解析失败时返回空映射，不影响合成。"""
        durations: dict[str, float] = {}
        product_demo = (project.get("workflow") or {}).get("product_demo") or {}
        rendered = product_demo.get("rendered_timeline") if isinstance(product_demo, dict) else None
        if isinstance(rendered, dict) and rendered.get("asset_url"):
            value = rendered.get("timeline_duration_seconds")
            if isinstance(value, (int, float)) and value > 0:
                durations["DEMO"] = float(value)
        scenes = (project.get("workflow") or {}).get("scenes") or {}
        content = scenes.get("content")
        if not isinstance(content, str) or not content.strip():
            return durations
        try:
            shots = normalize_scene_plan(content)["shots"]
        except ScenePlanError:
            return durations
        durations.update({
            str(shot["shot_id"]): float(shot["duration_seconds"])
            for shot in shots
        })
        return durations

    @staticmethod
    def _shot_durations(project: dict[str, Any]) -> dict[str, float]:
        """已就绪镜头的真实时长；未就绪或无元数据时不返回。"""
        durations: dict[str, float] = {}
        product_demo = (project.get("workflow") or {}).get("product_demo") or {}
        rendered = product_demo.get("rendered_timeline") if isinstance(product_demo, dict) else None
        if isinstance(rendered, dict) and rendered.get("asset_url"):
            value = rendered.get("timeline_duration_seconds")
            if isinstance(value, (int, float)) and value > 0:
                durations["DEMO"] = float(value)
        shots = ((project.get("workflow") or {}).get("video") or {}).get("shots") or []
        for shot in shots:
            video = shot.get("video") or {}
            value = video.get("duration_seconds")
            if video.get("asset_url") and isinstance(value, (int, float)) and value > 0:
                durations[str(shot.get("shot_id"))] = float(value)
        return durations

    @staticmethod
    def _trim_to_planned(clip_seconds: float, planned_seconds: float | None) -> float:
        """付费视频模型有最短生成秒数（Grok 5 秒）：多出来的部分裁回计划时长。

        必须对齐 30fps 帧格，否则裁出来的画面长度和计划值差一帧。
        合成与下载字幕共用这一条规则，避免成片裁了、字幕没裁。
        """
        if planned_seconds is not None and clip_seconds > planned_seconds + 1e-6:
            return math.ceil(planned_seconds * 30 - 1e-6) / 30
        return clip_seconds

    @classmethod
    def _timeline_durations(cls, project: dict[str, Any]) -> dict[str, float]:
        """字幕与成片共用同一条时间轴。

        两条规则必须和合成时一致，否则下载的字幕会和成片错位：
        1. 片段比计划时长长时裁回计划时长（付费模型有最短生成秒数）；
        2. 旁白比画面长时合成会把画面撑长（绝不截断旁白），字幕要跟着顺延。
        """
        durations = cls._shot_durations(project)
        if not durations:
            return durations
        planned = cls._planned_durations(project)
        narration = ((project.get("workflow") or {}).get("narration") or {}).get("shots") or {}
        for shot_id, seconds in list(durations.items()):
            seconds = cls._trim_to_planned(seconds, planned.get(shot_id))
            entry = narration.get(shot_id) or {}
            value = entry.get("duration_seconds")
            if isinstance(value, (int, float)) and value > seconds + 1e-6:
                seconds = math.ceil(float(value) * 30 - 1e-6) / 30
            durations[shot_id] = seconds
        return durations

    def _resolve_shot_sfx(self, label: str) -> dict[str, Any] | None:
        """把镜头里的声音标签（如「雨声」）匹配到音效库里的真实文件。

        模型不可能知道库里的随机 ID，所以用名称/文件名/ID 互相包含来做宽容匹配；
        匹配不上不报错，只在成片记录里标为未命中。
        """
        if self.sfx_catalog is None or self.sfx_lookup is None:
            return None
        needle = label.strip().lower()
        if not needle:
            return None
        try:
            tracks = self.sfx_catalog() or []
        except Exception:
            return None
        for track in tracks:
            if not isinstance(track, dict):
                continue
            track_id = str(track.get("id") or "").strip()
            name = str(track.get("name") or track.get("filename") or "").strip()
            if not track_id:
                continue
            haystack = f"{name} {track.get('filename') or ''} {track_id}".lower()
            if needle in haystack or (name and name.lower() in needle):
                path = self.sfx_lookup(track_id)
                if path is not None:
                    return {"id": track_id, "filename": name or track_id, "path": path}
        return None

    def _correct_loudness(self, ffmpeg: str, path: Path, quality: dict[str, Any]) -> dict[str, Any] | None:
        """单遍 loudnorm 在短素材上会有零点几到一 LU 的偏差。

        这里用实测值补一次增益（只重编码音频、视频流直接复制），把成片拉回 -16 LUFS；
        补增益后可能抬高峰值，所以接一个限幅器兑底。
        """
        measured = (quality or {}).get("measured") or {}
        lufs = measured.get("loudness_lufs")
        if not isinstance(lufs, (int, float)):
            return None
        delta = round(LOUDNORM_TARGET_LUFS - float(lufs), 2)
        if abs(delta) <= 0.3:
            return None
        target = path.with_name(f"corrected-{path.name}")
        command = [
            ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-i", str(path), "-c:v", "copy",
            "-af", f"volume={delta}dB,alimiter=limit=0.84:level=false,aresample=48000",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(target),
        ]
        try:
            result = self.runner(
                command, capture_output=True, text=True,
                timeout=min(self.timeout_seconds, 300),
                stdin=subprocess.DEVNULL, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0 or not target.is_file():
            target.unlink(missing_ok=True)
            return None
        try:
            os.replace(target, path)
        except OSError:
            target.unlink(missing_ok=True)
            return None
        return {
            "gain_db": delta,
            "from_lufs": round(float(lufs), 2),
            "target_lufs": LOUDNORM_TARGET_LUFS,
        }

    def _inspect_output(self, ffmpeg: str, path: Path, expected_duration: float) -> dict[str, Any]:
        """成片自检：黑场、长段无声、响度与真峰、时长偏差。

        只是提醒，不影响成片产出；所有数据都来自同一个 FFmpeg 实测。
        """
        command = [
            ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-i", str(path),
            "-filter_complex",
            "[0:v]blackdetect=d=0.4:pix_th=0.10[v];"
            "[0:a]silencedetect=n=-45dB:d=1.5,ebur128=peak=true[a]",
            "-map", "[v]", "-map", "[a]", "-f", "null", "-",
        ]
        try:
            result = self.runner(
                command, capture_output=True, text=True,
                timeout=min(self.timeout_seconds, 300),
                stdin=subprocess.DEVNULL, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return {
                "status": "skipped",
                "findings": [],
                "measured": {},
                "note": "成片自检超时或无法启动 FFmpeg；成片本身仍然有效。",
            }
        stderr = result.stderr or ""
        findings: list[dict[str, str]] = []

        black_seconds = 0.0
        for start, end in re.findall(r"black_start:([0-9.]+)\s+black_end:([0-9.]+)", stderr):
            black_seconds += max(0.0, float(end) - float(start))
        black_spans = len(re.findall(r"black_start:([0-9.]+)\s+black_end", stderr))
        if black_seconds >= 1.0:
            findings.append({
                "code": "black_frames",
                "severity": "warning",
                "message": f"检测到 {black_seconds:.1f} 秒黑场（{black_spans} 段）；若是刻意的黑场转场可忽略。",
            })

        silence_total = 0.0
        silence_longest = 0.0
        starts = [float(value) for value in re.findall(r"silence_start: ([0-9.]+)", stderr)]
        ends = [float(value) for value in re.findall(r"silence_end: ([0-9.]+)", stderr)]
        for index, start in enumerate(starts):
            end = ends[index] if index < len(ends) else expected_duration
            length = max(0.0, end - start)
            silence_total += length
            silence_longest = max(silence_longest, length)
        if silence_longest >= 2.0:
            findings.append({
                "code": "long_silence",
                "severity": "info",
                "message": f"最长一处无声 {silence_longest:.1f} 秒，全片无声合计 {silence_total:.1f} 秒；若为留白可忽略。",
            })

        loudness = re.findall(r"I:\s+(-?[0-9.]+) LUFS", stderr)
        peaks = re.findall(r"Peak:\s+(-?[0-9.]+) dBFS", stderr)
        measured_lufs = float(loudness[-1]) if loudness else None
        measured_peak = float(peaks[-1]) if peaks else None
        if measured_lufs is not None and abs(measured_lufs - LOUDNORM_TARGET_LUFS) > 2.0:
            findings.append({
                "code": "loudness_off_target",
                "severity": "warning",
                "message": f"实测响度 {measured_lufs:.1f} LUFS，偏离目标 {LOUDNORM_TARGET_LUFS:.0f} LUFS 超过 2 LU。",
            })
        if measured_peak is not None and measured_peak > -1.0:
            findings.append({
                "code": "true_peak_high",
                "severity": "warning",
                "message": f"实测真峰 {measured_peak:.1f} dBFS，高于 -1.0 dBFS，部分设备可能削波。",
            })

        actual_duration = None
        try:
            actual_duration = float(self._probe(ffmpeg, path)["duration"])
        except Exception:
            actual_duration = None
        if actual_duration is not None and abs(actual_duration - expected_duration) > 0.5:
            findings.append({
                "code": "duration_drift",
                "severity": "warning",
                "message": f"成片实际 {actual_duration:.2f} 秒，计划 {expected_duration:.2f} 秒，差 {abs(actual_duration - expected_duration):.2f} 秒。",
            })

        return {
            "status": "warn" if any(item["severity"] == "warning" for item in findings) else "pass",
            "findings": findings,
            "measured": {
                "loudness_lufs": measured_lufs,
                "true_peak_dbfs": measured_peak,
                "black_seconds": round(black_seconds, 2),
                "silence_seconds": round(silence_total, 2),
                "longest_silence_seconds": round(silence_longest, 2),
                "duration_seconds": round(actual_duration, 2) if actual_duration else None,
            },
            "checked_at": _utc_now(),
        }

    @staticmethod
    def _srt_timestamp(seconds: float) -> str:
        milliseconds = max(0, round(seconds * 1000))
        hours, remainder = divmod(milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        whole_seconds, millis = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{millis:03d}"

    @staticmethod
    def _ass_timestamp(seconds: float) -> str:
        centiseconds = max(0, round(seconds * 100))
        hours, remainder = divmod(centiseconds, 360_000)
        minutes, remainder = divmod(remainder, 6_000)
        whole_seconds, fraction = divmod(remainder, 100)
        return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{fraction:02d}"

    @staticmethod
    def _ass_text(text: str) -> str:
        return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\N")

    @classmethod
    def _render_srt(cls, cues: list[dict[str, Any]]) -> str:
        return "\n\n".join(
            f"{index}\n{cls._srt_timestamp(cue['start'])} --> {cls._srt_timestamp(cue['end'])}\n{cue['text'].replace(chr(13), '').strip()}"
            for index, cue in enumerate(cues, start=1)
        ) + "\n"

    @staticmethod
    def _subtitle_canvas(project: dict[str, Any]) -> tuple[int, int]:
        ratio = str((project.get("brief") or {}).get("output_aspect_ratio") or "9:16")
        return {
            "9:16": (1080, 1920),
            "16:9": (1920, 1080),
            "1:1": (1080, 1080),
            "4:5": (1080, 1350),
            "3:4": (1080, 1440),
        }.get(ratio, (1080, 1920))

    @staticmethod
    def _text_units(text: str) -> float:
        """按字形宽度折算（以字号为单位）：中文 1.0、ASCII 0.55、空格 0.33。"""
        units = 0.0
        for char in text:
            if char == " ":
                units += 0.33
            elif ord(char) < 128:
                units += 0.55
            else:
                units += 1.0
        return units

    @classmethod
    def _wrap_subtitle(cls, text: str, width: int, height: int, font_size: int, margin: int) -> str:
        """把长句在标点处断开，避免竖屏字幕超出画面宽度；按真实字宽而不是字数估算。"""
        available = float(max(font_size * 4, width - 2 * margin))
        lines: list[str] = []
        for raw in str(text or "").split("\n"):
            remaining = raw.strip()
            while remaining and cls._text_units(remaining) * font_size > available:
                used = 0.0
                cut = 0
                for index, char in enumerate(remaining):
                    unit = 0.33 if char == " " else (0.55 if ord(char) < 128 else 1.0)
                    if (used + unit) * font_size > available:
                        break
                    used += unit
                    cut = index + 1
                cut = max(1, cut)
                punctuation = max((remaining[:cut].rfind(ch) for ch in SUBTITLE_BREAKS), default=-1)
                if punctuation >= max(1, cut // 2):
                    cut = punctuation + 1
                lines.append(remaining[:cut].strip())
                remaining = remaining[cut:].strip()
            if remaining:
                lines.append(remaining)
        # Closing punctuation belongs with text, never on an orphan line. If
        # attaching it would exceed the width, rebalance the preceding line's
        # tail onto this line instead of letting the punctuation overflow.
        joined: list[str] = []
        for line in lines:
            while joined and line and line[0] in SUBTITLE_CLOSING_PUNCTUATION:
                previous = joined[-1]
                if cls._text_units(previous + line[0]) * font_size <= available:
                    joined[-1] = previous + line[0]
                    line = line[1:]
                    continue
                while previous:
                    moved = previous[-1]
                    if cls._text_units(moved + line) * font_size > available:
                        break
                    if cls._text_units(previous) <= cls._text_units(line) + cls._text_units(moved):
                        break
                    previous = previous[:-1]
                    line = moved + line
                joined[-1] = previous
                if line and line[0] in SUBTITLE_CLOSING_PUNCTUATION:
                    # The minimum subtitle width fits at least one glyph, so
                    # this is only a defensive fallback for malformed text.
                    joined[-1] += line[0]
                    line = line[1:]
            if line:
                joined.append(line)
        joined = [line.strip() for line in joined if line.strip()]
        return "\n".join(joined) if joined else str(text or "")

    @classmethod
    def _render_ass(cls, cues: list[dict[str, Any]], width: int = 1920, height: int = 1080) -> str:
        """带说话人样式的 ASS：字号/边距随画幅缩放，长句自动断行。"""
        font_size = max(24, min(96, round(height * SUBTITLE_FONT_RATIO / 2) * 2))
        margin_v = max(24, round(height * 0.07))
        margin_lr = max(24, round(width * SUBTITLE_MARGIN_RATIO))
        top_margin = max(24, round(height * 0.05))
        header = f"""[Script Info]
ScriptType: v4.00+
WrapStyle: 2
ScaledBorderAndShadow: yes
PlayResX: {width}
PlayResY: {height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,PingFang SC,{font_size},&H00FFFFFF,&H0000FFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,{margin_lr},{margin_lr},{margin_v},1
Style: Speaker,PingFang SC,{font_size},&H0070C0F0,&H0000FFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,{margin_lr},{margin_lr},{margin_v},1
Style: Screen,PingFang SC,{max(20, round(font_size * 0.8))},&H00E8E8E8,&H0000FFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,3,1,8,{margin_lr},{margin_lr},{top_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        events = []
        for cue in cues:
            kind = str(cue.get("kind") or "")
            # 屏幕文字走顶部样式，跟底部台词/旁白分开，避免同镜叠字
            style = "Screen" if kind == "screen" else ("Speaker" if kind == "dialogue" else "Default")
            event_margin = top_margin if style == "Screen" else 0
            name = str(cue.get("speaker") or "").replace(",", " ").strip()
            text = cls._wrap_subtitle(str(cue.get("text") or ""), width, height, font_size, margin_lr)
            events.append(
                f"Dialogue: 0,{cls._ass_timestamp(cue['start'])},{cls._ass_timestamp(cue['end'])},"
                f"{style},{name},0,0,{event_margin},,{cls._ass_text(text)}"
            )
        return header + "\n".join(events) + "\n"

    def generate_subtitles(self, project_id: str, subtitle_format: str) -> str:
        if subtitle_format not in {"srt", "ass"}:
            raise VideoAssemblyError("字幕格式仅支持 SRT 或 ASS。", 404)
        project = self._get_project(project_id)
        cues = self._subtitle_cues(project, self._timeline_durations(project))
        if not cues:
            raise VideoAssemblyError("镜头任务没有旁白或屏幕文字，无法生成字幕。", 422)
        if subtitle_format == "srt":
            return self._render_srt(cues)
        return self._render_ass(cues, *self._subtitle_canvas(project))

    def _local_media_path(self, asset_url: Any) -> Path:
        if not isinstance(asset_url, str):
            raise VideoAssemblyError("镜头视频没有本地媒体地址。", 422)
        parsed = urlparse(asset_url)
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
            raise VideoAssemblyError("只允许引用本地媒体文件，拒绝远程视频地址。", 422)
        prefix = f"{self.assets.public_prefix}/"
        if not parsed.path.startswith(prefix):
            raise VideoAssemblyError("镜头视频必须来自本地媒体存储。", 422)
        name = parsed.path[len(prefix):]
        if not name or Path(name).name != name or name in {".", ".."} or "\\" in name:
            raise VideoAssemblyError("本地视频文件路径无效。", 422)
        root = self.assets.directory.resolve()
        candidate = (root / name).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError as error:
            raise VideoAssemblyError("本地视频文件路径越界。", 422) from error
        if not candidate.is_file():
            raise VideoAssemblyError("镜头引用的本地视频文件不存在。", 422)
        return candidate

    def _probe_audio(self, ffmpeg: str, path: Path) -> float:
        """读取旁白音频的真实时长；读不到就报错，绝不猜一个值去裁音频。"""
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-"],
                capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise VideoAssemblyError(f"无法读取旁白音频时长：{error}", 422) from error
        diagnostic = result.stderr or ""
        has_audio = any("Audio:" in line and "Stream #" in line for line in diagnostic.splitlines())
        match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", diagnostic)
        if not has_audio or not match:
            raise VideoAssemblyError("旁白音频无法解码；请重新生成旁白。", 422)
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        if duration <= 0:
            raise VideoAssemblyError("旁白音频时长为 0 秒；请重新生成旁白。", 422)
        return duration

    def _probe(self, ffmpeg: str, path: Path) -> dict[str, Any]:
        try:
            result = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-frames:v", "1", "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise VideoAssemblyError("读取镜头视频信息超时。", 422) from error
        except OSError as error:
            raise VideoAssemblyError(f"无法读取本地镜头视频：{error}", 422) from error
        diagnostic = (result.stderr or "")
        video_line = next((line for line in diagnostic.splitlines() if "Video:" in line and "Stream #" in line), "")
        duration_match = re.search(r"Duration:\s*(\d{2}):(\d{2}):(\d{2}(?:\.\d+)?)", diagnostic)
        dimensions = re.search(r"(\d{2,5})x(\d{2,5})", video_line)
        if result.returncode != 0 or not video_line or not duration_match or not dimensions:
            raise VideoAssemblyError("无法解码镜头视频或读取其时长 / 尺寸；请检查片段后重试。", 422)
        hours, minutes, seconds = duration_match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        width, height = map(int, dimensions.groups())
        if duration <= 0 or width <= 0 or height <= 0:
            raise VideoAssemblyError("镜头视频时长或尺寸无效。", 422)
        return {
            "duration": duration,
            "width": width,
            "height": height,
            "has_audio": any("Audio:" in line and "Stream #" in line for line in diagnostic.splitlines()),
        }

    def assemble(self, project_id: str) -> dict[str, Any]:
        project = self._get_project(project_id)
        expected_updated_at = str(project.get("updated_at") or "")
        source_signature = self._signature(project)
        shots = self._shots(project)
        order = self._order(project, shots)
        by_id = {str(shot.get("shot_id")): shot for shot in shots}
        product_demo_clip = self._product_demo_clip(project)
        if product_demo_clip is not None:
            insert_at = self._product_demo_placement(project, order)
            shots = [
                *shots[:insert_at],
                product_demo_clip["shot"],
                *shots[insert_at:],
            ]
            order = [*order[:insert_at], "DEMO", *order[insert_at:]]
            by_id["DEMO"] = product_demo_clip["shot"]
        paths: list[Path] = []
        sizes = 0
        for shot_id in order:
            shot = by_id[shot_id]
            video = shot.get("video") or {}
            if video.get("status") != "ready" or video.get("stale_reason") or shot.get("stale"):
                raise VideoAssemblyError(f"镜头 {shot_id} 的视频片段尚未确认或已过期。", 409)
            path = self._local_media_path(video.get("asset_url"))
            sizes += path.stat().st_size
            if sizes > MAX_ASSEMBLY_BYTES:
                raise VideoAssemblyError("镜头视频总大小超过 512 MiB 限制。", 413)
            paths.append(path)
        ffmpeg = self._find_ffmpeg()
        probes = [self._probe(ffmpeg, path) for path in paths]
        if product_demo_clip is not None:
            demo_index = order.index("DEMO")
            probes[demo_index] = product_demo_clip["probe"]
        narration_entry = ((project.get("workflow") or {}).get("narration") or {})
        narration_shots = narration_entry.get("shots") if isinstance(narration_entry.get("shots"), dict) else {}
        narration_paths: dict[str, Path] = {}
        for shot_id in order:
            entry = narration_shots.get(str(shot_id)) or {}
            if not isinstance(entry, dict) or not entry.get("asset_url"):
                continue
            narration_path = self._local_media_path(entry["asset_url"])
            if not narration_path.is_file():
                raise VideoAssemblyError(f"镜头 {shot_id} 的旁白文件不存在；请重新生成旁白。", 422)
            narration_paths[str(shot_id)] = narration_path
        narration_seconds = {
            shot_id: self._probe_audio(ffmpeg, path) for shot_id, path in narration_paths.items()
        }
        narrated_ids = [shot_id for shot_id in order if shot_id in narration_paths]
        input_paths = paths + [narration_paths[shot_id] for shot_id in narrated_ids]
        shot_durations: dict[str, float] = {}
        narration_holds: list[dict[str, Any]] = []
        trimmed_shots: list[dict[str, Any]] = []
        planned_seconds = {
            str(shot.get("shot_id")): float(shot["duration_seconds"])
            for shot in (((project.get("workflow") or {}).get("video") or {}).get("shots") or [])
            if isinstance(shot.get("duration_seconds"), (int, float)) and shot["duration_seconds"] > 0
        }
        if product_demo_clip is not None:
            planned_seconds["DEMO"] = float(product_demo_clip["probe"]["duration"])
        for shot_id, probe in zip(order, probes):
            clip_seconds = float(probe["duration"])
            narration_seconds_value = narration_seconds.get(str(shot_id))
            # 付费视频模型有最短生成秒数（Grok 5 秒）：多出来的部分裁回计划时长，
            # 否则计划 2 秒会被成片拉成 5 秒，正是“生成太长”的成本陷阱。
            planned = planned_seconds.get(str(shot_id))
            effective = self._trim_to_planned(clip_seconds, planned)
            if effective < clip_seconds - 1e-6:
                trimmed_shots.append({
                    "shot_id": str(shot_id),
                    "clip_seconds": round(clip_seconds, 3),
                    "planned_seconds": round(float(planned), 3),
                    "trimmed_seconds": round(clip_seconds - planned, 3),
                })
            # 旁白绝不截断：只有旁白比画面长时才延长，并对齐到 30fps 帧格
            if narration_seconds_value is not None and narration_seconds_value > effective + 1e-6:
                effective = math.ceil(narration_seconds_value * 30 - 1e-6) / 30
            shot_durations[str(shot_id)] = effective
            if narration_seconds_value is not None and effective > clip_seconds + 1e-6:
                narration_holds.append({
                    "shot_id": str(shot_id),
                    "clip_seconds": round(clip_seconds, 3),
                    "narration_seconds": round(float(narration_seconds_value), 3),
                    "extended_seconds": round(effective - clip_seconds, 3),
                })
        total_duration = sum(shot_durations.values())
        if total_duration > MAX_TOTAL_SECONDS:
            raise VideoAssemblyError("视频总时长超过本地合成的 30 分钟限制。", 413)
        narration_input_index = {
            shot_id: len(paths) + position for position, shot_id in enumerate(narrated_ids)
        }
        brief = project.get("brief") or {}
        bgm_entry: dict[str, Any] | None = None
        bgm_path: Path | None = None
        bgm_fade_in_seconds = 0.0
        bgm_fade_seconds = 0.0
        bgm_id = str(brief.get("bgm_id") or "").strip()
        if bgm_id:
            if self.bgm_lookup is None:
                raise VideoAssemblyError("当前服务没有配置背景音乐库，无法使用背景音乐。", 503)
            bgm_path = self.bgm_lookup(bgm_id)
            if bgm_path is None:
                raise VideoAssemblyError("选中的背景音乐已不存在，请重新选择或重新导入。", 409)
            try:
                bgm_volume = float(brief.get("bgm_volume", 0.25))
            except (TypeError, ValueError):
                bgm_volume = 0.25
            bgm_volume = min(1.0, max(0.0, bgm_volume))
            if bgm_volume <= 0:
                raise VideoAssemblyError("背景音乐音量为 0，合成出来听不到；请调高音量或取消选择。", 422)
            bgm_entry = {
                "id": bgm_id,
                "filename": bgm_path.name,
                "volume": round(bgm_volume, 3),
                "ducking": bool(brief.get("bgm_ducking", True)),
            }
        sfx_entry: dict[str, Any] | None = None
        sfx_path: Path | None = None
        sfx_id = str(brief.get("sfx_id") or "").strip()
        if sfx_id:
            if self.sfx_lookup is None:
                raise VideoAssemblyError("当前服务没有配置环境声库，无法使用环境声。", 503)
            sfx_path = self.sfx_lookup(sfx_id)
            if sfx_path is None:
                raise VideoAssemblyError("选中的环境声已不存在，请重新选择或重新导入。", 409)
            try:
                sfx_volume = float(brief.get("sfx_volume", 0.35))
            except (TypeError, ValueError):
                sfx_volume = 0.35
            sfx_volume = min(1.0, max(0.0, sfx_volume))
            if sfx_volume <= 0:
                raise VideoAssemblyError("环境声音量为 0，合成出来听不到；请调高音量或取消选择。", 422)
            sfx_entry = {
                "id": sfx_id,
                "filename": sfx_path.name,
                "volume": round(sfx_volume, 3),
            }
        preset_name = str(brief.get("output_preset") or "standard")
        preset = OUTPUT_PRESETS.get(preset_name, OUTPUT_PRESETS["standard"])
        frame_mode = str(brief.get("output_frame_mode") or "pad")
        if frame_mode not in {"pad", "crop"}:
            frame_mode = "pad"
        transition = str(brief.get("output_transition") or "cut")
        if transition not in TRANSITIONS:
            transition = "cut"
        transition_seconds = 0.0
        transition_note = ""
        if transition != "cut" and len(order) > 1:
            shortest = min(shot_durations.values())
            transition_seconds = min(DEFAULT_TRANSITION_SECONDS, round(shortest * 0.45, 3))
            if transition_seconds < MIN_TRANSITION_SECONDS:
                transition = "cut"
                transition_seconds = 0.0
                transition_note = "镜头过短，已回退为硬切。"
        aspect_ratio = brief.get("output_aspect_ratio")
        max_edge = int(preset["max_edge"])
        if aspect_ratio in OUTPUT_ASPECT_RATIOS:
            ratio_width, ratio_height = (int(value) for value in aspect_ratio.split(":"))
            ratio_scale = max_edge / max(ratio_width, ratio_height)
            width = max(2, int(ratio_width * ratio_scale) // 2 * 2)
            height = max(2, int(ratio_height * ratio_scale) // 2 * 2)
        else:
            canvas_probe = next(
                (item for item in probes if item.get("width", 0) and item.get("height", 0)),
                probes[0],
            )
            scale = min(1.0, max_edge / max(canvas_probe["width"], canvas_probe["height"]))
            width = max(2, int(canvas_probe["width"] * scale) // 2 * 2)
            height = max(2, int(canvas_probe["height"] * scale) // 2 * 2)
            aspect_ratio = f"{width}:{height}"
        filters: list[str] = []
        concat_inputs: list[str] = []
        for index, (shot_id, probe) in enumerate(zip(order, probes)):
            clip_seconds = float(probe["duration"])
            effective = shot_durations[str(shot_id)]
            duration = f"{effective:.3f}"
            extension = ""
            if effective > clip_seconds + 1e-6:
                extension = f"tpad=stop_mode=clone:stop_duration={effective - clip_seconds:.3f},"
            head = ""
            tail = ""
            video_duration = effective
            if transition == "dissolve" and index > 0:
                # 入场先冻结首帧 T 秒，让叠化发生在上一个镜头的尾段上
                head = f"tpad=start_mode=clone:start_duration={transition_seconds:.3f},"
                video_duration = effective + transition_seconds
            if transition == "fadeblack":
                if index > 0:
                    tail += f",fade=t=in:st=0:d={transition_seconds:.3f}"
                if index < len(probes) - 1:
                    tail += (
                        f",fade=t=out:st={max(0.0, effective - transition_seconds):.3f}"
                        f":d={transition_seconds:.3f}"
                    )
            frame_filter = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
                if frame_mode == "crop"
                else f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
            )
            filters.append(
                f"[{index}:v:0]{head}{extension}fps=30,{frame_filter},setsar=1,format=yuv420p,"
                f"trim=duration={video_duration:.3f},setpts=PTS-STARTPTS{tail}[v{index}]"
            )
            narration_index = narration_input_index.get(str(shot_id))
            # 段落首尾各留 60ms 淡入淡出：拼接处不再因为波形突变产生爆音，
            # 淡变只做在边缘，不改变段落时长，也不影响「旁白绝不截断」。
            audio_fade = min(0.06, effective / 4) if effective > 0 else 0.0
            audio_fade_tail = (
                f",afade=t=in:st=0:d={audio_fade:.3f}"
                f",afade=t=out:st={max(0.0, effective - audio_fade):.3f}:d={audio_fade:.3f}"
                if audio_fade > 0 else ""
            )
            if narration_index is not None:
                voice_filter = (
                    f"{MARKETING_VOICE_FILTER},"
                    if narration_entry.get("audio_profile") == MARKETING_AUDIO_PROFILE else ""
                )
                filters.append(
                    f"[{narration_index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"{voice_filter}apad,atrim=duration={duration}{audio_fade_tail},asetpts=PTS-STARTPTS[a{index}]"
                )
            elif probe["has_audio"]:
                filters.append(
                    f"[{index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad,atrim=duration={duration}{audio_fade_tail},asetpts=PTS-STARTPTS[a{index}]"
                )
            else:
                filters.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=duration={duration},asetpts=PTS-STARTPTS[a{index}]"
                )
            concat_inputs.extend((f"[v{index}]", f"[a{index}]"))
        if transition == "dissolve":
            audio_inputs = "".join(f"[a{index}]" for index in range(len(probes)))
            filters.append(f"{audio_inputs}concat=n={len(probes)}:v=0:a=1[aout]")
            previous = "[v0]"
            elapsed = 0.0
            for position in range(1, len(probes)):
                elapsed += shot_durations[str(order[position - 1])]
                offset = max(0.0, elapsed - transition_seconds)
                label = f"[vx{position}]" if position < len(probes) - 1 else "[vout]"
                filters.append(
                    f"{previous}[v{position}]xfade=transition=fade"
                    f":duration={transition_seconds:.3f}:offset={offset:.3f}{label}"
                )
                previous = label
        else:
            filters.append(f"{''.join(concat_inputs)}concat=n={len(probes)}:v=1:a=1[vout][aout]")
        audio_map = "[aout]"
        bgm_index: int | None = None
        sfx_index: int | None = None
        bgm_fade_seconds = 0.0
        if bgm_path is not None:
            bgm_index = len(input_paths)
            input_paths.append(bgm_path)
            bgm_fade_in_seconds = min(0.6, total_duration / 4) if total_duration > 0 else 0.0
            bgm_fade_seconds = min(1.5, total_duration / 4) if total_duration > 0 else 0.0
            fade_start = max(0.0, total_duration - bgm_fade_seconds)
            fade_filter = (
                f",afade=t=in:st=0:d={bgm_fade_in_seconds:.3f}"
                if bgm_fade_in_seconds > 0 else ""
            ) + (
                f",afade=t=out:st={fade_start:.3f}:d={bgm_fade_seconds:.3f}"
                if bgm_fade_seconds > 0 else ""
            )
            filters.append(
                f"[{bgm_index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=duration={total_duration:.3f},asetpts=PTS-STARTPTS,"
                f"volume={bgm_entry['volume']:.3f}{fade_filter}[bmgin]"
            )
        sfx_fade_seconds = 0.0
        if sfx_path is not None:
            sfx_index = len(input_paths)
            input_paths.append(sfx_path)
            # 环境声要盖满全片，首尾淡入淡出避免与静音拼接处产生突兀的切变
            sfx_fade_seconds = min(2.0, total_duration / 3) if total_duration > 0 else 0.0
            sfx_fade_start = max(0.0, total_duration - sfx_fade_seconds)
            sfx_fade_filter = (
                f",afade=t=in:st=0:d={sfx_fade_seconds:.3f}"
                f",afade=t=out:st={sfx_fade_start:.3f}:d={sfx_fade_seconds:.3f}"
                if sfx_fade_seconds > 0 else ""
            )
            filters.append(
                f"[{sfx_index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=duration={total_duration:.3f},asetpts=PTS-STARTPTS,"
                f"volume={sfx_entry['volume']:.3f}{sfx_fade_filter}[sfxin]"
            )
        # 镜头级音效：按镜头起点 delay 铺入，短于镜头则只占开头，不拉长成片
        shot_sfx_entries: list[dict[str, Any]] = []
        shot_sfx_labels: list[str] = []
        demo_sfx_entries: list[dict[str, Any]] = []
        demo_sfx_labels: list[str] = []
        generated_audio_inputs: list[str] = []
        audio_mode = str(brief.get("audio_mode") or "voiceover_music")
        shift = 0.0
        if product_demo_clip is not None and order.index("DEMO") < len(order):
            for shot_id in order[:order.index("DEMO")]:
                shift += float(shot_durations.get(shot_id, 0.0))
        if product_demo_clip is not None and audio_mode != "silent":
            for index, step in enumerate(product_demo_clip["steps"], start=1):
                at = shift + float(step.get("timeline_start") or 0.0)
                delay_ms = max(0, round(at * 1000))
                filters.append(
                    f"[{index}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"adelay={delay_ms}|{delay_ms}[democlick{index}]"
                )
                generated_audio_inputs.append(
                    "aevalsrc=0.13*sin(2*PI*920*t)*exp(-70*t):s=48000:d=0.045:c=stereo"
                )
                demo_sfx_labels.append(f"[democlick{index}]")
                demo_sfx_entries.append({
                    "step": step.get("shot_id"),
                    "kind": "click",
                    "at_seconds": round(at, 3),
                })
            if product_demo_clip["steps"]:
                success_shift = shift + float(
                    product_demo_clip["steps"][-1].get("timeline_end")
                    or product_demo_clip["probe"]["duration"]
                )
                success_delay = max(0, round(success_shift * 1000))
                filters.append(
                    f"[{len(generated_audio_inputs)}:a]aresample=48000,"
                    "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"adelay={success_delay}|{success_delay}[demosuccess]"
                )
                generated_audio_inputs.append(
                    "aevalsrc=0.11*(sin(2*PI*660*t)+0.7*sin(2*PI*990*t))*exp(-24*t):"
                    "s=48000:d=0.14:c=stereo"
                )
                demo_sfx_labels.append("[demosuccess]")
                demo_sfx_entries.append({
                    "kind": "success",
                    "at_seconds": round(success_shift, 3),
                })
        if self.sfx_catalog is not None and self.sfx_lookup is not None:
            scene_plan: dict[str, dict[str, Any]] = {}
            scenes = (project.get("workflow") or {}).get("scenes") or {}
            if scenes.get("status") == "approved" and isinstance(scenes.get("content"), str):
                try:
                    scene_plan = {
                        str(item["shot_id"]): item
                        for item in normalize_scene_plan(scenes["content"])["shots"]
                    }
                except ScenePlanError:
                    scene_plan = {}
            cursor = 0.0
            for position, shot_id in enumerate(order):
                plan = scene_plan.get(str(shot_id)) or {}
                clip_seconds = float(shot_durations.get(str(shot_id), 0.0))
                items = plan.get("sfx_items")
                if not isinstance(items, list) or not items:
                    legacy = str(plan.get("sfx") or "").strip()
                    items = [{"label": legacy, "volume": plan.get("sfx_volume")}] if legacy else []
                for item_index, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    label = str(item.get("label") or "").strip()
                    if not label or clip_seconds <= 0:
                        continue
                    match = self._resolve_shot_sfx(label)
                    if match is None:
                        shot_sfx_entries.append({
                            "shot_id": str(shot_id), "label": label, "id": None, "matched": False,
                        })
                        continue
                    volume = item.get("volume")
                    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                        volume = plan.get("sfx_volume")
                    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                        volume = SHOT_SFX_VOLUME
                    volume = max(0.0, min(1.0, float(volume)))
                    if volume <= 0:
                        # 显式设成 0 视为关掉这个音效，但仍记录可追溯
                        shot_sfx_entries.append({
                            "shot_id": str(shot_id), "label": label, "id": match["id"],
                            "matched": True, "muted": True, "volume": 0.0,
                        })
                        continue
                    index = len(input_paths)
                    input_paths.append(match["path"])
                    fade = min(0.3, clip_seconds / 4)
                    delay_ms = max(0, round(cursor * 1000))
                    name = f"shotfx{position}" if item_index == 0 else f"shotfx{position}_{item_index}"
                    filters.append(
                        f"[{index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                        f"atrim=duration={clip_seconds:.3f},asetpts=PTS-STARTPTS,"
                        f"volume={volume:.3f}"
                        f",afade=t=in:st=0:d={fade:.3f}"
                        f",afade=t=out:st={max(0.0, clip_seconds - fade):.3f}:d={fade:.3f}"
                        f",adelay={delay_ms}|{delay_ms}[{name}]"
                    )
                    shot_sfx_labels.append(f"[{name}]")
                    shot_sfx_entries.append({
                        "shot_id": str(shot_id), "label": label, "id": match["id"],
                        "filename": match["filename"], "start_seconds": round(cursor, 3),
                        "duration_seconds": round(clip_seconds, 3), "volume": volume,
                        "matched": True,
                    })
                cursor += clip_seconds
        # 混音链：人声 →(背景音乐)→(环境声垫)→(镜头音效)→ 限幅 → 响度标准化
        mixed = "[aout]"
        if bgm_path is not None:
            if bgm_entry["ducking"]:
                filters.append(f"{mixed}asplit=2[voice][duckkey]")
                filters.append(
                    "[bmgin][duckkey]sidechaincompress="
                    "threshold=0.03:ratio=8:attack=20:release=350[bgmduck]"
                )
                filters.append(
                    "[voice][bgmduck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix1]"
                )
            else:
                filters.append(
                    f"{mixed}[bmgin]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix1]"
                )
            mixed = "[amix1]"
        if sfx_path is not None:
            filters.append(
                f"{mixed}[sfxin]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix2]"
            )
            mixed = "[amix2]"
        if shot_sfx_labels:
            # 镜头音效各自已经 delay 到镜头起点，先合成一条再并入主链
            if len(shot_sfx_labels) == 1:
                filters.append(
                    f"{mixed}{shot_sfx_labels[0]}amix=inputs=2:duration=first:"
                    "dropout_transition=0:normalize=0[amix_shot]"
                )
            else:
                filters.append(
                    f"{''.join(shot_sfx_labels)}amix=inputs={len(shot_sfx_labels)}:"
                    "duration=longest:normalize=0[shotmix]"
                )
                filters.append(
                    f"{mixed}[shotmix]amix=inputs=2:duration=first:"
                    "dropout_transition=0:normalize=0[amix_shot]"
                )
            mixed = "[amix_shot]"
        if demo_sfx_labels:
            filters.append(
                f"{''.join(demo_sfx_labels)}amix=inputs={len(demo_sfx_labels)}:"
                "duration=longest:normalize=0[demosfx]"
            )
            filters.append(
                f"{mixed}[demosfx]amix=inputs=2:duration=first:"
                "dropout_transition=0:normalize=0[amix_demo]"
            )
            mixed = "[amix_demo]"
        # 无论有没有音乐/环境声，都要过同一套响度标准化
        filters.append(f"{mixed}alimiter=limit=0.95,{LOUDNORM_CHAIN}[aoutmix]")
        audio_map = "[aoutmix]"
        subtitle_cues, screen_notes = self._subtitle_cues_with_notes(project, dict(shot_durations))
        planned = self._planned_durations(project)
        duration_gaps = []
        for shot_id, probe in zip(order, probes):
            planned_seconds = planned.get(str(shot_id))
            if planned_seconds is None:
                continue
            actual = round(float(shot_durations.get(str(shot_id), probe["duration"])), 3)
            duration_gaps.append({
                "shot_id": str(shot_id),
                "planned": planned_seconds,
                "actual": actual,
                "gap": round(planned_seconds - actual, 3),
            })
        with tempfile.TemporaryDirectory(prefix="agent-platform-render-") as temporary:
            output = Path(temporary) / "assembled.mp4"
            subtitle_warning = None
            # 合成设置里可以关掉烧录：画面保持干净，字幕仍可下载 SRT / ASS
            burn_subtitles = (project.get("brief") or {}).get("burn_subtitles", True) is not False
            burn_cues = list(subtitle_cues) if burn_subtitles else []
            if subtitle_cues and not burn_cues:
                subtitle_warning = "已按合成设置关闭字幕烧录；字幕文件仍可在成片页下载 SRT / ASS。"
            if burn_cues and not self._supports_filter(ffmpeg, "subtitles"):
                alternative = self._subtitle_capable_ffmpeg(ffmpeg)
                if alternative:
                    ffmpeg = alternative
                else:
                    # 没有 libass 就跳过烧录，不能让整片合成直接失败
                    burn_cues = []
                    subtitle_warning = (
                        "当前 FFmpeg 未包含 libass（subtitles 滤镜），已跳过字幕烧录；"
                        "字幕文件仍可在成片页下载，或安装带 libass 的 FFmpeg 后重新合成。"
                    )
            if screen_notes:
                screen_warning = (
                    f"有 {len(screen_notes)} 条屏幕文字没有烧录（"
                    + "；".join(screen_notes[:3])
                    + "）。屏幕文字应只写画面上要显示的字面文本；改好镜头任务后重新合成即可。"
                )
                subtitle_warning = (
                    f"{subtitle_warning} {screen_warning}" if subtitle_warning else screen_warning
                )
            if burn_cues:
                subtitle_path = Path(temporary) / "subtitles.ass"
                subtitle_path.write_text(self._render_ass(burn_cues, width, height), encoding="utf-8")
                escaped_subtitle_path = str(subtitle_path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
                filters.append(f"[vout]subtitles=filename='{escaped_subtitle_path}'[vsub]")
            command = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-filter_complex_threads", "1"]
            loop_indexes = {index for index in (bgm_index, sfx_index) if index is not None}
            for index, path in enumerate(input_paths):
                if index in loop_indexes:
                    command.extend(("-stream_loop", "-1"))
                command.extend(("-i", str(path)))
            for generated in generated_audio_inputs:
                command.extend(("-f", "lavfi", "-i", generated))
            command.extend((
                "-filter_complex", ";".join(filters), "-map", "[vsub]" if burn_cues else "[vout]", "-map", audio_map,
                "-c:v", "libx264", "-preset", "medium", "-crf", str(preset["crf"]), "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", str(preset["audio_bitrate"]), "-movflags", "+faststart",
                "-fs", str(MAX_ASSEMBLY_BYTES), str(output),
            ))
            try:
                result = self.runner(
                    command, capture_output=True, text=True, timeout=self.timeout_seconds,
                    stdin=subprocess.DEVNULL, check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise VideoAssemblyError("本地视频合成超时；原始镜头片段未被修改。", 504) from error
            except OSError as error:
                raise VideoAssemblyError(f"无法启动 FFmpeg：{error}", 503) from error
            if result.returncode != 0 or not output.is_file():
                detail = (result.stderr or "").strip()[-1200:]
                raise VideoAssemblyError(f"FFmpeg 合成失败；原始镜头片段未被修改。{f' {detail}' if detail else ''}", 502)
            output_size = output.stat().st_size
            if output_size < 32 or output_size > MAX_ASSEMBLY_BYTES:
                raise VideoAssemblyError("合成文件大小无效或超过 512 MiB 限制。", 413)
            with output.open("rb") as source:
                header = source.read(64)
            if b"ftyp" not in header:
                raise VideoAssemblyError("合成结果不是可识别的 MP4 文件。", 502)
            verify = self.runner(
                [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(output), "-frames:v", "1", "-f", "null", "-"],
                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, check=False,
            )
            if verify.returncode != 0:
                raise VideoAssemblyError("合成结果未通过解码校验；原始镜头片段未被修改。", 502)
            verified = self._probe(ffmpeg, output)
            duration_tolerance = max(1.0, total_duration * 0.001)
            if (
                abs(verified["duration"] - total_duration) > duration_tolerance
                or verified["width"] != width
                or verified["height"] != height
            ):
                raise VideoAssemblyError("合成结果时长或画幅与预期不符，可能不完整；原始镜头片段未被修改。", 502)
            quality = self._inspect_output(ffmpeg, output, total_duration)
            correction = self._correct_loudness(ffmpeg, output, quality)
            if correction:
                quality = self._inspect_output(ffmpeg, output, total_duration)
                quality["correction"] = correction
                # 响度校正会原地替换成片文件；大小必须以校正后的文件为准，
                # 否则记录里的 size_bytes 会与交付校验（实际文件大小）不一致，
                # 导致成片被误判为“不是当前版本”。
                output_size = output.stat().st_size
                if output_size < 32 or output_size > MAX_ASSEMBLY_BYTES:
                    raise VideoAssemblyError("响度校正后的合成文件大小无效或超过 512 MiB 限制。", 413)
            digest = hashlib.sha256()
            with output.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            current = self._get_project(project_id)
            if (
                str(current.get("updated_at") or "") != expected_updated_at
                or self._signature(current) != source_signature
            ):
                raise VideoAssemblyError("合成期间项目或镜头素材发生变化；未保存过期结果，请重新合成。", 409)
            filename = f"{uuid4().hex}.mp4"
            media_root = self.assets.directory.resolve()
            temporary_target = media_root / f".{filename}.tmp"
            final_target = media_root / filename
            try:
                shutil.copyfile(output, temporary_target)
                os.replace(temporary_target, final_target)
            except OSError:
                temporary_target.unlink(missing_ok=True)
                raise

        current = self._get_project(project_id)
        if (
            str(current.get("updated_at") or "") != expected_updated_at
            or self._signature(current) != source_signature
        ):
            final_target.unlink(missing_ok=True)
            raise VideoAssemblyError("合成期间项目发生变化；未保存过期结果，请重新合成。", 409)
        video = current["workflow"].setdefault("video", {})
        old = video.get("final_video")
        if isinstance(old, dict) and old.get("asset_url"):
            versions = video.setdefault("final_video_versions", [])
            versions.append(old)
            del versions[:-10]
        brief = project.get("brief") if isinstance(project.get("brief"), dict) else {}
        raw_target_duration = brief.get("duration_seconds")
        try:
            target_duration = float(raw_target_duration)
        except (TypeError, ValueError, OverflowError):
            target_duration = 0.0
        if isinstance(raw_target_duration, bool) or not math.isfinite(target_duration) or target_duration <= 0:
            target_duration = None
        actual_duration = round(float(verified["duration"]), 3)
        duration_delta = round(actual_duration - target_duration, 3) if target_duration else None
        duration_delta_percent = round(duration_delta / target_duration * 100, 1) if duration_delta is not None else None
        record = {
            "status": "ready",
            "asset_url": f"{self.assets.public_prefix}/{filename}",
            "order": order,
            "source_signature": source_signature,
            "sha256": digest.hexdigest(),
            "size_bytes": output_size,
            "duration_seconds": actual_duration,
            "duration_target_seconds": round(target_duration, 3) if target_duration else None,
            "duration_delta_seconds": duration_delta,
            "duration_delta_percent": duration_delta_percent,
            "width": width,
            "height": height,
            "output_aspect_ratio": aspect_ratio,
            "frame_mode": frame_mode,
            "preset": preset_name,
            "transition": transition,
            "transition_seconds": round(transition_seconds, 3),
            "transition_note": transition_note or None,
            "subtitles_burned": bool(burn_cues),
            "subtitle_cue_count": len(subtitle_cues),
            "subtitle_warning": subtitle_warning,
            # 字幕快照：交付包直接用它，保证包里的字幕与成片时间轴一一对应
            "subtitle_cues": [
                {
                    "start": round(float(cue["start"]), 3),
                    "end": round(float(cue["end"]), 3),
                    "text": str(cue.get("text") or ""),
                    "kind": cue.get("kind"),
                    "speaker": str(cue.get("speaker") or ""),
                }
                for cue in subtitle_cues
            ] or None,
            "duration_planned_seconds": round(sum(item["planned"] for item in duration_gaps), 3) if duration_gaps else None,
            "duration_gaps": duration_gaps,
            "narration_shots": narrated_ids,
            "narration_provider": narration_entry.get("provider"),
            "narration_voice": narration_entry.get("voice"),
            "narration_rate": narration_entry.get("rate"),
            "narration_audio_profile": narration_entry.get("audio_profile"),
            "narration_overflow": [
                item for item in (narration_entry.get("overflow") or []) if isinstance(item, dict)
            ],
            "narration_holds": narration_holds,
            "trimmed_shots": trimmed_shots,
            "bgm": dict(
                bgm_entry,
                fade_in_seconds=round(bgm_fade_in_seconds, 3),
                fade_out_seconds=round(bgm_fade_seconds, 3),
            ) if bgm_entry else None,
            "sfx": dict(sfx_entry, fade_seconds=round(sfx_fade_seconds, 3)) if sfx_entry else None,
            "shot_sfx": shot_sfx_entries or None,
            "product_demo_sfx": demo_sfx_entries or None,
            "product_demo_sfx_count": len(demo_sfx_entries),
            "quality": quality,
            "audio_loudness": {
                "target_lufs": LOUDNORM_TARGET_LUFS,
                "true_peak_db": LOUDNORM_TRUE_PEAK_DB,
                "mode": "single_pass+measured_correction" if quality.get("correction") else "single_pass",
                "shot_fade_seconds": 0.06,
                "correction": quality.get("correction"),
            },
            "rendered_at": _utc_now(),
        }
        video["final_video"] = record
        current["updated_at"] = record["rendered_at"]
        try:
            saved = self.store.save_if_updated_at(current, expected_updated_at)
        except Exception:
            final_target.unlink(missing_ok=True)
            raise
        if not saved:
            final_target.unlink(missing_ok=True)
            raise VideoAssemblyError("项目在保存合成结果时发生变化；未覆盖最新内容，请重新合成。", 409)
        return self.decorate(current)


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
