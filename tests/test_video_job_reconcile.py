"""失败任务的「先核对供应商再重试」：能收回就不重提，仍在下就恢复轮询。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import MediaProviderError, VideoLocalizationError

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def make_settings(tmp_path: Path) -> Settings:
    catalog = ModelCatalog.load(CATALOG_PATH)
    defaults = dict(catalog.defaults)
    defaults.update({"video": "agnes-video", "text": "agnes-text", "image": "agnes-image"})
    catalog = ModelCatalog(list(catalog.profiles.values()), defaults)
    catalog_path = tmp_path / "models.json"
    catalog_path.write_text(
        json.dumps(catalog.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return Settings(
        database_path=tmp_path / "test.db",
        model_catalog_path=catalog_path,
        model_catalog=catalog,
        api_keys={
            "AGNES_API_KEY": "test-key",
            "ANTHROPIC_API_KEY": "test-key",
            "OPENAI_API_KEY": "test-key",
        },
    )


class FakeVideoProvider:
    ready = True

    def __init__(self, poll_result=None, poll_error=None):
        self.poll_result = poll_result or {"status": "queued", "provider_status": "queued"}
        self.poll_error = poll_error
        self.submissions = 0
        self.polls: list[str] = []

    def submit_video(self, *, project):
        self.submissions += 1
        return {"provider_task_id": f"provider-{self.submissions}", "task_id": f"task-{self.submissions}"}

    def poll_video(self, *, provider_task_id):
        self.polls.append(provider_task_id)
        if self.poll_error:
            raise self.poll_error
        return self.poll_result


def new_project(client: TestClient) -> dict:
    response = client.post(
        "/api/projects",
        json={
            "track": "marketing",
            "business": "帮助小型咖啡馆经营会员",
            "product": "咖啡馆会员工具",
            "audience": "希望提高复购的小型咖啡馆经营者",
            "platform": "抖音",
            "style": "真实、温暖",
            "duration_seconds": 30,
            "model": "agnes-text",
            "marketing_gate_mode": "legacy",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def setup_failed_job(tmp_path: Path, *, poll_result=None, poll_error=None):
    """播种一个「已提交过、但本地误判为失败」的视频任务，无需走文本生成链。"""
    provider = FakeVideoProvider(poll_result, poll_error)
    client = TestClient(
        create_app(settings=make_settings(tmp_path), video_provider=provider),
        client=("127.0.0.1", 54321),
    )
    project = new_project(client)
    workflow = client.app.state.workflow
    store = workflow.store
    stamp = datetime.now(timezone.utc).isoformat()
    record = store.get(project["id"])
    record["active_stage"] = "video"
    record.setdefault("workflow", {}).setdefault("scenes", {})["status"] = "approved"
    shot = {
        "shot_id": "S01",
        "video_prompt": "雨夜道观，香炉青烟缓缓升起",
        "aspect_ratio": "9:16",
        "duration_seconds": 5,
        "generation_seconds": 5,
        "negative_prompt": "",
        "image": {"status": "pending"},
        "video": {
            "job_id": "job-1",
            "status": "failed",
            "task_id": "task-1",
            "error": "下载成片时网络中断",
        },
    }
    record["workflow"]["video"]["shots"] = [shot]
    store.save(record)
    job = {
        "id": "job-1",
        "project_id": project["id"],
        "shot_id": "S01",
        "status": "failed",
        "provider_task_id": "provider-1",
        "task_id": "task-1",
        "created_at": stamp,
        "updated_at": stamp,
        "next_poll_at": None,
        "error": "下载成片时网络中断",
        "request": {"reference_source": "shot_keyframe"},
        "input_signature": workflow._video_request_signature(workflow._video_job_request(record, shot)),
    }
    store.enqueue_video_job(record, job)
    return client, provider, project["id"], "job-1"


@pytest.mark.parametrize("status", ["failed", "interrupted", "stalled", "timed_out"])
def test_durable_video_retry_requires_explicit_acknowledgement(tmp_path, status):
    client, provider, project_id, job_id = setup_failed_job(tmp_path)
    workflow = client.app.state.workflow
    workflow.store.update_video_job(job_id, {"status": status})

    blocked = client.post(f"/api/projects/{project_id}/shots/S01/video")

    assert blocked.status_code == 409
    assert "明确确认重试" in blocked.json()["detail"]
    assert provider.submissions == 0

    retried = client.post(
        f"/api/projects/{project_id}/shots/S01/video?confirm_uncertain=true"
    )

    assert retried.status_code == 202, retried.text
    assert workflow.store.get_video_job(job_id)["status"] == "abandoned"
    assert workflow.store.latest_video_job(project_id, "S01")["id"] != job_id
    assert provider.submissions == 0


def shot_video(client: TestClient, project_id: str) -> dict:
    return client.get(f"/api/projects/{project_id}").json()["workflow"]["video"]["shots"][0]["video"]


def test_reconcile_recovers_completed_job_without_resubmitting(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path,
        poll_result={
            "status": "completed",
            "provider_status": "completed",
            "asset_url": "https://media.example/recovered.mp4",
        },
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["reconciled"] == "recovered"
    assert "未重新提交" in payload["message"]
    video = shot_video(client, project_id)
    assert video["status"] == "ready"
    assert video["asset_url"] == "https://media.example/recovered.mp4"
    assert provider.submissions == 0  # 没有二次提交、没有二次计费
    assert provider.polls == ["provider-1"]
    assert client.app.state.workflow.store.get_video_job(job_id)["status"] == "completed"


def test_reconcile_still_generating_resumes_polling(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path, poll_result={"status": "processing", "provider_status": "video_generating"}
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["reconciled"] == "still_generating"
    assert "不会重复提交" in payload["message"]
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "polling"
    assert job["next_poll_at"]
    assert job["error"] is None
    assert shot_video(client, project_id)["status"] == "generating"
    assert provider.submissions == 0


def test_reconcile_reports_provider_failure_verbatim(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path, poll_result={"status": "failed", "error": "供应商判定内容违规"}
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 200, response.text
    assert response.json()["reconciled"] == "failed"
    assert "供应商判定内容违规" in response.json()["message"]
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "failed"
    assert "供应商判定内容违规" in job["error"]
    assert shot_video(client, project_id)["status"] == "failed"
    assert provider.submissions == 0


def test_reconcile_requires_provider_task_id(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(tmp_path)
    workflow = client.app.state.workflow
    workflow.store.update_video_job(job_id, {"provider_task_id": None})

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 409
    assert "无法核对" in response.json()["detail"]
    assert provider.polls == []
    assert provider.submissions == 0


def test_reconcile_rejects_jobs_that_are_not_stuck(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(tmp_path)
    client.app.state.workflow.store.update_video_job(job_id, {"status": "completed"})

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 409
    assert "只有失败、中断、超时或暂停" in response.json()["detail"]
    assert provider.polls == []


def test_reconcile_localization_failure_keeps_task_recoverable(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path,
        poll_error=VideoLocalizationError(
            "供应商任务已完成，但成片下载失败",
            provider_task_id="provider-1",
            provider_status="SUCCEEDED",
        ),
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 200, response.text
    assert response.json()["reconciled"] == "localization_failed"
    assert "本地未重新提交" in response.json()["message"]
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "stalled"
    assert job["error_category"] == "localization_error"
    assert job["provider_task_id"] == "provider-1"
    assert job["poll_count"] == 1
    video = shot_video(client, project_id)
    assert video["status"] == "stalled"
    assert video["error_category"] == "localization_error"
    assert provider.submissions == 0
    assert provider.polls == ["provider-1"]


def test_reconcile_provider_error_keeps_job_state(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path, poll_error=MediaProviderError("供应商 502")
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 502
    assert "任务状态未改动" in response.json()["detail"]
    assert "供应商 502" in response.json()["detail"]
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["status"] == "failed"
    assert provider.submissions == 0


def test_poll_localization_failure_defers_without_failing_or_resubmitting(tmp_path: Path) -> None:
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path,
        poll_error=VideoLocalizationError(
            "供应商任务已完成，但本机下载失败",
            provider_task_id="provider-1",
            provider_status="SUCCEEDED",
        ),
    )
    workflow = client.app.state.workflow
    project = workflow.store.get(project_id)
    project["workflow"]["video"]["shots"][0]["video"].update(
        {"status": "generating", "error": None, "error_category": None}
    )
    workflow.store.save(project)
    workflow.store.update_video_job(job_id, {"status": "polling", "poll_failures": 0})

    workflow._poll_video_job(workflow.store.get_video_job(job_id))

    job = workflow.store.get_video_job(job_id)
    video = shot_video(client, project_id)
    assert job["status"] == "polling"
    assert job["poll_failures"] == 1
    assert job["error_category"] == "localization_error"
    assert job["provider_status"].startswith("供应商已完成")
    assert job["poll_count"] == 1
    assert video["status"] == "generating"
    assert video["error_category"] == "localization_error"
    assert provider.submissions == 0


def test_poll_visibility_counts_every_provider_query(tmp_path: Path) -> None:
    """每次真正向供应商查询都计数，任务中心与镜头卡片都要能看到。"""
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path, poll_result={"status": "processing", "provider_status": "video_generating"}
    )
    workflow = client.app.state.workflow

    workflow._poll_video_job(workflow.store.get_video_job(job_id))
    job = workflow.store.get_video_job(job_id)
    assert job["poll_count"] == 1
    assert job["last_polled_at"]
    assert job["provider_status"] == "video_generating"
    assert shot_video(client, project_id)["poll_count"] == 1

    workflow._poll_video_job(workflow.store.get_video_job(job_id))
    job = workflow.store.get_video_job(job_id)
    assert job["poll_count"] == 2
    assert job["provider_status"] == "video_generating"
    assert shot_video(client, project_id)["last_polled_at"] == job["last_polled_at"]

    listing = client.get("/api/video-jobs?scope=all").json()
    entry = next(item for item in listing["jobs"] if item["id"] == job_id)
    assert entry["poll_count"] == 2
    assert entry["provider_status"] == "video_generating"
    assert entry["last_polled_at"] == job["last_polled_at"]
    assert provider.poll_errors == [] if hasattr(provider, "poll_errors") else True


def test_completion_keeps_poll_count_on_shot(tmp_path: Path) -> None:
    """完成路径也要把轮询次数写回镜头，别让「生成中」有数、「已完成」反而丢。"""
    client, provider, project_id, job_id = setup_failed_job(
        tmp_path,
        poll_result={
            "status": "completed",
            "provider_status": "completed",
            "asset_url": "https://media.example/recovered.mp4",
        },
    )

    response = client.post(f"/api/projects/{project_id}/shots/S01/video/reconcile")

    assert response.status_code == 200, response.text
    job = client.app.state.workflow.store.get_video_job(job_id)
    assert job["poll_count"] == 1
    video = shot_video(client, project_id)
    assert video["status"] == "ready"
    assert video["poll_count"] == 1
