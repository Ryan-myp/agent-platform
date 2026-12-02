"""旁白音色 / 语速 / 试听：不产生真实语音，但覆盖校验与记录。"""

import json
import subprocess
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services.narration import (
    DEFAULT_MARKETING_RATE,
    DEFAULT_MARKETING_VOICE,
    DEFAULT_RATE,
    MARKETING_AUDIO_PROFILE,
    NarrationError,
    NarrationService,
    normalize_rate,
    normalize_voice,
)
from app.store import ProjectStore


def make_project(store: ProjectStore, voiceover: str = "这一句要念出来。") -> dict:
    return store.save({
        "id": "narration-voice",
        "mode": "workflow",
        "track": "drama",
        "title": "旁白测试",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "brief": {},
        "workflow": {
            "video": {
                "shots": [{
                    "shot_id": "S01",
                    "duration_seconds": 3,
                    "voiceover": voiceover,
                }],
            },
        },
    })


def make_service(tmp_path: Path, *, synth_voice=None, **kwargs) -> tuple[NarrationService, list]:
    store = ProjectStore(tmp_path / "narration.db")
    assets = AssetStore(tmp_path / "media")
    calls: list[tuple[str, str, Path]] = []
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("test double", encoding="utf-8")

    def synthesizer(text, voice, target: Path):
        calls.append((text, voice, target))
        target.write_bytes(b"RIFF" + b"\x00" * 4096)

    def fake_runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "", "Duration: 00:00:02.10, start: 0.0\n")

    service = NarrationService(
        store, assets,
        synthesizer=kwargs.pop("synthesizer", synthesizer),
        runner=kwargs.pop("runner", fake_runner),
        ffmpeg_path=str(ffmpeg),
        **kwargs,
    )
    return service, calls


def test_voice_and_rate_are_recorded_and_passed_to_synthesizer(tmp_path):
    service, calls = make_service(tmp_path)
    project = make_project(service.store)

    result = service.generate(project["id"], voice="Meijia", rate=210)

    narration = result["workflow"]["narration"]
    assert narration["voice"] == "Meijia"
    assert narration["rate"] == 210
    assert narration["shots"]["S01"]["voice"] == "Meijia"
    assert narration["shots"]["S01"]["rate"] == 210
    assert calls[0][1] == "Meijia"


def test_default_voice_and_rate_used_when_not_specified(tmp_path):
    service, _ = make_service(tmp_path)
    project = make_project(service.store)

    narration = service.generate(project["id"])["workflow"]["narration"]

    assert narration["voice"] == "Tingting"
    assert narration["rate"] == DEFAULT_RATE


def test_marketing_project_uses_clear_local_voice_profile_by_default(tmp_path):
    service, _ = make_service(tmp_path)
    project = make_project(service.store)
    project["track"] = "marketing"
    project = service.store.save(project)

    narration = service.generate(project["id"])["workflow"]["narration"]

    assert narration["voice"] == DEFAULT_MARKETING_VOICE == "Meijia"
    assert narration["rate"] == DEFAULT_MARKETING_RATE == 170
    assert narration["audio_profile"] == MARKETING_AUDIO_PROFILE == "marketing_clear_v1"
    assert narration["shots"]["S01"]["audio_profile"] == MARKETING_AUDIO_PROFILE


@pytest.mark.parametrize("rate", [89, 301, 0, -5])
def test_out_of_range_rate_is_rejected(rate):
    with pytest.raises(NarrationError) as error:
        normalize_rate(rate)
    assert error.value.status_code == 422
    assert "语速" in str(error.value)


def test_non_numeric_rate_is_rejected():
    with pytest.raises(NarrationError) as error:
        normalize_rate("很快")
    assert error.value.status_code == 422


@pytest.mark.parametrize("voice", ["x" * 41, "bad\x07name"])
def test_invalid_voice_is_rejected(voice):
    with pytest.raises(NarrationError) as error:
        normalize_voice(voice)
    assert error.value.status_code == 422


def test_voice_that_cannot_speak_chinese_is_rejected_before_synthesis(tmp_path):
    """英文音色念中文只会得到近无声 wav：必须在合成前拒绝。"""
    service, calls = make_service(tmp_path, synthesizer=None, say_path=str(tmp_path / "say"))
    project = make_project(service.store)

    with pytest.raises(NarrationError) as error:
        service.generate(project["id"], voice="Eddy")

    assert error.value.status_code == 422
    assert "不支持中文朗读" in str(error.value)
    assert calls == []


def test_preview_synthesizes_without_touching_project(tmp_path):
    service, calls = make_service(tmp_path)
    project = make_project(service.store)
    before = service.store.get(project["id"])

    result = service.preview("  开场白：你好，长安。 ", voice="Sinji", rate=150)

    assert result["voice"] == "Sinji"
    assert result["rate"] == 150
    assert result["duration_seconds"] == 2.1
    assert result["asset_url"].startswith("/media/")
    assert calls[0][0] == "你好，长安。"  # 说话人标签按既有规则剥离
    assert service.store.get(project["id"])["workflow"].get("narration") is None
    assert service.store.get(project["id"])["updated_at"] == before["updated_at"]


def test_preview_rejects_empty_and_too_long_text(tmp_path):
    service, _ = make_service(tmp_path)

    with pytest.raises(NarrationError) as empty:
        service.preview("  [SFX]  ")
    assert empty.value.status_code == 422

    with pytest.raises(NarrationError) as long_text:
        service.preview("字" * 201)
    assert long_text.value.status_code == 422
    assert "200" in str(long_text.value)
