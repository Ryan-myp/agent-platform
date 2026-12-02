from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse


class MarketingRenderError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class MarketingRenderer:
    """Local, deterministic brand copy rendering.

    Visual generation must not be trusted to render Chinese names, domains, or
    offers. This service owns those strings and keeps them out of model prompts.
    """

    def __init__(self, media_directory: Path, *, ffmpeg_path: str | None, runner: Any):
        self.media_directory = Path(media_directory)
        self.ffmpeg_path = ffmpeg_path
        self.runner = runner

    @staticmethod
    def end_card_spec(project: dict[str, Any]) -> dict[str, Any]:
        snapshot = project.get("brand_kit_snapshot")
        if not isinstance(snapshot, dict) or not str(snapshot.get("name") or "").strip():
            raise MarketingRenderError("品牌推广成片需要已关联的品牌资料快照。", 409)
        parsed = urlparse(str(snapshot.get("website_url") or ""))
        domain = parsed.hostname.removeprefix("www.") if parsed.hostname else ""
        if not domain:
            raise MarketingRenderError("品牌资料缺少可用的官网域名。", 409)
        cta = str((project.get("brief") or {}).get("cta") or "").strip()
        if not cta:
            raise MarketingRenderError("品牌推广成片需要单一 CTA。", 409)
        return {
            "brand": str(snapshot["name"]).strip()[:40],
            "domain": domain[:120],
            "cta": cta[:120],
            "logo_asset": (snapshot.get("logo_asset") or {}).get("asset_url")
            if isinstance(snapshot.get("logo_asset"), dict) else None,
            "safe_area": True,
        }

    def concept_copy(self, project: dict[str, Any]) -> dict[str, Any]:
        """Short on-brand copy rendered locally; no model-generated glyphs."""
        spec = self.end_card_spec(project)
        return {
            "brand": spec["brand"],
            "domain": spec["domain"],
            "cta": spec["cta"],
            "problem": "多模型接入，不该从五套配置开始。",
            "promise": "统一 API，少一点配置，多一点创造。",
            "proof": "一个 API Key · 100+ 模型",
            "disclaimer": "视觉方向样片 · 事实来源 aixinghuo.net",
        }
