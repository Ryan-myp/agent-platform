import json
from pathlib import Path

import httpx
import pytest

from app.providers.catalog import SUPPORTED_ADAPTERS, ModelProfile
from app.providers.media import (
    AssetStore,
    DashScopeVideoTransformProvider,
    MediaProviderError,
    create_video_provider,
)

BASE_URL = "https://llm-9img2qy6rlr3n214.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
STYLE_PROMPT = "国风水墨电影质感，青灰冷色调"


def _profile() -> ModelProfile:
    return ModelProfile.from_dict(
        {
            "id": "video-style-transform",
            "name": "阿里云 MaaS 视频风格转换",
            "modality": "video",
            "adapter": "dashscope_style_transform",
            "model_id": "video-style-transform",
            "base_url": BASE_URL,
            "api_key_env": "VIDEO_STYLE_TRANSFORM_API_KEY",
            "params": {"style_prompt": STYLE_PROMPT, "timeout_seconds": 1800, "poll_interval_seconds": 1},
        }
    )


def _source_clip(assets: AssetStore, size: int = 1024 * 1024 + 8) -> str:
    """写一个大于 1 MB 的假片段，避开"体积不足 1 MB 要重编码"的分支。"""
    name = "shot-source.mp4"
    (assets.directory / name).write_bytes(b"x" * size)
    return f"{assets.public_prefix}/{name}"


def _provider(tmp_path: Path, handler) -> tuple[DashScopeVideoTransformProvider, AssetStore]:
    assets = AssetStore(tmp_path / "media")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return DashScopeVideoTransformProvider(_profile(), "sk-test", assets, client=client), assets


def test_adapter_is_registered_and_factory_builds_transform_provider(tmp_path):
    assert "dashscope_style_transform" in SUPPORTED_ADAPTERS["video"]
    provider = create_video_provider(_profile(), "sk-test", AssetStore(tmp_path / "media"))
    assert isinstance(provider, DashScopeVideoTransformProvider)
    assert create_video_provider(_profile(), "").ready is False


def test_submit_uploads_clip_then_posts_signed_url(tmp_path):
    seen: list[tuple[str, str]] = []
    bodies: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/api/v1/files":
            assert b"shot-source.mp4" in request.content
            return httpx.Response(200, json={"data": {"uploaded_files": [{"file_id": "file-1"}]}})
        if request.method == "GET" and request.url.path == "/api/v1/files/file-1":
            return httpx.Response(200, json={"data": {"url": "https://signed.example/clip.mp4?Signature=abc"}})
        bodies["create"] = json.loads(request.content)
        return httpx.Response(200, json={"output": {"task_id": "task-1", "task_status": "PENDING"}})

    provider, assets = _provider(tmp_path, handler)
    task = provider.submit_video(project={"video_prompt": "镜头提示", "source_video": _source_clip(assets)})

    assert task == {"provider_task_id": "task-1", "task_id": "task-1"}
    assert seen == [
        ("POST", "/api/v1/files"),
        ("GET", "/api/v1/files/file-1"),
        ("POST", "/api/v1/services/aigc/video-generation/video-synthesis"),
    ]
    body = bodies["create"]
    assert body["model"] == "video-style-transform"
    # 供应商只能下载公网可读地址，必须用预签名直链而不是 oss://
    assert body["input"]["video_url"] == "https://signed.example/clip.mp4?Signature=abc"
    # 风格提示词来自 profile 配置，不被镜头提示词覆盖
    assert body["input"]["prompt"] == STYLE_PROMPT


MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 2048


def test_poll_reads_output_video_url_and_downloads_into_media_store(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/tasks/"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "task-1",
                        "task_status": "SUCCEEDED",
                        "output_video_url": "https://vigen.example/result.mp4",
                    },
                    "usage": {"duration": 3.125, "SR": 720},
                },
            )
        return httpx.Response(200, content=MP4_BYTES)

    provider, assets = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id="task-1")

    assert status["status"] == "completed"
    assert status["provider_status"] == "SUCCEEDED"
    assert status["asset_url"].startswith(f"{assets.public_prefix}/")
    saved = assets.directory / status["asset_url"].split("/")[-1]
    assert saved.read_bytes() == MP4_BYTES


def test_submit_requires_source_clip(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应发生
        raise AssertionError("不应发出请求")

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="需要输入片段"):
        provider.submit_video(project={"video_prompt": "镜头提示"})


def test_submit_rejects_clip_outside_media_store(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应发生
        raise AssertionError("不应发出请求")

    provider, _ = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="必须来自平台本机媒体库"):
        provider.submit_video(project={"video_prompt": "镜头提示", "source_video": "https://example.com/a.mp4"})


def test_submit_reports_missing_clip_file(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应发生
        raise AssertionError("不应发出请求")

    provider, assets = _provider(tmp_path, handler)
    with pytest.raises(MediaProviderError, match="已不在本机媒体库"):
        provider.submit_video(project={"video_prompt": "镜头提示", "source_video": f"{assets.public_prefix}/gone.mp4"})


def test_failed_task_surfaces_provider_message(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": {
                    "task_status": "FAILED",
                    "code": "InvalidParameter",
                    "message": "the size of input video is out of valid range: (0,100MB].",
                }
            },
        )

    provider, _ = _provider(tmp_path, handler)
    status = provider.poll_video(provider_task_id="task-1")
    assert status["status"] == "failed"
    assert "out of valid range" in status["error"]


def _workflow_for_transform():
    """不跑 __init__，只装配 _video_job_request 需要的最小依赖。"""
    from types import SimpleNamespace

    from app.services.workflow import WorkflowService

    profile = _profile()
    catalog = SimpleNamespace(
        defaults={"video": profile.id},
        resolve=lambda profile_id, modality: profile if profile_id == profile.id else None,
    )
    workflow = object.__new__(WorkflowService)
    workflow.settings = SimpleNamespace(model_catalog=catalog)
    workflow._shot_asset_context = lambda project, shot: {}
    return workflow


def _shot(video: dict) -> dict:
    return {
        "shot_id": "S01",
        "video_prompt": "镜头提示",
        "aspect_ratio": "9:16",
        "negative_prompt": "",
        "duration_seconds": 5,
        "generation_seconds": 1,
        "image": {},
        "video": video,
    }


def test_job_request_keeps_source_video_while_job_is_generating():
    """任务进行中 status 变成 generating，重算请求仍须与入队签名一致，否则轮询整体失败。"""
    workflow = _workflow_for_transform()
    project = {"brief": {}, "workflow": {}}

    ready = workflow._video_job_request(project, _shot({"status": "ready", "asset_url": "/media/a.mp4"}))
    generating = workflow._video_job_request(project, _shot({"status": "generating", "asset_url": "/media/a.mp4"}))

    assert ready["source_video"] == "/media/a.mp4"
    assert generating == ready


def test_job_request_still_requires_an_existing_clip():
    from app.services.workflow import WorkflowError

    workflow = _workflow_for_transform()
    with pytest.raises(WorkflowError, match="需要该镜头已有可用片段"):
        workflow._video_job_request({"brief": {}, "workflow": {}}, _shot({"status": "none"}))
