from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.text import ChatResult


ROOT = Path(__file__).resolve().parents[1]


def _client(tmp_path: Path, *, sandbox_enabled: bool, runner) -> TestClient:
    catalog_path = ROOT / "config" / "models.json"
    settings = Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=catalog_path,
        model_catalog=ModelCatalog.load(catalog_path),
        api_keys={"AGNES_API_KEY": "test-key"},
        sandbox_enabled=sandbox_enabled,
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    client.app.state.chat.sandbox_runner = runner
    return client


class TextProvider:
    def __init__(self, *, code: str):
        self.code = code
        self.turns = 0

    def chat(self, *, messages, tools=None):
        self.turns += 1
        if self.turns == 1:
            return ChatResult(tool_calls=[{
                "id": "call-1",
                "name": "run_python",
                "arguments": {"code": self.code},
            }])
        return ChatResult(
            text="已根据沙箱输出完成计算。",
            tool_calls=[],
        )


class Runner:
    def __init__(self):
        self.calls = []

    def run(self, *, project_id, code):
        self.calls.append((project_id, code))
        return {
            "success": True,
            "exit_code": 0,
            "stdout": "42\n",
            "stderr": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "fault": None,
            "network": "disabled",
        }


def test_sandbox_requires_confirmation_and_returns_real_output(
    tmp_path, monkeypatch
):
    provider = TextProvider(code="print(6 * 7)")
    monkeypatch.setattr("app.services.chat.create_text_provider", lambda *_args: provider)
    monkeypatch.setattr("app.services.chat.sandbox_supported", lambda: True)
    runner = Runner()
    client = _client(tmp_path, sandbox_enabled=True, runner=runner)
    project = client.post("/api/chat/sessions", json={}).json()

    pending = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "请写一段 Python 计算 6 乘 7 并运行"},
    )

    assert pending.status_code == 200
    assert runner.calls == []
    assistant = pending.json()[-1]["content"]
    assert "确认执行" in assistant
    assert "print(6 * 7)" in assistant

    confirmed = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "确认执行"},
    )

    assert confirmed.status_code == 200
    assert runner.calls == [(project["id"], "print(6 * 7)")]
    tool_message = next(item for item in confirmed.json() if item.get("name") == "run_python")
    assert "42" in tool_message["content"]
    assert confirmed.json()[-1]["content"] == "已根据沙箱输出完成计算。"


def test_unenabled_sandbox_never_becomes_pending_or_executes(
    tmp_path, monkeypatch
):
    class RefusingProvider:
        def chat(self, *, messages, tools=None):
            return ChatResult(tool_calls=[{
                "id": "call-1",
                "name": "run_python",
                "arguments": {"code": "print('should not run')"},
            }])

    provider = RefusingProvider()
    monkeypatch.setattr("app.services.chat.create_text_provider", lambda *_args: provider)
    monkeypatch.setattr("app.services.chat.sandbox_supported", lambda: True)
    runner = Runner()
    client = _client(tmp_path, sandbox_enabled=False, runner=runner)
    project = client.post("/api/chat/sessions", json={}).json()

    response = client.post(
        f"/api/projects/{project['id']}/chat",
        json={"message": "运行这段 Python"},
    )

    assert response.status_code == 200
    assert runner.calls == []
    assert not any("确认执行" in item.get("content", "") for item in response.json())
    assert client.app.state.chat.store.get(project["id"]).get("pending_action") is None


def test_config_exposes_sandbox_capability(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.sandbox.sandbox_supported", lambda: True)
    client = _client(tmp_path, sandbox_enabled=True, runner=Runner())
    payload = client.get("/api/config").json()
    assert payload["sandbox"]["enabled"] is True
    assert payload["sandbox"]["language"] == "python"
    assert payload["sandbox"]["network"] == "disabled"
