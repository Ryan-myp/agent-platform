from __future__ import annotations

import copy
from datetime import datetime, timezone
from urllib.parse import urlparse
from uuid import uuid4
from typing import Any

from app.store import ProjectStore


class BrandKitError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BrandKitService:
    """Reusable, source-linked brand references. Sources are user-provided, not crawled."""

    CONTENT_FIELDS = (
        "name", "website_url", "positioning", "voice_style", "visual_guidelines", "facts", "logo_asset"
    )
    TEXT_LIMITS = {
        "name": 120,
        "website_url": 2000,
        "positioning": 2000,
        "voice_style": 1200,
        "visual_guidelines": 2000,
    }

    def __init__(self, store: ProjectStore):
        self.store = store

    def list_brand_kits(self) -> list[dict[str, Any]]:
        return [self._decorate(item) for item in self.store.list_brand_kits()]

    def get_brand_kit(self, brand_kit_id: str) -> dict[str, Any]:
        item = self.store.get_brand_kit(brand_kit_id)
        if not item:
            raise BrandKitError("找不到这个品牌资料包。", status_code=404)
        return self._decorate(item)

    def create_brand_kit(self, data: dict[str, Any]) -> dict[str, Any]:
        values = self._clean_values(data, creating=True)
        now = _now()
        item = {
            "id": str(uuid4()),
            **values,
            "version": 1,
            "revisions": [],
            "archived": False,
            "created_at": now,
            "updated_at": now,
        }
        return self.store.save_brand_kit(item)

    def update_brand_kit(self, brand_kit_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        item = self.store.get_brand_kit(brand_kit_id)
        if not item:
            raise BrandKitError("找不到这个品牌资料包。", status_code=404)
        updates = dict(updates)
        expected_updated_at = updates.pop("expected_updated_at", None)
        original_updated_at = str(item.get("updated_at") or "")
        if expected_updated_at is not None and original_updated_at != expected_updated_at:
            raise BrandKitError("品牌资料包已被其他操作更新；请刷新后再保存。", status_code=409)
        if item.get("archived") and not (set(updates) == {"archived"} and updates.get("archived") is False):
            raise BrandKitError("品牌资料包已归档；请先恢复后再编辑。", status_code=409)
        values = self._clean_values(updates, creating=False)
        changed = any(item.get(key) != value for key, value in values.items())
        archived_changed = "archived" in updates and bool(updates["archived"]) != bool(item.get("archived"))
        if not changed and not archived_changed:
            return item
        now = _now()
        if changed:
            item.setdefault("revisions", []).append({
                **self.snapshot(item),
                "archived_at": now,
            })
            del item["revisions"][:-10]
            item["version"] = int(item.get("version") or 1) + 1
        for key, value in values.items():
            item[key] = value
        if "archived" in updates:
            item["archived"] = bool(updates["archived"])
        item["updated_at"] = now
        if not self.store.save_brand_kit_if_updated_at(item, original_updated_at):
            raise BrandKitError("品牌资料包已被其他操作更新；请刷新后再保存。", status_code=409)
        return item

    def set_logo(
        self, brand_kit_id: str, logo_asset: dict[str, Any], expected_updated_at: str | None = None
    ) -> dict[str, Any]:
        updates = {"logo_asset": logo_asset}
        if expected_updated_at is not None:
            updates["expected_updated_at"] = expected_updated_at
        return self.update_brand_kit(brand_kit_id, updates)

    @classmethod
    def snapshot(cls, item: dict[str, Any]) -> dict[str, Any]:
        result = {key: copy.deepcopy(item.get(key)) for key in cls.CONTENT_FIELDS}
        result.update({
            "id": str(item.get("id") or ""),
            "version": int(item.get("version") or 1),
            "updated_at": item.get("updated_at"),
        })
        return result

    @classmethod
    def _clean_values(cls, data: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        allowed = set(cls.CONTENT_FIELDS) | {"archived"}
        unknown = set(data) - allowed
        if unknown:
            raise BrandKitError("品牌资料包含不支持的字段。")
        values: dict[str, Any] = {}
        for field, limit in cls.TEXT_LIMITS.items():
            if field not in data and not creating:
                continue
            value = str(data.get(field) or "").strip()
            if len(value) > limit:
                raise BrandKitError(f"{field} 超过 {limit} 个字符。", status_code=422)
            if field == "name" and not value:
                raise BrandKitError("品牌名称不能为空。", status_code=422)
            if field == "website_url" and value:
                cls._validate_https_url(value, "官网地址")
            values[field] = value

        if "facts" in data or creating:
            raw_facts = data.get("facts") or []
            if not isinstance(raw_facts, list) or len(raw_facts) > 40:
                raise BrandKitError("产品事实最多 40 条。", status_code=422)
            facts = []
            for raw in raw_facts:
                if not isinstance(raw, dict):
                    raise BrandKitError("产品事实格式无效。", status_code=422)
                claim = str(raw.get("claim") or "").strip()
                source_url = str(raw.get("source_url") or "").strip()
                if not claim or len(claim) > 500:
                    raise BrandKitError("每条产品事实需填写内容，且不超过 500 个字符。", status_code=422)
                cls._validate_https_url(source_url, "事实来源")
                facts.append({
                    "id": str(raw.get("id") or uuid4()),
                    "claim": claim,
                    "source_url": source_url,
                    "confirmed_by_user": bool(raw.get("confirmed_by_user", False)),
                })
            values["facts"] = facts

        if "logo_asset" in data:
            logo = data.get("logo_asset")
            if logo is not None and not isinstance(logo, dict):
                raise BrandKitError("Logo 资产格式无效。", status_code=422)
            values["logo_asset"] = copy.deepcopy(logo)
        return values

    @staticmethod
    def _validate_https_url(value: str, label: str) -> None:
        try:
            parsed = urlparse(value)
        except ValueError as error:
            raise BrandKitError(f"{label}必须是有效的 HTTPS 地址。", status_code=422) from error
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise BrandKitError(f"{label}必须是无凭据的 HTTPS 地址。", status_code=422)

    @staticmethod
    def _decorate(item: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(item)
        result["revision_count"] = len(result.get("revisions") or [])
        return result
