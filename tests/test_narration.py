from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.providers.media import AssetStore
from app.services.narration import NarrationError, NarrationService, speakable_text
from app.services.video_assembly import VideoAssemblyService
from app.store import ProjectStore


def _project(store: ProjectStore, assets: AssetStore, *, voiceovers: list[str]) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    clip = assets.save(b"fake mp4", ".mp4")
    shots = []
    scene_shots = []
    for index, voiceover in enumerate(voiceovers, start=1):
        shot_id = f"S{index:02d}"
        shots.append({
            "shot_id": shot_id,
            "duration_seconds": 4,
            "voiceover": voiceover,
            "video_prompt": f"镜头 {index}",
            "video": {"status": "ready", "asset_url": clip},
        })
        scene_shots.append({
            "shot_id": shot_id, "duration_seconds": 4, "aspect_ratio": "16:9",
            "purpose": f"镜头 {index}", "visual_description": "雨夜道观",
            "voiceover": voiceover, "screen_text": "", "transition": "切入",
            "continuity": "保持夜色", "image_prompt": "雨夜道观",
            "video_prompt": f"镜头 {index}", "negative_prompt": "",
        })
    ids = [shot["shot_id"] for shot in shots]
    return store.save({
        "id": "narration-project",
        "mode": "workflow",
        "track": "drama",
        "created_at": now,
        "updated_at": now,
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps({
                "shots": scene_shots,
                "edit_plan": {"sequence": ids, "pacing": "克制", "transitions": "切入"},
            }, ensure_ascii=False)},
            "video": {"shots": shots, "render_order": ids},
        },
    })


def test_speakable_text_drops_sfx_and_stage_directions():
    assert speakable_text("[SFX] 低频心跳声 + 极轻微金属共鸣音") == ""
    assert speakable_text("[SFX] 沉闷钟声三响；之后骤静\n无对白") == ""
    assert speakable_text("") == ""
    assert speakable_text("柳清漪（压低，试探）：「昨夜那道金光……是你？」") == "昨夜那道金光……是你？"
    assert speakable_text(
        "苍老声音（带混响）：「残卷已认主。」\n陆沉（压低急促）：「谁在说话？」"
    ) == "残卷已认主。 谁在说话？"


def test_narration_service_synthesizes_only_shots_with_dialogue(tmp_path):
    store = ProjectStore(tmp_path / "narration.db")
    assets = AssetStore(tmp_path / "media")
    project = _project(store, assets, voiceovers=["", "「谁在说话？」", "[SFX] 钟声"])

    def fake_synth(text: str, voice: str, target: Path) -> None:
        assert text == "谁在说话？"
        assert voice == "Tingting"
        target.write_bytes(b"RIFF" + b"\x00" * 256)

    def fake_runner(command, **kwargs):
        assert "-i" in command
        return subprocess.CompletedProcess(
            command, 0, "",
            "Duration: 00:00:02.50, start: 0.000000, bitrate: 256 kb/s\n"
            " Stream #0:0: Audio: pcm_s16le, 48000 Hz, mono\n",
        )

    service = NarrationService(store, assets, synthesizer=fake_synth, runner=fake_runner)
    updated = service.generate(project["id"])
    narration = updated["workflow"]["narration"]
    assert narration["provider"] == "macos_say"
    assert narration["shot_count"] == 1
    assert list(narration["shots"]) == ["S02"]
    entry = narration["shots"]["S02"]
    assert entry["duration_seconds"] == 2.5
    assert entry["shot_seconds"] == 4.0
    assert entry["source"] == "macos_say"
    assert Path(assets.directory / Path(urlsplit(entry["asset_url"]).path).name).is_file()
    assert [item["shot_id"] for item in narration["skipped"]] == ["S01", "S03"]
    assert narration["overflow"] == []


def test_narration_service_rejects_project_without_speakable_lines(tmp_path):
    store = ProjectStore(tmp_path / "narration-empty.db")
    assets = AssetStore(tmp_path / "media-empty")
    project = _project(store, assets, voiceovers=["[SFX] 雨声", "无对白"])

    service = NarrationService(store, assets, synthesizer=lambda *args: None)
    with pytest.raises(NarrationError) as error:
        service.generate(project["id"])
    assert error.value.status_code == 422
    assert "旁白" in str(error.value)


def test_assembly_mixes_narration_into_each_shot(tmp_path):
    store = ProjectStore(tmp_path / "assembly-narration.db")
    assets = AssetStore(tmp_path / "assembly-narration-media")
    project = _project(store, assets, voiceovers=["「第一句。」", "「第二句。」"])
    narration_url = assets.save(b"RIFF" + b"\x00" * 256, ".wav")
    project["workflow"]["narration"] = {
        "provider": "macos_say",
        "shots": {
            "S01": {"asset_url": narration_url, "duration_seconds": 2.0, "text": "第一句。"},
            "S02": {"asset_url": narration_url, "duration_seconds": 2.4, "text": "第二句。"},
        },
        "overflow": [{"shot_id": "S02", "narration": 4.5, "shot": 4.0}],
    }
    store.save(project)
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        input_path = Path(command[command.index("-i") + 1])
        if input_path.suffix == ".wav":
            return subprocess.CompletedProcess(
                command, 0, "",
                "Duration: 00:00:02.40, start: 0.000000, bitrate: 256 kb/s\n"
                " Stream #0:0: Audio: pcm_s16le, 48000 Hz, mono\n",
            )
        if input_path.name == "assembled.mp4":
            return subprocess.CompletedProcess(
                command, 0, "",
                "Duration: 00:00:08.00, start: 0.000000, bitrate: 500 kb/s\n"
                " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n",
            )
        return subprocess.CompletedProcess(
            command, 0, "",
            "Duration: 00:00:04.00, start: 0.000000, bitrate: 500 kb/s\n"
            " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n",
        )

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(ffmpeg), runner=fake_runner)
    assembled = service.assemble(project["id"])
    final_video = assembled["workflow"]["video"]["final_video"]
    assert final_video["narration_shots"] == ["S01", "S02"]
    assert final_video["narration_provider"] == "macos_say"
    assert final_video["narration_overflow"] == [{"shot_id": "S02", "narration": 4.5, "shot": 4.0}]
    # 旁白 2.4 秒短于 4 秒镜头：不需要延长画面
    assert final_video["narration_holds"] == []

    render = next(command for command in commands if "-filter_complex" in command)
    graph = render[render.index("-filter_complex") + 1]
    # 两段旁白作为额外输入，且每镜音轨来自旁白而不是 anullsrc
    assert render.count("-i") == 4
    assert "[2:a:0]aresample=48000" in graph
    assert "[3:a:0]aresample=48000" in graph
    assert "anullsrc" not in graph


def test_narration_rejects_near_silent_synthesis(tmp_path):
    store = ProjectStore(tmp_path / "narration-silent.db")
    assets = AssetStore(tmp_path / "media-silent")
    project = _project(store, assets, voiceovers=["「残卷已认主。」"])

    def fake_synth(text: str, voice: str, target: Path) -> None:
        # 英文音色念中文时的典型结果：几乎没声音
        target.write_bytes(b"RIFF" + b"\x00" * 256)

    def fake_runner(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 0, "",
            "Duration: 00:00:00.016, start: 0.000000, bitrate: 256 kb/s\n"
            " Stream #0:0: Audio: pcm_s16le, 48000 Hz, mono\n",
        )

    service = NarrationService(store, assets, synthesizer=fake_synth, runner=fake_runner)
    with pytest.raises(NarrationError) as error:
        service.generate(project["id"])
    assert error.value.status_code == 502
    assert "几乎无声" in str(error.value)


def test_assembly_extends_shot_instead_of_cutting_narration(tmp_path):
    store = ProjectStore(tmp_path / "assembly-extend.db")
    assets = AssetStore(tmp_path / "assembly-extend-media")
    project = _project(store, assets, voiceovers=["「这一句有六秒钟。」", ""])
    narration_url = assets.save(b"RIFF" + b"\x00" * 256, ".wav")
    project["workflow"]["narration"] = {
        "provider": "macos_say",
        "shots": {"S01": {"asset_url": narration_url, "duration_seconds": 6.0, "text": "这一句有六秒钟。"}},
        "overflow": [{
            "shot_id": "S01", "narration": 6.0, "shot": 4.0,
            "required_shot_seconds": 6.0, "handled_by": "video_hold",
        }],
    }
    store.save(project)
    narration_path = assets.directory / Path(urlsplit(narration_url).path).name
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        input_path = Path(command[command.index("-i") + 1])
        if input_path.name == "assembled.mp4":
            duration = "00:00:10.00"
        elif input_path == narration_path:
            return subprocess.CompletedProcess(
                command, 0, "",
                "Duration: 00:00:06.00, start: 0.000000, bitrate: 256 kb/s\n"
                " Stream #0:0: Audio: pcm_s16le, 48000 Hz, mono\n",
            )
        else:
            duration = "00:00:04.00"
        return subprocess.CompletedProcess(
            command, 0, "",
            f"Duration: {duration}, start: 0.000000, bitrate: 500 kb/s\n"
            " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n",
        )

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(ffmpeg), runner=fake_runner)
    assembled = service.assemble(project["id"])
    final_video = assembled["workflow"]["video"]["final_video"]
    # 画面被延长 2 秒，成片总时长 6 + 4 = 10 秒
    assert final_video["duration_seconds"] == 10.0
    assert final_video["narration_holds"] == [{
        "shot_id": "S01", "clip_seconds": 4.0, "narration_seconds": 6.0, "extended_seconds": 2.0,
    }]
    graph = next(c for c in commands if "-filter_complex" in c)
    graph = graph[graph.index("-filter_complex") + 1]
    # 定格末帧延长，且旁白音轨按 6 秒保留、没有被裁到 4 秒
    assert "tpad=stop_mode=clone:stop_duration=2.000" in graph
    assert "[2:a:0]aresample=48000" in graph and "atrim=duration=6.000" in graph
    assert "atrim=duration=4.000" not in graph.split("[2:a:0]")[1].split(";")[0]
