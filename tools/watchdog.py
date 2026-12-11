#!/usr/bin/env python3
"""开发服务守护进程。

做两件事：
1. 用干净环境（去掉沙箱注入的 PYTHONPATH shim）启动 uvicorn，
   避免长时间运行后 broker capability 过期导致静态文件响应体被截断。
2. 定时探活，校验响应体的实际字节数是否等于 Content-Length；
   连续 N 次异常就重启服务，实现自愈。

用法：
    set -a && source .env && set +a
    env -u PYTHONPATH .venv/bin/python tools/watchdog.py

可通过环境变量调整：
    WATCHDOG_PORT      监听端口（默认 8000）
    WATCHDOG_INTERVAL  探活间隔秒数（默认 30）
    WATCHDOG_FAILS     连续失败多少次触发重启（默认 2）
    WATCHDOG_RELOAD    设为 0 关闭热重载（默认 1，开启）
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("WATCHDOG_PORT", "8000"))
INTERVAL = float(os.environ.get("WATCHDOG_INTERVAL", "30"))
FAIL_THRESHOLD = int(os.environ.get("WATCHDOG_FAILS", "2"))
RELOAD = os.environ.get("WATCHDOG_RELOAD", "1") != "0"
LOG_PATH = Path(
    os.environ.get("WATCHDOG_LOG", str(PROJECT_ROOT / "data" / "watchdog.log"))
)

# 探活路径：/health 是小 JSON，/ 是静态文件（capability 过期时正文会被截断）。
PROBE_PATHS = ("/health", "/")


def log(message: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def clean_env() -> dict[str, str]:
    """构造子进程环境：保留已加载的 .env 变量，去掉沙箱 shim。"""
    env = os.environ.copy()
    pythonpath = [
        entry
        for entry in env.get("PYTHONPATH", "").split(os.pathsep)
        if entry and "sandbox-center-runtime-kit" not in entry
    ]
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    else:
        env.pop("PYTHONPATH", None)
    return env


def probe(path: str) -> tuple[bool, str]:
    """请求一个路径，返回 (是否健康, 说明)。

    关键校验：响应体实际字节数必须等于声明的 Content-Length。
    uvicorn 的 FileResponse 会声明 Content-Length，但 shim 的 broker
    capability 过期后文件读不出来，导致 "Response content shorter than
    Content-Length" —— 此时 HTTP 头仍是 200，但正文一个字节都没有。
    """
    try:
        with urllib.request.urlopen(
            f"http://{HOST}:{PORT}{path}", timeout=8
        ) as response:
            body = response.read()
            declared = response.headers.get("Content-Length")
            if declared is not None and len(body) != int(declared):
                return False, f"{path}: 响应 {len(body)}B != Content-Length {declared}B"
            return True, f"{path}: {len(body)}B"
    except urllib.error.HTTPError as exc:
        return False, f"{path}: HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 守护脚本需要吞掉所有异常继续跑
        return False, f"{path}: {type(exc).__name__}: {exc}"


def start_server() -> subprocess.Popen[bytes]:
    cmd = [
        str(PROJECT_ROOT / ".venv" / "bin" / "python"),
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        HOST,
        "--port",
        str(PORT),
    ]
    if RELOAD:
        cmd.append("--reload")
    log(f"启动服务: {' '.join(cmd)} (reload={'on' if RELOAD else 'off'})")
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,  # 独立进程组，便于整组清理 reload 子进程
    )
    return proc


def stop_server(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    log(f"停止服务进程组 pid={proc.pid}")
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait(timeout=5)
    log("服务已停止")


def drain_output(proc: subprocess.Popen[bytes]) -> None:
    """读出 uvicorn 已缓冲的日志，避免管道写满阻塞子进程。"""
    if proc.stdout is None:
        return
    while True:
        line = proc.stdout.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace").rstrip()
        if text:
            log(f"[uvicorn] {text}")


def main() -> None:
    log(f"watchdog 启动: port={PORT} interval={INTERVAL}s fails={FAIL_THRESHOLD}")
    proc = start_server()
    consecutive_failures = 0
    heartbeat = 0
    # 刚启动给 3 秒初始化时间
    time.sleep(3)

    try:
        while True:
            heartbeat += 1
            if proc.poll() is not None:
                drain_output(proc)
                log(f"服务进程意外退出 (code={proc.returncode})，立即重启")
                stop_server(proc)
                proc = start_server()
                consecutive_failures = 0
                time.sleep(3)
                continue

            results = [probe(path) for path in PROBE_PATHS]
            details = "; ".join(detail for _, detail in results)
            if all(ok for ok, _ in results):
                if consecutive_failures:
                    log(f"服务恢复正常: {details}")
                elif heartbeat % 10 == 0:
                    # 每 10 次探活（默认约 5 分钟）记一次心跳，证明守护仍在运行。
                    log(f"心跳: 服务正常 · {details}")
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                log(f"探活失败 ({consecutive_failures}/{FAIL_THRESHOLD}): {details}")
                if consecutive_failures >= FAIL_THRESHOLD:
                    log("连续失败达到阈值，重启服务")
                    stop_server(proc)
                    drain_output(proc)
                    proc = start_server()
                    consecutive_failures = 0
                    time.sleep(3)

            drain_output(proc)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        log("watchdog 收到中断，正在停止")
    finally:
        stop_server(proc)


if __name__ == "__main__":
    sys.exit(main())
