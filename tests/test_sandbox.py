from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.sandbox import (
    MAX_STDOUT_BYTES,
    KernSandboxRunner,
    SandboxError,
    public_status,
)


class Result:
    success = True
    exit_code = 0
    stdout = "42\n"
    stderr = "warning\n"
    code_stderr = "warning\n"
    fault = None


class Instance:
    def __init__(self):
        self.calls = []

    def run_code(self, code, *, language):
        self.calls.append((code, language))
        return Result()


class Sandbox:
    options = []

    def __init__(self, **kwargs):
        self.options.append(kwargs)
        self.instance = Instance()

    def __enter__(self):
        return self.instance

    def __exit__(self, *_args):
        return False


def test_runner_uses_isolated_ephemeral_workspace_and_cleans_up(tmp_path, monkeypatch):
    Sandbox.options.clear()
    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    runner = KernSandboxRunner(
        sdk_factory=lambda: SimpleNamespace(Sandbox=Sandbox),
        workspace_root=tmp_path / "work",
    )

    result = runner.run(project_id="project-1", code="print(6 * 7)")

    assert result["success"] is True
    assert result["stdout"] == "42\n"
    options = Sandbox.options[-1]
    workspace = Path(options["workspace"])
    assert workspace.parent == (tmp_path / "work").resolve()
    assert not workspace.exists()
    assert options["network"] is False
    assert options["security_profile"] == "untrusted"
    assert options["require_limits"] is True
    assert options["workspace_max_bytes"] == 32 * 1024 * 1024


def test_runner_truncates_output_and_reports_fault(tmp_path, monkeypatch):
    class FaultResult(Result):
        success = False
        exit_code = 137
        stdout = "x" * (MAX_STDOUT_BYTES + 1)
        code_stderr = "y" * 40_000
        fault = SimpleNamespace(type="timeout", message="deadline exceeded")

    class FaultInstance(Instance):
        def run_code(self, code, *, language):
            return FaultResult()

    class FaultSandbox(Sandbox):
        def __enter__(self):
            return FaultInstance()

    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    runner = KernSandboxRunner(
        sdk_factory=lambda: SimpleNamespace(Sandbox=FaultSandbox),
        workspace_root=tmp_path / "work",
    )

    result = runner.run(project_id="project-1", code="while True: pass")

    assert result["success"] is False
    assert result["stdout_truncated"] is True
    assert result["stderr_truncated"] is True
    assert result["fault"] == {"type": "timeout", "message": "deadline exceeded"}


def test_runner_truncates_multibyte_output_by_utf8_bytes(tmp_path, monkeypatch):
    class UnicodeResult(Result):
        stdout = "中" * (MAX_STDOUT_BYTES // 3 + 20)
        code_stderr = ""

    class UnicodeInstance(Instance):
        def run_code(self, code, *, language):
            return UnicodeResult()

    class UnicodeSandbox(Sandbox):
        def __enter__(self):
            return UnicodeInstance()

    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    runner = KernSandboxRunner(
        sdk_factory=lambda: SimpleNamespace(Sandbox=UnicodeSandbox),
        workspace_root=tmp_path / "work",
    )

    result = runner.run(project_id="project-1", code="print('中')")

    assert result["stdout_truncated"] is True
    assert len(result["stdout"].encode("utf-8")) <= MAX_STDOUT_BYTES


def test_runner_rejects_unsupported_host_and_unsafe_project_id(tmp_path, monkeypatch):
    runner = KernSandboxRunner(
        sdk_factory=lambda: SimpleNamespace(Sandbox=Sandbox),
        workspace_root=tmp_path / "work",
    )
    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: False)
    with pytest.raises(SandboxError, match="Linux"):
        runner.run(project_id="project-1", code="print(1)")

    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    with pytest.raises(SandboxError, match="项目标识"):
        runner.run(project_id="../host", code="print(1)")


def test_missing_sdk_is_reported_without_running_host_python(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    runner = KernSandboxRunner(
        sdk_factory=lambda: (_ for _ in ()).throw(SandboxError("缺少可选依赖")),
        workspace_root=tmp_path / "work",
    )

    with pytest.raises(SandboxError, match="可选依赖"):
        runner.run(project_id="project-1", code="print(1)")


def test_public_status_never_claims_availability_on_macos(monkeypatch):
    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: False)
    status = public_status(True, object())
    assert status["enabled"] is False
    assert status["supported"] is False
    assert status["available"] is False
