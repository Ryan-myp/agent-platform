"""tools/watchdog.py 的探活与自愈逻辑测试。

不真实启动 uvicorn，用 monkeypatch 注入假的 probe / start / stop，
验证「响应体被截断会被识别为失败」以及「连续失败触发重启」。
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("watchdog", ROOT / "tools" / "watchdog.py")
watchdog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog)


@pytest.fixture(autouse=True)
def _silence_watchdog_log(monkeypatch):
    """测试不要写进 data/watchdog.log，避免污染真实守护日志。"""
    monkeypatch.setattr(watchdog, "log", lambda message: None)


class FakeResponse:
    def __init__(self, body: bytes, declared: int | None):
        self._body = body
        self.headers = {}
        if declared is not None:
            self.headers["Content-Length"] = str(declared)

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_probe_detects_truncated_body(monkeypatch):
    """正文字节数小于 Content-Length 时必须判为失败（半死状态的核心特征）。"""
    monkeypatch.setattr(
        watchdog.urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"", 12412)
    )
    ok, detail = watchdog.probe("/")
    assert ok is False
    assert "Content-Length" in detail


def test_probe_accepts_complete_body(monkeypatch):
    monkeypatch.setattr(
        watchdog.urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"x" * 154, 154)
    )
    ok, detail = watchdog.probe("/health")
    assert ok is True
    assert "154B" in detail


def test_probe_accepts_missing_content_length(monkeypatch):
    """没声明 Content-Length 的响应当作健康，不做长度校验。"""
    monkeypatch.setattr(
        watchdog.urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"ok", None)
    )
    ok, _ = watchdog.probe("/health")
    assert ok is True


def test_probe_handles_connection_error(monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("refused")

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", boom)
    ok, detail = watchdog.probe("/")
    assert ok is False
    assert "ConnectionError" in detail


def test_clean_env_strips_sandbox_shim(monkeypatch):
    monkeypatch.setenv(
        "PYTHONPATH",
        "/some/app:/Applications/WorkBuddy.app/x/sandbox-center-runtime-kit/shim:/other",
    )
    env = watchdog.clean_env()
    pp = env.get("PYTHONPATH", "")
    assert "sandbox-center-runtime-kit" not in pp
    assert "/some/app" in pp and "/other" in pp


def test_clean_env_removes_pythonpath_when_only_shim(monkeypatch):
    monkeypatch.setenv(
        "PYTHONPATH", "/Applications/WorkBuddy.app/x/sandbox-center-runtime-kit/shim"
    )
    env = watchdog.clean_env()
    assert "PYTHONPATH" not in env


class _StopLoop(Exception):
    """哨兵异常：穿透 main 的 while 循环，用于测试。"""


def test_main_restarts_after_consecutive_failures(monkeypatch):
    """连续探活失败达到阈值时，主循环会停止旧进程并重新启动。"""

    class FakeProc:
        stdout = io.BytesIO(b"")

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        @property
        def returncode(self):
            return 0

        pid = 1

    starts = {"n": 0}
    stops = {"n": 0}

    def counting_start():
        starts["n"] += 1
        if starts["n"] >= 3:
            # 已发生过一次重启（第 2 次 start），再启动时退出循环
            raise _StopLoop
        return FakeProc()

    monkeypatch.setattr(watchdog, "start_server", counting_start)
    monkeypatch.setattr(
        watchdog, "stop_server", lambda proc: stops.__setitem__("n", stops["n"] + 1)
    )
    monkeypatch.setattr(watchdog, "drain_output", lambda proc: None)
    monkeypatch.setattr(watchdog, "probe", lambda path: (False, f"{path}: broken"))
    monkeypatch.setattr(watchdog.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(watchdog, "FAIL_THRESHOLD", 2)
    monkeypatch.setattr(watchdog, "INTERVAL", 0)

    with pytest.raises(_StopLoop):
        watchdog.main()

    # 哨兵在第 3 次 start 时抛出；在此之前发生了重启（stop 至少 1 次）。
    assert starts["n"] == 3
    assert stops["n"] >= 1
