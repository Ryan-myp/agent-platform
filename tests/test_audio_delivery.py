from __future__ import annotations

import hashlib
import json
import subprocess
from urllib.parse import urlsplit
from datetime import datetime, timezone
from pathlib import Path

from app.providers.media import AssetStore
from app.services.narration import NarrationService
from app.services.video_assembly import VideoAssemblyService
from app.store import ProjectStore


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scene_shot(shot_id: str, **extra) -> dict:
    base = {
        "shot_id": shot_id,
        "duration_seconds": 4,
        "aspect_ratio": "16:9",
        "purpose": "",
        "visual_description": "",
        "voiceover": "",
        "screen_text": "",
        "dialogue": "",
        "speaker": "",
        "transition": "切入",
        "continuity": "",
        "image_prompt": "x",
        "video_prompt": "x",
        "negative_prompt": "",
    }
    base.update(extra)
    return base


def _assembly_project(store: ProjectStore, assets: AssetStore, *, brief: dict | None = None,
                      scene_shots: list[dict] | None = None) -> dict:
    urls = [assets.save(b"fake clip", ".mp4") for _ in range(2)]
    shots = [
        {"shot_id": f"S{index:02d}", "video_prompt": f"镜头 {index}",
         "video": {"status": "ready", "asset_url": url}}
        for index, url in enumerate(urls, start=1)
    ]
    ids = [shot["shot_id"] for shot in shots]
    scenes = scene_shots or [_scene_shot(shot_id) for shot_id in ids]
    return store.save({
        "id": "audio-delivery",
        "mode": "workflow",
        "track": "drama",
        "created_at": _now(),
        "updated_at": _now(),
        "brief": {"output_transition": "cut", **(brief or {})},
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps(
                {"shots": scenes, "edit_plan": {"sequence": ids}}, ensure_ascii=False)},
            "video": {"shots": shots, "render_order": ids},
        },
    })


def _fake_ffmpeg(tmp_path: Path):
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")
    return ffmpeg


def _standard_diagnostic(seconds: float) -> str:
    return (
        f"Duration: 00:00:{seconds:05.2f}, start: 0.000000, bitrate: 500 kb/s\n"
        " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n"
        " Stream #0:1: Audio: aac, 48000 Hz, stereo\n"
    )


def test_subtitles_include_dialogue_and_end_with_the_spoken_line():
    project = {
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    _scene_shot("S01", dialogue="「谁在那里？」"),
                    _scene_shot("S02", voiceover="雨停了，屋檐还在滴水。"),
                ], "edit_plan": {}}, ensure_ascii=False),
            },
            "narration": {"shots": {
                "S01": {"duration_seconds": 1.6},
                "S02": {"duration_seconds": 2.0},
            }},
        },
    }

    cues = VideoAssemblyService._subtitle_cues(project, {})

    assert [cue["text"] for cue in cues] == ["「谁在那里？」", "雨停了，屋檐还在滴水。"]
    # 台词念完就收字幕：1.6 秒 + 0.6 秒余量，而不是铺满 4 秒镜头
    assert cues[0]["start"] == 0.0
    assert cues[0]["end"] == 2.2
    assert cues[1]["start"] == 4.0
    assert cues[1]["end"] == 6.6


def test_screen_text_keeps_full_shot_while_voiceover_cue_ends_with_speech():
    project = {
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    _scene_shot("S01", voiceover="夜色沉了下来", screen_text="长安 · 亥时"),
                ], "edit_plan": {}}, ensure_ascii=False),
            },
            "narration": {"shots": {"S01": {"duration_seconds": 1.2}}},
        },
    }

    cues = VideoAssemblyService._subtitle_cues(project, {})

    # 屏幕文字属于画面内信息，独占一条铺满整镜；旁白条念完即收
    assert [cue["kind"] for cue in cues] == ["voiceover", "screen"]
    assert round(cues[0]["end"], 3) == 1.8
    assert cues[1]["start"] == 0.0
    assert cues[1]["end"] == 4.0
    assert cues[1]["text"] == "长安 · 亥时"


def test_dialogue_and_voiceover_split_into_two_timed_cues():
    project = {
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    _scene_shot("S01", dialogue="谁在那里？", speaker="女主", voiceover="雨停了，屋檐还在滴水。"),
                ], "edit_plan": {}}, ensure_ascii=False),
            },
            "narration": {"shots": {"S01": {"duration_seconds": 4.0}}},
        },
    }

    cues = VideoAssemblyService._subtitle_cues(project, {})

    # 同一镜里台词与旁白是先后念的，不能合并成一条同时显示
    assert [cue["kind"] for cue in cues] == ["dialogue", "voiceover"]
    assert cues[0]["text"] == "女主：谁在那里？"
    assert cues[0]["start"] == 0.0
    assert 0.8 <= cues[0]["end"] <= 2.0
    assert cues[1]["start"] >= cues[0]["start"] + 0.6
    assert cues[1]["end"] <= 4.0
    assert cues[1]["end"] > cues[1]["start"]


def test_subtitle_canvas_and_font_follow_aspect_ratio():
    portrait = VideoAssemblyService._render_ass([], 1080, 1920)
    landscape = VideoAssemblyService._render_ass([], 1920, 1080)

    assert VideoAssemblyService._subtitle_canvas({"brief": {"output_aspect_ratio": "9:16"}}) == (1080, 1920)
    assert VideoAssemblyService._subtitle_canvas({"brief": {"output_aspect_ratio": "16:9"}}) == (1920, 1080)
    assert "PlayResX: 1080" in portrait and "PlayResY: 1920" in portrait
    assert "PingFang SC,96," in portrait
    assert "PingFang SC,56," in landscape


def test_portrait_long_line_wraps_inside_frame_width():
    text = "雨停了，屋檐还在滴水，巷子里的灯一盏一盏亮起来，远处传来更鼓声。"
    wrapped = VideoAssemblyService._wrap_subtitle(text, 1080, 1920, 96, 65)
    lines = wrapped.split("\n")

    assert len(lines) >= 2
    # (1080 - 2*65) / 96 = 9 字：竖屏不超出安全边距
    assert all(len(line) <= 9 for line in lines)
    assert "".join(lines).replace(" ", "") == text
    assert any(line.endswith("了，") or line.endswith("。") for line in lines)


def test_shot_sfx_volume_can_be_overridden_per_shot(tmp_path):
    store = ProjectStore(tmp_path / "shot-sfx-volume.db")
    assets = AssetStore(tmp_path / "shot-sfx-volume-media")
    rain = tmp_path / "rain-loop.wav"
    rain.write_bytes(b"RIFF" + b"\x00" * 128)
    project = _assembly_project(store, assets, scene_shots=[_scene_shot("S01", sfx="雨声", sfx_volume=0.7)])
    pending = [2.0, 2.0]
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: rain if track_id == "rain" else None,
        sfx_catalog=lambda: [{"id": "rain", "name": "雨声.wav", "filename": "雨声.wav"}],
    )
    assembled = service.assemble(project["id"])

    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    entry = assembled["workflow"]["video"]["final_video"]["shot_sfx"][0]

    assert "volume=0.700" in graph
    assert entry["volume"] == 0.7


def test_shot_sfx_volume_zero_mutes_the_shot_without_mixing(tmp_path):
    store = ProjectStore(tmp_path / "shot-sfx-mute.db")
    assets = AssetStore(tmp_path / "shot-sfx-mute-media")
    rain = tmp_path / "rain-loop.wav"
    rain.write_bytes(b"RIFF" + b"\x00" * 128)
    project = _assembly_project(store, assets, scene_shots=[_scene_shot("S01", sfx="雨声", sfx_volume=0)])
    pending = [2.0, 2.0]
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: rain if track_id == "rain" else None,
        sfx_catalog=lambda: [{"id": "rain", "name": "雨声.wav", "filename": "雨声.wav"}],
    )
    assembled = service.assemble(project["id"])

    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    entry = assembled["workflow"]["video"]["final_video"]["shot_sfx"][0]

    assert "shotfx" not in graph
    assert entry["muted"] is True and entry["volume"] == 0.0


def test_assembly_mixes_ambient_track_before_loudnorm(tmp_path):
    store = ProjectStore(tmp_path / "ambient.db")
    assets = AssetStore(tmp_path / "ambient-media")
    ambience = tmp_path / "rain.wav"
    ambience.write_bytes(b"RIFF" + b"\x00" * 128)
    project = _assembly_project(store, assets, brief={"sfx_id": "rain", "sfx_volume": 0.5})

    commands: list[list[str]] = []
    pending = [2.0, 2.0]

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: ambience if track_id == "rain" else None,
    )
    assembled = service.assemble(project["id"])

    final = assembled["workflow"]["video"]["final_video"]
    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    assembly_command = next(item for item in commands if "-filter_complex" in item)

    assert "[sfxin]" in graph
    assert "volume=0.500" in graph
    assert graph.index("[aout]") < graph.index("[sfxin]")
    assert graph.index("[sfxin]") < graph.index("loudnorm=I=-16")
    # 循环的是环境声输入本身，而不是"最后一个输入"
    assert assembly_command.count("-stream_loop") == 1
    assert str(ambience) in assembly_command
    assert final["sfx"]["id"] == "rain"
    assert final["sfx"]["volume"] == 0.5


def test_assembly_quality_report_flags_black_loudness_and_peak(tmp_path):
    store = ProjectStore(tmp_path / "quality.db")
    assets = AssetStore(tmp_path / "quality-media")
    project = _assembly_project(store, assets)
    pending = [2.0, 2.0]

    def fake_runner(command, **kwargs):
        joined = " ".join(str(part) for part in command)
        if "-filter_complex" in command and "blackdetect" in joined:
            stderr = (
                "[blackdetect @ 0x1] black_start:0 black_end:1.5\n"
                "[silencedetect @ 0x2] silence_start: 2.0\n"
                "[silencedetect @ 0x2] silence_end: 4.5 | silence_duration: 2.5\n"
                "[Parsed_ebur128_0 @ 0x3] I:  -20.3 LUFS\n"
                "[Parsed_ebur128_0 @ 0x3] Peak:  -0.2 dBFS\n"
            )
            return subprocess.CompletedProcess(command, 0, "", stderr)
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner)
    assembled = service.assemble(project["id"])

    quality = assembled["workflow"]["video"]["final_video"]["quality"]
    codes = {item["code"] for item in quality["findings"]}
    assert quality["status"] == "warn"
    assert {"black_frames", "long_silence", "loudness_off_target", "true_peak_high"} <= codes
    assert quality["measured"]["loudness_lufs"] == -20.3
    assert quality["measured"]["true_peak_dbfs"] == -0.2
    assert quality["measured"]["black_seconds"] == 1.5


def _narration_project(store: ProjectStore, assets: AssetStore, shots: list[dict]):
    now = _now()
    clip = assets.save(b"fake mp4", ".mp4")
    video_shots = []
    scene_shots = []
    for item in shots:
        shot_id = item["shot_id"]
        video_shots.append({
            "shot_id": shot_id,
            "duration_seconds": item.get("duration_seconds", 4),
            "voiceover": item.get("voiceover", ""),
            "dialogue": item.get("dialogue", ""),
            "speaker": item.get("speaker", ""),
            "video_prompt": f"镜头 {shot_id}",
            "video": {"status": "ready", "asset_url": clip},
        })
        scene_shots.append(_scene_shot(
            shot_id,
            duration_seconds=item.get("duration_seconds", 4),
            voiceover=item.get("voiceover", ""),
            dialogue=item.get("dialogue", ""),
            speaker=item.get("speaker", ""),
        ))
    ids = [shot["shot_id"] for shot in video_shots]
    return store.save({
        "id": "narration-rate",
        "mode": "workflow",
        "track": "drama",
        "created_at": now,
        "updated_at": now,
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps(
                {"shots": scene_shots, "edit_plan": {"sequence": ids}}, ensure_ascii=False)},
            "video": {"shots": video_shots, "render_order": ids},
        },
    })


def test_narration_raises_rate_when_line_would_overflow_the_shot(tmp_path):
    store = ProjectStore(tmp_path / "narration-rate.db")
    assets = AssetStore(tmp_path / "narration-rate-media")
    long_line = "这是一句故意写得很长的旁白，为了验证语速会自动提高而不是让画面硬撑。"
    project = _narration_project(store, assets, [
        {"shot_id": "S01", "voiceover": long_line, "duration_seconds": 3},
        {"shot_id": "S02", "voiceover": "雨停了。", "duration_seconds": 4},
    ])

    def fake_synth(text: str, voice: str, target: Path) -> None:
        target.write_bytes(b"RIFF" + b"\x00" * 256)

    def fake_runner(command, **kwargs):
        if list(command[1:3]) == ["-v", "?"]:
            return subprocess.CompletedProcess(command, 0, "Tingting             zh_CN    # 你好\n", "")
        return subprocess.CompletedProcess(command, 0, "", "Duration: 00:00:02.50, start: 0.000000\n")

    service = NarrationService(store, assets, synthesizer=fake_synth, runner=fake_runner)
    updated = service.generate(project["id"], voice="Tingting", rate=180)

    first = updated["workflow"]["narration"]["shots"]["S01"]
    second = updated["workflow"]["narration"]["shots"]["S02"]
    assert first["rate"] > 180
    assert first["rate_adapted"] == {"from": 180, "to": first["rate"]}
    assert first["estimated_seconds"] > 3
    # 短句不该被顺手提速
    assert second["rate"] == 180
    assert "rate_adapted" not in second


def test_shot_level_sfx_is_delayed_to_the_shot_start(tmp_path):
    store = ProjectStore(tmp_path / "shot-sfx.db")
    assets = AssetStore(tmp_path / "shot-sfx-media")
    rain = tmp_path / "rain-loop.wav"
    rain.write_bytes(b"RIFF" + b"\x00" * 128)
    scenes = [_scene_shot("S01", sfx="雨声"), _scene_shot("S02", sfx="脚步")]
    project = _assembly_project(store, assets, scene_shots=scenes)

    commands: list[list[str]] = []
    pending = [2.0, 2.0]

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    footsteps = tmp_path / "steps.wav"
    footsteps.write_bytes(b"RIFF" + b"\x00" * 128)
    tracks = {"rain": rain, "steps": footsteps}
    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: tracks.get(track_id),
        sfx_catalog=lambda: [
            {"id": "rain", "name": "雨声.wav", "filename": "雨声.wav"},
            {"id": "steps", "name": "脚步.wav", "filename": "脚步.wav"},
        ],
    )
    assembled = service.assemble(project["id"])

    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    final = assembled["workflow"]["video"]["final_video"]

    # 第二镜从 2 秒开始（真实片段时长），音效必须 delay 到镜头起点而不是从头铺
    assert "adelay=2000|2000[shotfx1]" in graph.replace(" ", "")
    assert "volume=0.450" in graph
    assert [entry["shot_id"] for entry in final["shot_sfx"]] == ["S01", "S02"]
    assert final["shot_sfx"][1]["start_seconds"] == 2.0
    assert all(entry["matched"] for entry in final["shot_sfx"])


def test_unmatched_shot_sfx_is_recorded_but_not_mixed(tmp_path):
    store = ProjectStore(tmp_path / "shot-sfx-miss.db")
    assets = AssetStore(tmp_path / "shot-sfx-miss-media")
    project = _assembly_project(store, assets, scene_shots=[_scene_shot("S01", sfx="龙吟")])
    pending = [2.0, 2.0]

    def fake_runner(command, **kwargs):
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else 2.0
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: None,
        sfx_catalog=lambda: [{"id": "rain", "name": "雨声.wav"}],
    )
    assembled = service.assemble(project["id"])

    entry = assembled["workflow"]["video"]["final_video"]["shot_sfx"][0]
    assert entry["matched"] is False and entry["label"] == "龙吟"


def test_subtitles_label_speaker_and_style_dialogue_lines():
    project = {
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    _scene_shot("S01", dialogue="「谁在那里？」", speaker="女主"),
                    _scene_shot("S02", voiceover="雨停了", speaker="旁白"),
                ], "edit_plan": {}}, ensure_ascii=False),
            },
            "narration": {"shots": {"S01": {"duration_seconds": 1.6}, "S02": {"duration_seconds": 2.0}}},
        },
    }

    cues = VideoAssemblyService._subtitle_cues(project, {})
    ass = VideoAssemblyService._render_ass(cues)

    assert cues[0]["text"] == "女主：「谁在那里？」"
    assert cues[1]["text"] == "雨停了"
    assert "Style: Speaker," in ass
    assert "Style: Default," in ass
    assert "Speaker,女主," in ass
    assert "Default,旁白," in ass


def test_delivery_package_includes_subtitles(tmp_path):
    from app.services.delivery import DeliveryService

    store = ProjectStore(tmp_path / "delivery-subs.db")
    assets = AssetStore(tmp_path / "delivery-subs-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", dialogue="「谁在那里？」", speaker="女主"),
        _scene_shot("S02", voiceover="雨停了"),
    ])
    output = tmp_path / "delivery.zip"
    DeliveryService(store, assets).create_package(project["id"], output)

    import zipfile

    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        assert {"07-subtitles.srt", "07-subtitles.ass"} <= names
        assert "女主：「谁在那里？」" in archive.read("07-subtitles.srt").decode("utf-8")
        assert "07-subtitles" in archive.read("README.md").decode("utf-8")


def test_burning_skips_gracefully_when_no_ffmpeg_has_libass(tmp_path, monkeypatch):
    monkeypatch.setattr("imageio_ffmpeg.get_ffmpeg_exe", lambda: str(tmp_path / "missing-ffmpeg"))
    store = ProjectStore(tmp_path / "no-libass.db")
    assets = AssetStore(tmp_path / "no-libass-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", voiceover="雨停了"), _scene_shot("S02", voiceover="夜深了"),
    ])
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if list(command[1:3]) == ["-hide_banner", "-filters"]:
            return subprocess.CompletedProcess(command, 0, "Filters:\n T.. scale   V->V  Scale\n", "")
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else 2.0
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner)
    assembled = service.assemble(project["id"])

    final = assembled["workflow"]["video"]["final_video"]
    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    # 没有 libass 也不能让整片合成失败：跳过烧录、保留字幕文件、给出可读提示
    assert final["status"] == "ready"
    assert final["subtitles_burned"] is False
    assert final["subtitle_cue_count"] == 2
    assert "libass" in final["subtitle_warning"]
    assert "subtitles=filename=" not in graph


def test_subtitle_burn_falls_back_to_libass_capable_ffmpeg(tmp_path, monkeypatch):
    fallback = tmp_path / "imageio-ffmpeg"
    fallback.write_text("fallback binary", encoding="utf-8")
    monkeypatch.setattr("imageio_ffmpeg.get_ffmpeg_exe", lambda: str(fallback))
    store = ProjectStore(tmp_path / "libass-fallback.db")
    assets = AssetStore(tmp_path / "libass-fallback-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", voiceover="雨停了"), _scene_shot("S02", voiceover="夜深了"),
    ])
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if list(command[1:3]) == ["-hide_banner", "-filters"]:
            listing = (
                "Filters:\n .. subtitles  V->V  Render text\n"
                if str(command[0]) == str(fallback)
                else "Filters:\n T.. scale   V->V  Scale\n"
            )
            return subprocess.CompletedProcess(command, 0, listing, "")
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else 2.0
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner)
    assembled = service.assemble(project["id"])

    final = assembled["workflow"]["video"]["final_video"]
    assembly = next(item for item in commands if "-filter_complex" in item)
    graph = assembly[assembly.index("-filter_complex") + 1]
    # 主 FFmpeg 缺 libass 时换用带 libass 的构建，字幕照常烧录
    assert assembly[0] == str(fallback)
    assert "subtitles=filename=" in graph
    assert final["subtitles_burned"] is True
    assert final["subtitle_warning"] is None


def test_downloaded_subtitles_follow_narration_extended_timeline(tmp_path):
    store = ProjectStore(tmp_path / "timeline.db")
    assets = AssetStore(tmp_path / "timeline-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", voiceover="长旁白撑长了画面"), _scene_shot("S02", voiceover="短旁白"),
    ])
    for shot in project["workflow"]["video"]["shots"]:
        shot["video"]["duration_seconds"] = 4.0
    project["workflow"]["narration"] = {"shots": {
        "S01": {"duration_seconds": 4.64}, "S02": {"duration_seconds": 1.0},
    }}
    project = store.save(project)

    durations = VideoAssemblyService._timeline_durations(project)
    cues = VideoAssemblyService._subtitle_cues(project, durations)

    # 4.64 秒旁白把 4 秒画面撑到 4.667 秒（对齐 30fps），第二镜字幕必须跟着顺延
    assert round(durations["S01"], 3) == 4.667
    assert round(cues[1]["start"], 3) == 4.667

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(tmp_path / "ffmpeg"))
    srt = service.generate_subtitles(project["id"], "srt")
    assert "00:00:04,667 -->" in srt


def test_downloaded_subtitles_trim_back_to_planned_timeline(tmp_path):
    """付费模型每镜至少 5 秒：成片裁回计划时长后，下载的字幕也必须跟着裁。

    真实流程：计划 2 秒的镜头拿到 5.04 秒片段，成片按 2 秒裁；
    下载的 SRT 原来铺到 15.12 秒，第三条字幕永远看不到。
    """
    store = ProjectStore(tmp_path / "trim-timeline.db")
    assets = AssetStore(tmp_path / "trim-timeline-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", duration_seconds=2, voiceover="第一句"),
        _scene_shot("S02", duration_seconds=2, voiceover="第二句"),
    ])
    for shot in project["workflow"]["video"]["shots"]:
        shot["video"]["duration_seconds"] = 5.04
    project = store.save(project)

    durations = VideoAssemblyService._timeline_durations(project)
    assert round(durations["S01"], 3) == 2.0
    assert round(durations["S02"], 3) == 2.0

    cues = VideoAssemblyService._subtitle_cues(project, durations)
    assert round(cues[-1]["end"], 3) == 4.0

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(tmp_path / "ffmpeg"))
    srt = service.generate_subtitles(project["id"], "srt")
    assert "00:00:02,000 --> 00:00:04,000" in srt
    assert "00:00:10,080" not in srt


def test_multi_sfx_items_mix_with_individual_volumes(tmp_path):
    store = ProjectStore(tmp_path / "multi-sfx.db")
    assets = AssetStore(tmp_path / "multi-sfx-media")
    rain = tmp_path / "rain.wav"
    rain.write_bytes(b"RIFF" + b"\x00" * 128)
    steps = tmp_path / "steps.wav"
    steps.write_bytes(b"RIFF" + b"\x00" * 128)
    project = _assembly_project(store, assets, scene_shots=[_scene_shot("S01", sfx=[
        {"label": "雨声", "volume": 0.3}, {"label": "脚步", "volume": 0.7},
    ])])
    commands: list[list[str]] = []
    pending = [2.0, 2.0]

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    tracks = {"rain": rain, "steps": steps}
    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner,
        sfx_lookup=lambda track_id: tracks.get(track_id),
        sfx_catalog=lambda: [
            {"id": "rain", "name": "雨声.wav", "filename": "雨声.wav"},
            {"id": "steps", "name": "脚步.wav", "filename": "脚步.wav"},
        ],
    )
    assembled = service.assemble(project["id"])

    graph = next(item[item.index("-filter_complex") + 1] for item in commands if "-filter_complex" in item)
    entries = assembled["workflow"]["video"]["final_video"]["shot_sfx"]

    # 同一镜两个音效各用自己的音量，铺在同一起点
    assert "volume=0.300" in graph and "volume=0.700" in graph
    assert "[shotfx0]" in graph and "[shotfx0_1]" in graph
    assert [entry["label"] for entry in entries] == ["雨声", "脚步"]
    assert [entry["volume"] for entry in entries] == [0.3, 0.7]
    assert all(entry["start_seconds"] == 0.0 for entry in entries)


def test_narration_segments_give_exact_subtitle_windows():
    project = {
        "workflow": {
            "scenes": {
                "status": "approved",
                "content": json.dumps({"shots": [
                    _scene_shot("S01", dialogue="谁在那里？", speaker="女主", voiceover="雨停了，屋檐还在滴水。"),
                ], "edit_plan": {}}, ensure_ascii=False),
            },
            "narration": {"shots": {"S01": {
                "duration_seconds": 3.62,
                "segments": [
                    {"kind": "dialogue", "text": "谁在那里？", "start_seconds": 0.0, "duration_seconds": 1.5},
                    {"kind": "voiceover", "text": "雨停了，屋檐还在滴水。", "start_seconds": 1.62, "duration_seconds": 2.0},
                ],
            }}},
        },
    }

    cues = VideoAssemblyService._subtitle_cues(project, {})

    # 用分段实测起止，而不是按字数估比例
    assert [cue["kind"] for cue in cues] == ["dialogue", "voiceover"]
    assert cues[0]["start"] == 0.0 and round(cues[0]["end"], 2) == 1.75
    assert round(cues[1]["start"], 2) == 1.62
    assert round(cues[1]["end"], 2) == 3.87


def test_narration_synthesizes_dialogue_and_voiceover_separately(tmp_path):
    store = ProjectStore(tmp_path / "segments.db")
    assets = AssetStore(tmp_path / "segments-media")
    project = _narration_project(store, assets, [
        {"shot_id": "S01", "dialogue": "谁在那里？", "speaker": "女主",
         "voiceover": "雨停了，屋檐还在滴水。", "duration_seconds": 4},
    ])

    def fake_synth(text: str, voice: str, target: Path) -> None:
        target.write_bytes(b"RIFF" + b"\x00" * 256)

    def fake_runner(command, **kwargs):
        joined = " ".join(str(part) for part in command)
        if list(command[1:3]) == ["-v", "?"]:
            return subprocess.CompletedProcess(command, 0, "Tingting             zh_CN    # 你好\n", "")
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"RIFF" + b"\x00" * 256)
            return subprocess.CompletedProcess(command, 0, "", "")
        if "part-0.wav" in joined:
            return subprocess.CompletedProcess(command, 0, "", "Duration: 00:00:01.50, start: 0.000000\n")
        if "part-1.wav" in joined:
            return subprocess.CompletedProcess(command, 0, "", "Duration: 00:00:02.00, start: 0.000000\n")
        return subprocess.CompletedProcess(command, 0, "", "Duration: 00:00:03.62, start: 0.000000\n")

    service = NarrationService(store, assets, synthesizer=fake_synth, runner=fake_runner)
    updated = service.generate(project["id"], voice="Tingting", rate=180)

    entry = updated["workflow"]["narration"]["shots"]["S01"]
    assert [item["kind"] for item in entry["segments"]] == ["dialogue", "voiceover"]
    assert [item["duration_seconds"] for item in entry["segments"]] == [1.5, 2.0]
    assert entry["segments"][1]["start_seconds"] == 1.62
    assert entry["duration_seconds"] == 3.62


def test_screen_text_uses_top_style_to_avoid_overlapping_dialogue():
    cues = [
        {"start": 0, "end": 4, "text": "长安 · 亥时", "kind": "screen", "speaker": ""},
        {"start": 0, "end": 2, "text": "女主：谁在那里？", "kind": "dialogue", "speaker": "女主"},
    ]
    ass = VideoAssemblyService._render_ass(cues, 1080, 1920)
    screen_style = next(line for line in ass.splitlines() if line.startswith("Style: Screen"))

    assert screen_style.split(",")[18] == "8"  # Alignment 8 = 顶部居中
    assert any(line.startswith("Dialogue: ") and ",Screen," in line for line in ass.splitlines())
    assert any(line.startswith("Dialogue: ") and ",Speaker," in line for line in ass.splitlines())


def test_delivery_prefers_final_video_subtitle_snapshot(tmp_path):
    from app.services.delivery import DeliveryService

    store = ProjectStore(tmp_path / "snapshot.db")
    assets = AssetStore(tmp_path / "snapshot-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", dialogue="「谁在那里？」", speaker="女主"),
        _scene_shot("S02", voiceover="雨停了"),
    ])
    project["workflow"]["video"]["final_video"] = {
        "status": "ready",
        "subtitle_cues": [{"start": 0.0, "end": 2.0, "text": "快照台词", "kind": "dialogue", "speaker": "女主"}],
    }
    store.save(project)
    output = tmp_path / "snapshot.zip"
    DeliveryService(store, assets).create_package(project["id"], output)

    import zipfile

    with zipfile.ZipFile(output) as archive:
        srt = archive.read("07-subtitles.srt").decode("utf-8")
    assert "快照台词" in srt
    assert "谁在那里" not in srt


def test_subtitle_wrap_uses_ascii_narrow_units():
    text = "The quick brown fox jumps over the lazy dog again and again."
    wrapped = VideoAssemblyService._wrap_subtitle(text, 1080, 1920, 96, 65)
    lines = wrapped.split("\n")
    available = 1080 - 2 * 65

    assert len(lines) >= 2
    assert all(VideoAssemblyService._text_units(line) * 96 <= available for line in lines)
    # 按字数断行会让英文每行只有 9 个字符；按字宽应能放下更多
    assert max(len(line) for line in lines) > 9


def test_libass_probe_uses_filter_help_before_relying_on_filter_list(tmp_path, monkeypatch):
    monkeypatch.setattr("imageio_ffmpeg.get_ffmpeg_exe", lambda: str(tmp_path / "missing-ffmpeg"))
    store = ProjectStore(tmp_path / "libass-help.db")
    assets = AssetStore(tmp_path / "libass-help-media")
    project = _assembly_project(store, assets, scene_shots=[
        _scene_shot("S01", voiceover="雨停了"), _scene_shot("S02", voiceover="夜深了"),
    ])
    commands: list[list[str]] = []

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if list(command[1:4]) == ["-hide_banner", "-h", "filter=subtitles"]:
            return subprocess.CompletedProcess(command, 0, "Unknown filter 'subtitles'.\n", "")
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else 2.0
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner)
    assembled = service.assemble(project["id"])

    final = assembled["workflow"]["video"]["final_video"]
    # -h filter=subtitles 已能判定缺失，不必再拉整份滤镜清单
    assert not any(list(command[1:3]) == ["-hide_banner", "-filters"] for command in commands)
    assert final["subtitles_burned"] is False
    assert "libass" in final["subtitle_warning"]


def test_loudness_correction_keeps_size_and_hash_in_sync(tmp_path):
    """响度校正会原地替换成片：size_bytes / sha256 必须取自校正后的文件。

    回归来源：真实 10 秒成片记录 size_bytes 2,019,644，磁盘实际 2,099,218，
    交付校验据此把成片误判为「不是当前版本」。
    """
    store = ProjectStore(tmp_path / "size-sync.db")
    assets = AssetStore(tmp_path / "size-sync-media")
    project = _assembly_project(store, assets)
    pending = [2.0, 2.0]
    corrected = b"\x00\x00\x00\x18ftypisom" + b"y" * 4096

    def fake_runner(command, **kwargs):
        joined = " ".join(str(part) for part in command)
        if "-filter_complex" in command and "blackdetect" in joined:
            stderr = (
                "[Parsed_ebur128_0 @ 0x3] I:  -20.3 LUFS\n"
                "[Parsed_ebur128_0 @ 0x3] Peak:  -2.0 dBFS\n"
            )
            return subprocess.CompletedProcess(command, 0, "", stderr)
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        if "-af" in command:
            Path(command[-1]).write_bytes(corrected)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(_fake_ffmpeg(tmp_path)), runner=fake_runner
    )
    assembled = service.assemble(project["id"])
    final = assembled["workflow"]["video"]["final_video"]

    assert final["quality"]["correction"]["gain_db"] == 4.3
    media_file = assets.directory / Path(urlsplit(final["asset_url"]).path).name
    assert media_file.stat().st_size == len(corrected)
    assert final["size_bytes"] == len(corrected)
    assert final["sha256"] == hashlib.sha256(corrected).hexdigest()


def test_screen_display_text_extracts_literal_text():
    """屏幕文字里的导演说明只取引号内的字面文本，纯说明直接跳过。"""
    assert VideoAssemblyService._screen_display_text(
        "字幕淡入（后期叠加）：「周六的下午」居中偏下，白字暖灰底，0.5s起淡入，2.5s保持可见。"
    ) == ("周六的下午", "")
    assert VideoAssemblyService._screen_display_text("预约周末手冲课 ↓") == ("预约周末手冲课 ↓", "")
    text, reason = VideoAssemblyService._screen_display_text(
        "字幕在画面底部居中淡入，白字暖灰底，2 秒后淡出"
    )
    assert text == "" and "制作说明" in reason


def _subtitle_fake_runner(*, pending: list[float]):
    def fake_runner(command, **kwargs):
        joined = " ".join(str(part) for part in command)
        if "filter=subtitles" in joined:
            return subprocess.CompletedProcess(command, 0, " .. subtitles V->V ..", "")
        if "-filter_complex" in command and "blackdetect" in joined:
            stderr = "[Parsed_ebur128_0 @ 0x3] I:  -16.0 LUFS\n[Parsed_ebur128_0 @ 0x3] Peak:  -3.0 dBFS\n"
            return subprocess.CompletedProcess(command, 0, "", stderr)
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        seconds = 4.0 if Path(command[command.index("-i") + 1]).name == "assembled.mp4" else pending.pop(0)
        return subprocess.CompletedProcess(command, 0, "", _standard_diagnostic(seconds))

    return fake_runner


def test_director_notes_in_screen_text_are_not_burned(tmp_path):
    """真实事故回归：屏幕文字写着导演说明，不能原样烧进画面。"""
    store = ProjectStore(tmp_path / "screen-notes.db")
    assets = AssetStore(tmp_path / "screen-notes-media")
    scene_shots = [
        _scene_shot(
            "S01",
            voiceover="周六的下午……",
            screen_text="字幕淡入（后期叠加）：「周六的下午」居中偏下，白字暖灰底，0.5s起淡入。",
        ),
        _scene_shot(
            "S02",
            voiceover="周末手冲体验课，等你来。",
            screen_text="CTA字幕淡入（后期叠加）：「预约周末手冲课 ↓」出现在画面底部居中偏右位置。",
        ),
    ]
    project = _assembly_project(store, assets, scene_shots=scene_shots)
    service = VideoAssemblyService(
        store, assets,
        ffmpeg_path=str(_fake_ffmpeg(tmp_path)),
        runner=_subtitle_fake_runner(pending=[2.0, 2.0]),
    )
    assembled = service.assemble(project["id"])
    final = assembled["workflow"]["video"]["final_video"]

    kinds = [(cue["kind"], cue["text"]) for cue in final["subtitle_cues"]]
    # S02 的引号内文字是真正的画面文字，保留
    assert ("screen", "预约周末手冲课 ↓") in kinds
    # S01 与旁白是同一句话，不再叠一条重复字幕
    assert ("screen", "周六的下午") not in kinds
    # 任何一条烧录字幕都不能是制作说明
    assert all("淡入" not in text and "居中" not in text for _, text in kinds)
    assert "屏幕文字" in final["subtitle_warning"]
    assert "S01" in final["subtitle_warning"]
    # 下载的字幕文件同样不含说明文字
    ass = service.generate_subtitles(project["id"], "ass")
    assert "预约周末手冲课" in ass and "淡入" not in ass


def test_burn_subtitles_setting_can_keep_frames_clean(tmp_path):
    """关闭烧录后画面干净，但字幕条目仍在，SRT/ASS 依然可下载。"""
    store = ProjectStore(tmp_path / "clean-frames.db")
    assets = AssetStore(tmp_path / "clean-frames-media")
    scene_shots = [
        _scene_shot("S01", voiceover="第一句旁白。"),
        _scene_shot("S02", voiceover="第二句旁白。"),
    ]
    project = _assembly_project(
        store, assets, brief={"burn_subtitles": False}, scene_shots=scene_shots
    )
    service = VideoAssemblyService(
        store, assets,
        ffmpeg_path=str(_fake_ffmpeg(tmp_path)),
        runner=_subtitle_fake_runner(pending=[2.0, 2.0]),
    )
    assembled = service.assemble(project["id"])
    final = assembled["workflow"]["video"]["final_video"]

    assert final["subtitles_burned"] is False
    assert final["subtitle_cue_count"] == 2
    assert "关闭字幕烧录" in final["subtitle_warning"]
    assert "第一句旁白" in service.generate_subtitles(project["id"], "srt")

    saved = service.update_settings(
        project["id"],
        output_aspect_ratio="9:16",
        output_frame_mode="pad",
        output_preset="compact",
        output_transition="cut",
        burn_subtitles=True,
    )
    assert saved["brief"]["burn_subtitles"] is True
