from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


PUBLISH_CHECKLIST = (
    ("brand_identity", "品牌识别", "品牌名、产品与视觉风格清楚一致，观众能记住是谁。"),
    ("proof", "真实证据", "画面或旁白只使用已核验事实、真实演示或明确标注的限制。"),
    ("hook", "开场钩子", "前几秒直接呈现具体问题或产品动作，不用空泛片头。"),
    ("mobile", "手机可读性", "关键画面、屏幕文字和 CTA 在手机全屏下清楚可读。"),
    ("audio", "声音与字幕", "原生声音 / 旁白、配乐和字幕没有重复、缺失或遮挡。"),
    ("cta", "单一 CTA", "结尾只有一个明确、可执行且与 brief 一致的下一步。"),
)


class MarketingReadinessService:
    """Deterministic campaign readiness and publish-review gates."""

    @staticmethod
    def readiness(project: dict[str, Any]) -> dict[str, Any]:
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            return {}
        brief = project.get("brief") if isinstance(project.get("brief"), dict) else {}
        blocking: list[str] = []
        warning: list[str] = []
        passes: list[str] = []

        snapshot = project.get("brand_kit_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("name"):
            passes.append("brand_kit")
        else:
            blocking.append("missing_brand_kit")

        facts = str(brief.get("product_facts") or "").strip()
        if facts:
            passes.append("facts")
        else:
            blocking.append("missing_facts")

        if str(brief.get("demo_material") or "").strip():
            passes.append("demo")
        else:
            warning.append("missing_demo")

        if str(brief.get("cta") or "").strip():
            passes.append("cta")
        else:
            warning.append("missing_cta")

        duration = brief.get("duration_seconds")
        if isinstance(duration, int) and 5 <= duration <= 180:
            passes.append("duration")
        else:
            blocking.append("invalid_duration")

        if not str(brief.get("product") or "").strip():
            blocking.append("missing_product")
        if not str(brief.get("audience") or "").strip():
            blocking.append("missing_audience")

        gate_mode = str(project.get("marketing_gate_mode") or "strict")
        if gate_mode == "legacy":
            blocking = [
                item for item in blocking
                if item in {"missing_product", "missing_audience", "invalid_duration"}
            ]
        return {
            "ready": not blocking,
            "gate_mode": gate_mode,
            "blocking": blocking,
            "warning": warning,
            "passes": passes,
            "publish_checklist": [
                {"id": key, "label": label, "instruction": instruction}
                for key, label, instruction in PUBLISH_CHECKLIST
            ],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    @staticmethod
    def demo_steps(project: dict[str, Any]) -> list[str]:
        """Readable, ordered product interactions to capture in a real UI clip."""
        raw = str((project.get("brief") or {}).get("product_demo_steps") or "")
        steps = [
            line.strip(" -0123456789.、")
            for line in raw.splitlines()
            if line.strip(" -0123456789.、")
        ]
        return steps[:8]

    @staticmethod
    def publish_gate(project: dict[str, Any], review_count: int = 0) -> dict[str, Any]:
        readiness = MarketingReadinessService.readiness(project)
        blockers = list(readiness.get("blocking", []))
        final = (((project.get("workflow") or {}).get("video") or {}).get("final_video") or {})
        if final.get("status") != "ready" or not final.get("asset_url"):
            blockers.append("final_video_not_ready")
        return {
            "publishable": not blockers and bool(readiness),
            "blocking": list(dict.fromkeys(blockers)),
            "warning": readiness.get("warning", []),
            "publish_checklist": readiness.get("publish_checklist", []),
        }

    @staticmethod
    def audit(project: dict[str, Any], review_count: int = 0) -> dict[str, Any]:
        """Summarize whether a marketing project can be handed off for publication."""
        readiness = MarketingReadinessService.readiness(project)
        gate = MarketingReadinessService.publish_gate(project, review_count)
        return {
            "ready_for_generation": readiness.get("ready", False),
            "publishable": gate["publishable"],
            "blocking": gate["blocking"],
            "warning": gate["warning"],
            "publish_checklist": gate["publish_checklist"],
            "review_count": review_count,
        }

    @staticmethod
    def register_concept(project: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        """Attach an explicitly labeled local visual concept to a marketing project."""
        if project.get("track") != "marketing" or project.get("mode") != "workflow":
            raise ValueError("只有品牌推广创作流程可以登记视觉方向样片。")
        video = project.setdefault("workflow", {}).setdefault("video", {})
        concept = dict(payload)
        concept["status"] = "concept"
        concept["is_provider_video"] = False
        concept["publishable"] = False
        video["marketing_concept"] = concept
        return project
