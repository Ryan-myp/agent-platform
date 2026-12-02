from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any


MAX_CODE_CHARS = 24_000
MAX_STDOUT_BYTES = 16_000
MAX_STDERR_BYTES = 16_000
MAX_WORKSPACE_BYTES = 32 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 20
DEFAULT_MEMORY_MB = 256
DEFAULT_CPUS = 1
DEFAULT_PIDS = 64

_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


class SandboxError(RuntimeError):
    """A safe, user-facing sandbox failure."""


def sandbox_supported() -> bool:
    """Kern relies on Linux namespaces; other hosts must not get a fake sandbox."""
    return os.name == "posix" and sys.platform.startswith("linux")


def sandbox_sdk_available() -> bool:
    try:
        return importlib.util.find_spec("kern_sandbox") is not None
    except (ImportError, ValueError):
        return False


def _truncate_utf8(value: str, limit: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return value, False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


class KernSandboxRunner:
    """Narrow adapter around kern-sandbox with no host mounts or network access."""

    def __init__(
        self,
        *,
        sdk_factory: Callable[[], Any] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        memory_mb: int = DEFAULT_MEMORY_MB,
        cpus: float = DEFAULT_CPUS,
        pids: int = DEFAULT_PIDS,
        workspace_root: Path | None = None,
    ) -> None:
        self._sdk_factory = sdk_factory or self._load_sdk
        self._sdk: Any | None = None
        self.timeout_seconds = max(1, min(int(timeout_seconds), 60))
        self.memory_mb = max(64, min(int(memory_mb), 2048))
        self.cpus = max(0.1, min(float(cpus), 8.0))
        self.pids = max(16, min(int(pids), 512))
        self.workspace_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else Path(tempfile.gettempdir()).resolve() / "agent-platform-sandbox"
        )

    @staticmethod
    def _load_sdk() -> Any:
        try:
            return importlib.import_module("kern_sandbox")
        except (ImportError, OSError) as error:
            raise SandboxError(
                "kern-sandbox 尚未安装或当前宿主不可用；"
                "请安装项目的 sandbox 可选依赖并在 Linux 运行。"
            ) from error

    def _client(self) -> Any:
        if self._sdk is None:
            self._sdk = self._sdk_factory()
        return self._sdk

    def run(self, *, project_id: str, code: str) -> dict[str, Any]:
        if not sandbox_supported():
            raise SandboxError("当前系统不支持 kern-sandbox；仅 Linux 宿主可以执行隔离 Python。")
        if not _PROJECT_ID.fullmatch(project_id):
            raise SandboxError("项目标识不适用于沙箱执行。")
        sdk = self._client()
        sandbox_type = getattr(sdk, "Sandbox", None)
        if sandbox_type is None:
            raise SandboxError("kern-sandbox SDK 缺少 Sandbox 接口。")
        self.workspace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(
            prefix=f"{project_id}-",
            dir=self.workspace_root,
        ))
        if os.name == "posix":
            workspace.chmod(0o700)
        try:
            sandbox = sandbox_type(
                workspace=str(workspace),
                memory_mb=self.memory_mb,
                cpus=self.cpus,
                pids=self.pids,
                timeout_s=self.timeout_seconds,
                network=False,
                security_profile="untrusted",
                require_limits=True,
                workspace_max_bytes=MAX_WORKSPACE_BYTES,
                max_output_bytes=max(MAX_STDOUT_BYTES, MAX_STDERR_BYTES),
            )
            with sandbox as instance:
                result = instance.run_code(code, language="python")
        except SandboxError:
            raise
        except Exception as error:
            raise SandboxError(f"沙箱启动或执行失败：{error}") from error
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        stdout, stdout_truncated = _truncate_utf8(
            str(getattr(result, "stdout", "") or ""),
            MAX_STDOUT_BYTES,
        )
        stderr, stderr_truncated = _truncate_utf8(
            str(getattr(result, "code_stderr", "")
                if hasattr(result, "code_stderr")
                else getattr(result, "stderr", "") or ""),
            MAX_STDERR_BYTES,
        )
        fault = getattr(result, "fault", None)
        return {
            "success": bool(getattr(result, "success", False)),
            "exit_code": int(getattr(result, "exit_code", -1)),
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "fault": {
                "type": str(getattr(fault, "type", "") or ""),
                "message": str(getattr(fault, "message", "") or ""),
            } if fault is not None else None,
            "network": "disabled",
            "workspace": "一次性的项目私有工作区",
        }


def public_status(enabled: bool = False, runner: KernSandboxRunner | None = None) -> dict[str, Any]:
    """Report capability without importing the optional SDK on unsupported hosts."""
    supported = sandbox_supported()
    active = bool(enabled and supported)
    return {
        "enabled": active,
        "supported": supported,
        "available": active and runner is not None and sandbox_sdk_available(),
        "sdk_installed": sandbox_sdk_available(),
        "label": (
            "kern-sandbox Python 执行"
            if active and sandbox_sdk_available()
            else "kern-sandbox 已启用但缺少可选依赖"
            if active
            else "kern-sandbox 需在 Linux 启用"
            if not supported
            else "kern-sandbox 未启用"
        ),
        "language": "python",
        "network": "disabled",
    }


__all__ = [
    "DEFAULT_CPUS",
    "DEFAULT_MEMORY_MB",
    "DEFAULT_PIDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "KernSandboxRunner",
    "MAX_CODE_CHARS",
    "SandboxError",
    "public_status",
    "sandbox_sdk_available",
    "sandbox_supported",
]
