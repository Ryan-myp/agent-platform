"""声音克隆模块测试：适配器行为、凭据边界、本地兜底标记。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from app.providers.voice_clone import (
    LocalVoiceCloneProvider,
    VoiceCloneError,
    VoiceCloneSubmissionUncertainError,
    VoiceProfile,
    VoiceProfileStore,
    VolcengineVoiceCloneProvider,
    create_voice_clone_provider,
    probe_audio_duration,
)


def _volc(tmp_path: Path, handler) -> VolcengineVoiceCloneProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return VolcengineVoiceCloneProvider(
        base_url="https://voice.example.com",
        api_key="sk-test",
        client=client,
    )


def test_voice_profile_store_round_trip_and_hides_sample(tmp_path: Path):
    store = VoiceProfileStore(tmp_path / "voice-profiles")
    profile = VoiceProfile(
        voice_id="vc-123", name="主人声", provider="volcengine",
        sample_asset_url="/media/sample.wav",
    )
    store.save(profile)
    loaded = store.get("vc-123")
    assert loaded is not None
    assert loaded.name == "主人声"
    # 档案里只有标识，不含原始音频或指纹
    public = loaded.to_public()
    assert "audio" not in public and "base64" not in public
    assert store.list()[0].voice_id == "vc-123"
    assert store.delete("vc-123") is True
    assert store.get("vc-123") is None


def test_volcengine_clone_voice_returns_profile(tmp_path: Path):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        body = json.loads(request.content)
        captured["sample_len"] = len(base64.b64decode(body["audio_base64"]))
        return httpx.Response(200, json={"voice_id": "volc-abc"})

    provider = _volc(tmp_path, handler)
    sample = b"\x00" * 4096
    profile = provider.clone_voice(sample=sample, name="我的声音")
    assert profile.voice_id == "volc-abc"
    assert profile.simulated is False
    assert captured["auth"] == "Bearer sk-test"
    assert captured["sample_len"] == 4096
    assert captured["url"].endswith("/voice/clone")


def test_volcengine_clone_voice_rejects_tiny_sample(tmp_path: Path):
    provider = _volc(tmp_path, lambda request: httpx.Response(200, json={"voice_id": "x"}))
    with pytest.raises(VoiceCloneError) as exc:
        provider.clone_voice(sample=b"\x00" * 10, name="太短")
    assert exc.value.status_code == 422


def test_volcengine_clone_voice_missing_id_is_uncertain(tmp_path: Path):
    provider = _volc(tmp_path, lambda request: httpx.Response(200, json={}))
    with pytest.raises(VoiceCloneSubmissionUncertainError):
        provider.clone_voice(sample=b"\x00" * 4096, name="无 id")


def test_volcengine_synthesize_returns_audio_bytes(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("/tts")
        return httpx.Response(200, content=b"RIFFxxxxWAVE", headers={"content-type": "audio/wav"})

    provider = _volc(tmp_path, handler)
    audio = provider.synthesize(text="你好世界", voice_id="volc-abc")
    assert audio == b"RIFFxxxxWAVE"


def test_volcengine_synthesize_downloads_url(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/tts"):
            return httpx.Response(200, json={"audio_url": "https://cdn.example.com/a.wav"})
        return httpx.Response(200, content=b"AUDIO-DATA", headers={"content-type": "audio/wav"})

    provider = _volc(tmp_path, handler)
    assert provider.synthesize(text="hi", voice_id="v") == b"AUDIO-DATA"


def test_volcengine_requires_api_key(tmp_path: Path):
    provider = VolcengineVoiceCloneProvider(base_url="https://x", api_key="")
    assert provider.ready is False
    with pytest.raises(VoiceCloneError):
        provider.synthesize(text="hi", voice_id="v")


def test_local_provider_marks_simulated():
    provider = LocalVoiceCloneProvider(say_path="/usr/bin/say")
    assert provider.simulated is True
    profile = provider.clone_voice(sample=b"\x00" * 4096, name="兜底")
    assert profile.simulated is True
    assert profile.provider == "local"


def test_local_provider_rejects_empty_sample():
    provider = LocalVoiceCloneProvider(say_path="/usr/bin/say")
    with pytest.raises(VoiceCloneError):
        provider.clone_voice(sample=b"", name="空")


def test_create_provider_falls_back_to_local_without_credentials():
    provider = create_voice_clone_provider({})
    assert isinstance(provider, LocalVoiceCloneProvider)


def test_create_provider_uses_volcengine_with_credentials():
    provider = create_voice_clone_provider(
        {"provider": "volcengine", "base_url": "https://v", "api_key": "k"}
    )
    assert isinstance(provider, VolcengineVoiceCloneProvider)
    assert provider.simulated is False


def test_probe_audio_duration_reads_wav_header(tmp_path: Path):
    import wave

    path = tmp_path / "a.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x00\x00" * 16000)  # 1 秒
    assert probe_audio_duration(path.read_bytes()) == pytest.approx(1.0, abs=0.02)
    assert probe_audio_duration(b"not-a-wav") == 0.0
