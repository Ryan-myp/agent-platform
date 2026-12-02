from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services.narration import NarrationError, NarrationService
from app.services.production import (
    build_continuity_report,
    estimate_speech_seconds,
    normalize_scene_plan,
)
from app.services.video_assembly import VideoAssemblyService
from app.services.workflow import WorkflowService
from app.store import ProjectStore


def _scene_plan(*shots: dict) -> str:
    return json.dumps({"shots": list(shots), "edit_plan": {}}, ensure_ascii=False)


def _shot(shot_id: str, **extra) -> dict:
    base = {
        "shot_id": shot_id,
        "duration_seconds": 4,
        "aspect_ratio": "9:16",
        "image_prompt": "雨夜道观，灯笼微晃",
        "video_prompt": "角色推门走进道观",
    }
    base.update(extra)
    return base


def test_scene_plan_keeps_structured_continuity_fields():
    plan = normalize_scene_plan(_scene_plan(
        _shot(
            "S01",
            action="推门进屋",
            entry_state="站在门外，手扶门框",
            exit_state="已进屋，站在供桌旁",
            handoff="从供桌旁转身看向门口",
            dialogue="「谁在那里？」",
            speaker="女主",
        ),
    ))

    shot = plan["shots"][0]
    assert shot["action"] == "推门进屋"
    assert shot["entry_state"] == "站在门外，手扶门框"
    assert shot["exit_state"] == "已进屋，站在供桌旁"
    assert shot["handoff"] == "从供桌旁转身看向门口"
    assert shot["dialogue"] == "「谁在那里？」"
    assert shot["speaker"] == "女主"


def test_scene_plan_defaults_new_fields_to_empty_string():
    plan = normalize_scene_plan(_scene_plan(_shot("S01")))
    shot = plan["shots"][0]
    for key in ("action", "entry_state", "exit_state", "handoff", "dialogue", "speaker"):
        assert shot[key] == ""


def test_continuity_report_flags_broken_chain():
    report = build_continuity_report([
        {
            "shot_id": "S01", "duration_seconds": 4, "action": "推门进屋",
            "entry_state": "站在门外，手扶门框", "exit_state": "已进屋，站在供桌旁",
            "handoff": "从供桌旁转身看向门口", "video_prompt": "角色推门进屋走到供桌旁",
        },
        {
            "shot_id": "S02", "duration_seconds": 3, "action": "推门进屋",
            "entry_state": "停在院子里抬头看天", "exit_state": "转身离开",
            "handoff": "", "video_prompt": "角色站在院中抬头",
            "dialogue": "这是一段非常长的台词，长到三秒钟根本念不完，必须拆成两个镜头才行",
        },
    ])

    kinds = {(issue["shot_id"], issue["kind"]) for issue in report["issues"]}
    assert ("S02", "state_mismatch") in kinds
    assert ("S02", "repeated_action") in kinds
    assert ("S02", "action_missing_in_prompt") in kinds
    assert ("S02", "dialogue_overflow") in kinds
    # S01 的 handoff 是齐的，不该被误报
    assert not any(shot == "S01" and kind == "missing_handoff" for shot, kind in kinds)
    assert report["status"] == "warn"


def test_continuity_report_passes_linked_shots():
    report = build_continuity_report([
        {
            "shot_id": "S01", "duration_seconds": 4, "action": "推门进屋",
            "entry_state": "站在门外，手扶门框", "exit_state": "已进屋，站在供桌旁",
            "handoff": "从供桌旁转身看向门口", "video_prompt": "角色推门进屋走到供桌旁",
        },
        {
            "shot_id": "S02", "duration_seconds": 4, "action": "从供桌旁转身看向门口",
            "entry_state": "已进屋，站在供桌旁", "exit_state": "看向门口，手按在供桌上",
            "handoff": "向门口迈出一步", "video_prompt": "角色从供桌旁转身看向门口",
        },
    ])

    assert report["status"] == "ok"
    assert report["issues"] == []
    assert report["linked_shots"] == 2


def test_speech_estimate_scales_with_rate():
    text = "这是一段二十个字的测试台词内容示例"
    slow = estimate_speech_seconds(text, 180)
    fast = estimate_speech_seconds(text, 300)
    assert slow > fast > 0
    assert estimate_speech_seconds("", 180) == 0.0


def _chain_service() -> WorkflowService:
    # _continuity_clause 只读项目数据，不需要真实 provider/store
    return WorkflowService.__new__(WorkflowService)


def _chain_project(mode: str) -> dict:
    shots = [
        {
            "shot_id": "S01", "action": "推门进屋",
            "entry_state": "站在门外", "exit_state": "已进屋，站在供桌旁",
            "handoff": "从供桌旁转身看向门口",
            "video_prompt": "角色推门进屋",
        },
        {
            "shot_id": "S02", "action": "从供桌旁转身看向门口",
            "entry_state": "已进屋，站在供桌旁", "exit_state": "看向门口",
            "handoff": "", "video_prompt": "角色转身看向门口",
        },
    ]
    return {
        "continuity_mode": mode,
        "workflow": {"video": {"shots": shots, "render_order": ["S01", "S02"]}},
    }


def test_chain_clause_carries_previous_exit_and_handoff():
    service = _chain_service()
    project = _chain_project("chain")
    shot = project["workflow"]["video"]["shots"][1]

    clause = service._continuity_clause(project, shot)
    assert "承接上一镜结尾" in clause
    assert "已进屋，站在供桌旁" in clause
    assert "从供桌旁转身看向门口" in clause
    assert "本镜主要动作" in clause


def test_cut_clause_still_links_story_but_words_differently():
    service = _chain_service()
    project = _chain_project("cut")
    shot = project["workflow"]["video"]["shots"][1]

    clause = service._continuity_clause(project, shot)
    assert "故事承接" in clause
    assert "已进屋，站在供桌旁" in clause


def test_first_shot_has_no_continuity_clause():
    service = _chain_service()
    project = _chain_project("chain")
    first = project["workflow"]["video"]["shots"][0]
    assert service._continuity_clause(project, first) == ""


def _narration_project(store: ProjectStore, assets: AssetStore, shots: list[dict]) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    clip = assets.save(b"fake mp4", ".mp4")
    video_shots = []
    scene_shots = []
    for item in shots:
        shot_id = item["shot_id"]
        video_shots.append({
            "shot_id": shot_id,
            "duration_seconds": 4,
            "voiceover": item.get("voiceover", ""),
            "dialogue": item.get("dialogue", ""),
            "speaker": item.get("speaker", ""),
            "video_prompt": f"镜头 {shot_id}",
            "video": {"status": "ready", "asset_url": clip},
        })
        scene_shots.append({
            "shot_id": shot_id, "duration_seconds": 4, "aspect_ratio": "16:9",
            "purpose": f"镜头 {shot_id}", "visual_description": "雨夜道观",
            "voiceover": item.get("voiceover", ""),
            "dialogue": item.get("dialogue", ""),
            "speaker": item.get("speaker", ""),
            "screen_text": "", "transition": "切入", "continuity": "保持夜色",
            "image_prompt": "雨夜道观", "video_prompt": f"镜头 {shot_id}",
            "negative_prompt": "",
        })
    ids = [shot["shot_id"] for shot in video_shots]
    return store.save({
        "id": "continuity-narration",
        "mode": "workflow",
        "track": "drama",
        "created_at": now,
        "updated_at": now,
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps({
                "shots": scene_shots,
                "edit_plan": {"sequence": ids, "pacing": "克制", "transitions": "切入"},
            }, ensure_ascii=False)},
            "video": {"shots": video_shots, "render_order": ids},
        },
    })


def test_narration_uses_per_speaker_voice(tmp_path):
    store = ProjectStore(tmp_path / "narration-voices.db")
    assets = AssetStore(tmp_path / "narration-voices-media")
    project = _narration_project(store, assets, [
        {"shot_id": "S01", "voiceover": "夜色沉了下来", "speaker": "旁白"},
        {"shot_id": "S02", "dialogue": "「谁在那里？」", "speaker": "女主"},
    ])
    calls: list[tuple[str, str]] = []

    def fake_synth(text: str, voice: str, target: Path) -> None:
        calls.append((text, voice))
        target.write_bytes(b"RIFF" + b"\x00" * 256)

    def fake_runner(command, **kwargs):
        if list(command[1:3]) == ["-v", "?"]:
            return subprocess.CompletedProcess(
                command, 0,
                "Tingting             zh_CN    # 你好\nMeijia               zh_TW    # 你好\n",
                "",
            )
        return subprocess.CompletedProcess(
            command, 0, "", "Duration: 00:00:02.50, start: 0.000000, bitrate: 500 kb/s\n"
        )

    service = NarrationService(store, assets, synthesizer=fake_synth, runner=fake_runner)
    updated = service.generate(project["id"], voice_map={"旁白": "Tingting", "女主": "Meijia"})

    narration = updated["workflow"]["narration"]
    assert narration["voice_map"] == {"旁白": "Tingting", "女主": "Meijia"}
    assert narration["shots"]["S01"]["voice"] == "Tingting"
    assert narration["shots"]["S02"]["voice"] == "Meijia"
    assert narration["shots"]["S02"]["speaker"] == "女主"
    assert narration["shots"]["S02"]["voice_mapped"] is True
    # speakable_text 会剥掉引号，只念台词本身
    assert narration["shots"]["S02"]["text"] == "谁在那里？"
    assert narration["shots"]["S02"]["dialogue"] == "谁在那里？"
    assert {voice for _, voice in calls} == {"Tingting", "Meijia"}


def test_narration_rejects_voice_map_with_unavailable_voice(tmp_path):
    store = ProjectStore(tmp_path / "narration-bad-map.db")
    assets = AssetStore(tmp_path / "narration-bad-map-media")
    project = _narration_project(store, assets, [
        {"shot_id": "S01", "voiceover": "夜色沉了下来", "speaker": "旁白"},
    ])

    def fake_runner(command, **kwargs):
        if list(command[1:3]) == ["-v", "?"]:
            return subprocess.CompletedProcess(command, 0, "Tingting             zh_CN    # 你好\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    service = NarrationService(
        store, assets, synthesizer=lambda *args: None, runner=fake_runner,
    )
    with pytest.raises(NarrationError) as error:
        service.generate(project["id"], voice_map={"旁白": "GhostVoice"})
    assert error.value.status_code == 422
    assert "GhostVoice" in str(error.value)


def test_assembly_normalizes_loudness_and_fades_segments(tmp_path):
    store = ProjectStore(tmp_path / "assembly-loudness.db")
    assets = AssetStore(tmp_path / "assembly-loudness-media")
    now = datetime.now(timezone.utc).isoformat()
    urls = [assets.save(b"fake clip", ".mp4") for _ in range(2)]
    shots = [
        {"shot_id": f"S{index:02d}", "video_prompt": f"镜头 {index}",
         "video": {"status": "ready", "asset_url": url}}
        for index, url in enumerate(urls, start=1)
    ]
    ids = [shot["shot_id"] for shot in shots]
    project = store.save({
        "id": "assembly-loudness",
        "mode": "workflow",
        "track": "drama",
        "created_at": now,
        "updated_at": now,
        "brief": {"output_transition": "cut"},
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps({
                "shots": [
                    {"shot_id": shot_id, "duration_seconds": 2, "aspect_ratio": "16:9",
                     "purpose": "", "visual_description": "", "voiceover": "",
                     "screen_text": "", "transition": "切入", "continuity": "",
                     "image_prompt": "x", "video_prompt": "x", "negative_prompt": ""}
                    for shot_id in ids
                ],
                "edit_plan": {"sequence": ids},
            }, ensure_ascii=False)},
            "video": {"shots": shots, "render_order": ids},
        },
    })

    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")
    pending = [2.0, 2.0]
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        diagnostic = (
            f"Duration: 00:00:{seconds:05.2f}, start: 0.000000, bitrate: 500 kb/s\n"
            " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n"
            " Stream #0:1: Audio: aac, 48000 Hz, stereo\n"
        )
        return subprocess.CompletedProcess(command, 0, "", diagnostic)

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(ffmpeg), runner=fake_runner)
    assembled = service.assemble(project["id"])
    final = assembled["workflow"]["video"]["final_video"]
    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)

    assert "loudnorm=I=-16:TP=-1.5:LRA=11" in graph
    assert "afade=t=in:st=0:d=0.060" in graph
    assert "afade=t=out:st=1.940:d=0.060" in graph
    assert final["audio_loudness"]["target_lufs"] == -16.0
    assert final["audio_loudness"]["shot_fade_seconds"] == 0.06
    assert final["duration_seconds"] == 4.0


class _FakeStore:
    def __init__(self, project: dict):
        self.project = project

    def get(self, project_id: str):
        return self.project if self.project.get("id") == project_id else None

    def save(self, project: dict):
        self.project = project
        return project


def test_editing_scene_content_stores_continuity_report():
    project = {
        "id": "store-report",
        "mode": "workflow",
        "track": "drama",
        "active_stage": "scenes",
        "workflow": {
            "scenes": {"status": "ready", "content": "{}"},
            "video": {"shots": []},
        },
    }
    service = WorkflowService.__new__(WorkflowService)
    service.store = _FakeStore(project)
    service._video_generation_cap = lambda: None

    content = _scene_plan(
        _shot(
            "S01", action="推门进屋",
            entry_state="站在门外", exit_state="已进屋，站在供桌旁",
            handoff="从供桌旁转身看向门口",
            video_prompt="角色推门进屋走到供桌旁",
        ),
        _shot(
            "S02", action="推门进屋",
            entry_state="停在院子里", exit_state="转身离开",
            handoff="", video_prompt="角色站在院中",
        ),
    )
    updated = service.update_content(project["id"], "scenes", content)

    report = updated["workflow"]["scenes"]["continuity_report"]
    assert report["status"] == "warn"
    # 两镜都写了起止状态，所以都算「有完整起止」，问题出在对不上
    assert report["linked_shots"] == 2
    kinds = {(issue["shot_id"], issue["kind"]) for issue in report["issues"]}
    assert ("S02", "state_mismatch") in kinds
    assert ("S02", "repeated_action") in kinds
    # 新字段必须真正落进镜头记录，而不只是存在报告里
    assert updated["workflow"]["scenes"]["shots"][1]["entry_state"] == "停在院子里"
