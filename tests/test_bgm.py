"""本机背景音乐库与合成混音（ducking）。"""

import json
import subprocess
from pathlib import Path

import pytest

import app.services.bgm as bgm_module
from app.providers.media import AssetStore
from app.services.bgm import BgmError, BgmService
from app.services.video_assembly import VideoAssemblyError, VideoAssemblyService
from app.store import ProjectStore


def make_bgm_service(tmp_path: Path, diagnostic: str = "Duration: 00:00:30.00, start: 0.0\n"):
    calls = []

    def fake_runner(command, **kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, "", diagnostic)

    service = BgmService(tmp_path / "bgm", runner=fake_runner)
    service.ffmpeg_path = str(tmp_path / "ffmpeg")
    Path(service.ffmpeg_path).write_text("test double", encoding="utf-8")
    return service, calls


def test_upload_records_real_duration(tmp_path):
    service, _ = make_bgm_service(tmp_path)

    track = service.save_track("Night Walk.mp3", b"audio-bytes" * 100)

    assert track["name"] == "Night Walk.mp3"
    assert track["duration_seconds"] == 30.0
    assert track["size_bytes"] == 1100
    assert service.path_for(track["id"]).is_file()
    assert [item["id"] for item in service.list_tracks()] == [track["id"]]


@pytest.mark.parametrize("filename", ["cover.png", "notes.txt", "noext"])
def test_unsupported_suffix_is_rejected(tmp_path, filename):
    service, _ = make_bgm_service(tmp_path)

    with pytest.raises(BgmError) as error:
        service.save_track(filename, b"data")

    assert error.value.status_code == 415
    assert not list((tmp_path / "bgm").glob("*.*")) or all(
        path.suffix == ".json" for path in (tmp_path / "bgm").glob("*.*")
    )


def test_empty_and_oversized_files_are_rejected(tmp_path, monkeypatch):
    service, _ = make_bgm_service(tmp_path)

    with pytest.raises(BgmError) as empty:
        service.save_track("a.mp3", b"")
    assert empty.value.status_code == 422

    monkeypatch.setattr(bgm_module, "MAX_BGM_BYTES", 10)
    with pytest.raises(BgmError) as oversized:
        service.save_track("b.mp3", b"x" * 11)
    assert oversized.value.status_code == 413


def test_undecodable_audio_is_rejected_and_not_kept(tmp_path):
    service, _ = make_bgm_service(tmp_path, diagnostic="Invalid data found when processing input\n")

    with pytest.raises(BgmError) as error:
        service.save_track("broken.mp3", b"not-audio")

    assert error.value.status_code == 415
    assert [path for path in (tmp_path / "bgm").iterdir() if path.suffix == ".mp3"] == []
    assert service.list_tracks() == []


def test_too_short_and_too_long_tracks_are_rejected(tmp_path):
    short, _ = make_bgm_service(tmp_path / "short", diagnostic="Duration: 00:00:01.00\n")
    with pytest.raises(BgmError) as too_short:
        short.save_track("short.mp3", b"x" * 100)
    assert too_short.value.status_code == 422

    long, _ = make_bgm_service(tmp_path / "long", diagnostic="Duration: 00:20:00.00\n")
    with pytest.raises(BgmError) as too_long:
        long.save_track("long.mp3", b"x" * 100)
    assert too_long.value.status_code == 422


def test_delete_track_removes_file_and_index(tmp_path):
    service, _ = make_bgm_service(tmp_path)
    track = service.save_track("bgm.wav", b"x" * 200)

    service.delete_track(track["id"])

    assert service.list_tracks() == []
    assert service.path_for(track["id"]) is None
    assert not (tmp_path / "bgm" / f"{track['id']}.wav").exists()
    with pytest.raises(BgmError) as missing:
        service.delete_track(track["id"])
    assert missing.value.status_code == 404


def test_missing_file_is_dropped_from_listing(tmp_path):
    service, _ = make_bgm_service(tmp_path)
    track = service.save_track("gone.mp3", b"x" * 200)
    (tmp_path / "bgm" / f"{track['id']}.mp3").unlink()

    assert service.list_tracks() == []
    assert service.path_for(track["id"]) is None


# ---------------- 合成混音 ----------------

def _scene_shot(shot_id: str, seconds: int, purpose: str) -> dict:
    return {
        "shot_id": shot_id,
        "duration_seconds": seconds,
        "aspect_ratio": "4:3",
        "purpose": purpose,
        "visual_description": purpose,
        "image_prompt": purpose,
        "video_prompt": purpose,
        "negative_prompt": "",
        "voiceover": "",
        "screen_text": "",
        "transition": "切入",
        "continuity": "纯色",
    }


def _build_project(store: ProjectStore, urls: list[str], durations: list[float]) -> dict:
    shots = [
        {"shot_id": f"S0{index + 1}", "video": {"status": "ready", "asset_url": url,
                                                "duration_seconds": durations[index]}}
        for index, url in enumerate(urls)
    ]
    plan = {"shots": [_scene_shot(f"S0{index + 1}", int(d) or 1, f"镜头{index + 1}")
                      for index, d in enumerate(durations)]}
    return store.save({
        "id": "bgm-assembly",
        "mode": "workflow",
        "track": "drama",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "brief": {},
        "workflow": {
            "scenes": {"status": "approved", "content": json.dumps(plan, ensure_ascii=False)},
            "video": {"shots": shots, "render_order": [shot["shot_id"] for shot in shots]},
        },
    })


def _run_with_bgm(tmp_path: Path, *, ducking: bool, durations=(2.0, 2.0)):
    store = ProjectStore(tmp_path / "assembly.db")
    assets = AssetStore(tmp_path / "media")
    urls = [assets.save(b"clip", ".mp4") for _ in durations]
    project = _build_project(store, urls, list(durations))
    bgm_file = tmp_path / "track.mp3"
    bgm_file.write_bytes(b"music")
    project.setdefault("brief", {}).update({
        "bgm_id": "track-1", "bgm_volume": 0.3, "bgm_ducking": ducking,
    })
    project = store.save(project)

    total = sum(durations)
    pending = list(durations)
    commands: list[list[str]] = []
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")

    def fake_runner(command, **kwargs):
        commands.append(list(command))
        if "-filter_complex" in command:
            Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 64)
            return subprocess.CompletedProcess(command, 0, "", "")
        path = Path(command[command.index("-i") + 1])
        seconds = total if path.name == "assembled.mp4" else pending.pop(0)
        diagnostic = (
            f"Duration: 00:00:{seconds:05.2f}, start: 0.000000\n"
            " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n"
            " Stream #0:1: Audio: aac, 48000 Hz, stereo\n"
        )
        return subprocess.CompletedProcess(command, 0, "", diagnostic)

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(ffmpeg), runner=fake_runner,
        bgm_lookup=lambda track_id: bgm_file if track_id == "track-1" else None,
    )
    final = service.assemble(project["id"])["workflow"]["video"]["final_video"]
    command = next(item for item in commands if "-filter_complex" in item)
    graph = command[command.index("-filter_complex") + 1]
    return final, graph, command


def test_bgm_is_mixed_with_ducking_and_faded_out(tmp_path):
    final, graph, command = _run_with_bgm(tmp_path, ducking=True)

    assert final["bgm"]["id"] == "track-1"
    assert final["bgm"]["ducking"] is True
    assert final["bgm"]["volume"] == 0.3
    assert final["bgm"]["fade_in_seconds"] == 0.6
    assert final["duration_seconds"] == 4.0
    # 背景音乐循环到全片长度、按设定音量、开头淡入、结尾淡出
    assert "-stream_loop" in command and command[command.index("-stream_loop") + 1] == "-1"
    assert "atrim=duration=4.000" in graph
    assert "volume=0.300" in graph
    assert "afade=t=in:st=0:d=0.600" in graph
    assert "afade=t=out:st=3.000:d=1.000" in graph
    # 旁白说话时把 BGM 压下去，再说回来
    assert "sidechaincompress=threshold=0.03:ratio=8:attack=20:release=350" in graph
    assert "[aout]asplit=2[voice][duckkey]" in graph
    assert "amix=inputs=2:duration=first:dropout_transition=0:normalize=0" in graph
    assert command[command.index("-map", command.index("-map") + 1) + 1] == "[aoutmix]"
    # 混音不吃掉镜头时长：音轨总长仍等于全片
    assert final["narration_holds"] == []


def test_bgm_without_ducking_uses_plain_amix(tmp_path):
    final, graph, _ = _run_with_bgm(tmp_path, ducking=False)

    assert final["bgm"]["ducking"] is False
    assert "sidechaincompress" not in graph
    assert "amix=inputs=2" in graph
    assert "volume=0.300" in graph


def test_missing_bgm_file_is_reported_not_silently_ignored(tmp_path):
    store = ProjectStore(tmp_path / "assembly.db")
    assets = AssetStore(tmp_path / "media")
    urls = [assets.save(b"clip", ".mp4")]
    project = _build_project(store, urls, [2.0])
    project.setdefault("brief", {})["bgm_id"] = "gone"
    project = store.save(project)
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")

    def fake_runner(command, **kwargs):
        diagnostic = (
            "Duration: 00:00:02.00, start: 0.0\n"
            " Stream #0:0: Video: h264, yuv420p, 640x360, 30 fps\n"
            " Stream #0:1: Audio: aac, 48000 Hz, stereo\n"
        )
        return subprocess.CompletedProcess(command, 0, "", diagnostic)

    service = VideoAssemblyService(
        store, assets, ffmpeg_path=str(ffmpeg), runner=fake_runner,
        bgm_lookup=lambda track_id: None,
    )

    with pytest.raises(VideoAssemblyError) as error:
        service.assemble(project["id"])

    assert error.value.status_code == 409
    assert "背景音乐" in str(error.value)


def test_update_settings_rejects_zero_volume_and_unknown_track(tmp_path):
    store = ProjectStore(tmp_path / "assembly.db")
    assets = AssetStore(tmp_path / "media")
    urls = [assets.save(b"clip", ".mp4")]
    project = _build_project(store, urls, [2.0])
    service = VideoAssemblyService(store, assets, bgm_lookup=lambda track_id: None)

    base = {"output_aspect_ratio": "9:16", "output_frame_mode": "pad", "output_preset": "standard"}
    with pytest.raises(VideoAssemblyError) as zero:
        service.update_settings(project["id"], **base, bgm_id="track-1", bgm_volume=0.0)
    assert zero.value.status_code == 422

    with pytest.raises(VideoAssemblyError) as unknown:
        service.update_settings(project["id"], **base, bgm_id="track-1", bgm_volume=0.4)
    assert unknown.value.status_code == 409


def test_update_settings_persists_bgm_choice(tmp_path):
    store = ProjectStore(tmp_path / "assembly.db")
    assets = AssetStore(tmp_path / "media")
    urls = [assets.save(b"clip", ".mp4")]
    project = _build_project(store, urls, [2.0])
    track = tmp_path / "ok.mp3"
    track.write_bytes(b"music")
    service = VideoAssemblyService(store, assets, bgm_lookup=lambda track_id: track)

    saved = service.update_settings(
        project["id"],
        output_aspect_ratio="9:16", output_frame_mode="pad", output_preset="standard",
        bgm_id="track-1", bgm_volume=0.35, bgm_ducking=False,
    )

    brief = saved["brief"]
    assert brief["bgm_id"] == "track-1"
    assert brief["bgm_volume"] == 0.35
    assert brief["bgm_ducking"] is False
