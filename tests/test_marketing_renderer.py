from pathlib import Path

import pytest

from app.services.marketing_renderer import MarketingRenderError, MarketingRenderer
from app.services.marketing_audit import MarketingVideoAudit


def test_marketing_end_card_uses_brand_snapshot_and_safe_copy(tmp_path: Path):
    renderer = MarketingRenderer(tmp_path, ffmpeg_path=None, runner=None)
    project = {
        "brief": {"cta": "访问 aixinghuo.net 查看接入方式"},
        "brand_kit_snapshot": {
            "name": "AI 星火",
            "website_url": "https://aixinghuo.net/",
            "logo_asset": None,
        },
    }
    spec = renderer.end_card_spec(project)
    assert spec["brand"] == "AI 星火"
    assert spec["domain"] == "aixinghuo.net"
    assert spec["cta"] == "访问 aixinghuo.net 查看接入方式"
    assert spec["safe_area"] is True


def test_marketing_end_card_requires_brand_snapshot(tmp_path: Path):
    renderer = MarketingRenderer(tmp_path, ffmpeg_path=None, runner=None)
    with pytest.raises(MarketingRenderError, match="品牌"):
        renderer.end_card_spec({"brief": {}, "brand_kit_snapshot": None})


def test_marketing_concept_copy_keeps_facts_and_cta_short(tmp_path: Path):
    renderer = MarketingRenderer(tmp_path, ffmpeg_path=None, runner=None)
    project = {
        "brief": {"cta": "访问 aixinghuo.net 查看接入方式"},
        "brand_kit_snapshot": {
            "name": "AI 星火",
            "website_url": "https://aixinghuo.net/",
        },
    }
    copy = renderer.concept_copy(project)
    assert copy["proof"] == "一个 API Key · 100+ 模型"
    assert copy["brand"] == "AI 星火"
    assert copy["domain"] == "aixinghuo.net"
    assert "视觉方向样片" in copy["disclaimer"]


def test_marketing_video_audit_blocks_missing_evidence_and_short_video(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "final.mp4").write_bytes(b"video")

    def runner(command, **_kwargs):
        return __import__("subprocess").CompletedProcess(
            command,
            0,
            "",
            "Duration: 00:00:02.00, start: 0.000000, bitrate: 1000 kb/s\n"
            "Stream #0:0: Video: h264, yuv420p, 720x1280, 30 fps\n",
        )

    audit = MarketingVideoAudit(media, ffmpeg_path="/usr/bin/ffmpeg", runner=runner)
    result = audit.audit(
        "/media/final.mp4",
        {
            "track": "marketing",
            "brief": {},
            "brand_kit_snapshot": None,
            "workflow": {},
        },
    )

    assert result["status"] == "blocked"
    codes = {item["code"] for item in result["findings"]}
    assert {"too_short", "product_demo_missing", "brand_landing_missing"} <= codes


def test_marketing_video_audit_accepts_real_rendered_demo_with_audio(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "final.mp4").write_bytes(b"video")

    def runner(command, **_kwargs):
        diagnostic = (
            "Duration: 00:00:15.00, start: 0.000000, bitrate: 3000 kb/s\n"
            "Stream #0:0: Video: h264, yuv420p, 720x1280, 30 fps\n"
            "Stream #0:1: Audio: aac, 48000 Hz, stereo\n"
        )
        return __import__("subprocess").CompletedProcess(command, 0, "", diagnostic)

    result = MarketingVideoAudit(
        media, ffmpeg_path="/usr/bin/ffmpeg", runner=runner
    ).audit(
        "/media/final.mp4",
        {
            "track": "marketing",
            "brief": {"cta": "访问官网"},
            "brand_kit_snapshot": {"name": "AI 星火"},
            "workflow": {"product_demo": {
                "steps": [{"label": "打开模型广场", "start_seconds": 0, "end_seconds": 3}],
                "rendered_timeline": {"asset_url": "/media/demo.mp4"},
            }},
        },
    )

    assert result["status"] == "ready"
    assert result["score"] == 100
