"""口播编排服务测试：分段校验、配音、本地渲染编排、降级路径、真 ffmpeg 出片冒烟。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from app.providers.media import AssetStore
from app.services.talking_head import (
    LipSyncConfig,
    LocalLipSyncRenderer,
    TalkingHeadError,
    TalkingHeadService,
)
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
        {"shot_id": "S01", "duration_seconds": 4,
         "voiceover": "今天聊一个大模型降温的真实原因。", "screen_text": "成本涨三倍"},
        {"shot_id": "S02", "duration_seconds": 5,
         "voiceover": "算力成本比去年涨了三倍。", "screen_text": "会提问大于选模型"},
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


class StubLipSync:
    """可编排结果的唇形渲染替身，用于验证降级优先级与返回体计数。"""

    def __init__(self, outcomes):
        # outcomes: ("clip",) 或 ("fail", "原因")
        self.outcomes = list(outcomes)
        self.calls = 0
        self.subtitles = []
        self.videos = []
        self.available = True

    def render(self, portrait, suffix, audio_path, workdir, index, ffmpeg,
               *, screen_text="", font=None, video_path=None):
        self.calls += 1
        self.subtitles.append(screen_text)
        self.videos.append(video_path)
        outcome = self.outcomes.pop(0) if self.outcomes else ("fail", "唇形环境未就绪")
        if outcome[0] == "clip":
            clip = workdir / f"stub-lip-{index:02d}.mp4"
            clip.write_bytes(b"FAKE_LIPSYNC_MP4")
            return clip, None
        return None, outcome[1] if len(outcome) > 1 else "唇形渲染失败"


class StubOmniHuman:
    ready = True

    def __init__(self):
        self.calls = 0

    def generate_video(self, project):
        self.calls += 1
        return {"asset_url": "https://example.invalid/clip.mp4"}


class StubPerformance:
    ready = True

    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    def generate_video(self, project):
        self.calls.append(project)
        if self.fail:
            raise RuntimeError("供应商限流")
        return {"asset_url": "https://example.invalid/performance.mp4"}


def _fake_runner(cmd, **kwargs):
    """只伪造产物文件，不真跑 ffmpeg/ffprobe。"""
    out = str(cmd[-1])
    if "ffprobe" in str(cmd[0]):
        return subprocess.CompletedProcess(cmd, 0, stdout="3.0\n", stderr="")
    if out.endswith(".mp4"):
        Path(out).write_bytes(b"FAKE_MP4_DATA")
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _service_with_portrait(tmp_path, **service_kwargs):
    store = ProjectStore(tmp_path / "db.sqlite")
    assets = AssetStore(tmp_path / "media")
    shot_url = assets.save(_png_bytes(), ".png")
    shots = _shots()
    shots[0]["image"] = {"status": "ready", "asset_url": shot_url}
    project = _make_project(store, shots)
    service_kwargs.setdefault("ffmpeg_path", shutil.which("ffmpeg") or "/bin/true")
    service_kwargs.setdefault("runner", _fake_runner)
    service = TalkingHeadService(store, assets, FakeVoiceProvider(), **service_kwargs)
    return service, project


# ---------- 本地唇形渲染器 ----------

def test_lipsync_renderer_reports_missing_environment(tmp_path: Path):
    config = LipSyncConfig(
        python=tmp_path / "nope" / "python",
        script=tmp_path / "nope" / "cli.py",
        root=tmp_path / "nope" / "Wav2Lip",
        checkpoint=tmp_path / "nope" / "gan.pth",
    )
    renderer = LocalLipSyncRenderer(config)
    assert renderer.available is False
    reason = renderer.missing_reason() or ""
    assert "python" in reason and "模型权重" in reason
    clip, note = renderer.render(b"x", ".png", tmp_path, tmp_path, 1, "ffmpeg")
    assert clip is None and "缺" in (note or "")


def test_lipsync_renderer_invokes_cli_with_expected_arguments(tmp_path: Path):
    config = LipSyncConfig(
        python=tmp_path / "python", script=tmp_path / "cli.py",
        root=tmp_path / "Wav2Lip", checkpoint=tmp_path / "gan.pth",
        size="1080x1920",
    )
    for path in (config.python, config.script, config.checkpoint):
        path.write_bytes(b"x")
    config.root.mkdir()
    captured = {}

    def runner(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"REAL_MP4_BYTES" * 100)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    renderer = LocalLipSyncRenderer(config, runner=runner)
    audio = tmp_path / "seg.wav"
    audio.write_bytes(b"RIFF")
    workdir = tmp_path / "work"
    workdir.mkdir()
    clip, note = renderer.render(b"PNG_BYTES", ".png", audio, workdir, 2, "/usr/bin/ffmpeg")
    assert note is None
    assert clip is not None and clip.is_file()
    cmd = captured["cmd"]
    assert cmd[0] == str(config.python) and cmd[1] == str(config.script)
    assert cmd[cmd.index("--size") + 1] == "1080x1920"
    assert cmd[cmd.index("--ffmpeg") + 1] == "/usr/bin/ffmpeg"
    assert (workdir / "portrait.png").read_bytes() == b"PNG_BYTES"


@pytest.mark.parametrize("failure", ["nonzero", "empty", "exception"])
def test_lipsync_renderer_failures_return_note(tmp_path: Path, failure: str):
    config = LipSyncConfig(
        python=tmp_path / "python", script=tmp_path / "cli.py",
        root=tmp_path / "Wav2Lip", checkpoint=tmp_path / "gan.pth",
    )
    for path in (config.python, config.script, config.checkpoint):
        path.write_bytes(b"x")
    config.root.mkdir()

    def runner(cmd, **kwargs):
        if failure == "exception":
            raise subprocess.TimeoutExpired(cmd, 1)
        if failure == "nonzero":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="CUDA out of memory")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    renderer = LocalLipSyncRenderer(config, runner=runner)
    clip, note = renderer.render(b"x", ".png", tmp_path / "a.wav", tmp_path, 1, "ffmpeg")
    assert clip is None
    assert note and ("失败" in note or "异常" in note)


# ---------- 三级降级 ----------

def test_render_prefers_lipsync_over_static_fallback(tmp_path: Path):
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(tmp_path, lipsync=lipsync)
    result = service.render(project["id"], "vc-1")
    assert result["lipsync_segments"] == 2
    assert result["omnihuman_segments"] == 0
    assert result["lip_sync"] is True
    assert result["simulated"] is False
    assert result["lipsync_notes"] == []
    assert lipsync.calls == 2
    assert lipsync.subtitles == ["成本涨三倍", "会提问大于选模型"]


def test_render_lipsync_partial_failure_degrades_only_that_segment(tmp_path: Path):
    lipsync = StubLipSync([("clip",), ("fail", "人脸检测失败")])
    service, project = _service_with_portrait(tmp_path, lipsync=lipsync)
    result = service.render(project["id"], "vc-1")
    assert result["lipsync_segments"] == 1
    assert result["lip_sync"] is False
    assert result["simulated"] is False   # 有一段真同步，就不能叫「纯兜底」
    assert len(result["lipsync_notes"]) == 1
    assert "S02" in result["lipsync_notes"][0]
    assert "人脸检测失败" in result["lipsync_notes"][0]


def test_render_lipsync_total_failure_falls_back_to_static(tmp_path: Path):
    lipsync = StubLipSync([("fail", "模型权重缺失"), ("fail", "ffmpeg 超时")])
    service, project = _service_with_portrait(tmp_path, lipsync=lipsync)
    result = service.render(project["id"], "vc-1")
    assert result["lipsync_segments"] == 0
    assert result["lip_sync"] is False
    assert result["simulated"] is True
    assert len(result["lipsync_notes"]) == 2
    assert result["asset_url"].endswith(".mp4")


def test_render_omnihuman_takes_priority_over_lipsync(tmp_path: Path):
    omni = StubOmniHuman()
    lipsync = StubLipSync([])
    service, project = _service_with_portrait(
        tmp_path,
        video_provider=omni,
        media_url_resolver=lambda url: f"https://cdn.example/{url.split('/')[-1]}",
        lipsync=lipsync,
    )
    service._download = lambda url, target: target.write_bytes(b"FAKE_REMOTE_MP4")
    result = service.render(project["id"], "vc-1")
    assert result["omnihuman_segments"] == 2
    assert result["lipsync_segments"] == 0
    assert result["lip_sync"] is True
    assert result["simulated"] is False
    assert lipsync.calls == 0
    assert omni.calls == 2


def test_render_performance_base_preserves_body_and_gestures(tmp_path: Path):
    performance = StubPerformance()
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(
        tmp_path, performance_provider=performance, lipsync=lipsync,
    )
    service._download = lambda url, target: target.write_bytes(b"PERFORMANCE_MP4" * 200)
    result = service.render(project["id"], "vc-1")
    assert result["performance_segments"] == 2
    assert result["lipsync_segments"] == 2
    assert result["lip_sync"] is True
    assert result["performance_notes"] == []
    assert performance.calls and all(call["reference_images"] for call in performance.calls)
    assert "手势" in performance.calls[0]["video_prompt"]
    assert lipsync.calls == 2
    assert all(path is not None and path.name.startswith("performance-") for path in lipsync.videos)


def test_render_performance_failure_falls_back_to_static_lipsync(tmp_path: Path):
    performance = StubPerformance(fail=True)
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(
        tmp_path, performance_provider=performance, lipsync=lipsync,
    )
    result = service.render(project["id"], "vc-1")
    assert result["performance_segments"] == 0
    assert result["lipsync_segments"] == 2
    assert result["lip_sync"] is True
    assert len(result["performance_notes"]) == 2
    assert lipsync.videos == [None, None]


def test_render_performance_tracking_failure_retries_static_lipsync(tmp_path: Path):
    performance = StubPerformance()
    lipsync = StubLipSync([
        ("fail", "人脸跟踪丢失"), ("clip",),
        ("fail", "人脸跟踪丢失"), ("clip",),
    ])
    service, project = _service_with_portrait(
        tmp_path, performance_provider=performance, lipsync=lipsync,
    )
    service._download = lambda url, target: target.write_bytes(b"PERFORMANCE_MP4" * 200)
    result = service.render(project["id"], "vc-1")
    assert result["performance_segments"] == 0
    assert result["lipsync_segments"] == 2
    assert result["lip_sync"] is True
    assert lipsync.calls == 4
    assert len(result["performance_notes"]) == 2


def test_render_records_output_on_project(tmp_path: Path):
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(tmp_path, lipsync=lipsync)
    result = service.render(project["id"], "vc-1")
    saved = service.store.get(project["id"])["workflow"]["video"]["talking_head_output"]
    assert saved["asset_url"] == result["asset_url"]
    assert saved["lipsync_segments"] == 2


def test_lipsync_config_reads_environment(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LIPSYNC_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LIPSYNC_SIZE", "720x1280")
    monkeypatch.setenv("LIPSYNC_TIMEOUT", "42")
    config = LipSyncConfig.from_env()
    assert config.size == "720x1280"
    assert config.timeout_seconds == 42
    assert config.root == tmp_path / "cache" / "Wav2Lip"
    assert config.checkpoint == tmp_path / "cache" / "wav2lip_gan.pth"


# ---------- 屏幕文字 ----------

def test_lipsync_renderer_passes_screen_text_to_cli(tmp_path: Path):
    config = LipSyncConfig(
        python=tmp_path / "python", script=tmp_path / "cli.py",
        root=tmp_path / "Wav2Lip", checkpoint=tmp_path / "gan.pth",
    )
    for path in (config.python, config.script, config.checkpoint):
        path.write_bytes(b"x")
    config.root.mkdir()
    captured = {}

    def runner(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"MP4DATA" * 100)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    renderer = LocalLipSyncRenderer(config, runner=runner)
    workdir = tmp_path / "work"
    workdir.mkdir()
    audio = tmp_path / "seg.wav"
    audio.write_bytes(b"RIFF")
    clip, note = renderer.render(
        b"PNG", ".png", audio, workdir, 1, "ffmpeg",
        screen_text="会提问 > 选模型", font="/System/Library/Fonts/STHeiti Medium.ttc",
    )
    assert clip is not None and note is None
    cmd = captured["cmd"]
    assert cmd[cmd.index("--subtitle") + 1] == "会提问 > 选模型"
    assert cmd[cmd.index("--font") + 1].endswith("STHeiti Medium.ttc")


def test_lipsync_renderer_passes_video_base_to_cli(tmp_path: Path):
    config = LipSyncConfig(
        python=tmp_path / "python", script=tmp_path / "cli.py",
        root=tmp_path / "Wav2Lip", checkpoint=tmp_path / "gan.pth",
    )
    for path in (config.python, config.script, config.checkpoint):
        path.write_bytes(b"x")
    config.root.mkdir()
    captured = {}

    def runner(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"MP4DATA" * 100)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    renderer = LocalLipSyncRenderer(config, runner=runner)
    workdir = tmp_path / "work"
    workdir.mkdir()
    audio = tmp_path / "seg.wav"
    audio.write_bytes(b"RIFF")
    base = workdir / "base.mp4"
    base.write_bytes(b"BASE_MP4")
    clip, note = renderer.render(
        b"PNG", ".png", audio, workdir, 1, "ffmpeg", video_path=base,
    )
    assert clip is not None and note is None
    assert captured["cmd"][captured["cmd"].index("--video") + 1] == str(base)


def test_lipsync_renderer_omits_subtitle_flags_when_blank(tmp_path: Path):
    config = LipSyncConfig(
        python=tmp_path / "python", script=tmp_path / "cli.py",
        root=tmp_path / "Wav2Lip", checkpoint=tmp_path / "gan.pth",
    )
    for path in (config.python, config.script, config.checkpoint):
        path.write_bytes(b"x")
    config.root.mkdir()
    captured = {}

    def runner(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"MP4DATA" * 100)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    renderer = LocalLipSyncRenderer(config, runner=runner)
    workdir = tmp_path / "work"
    workdir.mkdir()
    (tmp_path / "seg.wav").write_bytes(b"RIFF")
    renderer.render(b"PNG", ".png", tmp_path / "seg.wav", workdir, 1, "ffmpeg")
    assert "--subtitle" not in captured["cmd"]
    assert "--font" not in captured["cmd"]


def test_drawtext_filter_uses_textfile_and_escapes_font(tmp_path: Path):
    service, _ = _service_with_portrait(tmp_path)
    expression = service._drawtext_filter("屏幕文字：A > B", 1080, 1920, tmp_path)
    if expression is None:
        pytest.skip("本机没有可用中文字体")
    assert "textfile=" in expression and "drawtext=" in expression
    assert "屏幕文字" not in expression          # 文本不内联，避免转义地狱
    assert (tmp_path / "screen-text.txt").read_text(encoding="utf-8") == "屏幕文字：A > B"


def test_drawtext_filter_wraps_long_headline_to_fit_narrow_frame(tmp_path: Path):
    service, _ = _service_with_portrait(tmp_path)
    long_text = "三段式挂耳滤袋 · 无需额外器具 · 了解山野挂耳咖啡"
    expression = service._drawtext_filter(long_text, 720, 1280, tmp_path)
    if expression is None:
        pytest.skip("本机没有可用中文字体")
    wrapped = (tmp_path / "screen-text.txt").read_text(encoding="utf-8")
    assert "\n" in wrapped
    assert "".join(wrapped.split()) == "".join(long_text.split())
    assert "line_spacing=" in expression


def test_drawtext_filter_returns_none_for_blank_text(tmp_path: Path):
    service, _ = _service_with_portrait(tmp_path)
    assert service._drawtext_filter("   ", 1080, 1920, tmp_path) is None


def test_burn_remote_subtitle_failure_keeps_original_clip(tmp_path: Path):
    """数字人片段已付费生成，字幕转码失败必须保留原片而不是丢段。"""
    service, _ = _service_with_portrait(tmp_path)
    clip = tmp_path / "remote.mp4"
    clip.write_bytes(b"REMOTE_MP4")

    def failing_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="drawtext missing")

    service.runner = failing_runner
    kept = service._burn_remote_subtitle(clip, "字幕", tmp_path, 1)
    assert kept == clip and kept.read_bytes() == b"REMOTE_MP4"


def test_find_ffmpeg_prefers_bundled_binary(tmp_path: Path):
    """服务层应优先选带 libass 的 ffmpeg，而不是可能缺滤镜的系统版。"""
    service, _ = _service_with_portrait(tmp_path, ffmpeg_path=None)
    chosen = service._find_ffmpeg()
    probe = subprocess.run(
        [chosen, "-hide_banner", "-filters"], capture_output=True, text=True, check=False
    )
    assert "drawtext" in (probe.stdout or "")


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


# ---------- 唇形节奏控制（CLI 纯标准库逻辑，主服务环境可直接跑） ----------

def _load_lipsync_cli():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "tools" / "lipsync" / "wav2lip_cli.py"
    spec = importlib.util.spec_from_file_location("wav2lip_cli_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_exposes_rhythm_controls():
    """节奏控制要有开关，便于对照旧行为与调参。"""
    import sys

    path = Path(__file__).resolve().parents[1] / "tools" / "lipsync" / "wav2lip_cli.py"
    result = subprocess.run(
        [sys.executable, str(path), "--help"],
        capture_output=True, text=True, check=True,
    )
    for flag in ("--ref-mode", "--mouth-deadzone", "--mouth-strength",
                 "--silence-gate"):
        assert flag in result.stdout


def test_activity_envelope_tracks_silence_and_speech():
    """前半静音、后半有声时，活跃度必须能区分出停顿，否则门控形同虚设。"""
    import math

    cli = _load_lipsync_cli()
    sample_rate = 16000
    wav = [0.0] * (sample_rate * 4)
    for i in range(sample_rate * 2, len(wav)):
        wav[i] = 0.5 * math.sin(2 * math.pi * 220 * i / sample_rate)
    activity = cli._activity_envelope(wav, 100, 25)
    assert len(activity) == 100
    assert max(activity[:30]) < 0.1, "静音段不该被判成说话"
    assert min(activity[70:]) > 0.9, "有声段必须全量接管"
    assert all(0.0 <= value <= 1.0 for value in activity)


def test_mouth_gate_reduces_weight_only_when_silent():
    """静音压低模型嘴型权重，说话时保持全量；gate=1 可关闭门控。"""
    cli = _load_lipsync_cli()
    assert cli._mouth_gate(0.0, 0.22) == pytest.approx(0.22)
    assert cli._mouth_gate(1.0, 0.22) == pytest.approx(1.0)
    assert cli._mouth_gate(0.0, 1.0) == pytest.approx(1.0)
    assert cli._mouth_gate(-3.0, 0.22) == pytest.approx(0.22)
    assert cli._mouth_gate(9.0, 0.22) == pytest.approx(1.0)


def test_compose_reference_freezes_lower_face_only():
    """fixed 模式只盖住下半脸，上半脸的点头/表情仍来自视频底片。"""
    cli = _load_lipsync_cli()
    current = [[[1.0, 1.0, 1.0]] for _ in range(96)]
    patch = [[[9.0, 9.0, 9.0]] for _ in range(96)]

    assert cli._compose_reference(current, patch, "frame") is current

    composed = cli._compose_reference(current, patch, "fixed")
    assert composed[:48] == [[[1.0, 1.0, 1.0]] for _ in range(48)]
    assert composed[48:] == [[[9.0, 9.0, 9.0]] for _ in range(48)]
    assert current[48] == [[1.0, 1.0, 1.0]], "不能就地改坏当前帧"


def test_mouth_window_only_covers_lips():
    """融合窗口必须只覆盖嘴唇周围，鼻子/脸颊/下巴保留底片原帧。

    回归：早期窗口从脸部 42% 一路铺到下巴、横向近全宽，实测 34.5% 的人脸框
    被 96×96 放大图接管，成片鼻下到下巴整片糊掉（用户反馈「嘴巴都扭曲了」）。
    """
    cli = _load_lipsync_cli()
    width, height = 191, 283
    values = cli._mouth_window((width, height), (0.60, 0.91, 0.24, 0.76))
    assert len(values) == height
    assert all(len(row) == width for row in values)

    # 额头/眼睛/鼻梁完全不动
    assert max(max(row) for row in values[: int(height * 0.55)]) == 0.0
    # 左右脸颊外缘完全不动
    assert max(row[0] for row in values) == 0.0
    assert max(row[-1] for row in values) == 0.0
    # 嘴部中心全量接管
    assert values[int(height * 0.75)][int(width * 0.5)] == pytest.approx(1.0, abs=1e-6)
    # 下巴外缘不该被接管
    assert max(values[-1]) == 0.0
    # 覆盖面积相对旧版 34.5% 显著收紧
    covered = sum(1 for row in values for value in row if value > 0.5)
    assert covered / (width * height) < 0.20


def test_mouth_window_edges_are_soft():
    """软边过渡，避免矩形补丁边界；靠边权重低于中心。"""
    cli = _load_lipsync_cli()
    width, height = 191, 283
    values = cli._mouth_window((width, height), (0.60, 0.91, 0.24, 0.76))
    center = values[int(height * 0.75)][int(width * 0.5)]
    top_row = int(height * 0.60)
    assert any(0.0 < value < 1.0 for value in values[top_row])
    assert 0.0 < values[top_row][int(width * 0.5)] < center
    assert values[int(height * 0.62)][int(width * 0.26)] < center


def test_cli_exposes_mouth_window_controls():
    """窗口与锐化强度要可调，便于对照旧行为与调参。"""
    import sys

    path = Path(__file__).resolve().parents[1] / "tools" / "lipsync" / "wav2lip_cli.py"
    result = subprocess.run(
        [sys.executable, str(path), "--help"],
        capture_output=True, text=True, check=True,
    )
    for flag in ("--mouth-window", "--blend-start", "--sharpen", "--detect-interval"):
        assert flag in result.stdout


# ---------- 纯文生视频（native） ----------

def test_native_slices_are_lossless_and_bounded():
    """长段按语义切成 5-15s 切片，拼回去不能丢字；短段保持一片。"""
    from types import SimpleNamespace

    from app.services.talking_head import NATIVE_CHARS_PER_SECOND, NATIVE_MAX_SECONDS

    text = "第一句话说清楚问题是什么。" * 12
    parts = TalkingHeadService._native_slices(SimpleNamespace(text=text))
    assert len(parts) > 1
    assert "".join(parts) == text
    assert all(len(p) / NATIVE_CHARS_PER_SECOND <= NATIVE_MAX_SECONDS + 1 for p in parts)

    short = TalkingHeadService._native_slices(SimpleNamespace(text="今天聊一个反常识结论。"))
    assert short == ["今天聊一个反常识结论。"]


def test_native_render_uses_model_audio_without_tts(tmp_path: Path):
    """native 不走克隆 TTS、不跑 Wav2Lip，台词交给模型原生音轨。"""
    performance = StubPerformance()
    service, project = _service_with_portrait(
        tmp_path, performance_provider=performance, default_mode="native",
    )
    service._download = lambda url, target: target.write_bytes(b"NATIVE_MP4" * 200)
    result = service.render(project["id"])

    assert result["mode"] == "native"
    assert result["native_segments"] == 2
    assert result["lip_sync"] is True
    assert result["simulated"] is False
    assert result["lipsync_segments"] == 0
    assert result["performance_segments"] == 0
    assert result["voice_id"] is None
    assert result["native_subtitles_burned"] is True
    assert result["asset_url"].endswith(".mp4")
    assert service.voice_provider.calls == []
    assert len(performance.calls) == 2
    for call in performance.calls:
        assert call["native_audio"] is True
        assert call["native_subtitles"] is False
        assert call["dialogue"]
        assert call["reference_images"]
        assert call["aspect_ratio"] == "9:16"
        assert 5 <= call["duration_seconds"] <= 15


def test_native_slices_are_cached_and_reused_on_failure(tmp_path: Path):
    """前面切片成功后应缓存；后续供应商失败时重跑不再重复提交付费任务。"""
    def _fat_runner(cmd, **kwargs):
        out = str(cmd[-1])
        if "ffprobe" in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="3.0\n", stderr="")
        if out.endswith(".mp4"):
            Path(out).write_bytes(b"NATIVE_MP4" * 300)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    first = StubPerformance()
    service, project = _service_with_portrait(
        tmp_path, performance_provider=first, default_mode="native", runner=_fat_runner,
    )
    service._download = lambda url, target: target.write_bytes(b"NATIVE_MP4" * 300)
    first_result = service.render(project["id"])
    assert first_result["native_cached_segments"] == 0
    assert len(first.calls) == 2

    # 同一项目重跑时供应商全部失败，但缓存命中应正常出片且不再提交
    second = StubPerformance(fail=True)
    retry = TalkingHeadService(
        service.store, service.assets, FakeVoiceProvider(),
        performance_provider=second, default_mode="native", runner=_fat_runner,
        ffmpeg_path=service.ffmpeg_path,
    )
    retry._download = lambda url, target: target.write_bytes(b"NATIVE_MP4" * 300)
    result = retry.render(project["id"])
    assert result["native_cached_segments"] == 2
    assert result["native_segments"] == 2
    assert second.calls == []


def test_native_cache_key_changes_with_inputs():
    portrait = b"portrait-bytes"
    base = TalkingHeadService._native_cache_key(portrait, "台词 A", "字幕", 6, "model-T")
    assert TalkingHeadService._native_cache_key(portrait, "台词 A", "字幕", 6, "model-T") == base
    assert TalkingHeadService._native_cache_key(portrait, "台词 B", "字幕", 6, "model-T") != base
    assert TalkingHeadService._native_cache_key(portrait, "台词 A", "字幕", 7, "model-T") != base
    assert TalkingHeadService._native_cache_key(b"other", "台词 A", "字幕", 6, "model-T") != base


def test_dialogue_lines_split_on_pauses_within_char_limit():
    lines = TalkingHeadService._split_dialogue_lines(
        "很多人以为，AI 科普最难的是把模型讲清楚。其实真正难的是，让听众听完就知道下一步做什么。"
    )
    assert lines
    assert all(len(line) <= 18 for line in lines)
    assert "".join(lines).replace(" ", "") == (
        "很多人以为，AI科普最难的是把模型讲清楚。其实真正难的是，让听众听完就知道下一步做什么。"
    ).replace(" ", "")
    assert TalkingHeadService._split_dialogue_lines("   ") == []


def test_dialogue_subtitle_filter_distributes_time_by_length(tmp_path: Path):
    text = "第一行短。第二行是一句明显更长一些的台词，用于验证时长按字数分配。"
    expression = TalkingHeadService._dialogue_subtitle_filter(
        text, 12.0, tmp_path, prefix="s01"
    )
    assert expression
    assert expression.count("drawtext=") == len(TalkingHeadService._split_dialogue_lines(text))
    assert "enable='between(t,0.000," in expression
    assert "y=h*0.80" in expression
    assert "fontcolor=white" in expression
    assert (tmp_path / "s01-00.txt").read_text(encoding="utf-8")

    # 空台词 / 零时长不产生滤镜，不影响出片
    assert TalkingHeadService._dialogue_subtitle_filter("   ", 12.0, tmp_path) is None
    assert TalkingHeadService._dialogue_subtitle_filter("有台词", 0.0, tmp_path) is None


def test_native_burn_subtitles_combines_headline_and_dialogue(tmp_path: Path):
    captured: dict[str, object] = {}

    def _runner(cmd, **kwargs):
        captured["cmd"] = cmd
        out = str(cmd[-1])
        if "ffprobe" in str(cmd[0]):
            return subprocess.CompletedProcess(cmd, 0, stdout="8.0\n", stderr="")
        Path(out).write_bytes(b"SUBTITLED" * 200)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    service, _ = _service_with_portrait(tmp_path, runner=_runner)
    clip = tmp_path / "segment.mp4"
    clip.write_bytes(b"RAW" * 200)
    output = service._burn_native_subtitles(
        clip, "第一行。第二行台词更长一些。", tmp_path, 1, headline="要点字幕"
    )
    assert output != clip
    vf = captured["cmd"][captured["cmd"].index("-vf") + 1]
    assert "y=h*0.10" in vf  # 顶部要点
    assert "y=h*0.80" in vf  # 底部逐句台词
    assert "between(t," in vf


def test_native_cache_key_changes_with_subtitle_version():
    base = TalkingHeadService._native_cache_key(b"portrait", "台词", "字幕", 6, "model")
    assert base != hashlib.sha256(b"portrait" + "台词字幕6model".encode()).hexdigest()


def test_native_render_requires_video_provider(tmp_path: Path):
    """没有视频模型凭据时明确报错，而不是悄悄退回会糊嘴的 hybrid。"""
    service, project = _service_with_portrait(tmp_path, default_mode="native")
    with pytest.raises(TalkingHeadError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 503
    assert "视频模型" in str(exc.value)


def test_native_render_failure_does_not_fall_back_to_lipsync(tmp_path: Path):
    """生成失败要带出原因并停下，不能偷偷切回本地唇形。"""
    performance = StubPerformance(fail=True)
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(
        tmp_path, performance_provider=performance, lipsync=lipsync,
        default_mode="native",
    )
    with pytest.raises(TalkingHeadError) as exc:
        service.render(project["id"])
    assert exc.value.status_code == 502
    assert "切片生成失败" in str(exc.value)
    assert lipsync.calls == 0
    assert service.voice_provider.calls == []


def test_render_explicit_hybrid_overrides_default(tmp_path: Path):
    """显式 mode=hybrid 仍能走原来的克隆音色 + 唇形链路。"""
    lipsync = StubLipSync([("clip",), ("clip",)])
    service, project = _service_with_portrait(
        tmp_path, lipsync=lipsync, default_mode="native",
    )
    result = service.render(project["id"], "vc-1", mode="hybrid")
    assert result["mode"] == "hybrid"
    assert result["lipsync_segments"] == 2


def test_render_rejects_unknown_mode(tmp_path: Path):
    service, project = _service_with_portrait(tmp_path, default_mode="native")
    with pytest.raises(TalkingHeadError):
        service.render(project["id"], "vc-1", mode="nonsense")


def test_native_uncertain_submission_does_not_retry(tmp_path: Path):
    """供应商 5xx 时任务可能已受理，必须停下并提示核对，绝不自动重试。"""
    from app.providers.media import VideoSubmissionUncertainError

    class UncertainProvider:
        ready = True

        def __init__(self):
            self.calls = 0

        def generate_video(self, project):
            self.calls += 1
            raise VideoSubmissionUncertainError("供应商 HTTP 502，任务是否已受理未知。")

    provider = UncertainProvider()
    service, project = _service_with_portrait(
        tmp_path, performance_provider=provider, default_mode="native",
    )
    with pytest.raises(TalkingHeadError) as exc:
        service.render(project["id"])
    assert provider.calls == 1
    assert "不自动重试" in str(exc.value)
    assert service.voice_provider.calls == []
