"""口播编排服务测试：分段校验、配音、本地渲染编排、降级路径、真 ffmpeg 出片冒烟。"""

from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services.talking_head import TalkingHeadError, TalkingHeadService
from app.store import ProjectStore


class FakeVoiceProvider:
    simulated = True

    def __init__(self):
        self.calls = []

    @property
    def ready(self):
        return True

    def synthesize(self, *, text, voice_id):
        self.calls.append((text, voice_id))
        return _wav_bytes(max(1.0, len(text) / 4.5))


def _wav_bytes(seconds: float) -> bytes:
    import io

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b"\x00\x00" * int(8000 * seconds))
    return buffer.getvalue()


def _png_bytes() -> bytes:
    import base64

    # 1x1 透明 PNG
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )


def _make_project(store: ProjectStore, shots, **overrides):
    project = {
        "id": "proj-talk-1",
        "title": "AI 口播演示",
        "mode": "workflow",
        "track": "talking_head",
        "brief": {"product": "AI 科普", "duration_seconds": 30},
        "workflow": {
            "video": {"shots": shots},
        },
        "created_at": "2026-12-02T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "archived": False,
    }
    project.update(overrides)
    return store.save(project)


def _shots():
    return [
        {"shot_id": "S01", "duration_seconds": 4, "voiceover": "今天聊一个大模型降温的真实原因。"},
        {"shot_id": "S02", "duration_seconds": 5, "voiceover": "算力成本比去年涨了三倍。"},
    ]


def test_segments_require_talking_head_track(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    project = _make_project(store, _shots(), track="marketing")
    service = TalkingHeadService(store, assets, FakeVoiceProvider())
    with pytest.raises(TalkingHeadError) as exc:
        service._segments(project)
    assert exc.value.status_code == 409


def test_segments_reject_missing_voiceover(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    project = _make_project(store, [{"shot_id": "S01", "duration_seconds": 4, "voiceover": ""}])
    service = TalkingHeadService(store, assets, FakeVoiceProvider())
    with pytest.raises(TalkingHeadError) as exc:
        service._segments(project)
    assert "没有口播台词" in str(exc.value)


def test_synthesize_segments_saves_audio(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    voice = FakeVoiceProvider()
    project = _make_project(store, _shots())
    service = TalkingHeadService(store, assets, voice)
    narration = service.synthesize_segments(project["id"], "vc-1")
    assert len(narration["shots"]) == 2
    assert narration["total_seconds"] > 0
    assert all(v["asset_url"].endswith(".wav") for v in narration["shots"].values())
    assert voice.calls[0][1] == "vc-1"
    # 持久化到项目
    reloaded = store.get(project["id"])
    assert reloaded["workflow"]["talking_head_narration"]["voice_id"] == "vc-1"


def test_resolve_portrait_requires_image(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    project = _make_project(store, _shots())
    service = TalkingHeadService(store, assets, FakeVoiceProvider())
    with pytest.raises(TalkingHeadError) as exc:
        service._resolve_portrait_bytes(project)
    assert "出镜人像" in str(exc.value)


def test_resolve_portrait_uses_first_ready_shot_image(tmp_path: Path):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    shot_url = assets.save(_png_bytes(), ".png")
    shots = _shots()
    shots[0]["image"] = {"status": "ready", "asset_url": shot_url}
    project = _make_project(store, shots)
    service = TalkingHeadService(store, assets, FakeVoiceProvider())
    content, suffix = service._resolve_portrait_bytes(project)
    assert content[:4] == b"\x89PNG"
    assert suffix == ".png"


def test_render_with_fake_ffmpeg_runs_full_pipeline(tmp_path: Path):
    """用假 runner 验证编排流程：配音→逐段→拼接，全部产出文件。"""
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    shot_url = assets.save(_png_bytes(), ".png")
    shots = _shots()
    shots[0]["image"] = {"status": "ready", "asset_url": shot_url}
    project = _make_project(store, shots)

    def fake_runner(cmd, **kwargs):
        # 模拟 ffmpeg/ffprobe：把输出路径的最后一项写成假文件
        out = cmd[-1]
        try:
            Path(out).write_bytes(b"FAKE_MP4_DATA")
        except OSError:
            pass
        # ffprobe 支持：返回静音时长
        if "ffprobe" in cmd[0]:
            return subprocess.CompletedProcess(cmd, 0, stdout="3.0\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    service = TalkingHeadService(
        store, assets, FakeVoiceProvider(), ffmpeg_path=shutil.which("ffmpeg") or "/bin/true",
        runner=fake_runner,
    )
    result = service.render(project["id"], "vc-1")
    assert result["segment_count"] == 2
    assert result["asset_url"].endswith(".mp4")
    assert result["simulated"] is True       # 无数字人 → 本地兜底
    assert result["lip_sync"] is False
    # 成片已落盘
    parsed = result["asset_url"].split("/")[-1]
    assert (assets.directory / parsed).is_file()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要本机 ffmpeg")
def test_render_produces_real_playable_mp4(tmp_path: Path):
    """真 ffmpeg 端到端：确认产出的是可被 ffprobe 识别的真实视频。"""
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    # 生成一张 16x16 的真 PNG（用 ffmpeg 造）
    portrait = tmp_path / "p.png"
    subprocess.run(
        [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=white:s=64x64:d=1", "-frames:v", "1", str(portrait)],
        check=True, capture_output=True,
    )
    shot_url = assets.save(portrait.read_bytes(), ".png")
    shots = [{"shot_id": "S01", "duration_seconds": 2, "voiceover": "这是一段测试口播。"}]
    shots[0]["image"] = {"status": "ready", "asset_url": shot_url}
    project = _make_project(store, shots)

    service = TalkingHeadService(store, assets, FakeVoiceProvider(), ffmpeg_path=shutil.which("ffmpeg"))
    result = service.render(project["id"], "vc-1")
    out = assets.directory / result["asset_url"].split("/")[-1]
    assert out.is_file() and out.stat().st_size > 0

    ffprobe = str(Path(shutil.which("ffmpeg")).with_name("ffprobe"))
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
         "-of", "json", str(out)],
        capture_output=True, text=True, check=False,
    )
    data = json.loads(probe.stdout or "{}")
    types = {s.get("codec_type") for s in data.get("streams", [])}
    assert "video" in types
    assert "audio" in types
