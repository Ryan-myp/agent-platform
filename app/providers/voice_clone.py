"""声音克隆与语音合成。

口播智能体的核心是「用操盘人自己的声音讲」。本模块提供两层能力：

1. ``clone_voice``：上传一段干净人声样本，训练出可复用的音色（voice_id）。
2. ``synthesize``：用指定音色把文本念成音频字节。

适配器分两类：
- ``VolcengineVoiceCloneProvider``：真实火山引擎声音复刻 + 语音合成。
- ``LocalVoiceCloneProvider``：无第三方凭据时的兜底，用本机 ``say`` 合成，
  **并不做真正的音色克隆**，因此产出的音色档案显式标记 ``simulated=True``，
  不得当作真人音色对外发布。

所有原始音频样本只落在本机媒体目录，音色档案只记录 voice_id 与元信息，
不把样本或其指纹写进数据库或日志。
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
import wave
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import httpx


class VoiceCloneError(RuntimeError):
    """声音克隆或合成失败；``status_code`` 供 API 层透出。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class VoiceCloneSubmissionUncertainError(VoiceCloneError):
    """克隆/合成请求可能已被供应商受理，但结果不可确认，禁止自动重试以避免重复扣费。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class VoiceProfile:
    """一个可用音色的档案；不含原始样本，只记标识与来源。"""

    voice_id: str
    name: str
    provider: str
    simulated: bool = False
    source: str = "clone"
    locale: str = "zh-CN"
    created_at: str = field(default_factory=_utc_now)
    sample_asset_url: str | None = None
    note: str = ""

    def to_public(self) -> dict[str, Any]:
        """对外暴露的字段：刻意不包含任何原始音频或指纹。"""
        return asdict(self)


class VoiceProfileStore:
    """音色档案以 JSON 落盘，一个音色一个文件，便于批量与审计。"""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, voice_id: str) -> Path:
        safe = "".join(ch for ch in voice_id if ch.isalnum() or ch in {"-", "_"})
        if not safe:
            raise VoiceCloneError("音色标识无效。", 400)
        return self.directory / f"{safe}.json"

    def save(self, profile: VoiceProfile) -> VoiceProfile:
        self._path(profile.voice_id).write_text(
            json.dumps(profile.to_public(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return profile

    def get(self, voice_id: str) -> VoiceProfile | None:
        path = self._path(voice_id)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return VoiceProfile(**data)

    def list(self) -> list[VoiceProfile]:
        profiles: list[VoiceProfile] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                profiles.append(VoiceProfile(**json.loads(path.read_text(encoding="utf-8"))))
            except (json.JSONDecodeError, TypeError):
                continue
        return profiles

    def delete(self, voice_id: str) -> bool:
        path = self._path(voice_id)
        if path.exists():
            path.unlink()
            return True
        return False


class VoiceCloneProvider(Protocol):
    """声音克隆适配器协议。"""

    @property
    def ready(self) -> bool: ...

    @property
    def simulated(self) -> bool: ...

    def clone_voice(self, *, sample: bytes, name: str, sample_mime: str = "audio/wav") -> VoiceProfile: ...

    def synthesize(self, *, text: str, voice_id: str) -> bytes: ...


class LocalVoiceCloneProvider:
    """无第三方凭据时的本地兜底：用本机 ``say`` 合成，不做真正克隆。

    只保证「管线可跑通、能听到声音」，音色档案显式 ``simulated=True``。
    """

    def __init__(self, *, say_path: str | None = None, voice: str = "Meijia", rate: int = 175):
        self.say_path = say_path or shutil.which("say")
        self.voice = voice
        self.rate = rate

    @property
    def ready(self) -> bool:
        return bool(self.say_path)

    @property
    def simulated(self) -> bool:
        return True

    def clone_voice(self, *, sample: bytes, name: str, sample_mime: str = "audio/wav") -> VoiceProfile:
        if not self.ready:
            raise VoiceCloneError("本机没有可用的语音合成命令（say），无法生成兜底音色。", 503)
        # 兜底并不解析样本，只登记一个本地音色标识；
        # 但会校验样本非空，避免「假装克隆」了空文件。
        if not sample or len(sample) < 1024:
            raise VoiceCloneError("声音样本太短或为空，至少需要一段可听的清晰人声。", 422)
        return VoiceProfile(
            voice_id=f"local-{uuid4().hex[:12]}",
            name=name.strip() or "本机音色",
            provider="local",
            simulated=True,
            source="fallback",
            note="本地兜底音色，未做真实声音克隆；正式出片请配置火山引擎声音复刻。",
        )

    def synthesize(self, *, text: str, voice_id: str) -> bytes:
        if not self.ready:
            raise VoiceCloneError("本机没有可用的语音合成命令（say）。", 503)
        clean = (text or "").strip()
        if not clean:
            raise VoiceCloneError("要合成的文本为空。", 422)
        with tempfile.TemporaryDirectory(prefix="voice-clone-") as tmp:
            aiff = Path(tmp) / "out.aiff"
            try:
                subprocess.run(
                    [self.say_path, "-v", self.voice, "-r", str(self.rate), "-o", str(aiff), clean],
                    check=True, timeout=120, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                raise VoiceCloneError(f"本地语音合成失败：{exc}", 502) from exc
            if not aiff.exists() or aiff.stat().st_size == 0:
                raise VoiceCloneError("本地语音合成没有产出音频。", 502)
            return aiff.read_bytes()


class VolcengineVoiceCloneProvider:
    """火山引擎声音复刻 + 语音合成适配器。

    端点形状与火山官方「声音复刻 / 语音合成」一致：
    - 克隆：``POST {base_url}/voice/clone``（base64 音频 + 名称）-> ``{voice_id}``
    - 合成：``POST {base_url}/tts``（text + voice_id）-> 音频字节（或 ``{audio_url}`` 再下载）

    由于火山签名体系较重，此适配器默认走「Bearer Key + 官方兼容网关」；
    如使用 AK/SK 直连，可在网关层完成签名，本适配器不改动调用形状。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        clone_path: str = "/voice/clone",
        tts_path: str = "/tts",
        timeout_seconds: int = 120,
        client: httpx.Client | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.clone_path = clone_path
        self.tts_path = tts_path
        self.timeout_seconds = timeout_seconds
        self.client = client or httpx.Client(timeout=httpx.Timeout(timeout_seconds, connect=20.0))

    @property
    def ready(self) -> bool:
        return bool(self.api_key and self.base_url)

    @property
    def simulated(self) -> bool:
        return False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def clone_voice(self, *, sample: bytes, name: str, sample_mime: str = "audio/wav") -> VoiceProfile:
        if not self.ready:
            raise VoiceCloneError("火山引擎声音克隆未配置 API Key 或地址。", 400)
        if not sample or len(sample) < 1024:
            raise VoiceCloneError("声音样本太短或为空，至少需要一段可听的清晰人声。", 422)
        body = {
            "name": (name or "克隆音色").strip()[:60],
            "audio_base64": base64.b64encode(sample).decode("ascii"),
            "mime_type": sample_mime or "audio/wav",
            "locale": "zh-CN",
        }
        try:
            response = self.client.post(
                f"{self.base_url}{self.clone_path}", headers=self._headers(), json=body
            )
        except httpx.HTTPError as exc:
            raise VoiceCloneSubmissionUncertainError(
                "声音克隆请求异常，供应商是否已受理未知；请先在控制台核对后再决定是否重试。",
                502,
            ) from exc
        if response.status_code >= 400:
            raise VoiceCloneError(f"声音克隆失败：{_error_text(response)}", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise VoiceCloneSubmissionUncertainError(
                "声音克隆已响应，但返回内容无法识别；请核对供应商任务后再重试。", 502
            ) from exc
        voice_id = str((payload or {}).get("voice_id") or (payload or {}).get("id") or "").strip()
        if not voice_id:
            raise VoiceCloneSubmissionUncertainError(
                "声音克隆响应里没有 voice_id，任务是否成功未知。", 502
            )
        return VoiceProfile(
            voice_id=voice_id,
            name=(name or "克隆音色").strip()[:60],
            provider="volcengine",
            simulated=False,
            source="clone",
        )

    def synthesize(self, *, text: str, voice_id: str) -> bytes:
        if not self.ready:
            raise VoiceCloneError("火山引擎语音合成未配置 API Key 或地址。", 400)
        clean = (text or "").strip()
        if not clean:
            raise VoiceCloneError("要合成的文本为空。", 422)
        if not voice_id:
            raise VoiceCloneError("缺少音色标识。", 422)
        try:
            response = self.client.post(
                f"{self.base_url}{self.tts_path}",
                headers=self._headers(),
                json={"text": clean, "voice_id": voice_id, "format": "wav", "locale": "zh-CN"},
            )
        except httpx.HTTPError as exc:
            raise VoiceCloneError("语音合成请求异常。", 502) from exc
        if response.status_code >= 400:
            raise VoiceCloneError(f"语音合成失败：{_error_text(response)}", response.status_code)
        content_type = (response.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            try:
                payload = response.json()
            except ValueError as exc:
                raise VoiceCloneError("语音合成返回内容无法识别。", 502) from exc
            audio_url = str((payload or {}).get("audio_url") or "").strip()
            if audio_url:
                return self._download(audio_url)
            audio_b64 = (payload or {}).get("audio_base64")
            if audio_b64:
                return base64.b64decode(audio_b64)
            raise VoiceCloneError("语音合成响应里没有音频。", 502)
        if not response.content:
            raise VoiceCloneError("语音合成没有返回音频内容。", 502)
        return response.content

    def _download(self, url: str) -> bytes:
        try:
            response = self.client.get(url, timeout=self.timeout_seconds)
        except httpx.HTTPError as exc:
            raise VoiceCloneError("下载合成音频失败。", 502) from exc
        if response.status_code >= 400 or not response.content:
            raise VoiceCloneError("下载合成音频失败。", 502)
        return response.content


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "").strip()[:300] or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        for key in ("message", "msg", "error", "detail"):
            value = payload.get(key)
            if value:
                return str(value)[:300]
    return str(payload)[:300]


def create_voice_clone_provider(profile_params: dict[str, Any] | None = None) -> VoiceCloneProvider:
    """根据配置选择适配器：有火山凭据走真实克隆，否则退本地兜底。

    ``profile_params`` 约定：
    - ``provider``: ``"volcengine"`` / ``"local"``
    - ``base_url`` / ``api_key`` / ``clone_path`` / ``tts_path``（火山时用）
    - ``voice``（本地兜底音色，默认 Meijia）
    """
    params = profile_params or {}
    provider = str(params.get("provider") or "").strip().lower()
    base_url = str(params.get("base_url") or "").strip()
    api_key = str(params.get("api_key") or "").strip()
    if provider == "volcengine" or (base_url and api_key):
        return VolcengineVoiceCloneProvider(
            base_url=base_url,
            api_key=api_key,
            clone_path=str(params.get("clone_path") or "/voice/clone"),
            tts_path=str(params.get("tts_path") or "/tts"),
            timeout_seconds=int(params.get("timeout_seconds") or 120),
        )
    return LocalVoiceCloneProvider(voice=str(params.get("voice") or "Meijia"))


def probe_audio_duration(wav_bytes: bytes) -> float:
    """读 wav 头取时长；给不出就返回 0（调用方应容忍）。"""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
            handle.write(wav_bytes)
            path = Path(handle.name)
        try:
            with wave.open(str(path), "rb") as reader:
                frames = reader.getnframes()
                rate = reader.getframerate() or 1
                return round(frames / float(rate), 3)
        finally:
            path.unlink(missing_ok=True)
    except (wave.Error, OSError, EOFError):
        return 0.0
