"""视频创作台（VideoStudioService）与 /api/video-studio 端点测试。

重点验证「模式矩阵如实、预检不空转、提交不确定不重试、成片进作品集」。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import AssetStore, VideoSubmissionUncertainError
from app.services.video_studio import VideoStudioError, VideoStudioService

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"
ORIGIN = {"Origin": "http://testserver"}


class StubVideoProvider:
    """可编排的异步视频 provider：submit 拿任务号，poll 返回成片/失败/不确定。"""

    def __init__(self, assets: AssetStore, *, poll_result: str = "completed", fail_submit: bool = False,
                 uncertain_submit: bool = False):
        self.assets = assets
        self.poll_result = poll_result
        self.fail_submit = fail_submit
        self.uncertain_submit = uncertain_submit
        self.submit_calls: list[dict] = []
        self.poll_calls: list[str] = []

    @property
    def ready(self) -> bool:
        return True

    def submit_video(self, *, project: dict) -> dict:
        self.submit_calls.append(project)
        if self.uncertain_submit:
            raise VideoSubmissionUncertainError("供应商返回 502，是否已受理未知")
        if self.fail_submit:
            raise RuntimeError("upstream 400")
        return {"provider_task_id": "provider-1", "task_id": "task-1"}

    def poll_video(self, *, provider_task_id: str) -> dict:
        self.poll_calls.append(provider_task_id)
        if self.poll_result == "completed":
            url = self.assets.save(b"VIDEO_MP4" * 200, ".mp4")
            return {"status": "completed", "asset_url": url, "provider_status": "succeeded"}
        if self.poll_result == "failed":
            return {"status": "failed", "error": "供应商报告生成失败"}
        return {"status": "queued", "provider_status": "queued"}


def make_settings(tmp_path: Path) -> Settings:
    catalog = ModelCatalog.load(CATALOG_PATH)
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )


def make_service(tmp_path: Path, provider) -> tuple[VideoStudioService, AssetStore]:
    settings = make_settings(tmp_path)
    assets = AssetStore(settings.database_path.parent / "media")
    service = VideoStudioService(settings=settings, assets=assets, provider=provider)
    return service, assets


def drain_jobs(service: VideoStudioService, *, rounds: int = 12) -> None:
    """把队列从 queued 一路驱动到终态；绕过 3 秒轮询延迟。"""
    for _ in range(rounds):
        # 把到期时间提前，让轮询立即发生。
        with service._lock:
            state = service._load()
            for job in state["jobs"]:
                if job.get("status") == "polling":
                    job["next_poll_at"] = "2000-01-01T00:00:00+00:00"
            service._save(state)
        if not service.process_once():
            break


def make_client(tmp_path: Path, provider=None) -> TestClient:
    settings = make_settings(tmp_path)
    if provider is None:
        assets = AssetStore(settings.database_path.parent / "media")
        provider = StubVideoProvider(assets)
    app = create_app(database_path=settings.database_path, settings=settings, video_provider=provider)
    return TestClient(app, client=("127.0.0.1", 54321))


# ---------- 模式矩阵 / 预检 ----------

def test_describe_marks_modes_without_provider_as_unsupported(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    described = service.describe()
    by_id = {m["id"]: m for m in described["modes"]}
    assert by_id["text"]["supported"] is True
    assert by_id["image"]["supported"] is True
    # 首尾帧 / 视频续写当前没有真实适配器，必须如实标注。
    assert by_id["first_last"]["supported"] is False
    assert by_id["video_continue"]["supported"] is False
    assert by_id["first_last"]["inputs"] == ["first_frame", "last_frame"]


def test_preflight_text_mode_ok_with_cost(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.preflight(mode="text", prompt="一台台灯缓缓旋转", seconds=5)
    assert result["can_submit"] is True
    assert result["problems"] == []
    assert result["seconds"] == 5
    assert result["provider"]["configured"] is True
    assert result["estimated_cost_cny"] is not None
    assert result["estimated_cost_cny"] >= 0
    if result["estimated_cost_cny"] == 0:
        assert "Credits" in result["cost_note"]
    assert isinstance(result["alternatives"], list)
    assert all(item["id"] != result["provider"]["id"] for item in result["alternatives"])


def test_preflight_rejects_empty_prompt(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.preflight(mode="text", prompt="!!!")
    assert result["can_submit"] is False
    assert any("至少两个字" in p for p in result["problems"])


def test_preflight_rejects_missing_source_video(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.preflight(mode="video_edit", prompt="转成水墨风")
    assert result["can_submit"] is False
    assert any("源视频" in p for p in result["problems"])


def test_preflight_rejects_foreign_media_url(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.preflight(
        mode="image", prompt="让杯子旋转", reference_images=["https://evil.example/x.png"]
    )
    assert result["can_submit"] is False
    assert any("本机媒体库" in p for p in result["problems"])


def test_preflight_rejects_unsupported_mode(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.preflight(mode="first_last", prompt="产品特写过渡到落版")
    assert result["can_submit"] is False
    assert any("没有能真实驱动" in p for p in result["problems"])


def test_preflight_unknown_mode_raises(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    with pytest.raises(VideoStudioError) as exc:
        service.preflight(mode="nope", prompt="随便")
    assert exc.value.status_code == 400


# ---------- 生成 / 队列 / 成片 ----------

def test_generate_queues_then_worker_completes_into_gallery(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    result = service.generate(mode="text", prompt="一盏台灯缓缓旋转", seconds=5)
    assert result["status"] == "queued"
    assert result["job_id"]

    # 一个循环把提交 + 轮询跑完（worker 后台不启动，直接驱动 process_once）。
    drain_jobs(service)
    listing = service.list_clips()
    assert listing["total_all"] == 1
    clip = listing["clips"][0]
    assert clip["storage"] == "local"
    assert clip["asset_url"].startswith("/media/")
    assert provider.submit_calls and provider.poll_calls
    jobs = service.list_jobs()["jobs"]
    assert jobs[0]["status"] == "completed"


def test_generate_blocks_second_task_while_one_active(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    service.generate(mode="text", prompt="第一段视频")
    with pytest.raises(VideoStudioError) as exc:
        service.generate(mode="text", prompt="第二段视频")
    assert exc.value.status_code == 409
    assert provider.submit_calls == []


def test_uncertain_submit_marks_interrupted_without_retry(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"), uncertain_submit=True)
    service, _ = make_service(tmp_path, provider)
    service.generate(mode="text", prompt="一段可能失败的视频")
    drain_jobs(service)
    jobs = service.list_jobs()["jobs"]
    assert jobs[0]["status"] == "interrupted"
    assert "未自动重试" in jobs[0]["error"]
    assert len(provider.submit_calls) == 1  # 只提交一次


def test_provider_failure_marks_failed(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"), poll_result="failed")
    service, _ = make_service(tmp_path, provider)
    service.generate(mode="text", prompt="会失败的视频")
    drain_jobs(service)
    jobs = service.list_jobs()["jobs"]
    assert jobs[0]["status"] == "failed"
    assert "供应商报告" in jobs[0]["error"]


def test_generate_rejects_unsupported_mode(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    with pytest.raises(VideoStudioError) as exc:
        service.generate(mode="video_continue", prompt="接着上一段")
    assert exc.value.status_code == 409
    assert provider.submit_calls == []


# ---------- API ----------

def test_api_modes_and_preflight(tmp_path):
    with make_client(tmp_path) as client:
        modes = client.get("/api/video-studio/modes").json()
        assert any(m["id"] == "text" and m["supported"] for m in modes["modes"])
        pre = client.post(
            "/api/video-studio/preflight",
            json={"mode": "text", "prompt": "台灯缓缓旋转", "seconds": 5},
            headers=ORIGIN,
        ).json()
        assert pre["can_submit"] is True


def test_api_generate_requires_same_origin(tmp_path):
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/video-studio/generate",
            json={"mode": "text", "prompt": "台灯缓缓旋转"},
            headers={"Origin": "https://attacker.example"},
        )
        assert response.status_code == 403


def test_api_generate_returns_job(tmp_path):
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/video-studio/generate",
            json={"mode": "text", "prompt": "台灯缓缓旋转", "seconds": 5},
            headers=ORIGIN,
        )
        assert response.status_code == 201
        assert response.json()["status"] == "queued"


def test_preflight_and_generate_accept_explicit_profile_id(tmp_path):
    """允许为同一模式显式选择备选供应商，用于失败后手动切换重试。"""
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    pre = service.preflight(
        mode="text", prompt="一台台灯缓缓旋转", seconds=5,
        profile_id="aixinghuo-grok-video-3",
    )
    assert pre["can_submit"] is True
    assert pre["provider"]["id"] == "aixinghuo-grok-video-3"
    assert pre["estimated_cost_cny"] and pre["estimated_cost_cny"] > 0
    assert any(item["id"] == "agnes-agent-video-flash" for item in pre["alternatives"])

    job = service.generate(
        mode="text", prompt="一台台灯缓缓旋转", seconds=5,
        profile_id="aixinghuo-grok-video-3",
    )
    stored = service.list_jobs()["jobs"][0]
    assert stored["profile_id"] == "aixinghuo-grok-video-3"
    assert job["status"] == "queued"


def test_api_generate_accepts_profile_id(tmp_path):
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/video-studio/generate",
            json={
                "mode": "text", "prompt": "台灯缓缓旋转", "seconds": 5,
                "profile_id": "aixinghuo-grok-video-3",
            },
            headers=ORIGIN,
        )
        assert response.status_code == 201
        assert client.get("/api/video-studio/jobs", headers=ORIGIN).json()["jobs"][0]["profile_id"] == "aixinghuo-grok-video-3"


def test_describe_exposes_configured_video_providers(tmp_path):
    provider = StubVideoProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    described = service.describe()
    ids = {item["id"] for item in described["providers"]}
    assert "agnes-agent-video-flash" in ids
    assert "aixinghuo-grok-video-3" in ids
    text_mode = next(m for m in described["modes"] if m["id"] == "text")
    assert text_mode["alternative_count"] >= 1


def test_failed_submission_suggests_alternatives_without_auto_retry(tmp_path):
    """明确失败时给出可手动切换的备选，平台绝不自动重提交付费任务。"""
    from app.providers.media import MediaProviderError

    class QueueFullProvider(StubVideoProvider):
        def submit_video(self, *, project):
            self.submit_calls.append(project)
            raise MediaProviderError("视频生成队列已满，供应商暂时无法受理新任务")

    provider = QueueFullProvider(AssetStore(tmp_path / "media"))
    service, _ = make_service(tmp_path, provider)
    service.generate(mode="text", prompt="一台台灯缓缓旋转", seconds=5)
    drain_jobs(service, rounds=4)
    job = service.list_jobs()["jobs"][0]
    assert job["status"] == "failed"
    assert "队列已满" in job["error"]
    assert "手动切换" in job["error"]
    assert job["suggested_alternatives"]
    assert all(item["id"] != job["profile_id"] for item in job["suggested_alternatives"])
    assert len(provider.submit_calls) == 1
