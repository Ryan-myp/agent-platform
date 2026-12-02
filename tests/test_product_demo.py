from pathlib import Path
import shutil
import subprocess

import pytest

from app.services.product_demo import ProductDemoError, ProductDemoService
from app.services.product_demo_renderer import ProductDemoRenderError, ProductDemoRenderer
from app.services.product_demo_audit import ProductDemoAudit
from app.store import ProjectStore


def _project(store: ProjectStore) -> dict:
    now = "2026-01-01T00:00:00+00:00"
    project = {
        "id": "demo-project",
        "title": "AI 星火",
        "mode": "workflow",
        "track": "marketing",
        "brief": {"duration_seconds": 15},
        "workflow": {"video": {}},
        "created_at": now,
        "updated_at": now,
    }
    store.save(project)
    return project


def _payload() -> dict:
    return {
        "version": 1,
        "source_type": "recording",
        "source_url": "/media/product-demo.mp4",
        "steps": [
            {"label": "打开模型广场", "start_seconds": 0.0, "end_seconds": 3.0},
            {
                "label": "选择 Claude",
                "start_seconds": 3.0,
                "end_seconds": 6.0,
                "focus": {"x": 0.12, "y": 0.24, "width": 0.7, "height": 0.2},
            },
        ],
    }


def test_product_demo_sequence_is_versioned_and_validated(tmp_path: Path, monkeypatch):
    store = ProjectStore(tmp_path / "demo.db")
    project = _project(store)
    media = tmp_path / "media"
    media.mkdir()
    (media / "product-demo.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        "app.services.product_demo.ProductDemoService._probe_duration",
        lambda self, path: 15.0,
    )
    service = ProductDemoService(store, media)

    saved = service.save(project["id"], _payload(), project["updated_at"])

    assert saved["workflow"]["product_demo"]["steps"][1]["label"] == "选择 Claude"
    assert saved["workflow"]["product_demo"]["duration_seconds"] == 15.0
    assert saved["updated_at"] != project["updated_at"]


def test_product_demo_rejects_out_of_range_steps_and_missing_media(tmp_path: Path, monkeypatch):
    store = ProjectStore(tmp_path / "demo.db")
    project = _project(store)
    media = tmp_path / "media"
    media.mkdir()
    (media / "product-demo.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        "app.services.product_demo.ProductDemoService._probe_duration",
        lambda self, path: 5.0,
    )
    service = ProductDemoService(store, media)
    payload = _payload()
    payload["steps"][1]["end_seconds"] = 8.0

    with pytest.raises(ProductDemoError, match="超出"):
        service.save(project["id"], payload, project["updated_at"])

    payload = _payload()
    payload["source_url"] = "/media/missing.mp4"
    with pytest.raises(ProductDemoError, match="找不到"):
        service.save(project["id"], payload, project["updated_at"])


def test_product_demo_can_be_saved_through_api(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app
    from app.providers.catalog import ModelCatalog

    catalog_path = Path(__file__).resolve().parents[1] / "config" / "models.json"
    settings = Settings(
        database_path=tmp_path / "api.db",
        model_catalog_path=catalog_path,
        model_catalog=ModelCatalog.load(catalog_path),
        api_keys={},
    )
    media = tmp_path / "media"
    media.mkdir()
    (media / "product-demo.mp4").write_bytes(b"video")
    monkeypatch.setattr(
        "app.services.product_demo.ProductDemoService._probe_duration",
        lambda self, path: 10.0,
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "API 网关", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()

    response = client.put(
        f"/api/projects/{project['id']}/product-demo",
        json={
            "expected_updated_at": project["updated_at"],
            "source_url": "/media/product-demo.mp4",
            "steps": [{"label": "打开模型广场", "start_seconds": 0, "end_seconds": 5}],
        },
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["workflow"]["product_demo"]["steps"][0]["label"] == "打开模型广场"


def test_product_demo_upload_validates_container_and_probes_duration(
    tmp_path: Path, monkeypatch
):
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app
    from app.providers.catalog import ModelCatalog

    catalog_path = Path(__file__).resolve().parents[1] / "config" / "models.json"
    settings = Settings(
        database_path=tmp_path / "upload.db",
        model_catalog_path=catalog_path,
        model_catalog=ModelCatalog.load(catalog_path),
        api_keys={},
    )
    monkeypatch.setattr(
        "app.services.product_demo.ProductDemoService._probe_duration",
        lambda self, path: 7.5,
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "API 网关", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 128

    uploaded = client.post(
        f"/api/projects/{project['id']}/product-demo/upload",
        files={"file": ("demo.mp4", mp4, "video/mp4")},
        headers={"Origin": "http://testserver"},
    )
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["duration_seconds"] == 7.5
    assert uploaded.json()["source_url"].startswith("/media/")
    assert uploaded.json()["filename"] == "demo.mp4"

    invalid = client.post(
        f"/api/projects/{project['id']}/product-demo/upload",
        files={"file": ("demo.mp4", b"<script>alert(1)</script>", "video/mp4")},
        headers={"Origin": "http://testserver"},
    )
    assert invalid.status_code == 415


def test_product_demo_renderer_builds_real_cropped_timeline(tmp_path: Path):
    from app.providers.media import AssetStore

    media = tmp_path / "media"
    media.mkdir()
    (media / "demo.mp4").write_bytes(b"video")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "-i" in command and "-f" in command and "null" in command:
            return __import__("subprocess").CompletedProcess(
                command, 0, "",
                "Stream #0:0: Video: h264, yuv420p, 1280x720, 30 fps\n",
            )
        Path(command[-1]).write_bytes(b"rendered")
        return __import__("subprocess").CompletedProcess(command, 0, "", "")

    project = {
        "id": "demo-project",
        "track": "marketing",
        "mode": "workflow",
        "brief": {"output_aspect_ratio": "9:16"},
        "workflow": {
            "product_demo": {
                "source_url": "/media/demo.mp4",
                "duration_seconds": 12,
                "steps": [
                    {"label": "打开模型广场", "start_seconds": 1, "end_seconds": 3},
                    {
                        "label": "选择 Claude",
                        "start_seconds": 4,
                        "end_seconds": 7,
                        "focus": {"x": 0.2, "y": 0.1, "width": 0.5, "height": 0.3},
                    },
                ],
            }
        },
        "updated_at": "2026-12-01T00:00:00+00:00",
    }
    renderer = ProductDemoRenderer(
        AssetStore(media),
        ffmpeg_path="/usr/bin/ffmpeg",
        runner=runner,
    )

    plan = renderer.plan(project)
    assert [step["shot_id"] for step in plan["steps"]] == ["DEMO01", "DEMO02"]
    assert plan["steps"][1]["zoom"] > 1
    assert plan["steps"][1]["caption_end"] - plan["steps"][1]["caption_start"] <= 2.4
    assert plan["steps"][1]["caption_end"] < plan["steps"][1]["timeline_end"]
    result = renderer.render(
        project["id"], project,
        expected_updated_at=project["updated_at"],
    )

    assert result["timeline"]["asset_url"].startswith("/media/")
    command = calls[-1]
    assert "-filter_complex" in command
    assert "zoompan=z='if(lte(on," in " ".join(command)
    assert "drawbox=" in " ".join(command)
    assert "s=720x1280:fps=30" in " ".join(command)
    assert "pad=720:1280" in " ".join(command)
    assert result["timeline"]["render_settings"]["width"] == 720
    assert result["timeline"]["render_settings"]["height"] == 1280
    assert Path(result["output_path"]).is_file()


def test_product_demo_renderer_rejects_cross_project_or_bad_media(tmp_path: Path):
    from app.providers.media import AssetStore

    media = tmp_path / "media"
    media.mkdir()
    (media / "demo.mp4").write_bytes(b"video")
    renderer = ProductDemoRenderer(AssetStore(media))
    project = {
        "id": "demo-project", "track": "marketing", "mode": "workflow",
        "workflow": {"product_demo": {
            "source_url": "/media/demo.mp4", "duration_seconds": 5,
            "steps": [{"label": "打开", "start_seconds": 0, "end_seconds": 2}],
        }},
        "updated_at": "2026-12-01T00:00:00+00:00",
    }

    with pytest.raises(ProductDemoRenderError, match="刷新"):
        renderer.render(project["id"], project, expected_updated_at="stale")


def test_product_demo_timeline_and_render_endpoints(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app
    from app.providers.catalog import ModelCatalog

    catalog_path = Path(__file__).resolve().parents[1] / "config" / "models.json"
    settings = Settings(
        database_path=tmp_path / "timeline.db",
        model_catalog_path=catalog_path,
        model_catalog=ModelCatalog.load(catalog_path),
        api_keys={},
    )
    monkeypatch.setattr(
        "app.services.product_demo.ProductDemoService._probe_duration",
        lambda self, path: 12.0,
    )
    client = TestClient(create_app(settings=settings), client=("127.0.0.1", 54321))
    project = client.post("/api/projects", json={
        "track": "marketing", "business": "模型 API", "product": "AI 星火",
        "audience": "开发者", "duration_seconds": 15, "model": "agnes-text",
    }).json()
    media = settings.database_path.parent / "media"
    (media / "demo.mp4").write_bytes(b"video")
    saved = client.put(
        f"/api/projects/{project['id']}/product-demo",
        json={
            "expected_updated_at": project["updated_at"],
            "source_url": "/media/demo.mp4",
            "steps": [
                {"label": "打开模型广场", "start_seconds": 1, "end_seconds": 3},
                {"label": "复制 API Key", "start_seconds": 4, "end_seconds": 7},
            ],
        },
        headers={"Origin": "http://testserver"},
    )
    assert saved.status_code == 200, saved.text

    timeline = client.get(f"/api/projects/{project['id']}/product-demo/timeline")
    assert timeline.status_code == 200, timeline.text
    assert timeline.json()["steps"][0]["shot_id"] == "DEMO01"
    assert timeline.json()["steps"][1]["timeline_start"] > 0


def test_product_demo_renderer_outputs_a_real_mp4_when_ffmpeg_is_available(tmp_path: Path):
    from app.providers.media import AssetStore

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    media = tmp_path / "media"
    media.mkdir()
    source = media / "source.mp4"
    generated = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-t", "8", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
        ],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if generated.returncode != 0:
        pytest.fail(f"ffmpeg could not create test input: {generated.stderr[-600:]}")
    project = {
        "id": "real-render-project",
        "track": "marketing",
        "mode": "workflow",
        "brief": {"output_aspect_ratio": "9:16"},
        "workflow": {"product_demo": {
            "source_url": "/media/source.mp4",
            "duration_seconds": 8,
            "steps": [
                {"label": "打开模型广场", "start_seconds": 0.5, "end_seconds": 2.0},
                {
                    "label": "复制 API Key",
                    "start_seconds": 3.0,
                    "end_seconds": 5.5,
                    "focus": {"x": 0.2, "y": 0.2, "width": 0.5, "height": 0.4},
                },
            ],
        }},
        "updated_at": "2026-12-01T00:00:00+00:00",
    }
    result = ProductDemoRenderer(
        AssetStore(media), ffmpeg_path=ffmpeg
    ).render(
        project["id"], project,
        expected_updated_at=project["updated_at"],
    )

    output = Path(result["output_path"])
    assert output.is_file()
    probe = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(output), "-f", "null", "-"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert probe.returncode == 0
    assert "Video:" in probe.stderr
    assert "720x1280" in probe.stderr


def test_product_demo_audit_warns_about_landscape_source_and_bad_step_lengths(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "source.mp4").write_bytes(b"video")

    def runner(command, **_kwargs):
        return __import__("subprocess").CompletedProcess(
            command,
            0,
            "",
            "Duration: 00:00:15.00, start: 0.0, bitrate: 5000 kb/s\n"
            " Stream #0:0: Video: h264, yuv420p, 1920x1080, 30 fps\n",
        )

    result = ProductDemoAudit(
        media, ffmpeg_path="/usr/bin/ffmpeg", runner=runner
    ).audit({
        "brief": {"output_aspect_ratio": "9:16"},
        "workflow": {"product_demo": {
            "source_url": "/media/source.mp4",
            "duration_seconds": 15,
            "steps": [
                {"label": "太短", "start_seconds": 0, "end_seconds": 0.4},
                {"label": "太长", "start_seconds": 1, "end_seconds": 12},
            ],
        }},
    })

    assert result["status"] == "review"
    codes = {item["code"] for item in result["findings"]}
    assert "landscape_to_portrait" in codes
    assert "step_too_short_1" in codes
    assert "step_too_long_2" in codes


def test_product_demo_audit_returns_ready_for_vertical_hd_source(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "source.mp4").write_bytes(b"video")

    def runner(command, **_kwargs):
        return __import__("subprocess").CompletedProcess(
            command,
            0,
            "",
            "Duration: 00:00:12.00, start: 0.0, bitrate: 5000 kb/s\n"
            " Stream #0:0: Video: h264, yuv420p, 1080x1920, 30 fps\n",
        )

    result = ProductDemoAudit(
        media, ffmpeg_path="/usr/bin/ffmpeg", runner=runner
    ).audit({
        "brief": {"output_aspect_ratio": "9:16"},
        "workflow": {"product_demo": {
            "source_url": "/media/source.mp4",
            "duration_seconds": 12,
            "steps": [{"label": "打开模型广场", "start_seconds": 0.5, "end_seconds": 3.0}],
        }},
    })
    assert result["status"] == "ready"
