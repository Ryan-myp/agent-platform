from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.providers.catalog import ModelCatalog
from app.services.novels import NovelError, NovelService
from app.services.usage import UsageService
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "config" / "models.json"


def _service(tmp_path: Path) -> tuple[NovelService, ProjectStore]:
    catalog = ModelCatalog.load(CATALOG_PATH)
    settings = Settings(
        database_path=tmp_path / "novels.db",
        model_catalog_path=CATALOG_PATH,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "test-key" for profile in catalog.profiles.values()},
    )
    store = ProjectStore(tmp_path / "novels.db")
    return NovelService(store, settings, UsageService(store)), store


def _novel(service: NovelService, title: str = "测试作品") -> dict:
    return service.create_novel({"title": title, "protagonist": "主角设定"})


def _chapter(service: NovelService, novel_id: str, number: int = 1) -> dict:
    return service.create_chapter(novel_id, {"chapter_number": number, "title": f"第 {number} 章"})


class _StaticProvider:
    def __init__(self, text: str = "生成的正文"):
        self.text = text

    def generate(self, *, system, user):
        return self.text


# ---------- 基础 CRUD ----------

def test_create_and_update_novel(tmp_path):
    service, _ = _service(tmp_path)
    novel = _novel(service)
    assert novel["title"] == "测试作品"
    assert novel["chapters"] == []

    updated = service.update_novel(novel["id"], {"title": "新标题", "logline": "一句话梗概"})
    assert updated["title"] == "新标题"
    assert updated["logline"] == "一句话梗概"

    with pytest.raises(NovelError) as exc:
        service.update_novel(novel["id"], {"title": "   "})
    assert exc.value.status_code == 422


def test_chapter_number_unique_and_title_required(tmp_path):
    service, _ = _service(tmp_path)
    novel = _novel(service)
    _chapter(service, novel["id"], 1)

    with pytest.raises(NovelError) as exc:
        _chapter(service, novel["id"], 1)
    assert exc.value.status_code == 409

    with pytest.raises(NovelError) as exc:
        service.create_chapter(novel["id"], {"chapter_number": 2, "title": ""})
    assert exc.value.status_code == 422


def test_update_chapter_archives_and_resets_status(tmp_path):
    service, _ = _service(tmp_path)
    novel = _novel(service)
    chapter = _chapter(service, novel["id"])

    service.update_chapter(novel["id"], chapter["id"], {"content": "第一章正文"})
    service.approve_chapter(novel["id"], chapter["id"])
    assert service.get_novel(novel["id"])["chapters"][0]["status"] == "approved"

    edited = service.update_chapter(novel["id"], chapter["id"], {"content": "修订后的正文"})
    assert edited["status"] == "draft"
    assert edited["revisions"][-1]["content"] == "第一章正文"
    assert edited["revisions"][-1]["status"] == "approved"


def test_approve_requires_content(tmp_path):
    service, _ = _service(tmp_path)
    novel = _novel(service)
    chapter = _chapter(service, novel["id"])
    with pytest.raises(NovelError) as exc:
        service.approve_chapter(novel["id"], chapter["id"])
    assert exc.value.status_code == 409


# ---------- 前文变更使后续章节过期 ----------

def test_editing_approved_chapter_invalidates_later_chapters(tmp_path):
    service, _ = _service(tmp_path)
    novel = _novel(service)
    first = _chapter(service, novel["id"], 1)
    second = _chapter(service, novel["id"], 2)

    service.update_chapter(novel["id"], first["id"], {"content": "确认后的第一章"})
    service.approve_chapter(novel["id"], first["id"])
    service.update_chapter(novel["id"], second["id"], {"content": "第二章正文"})

    service.update_chapter(novel["id"], first["id"], {"content": "改写第一章"})
    refreshed = service.get_novel(novel["id"])
    by_number = {c["chapter_number"]: c for c in refreshed["chapters"]}
    assert by_number[1]["status"] == "draft"
    assert by_number[2]["status"] == "stale"
    assert "改写第一章" not in [c["content"] for c in by_number[2]["revisions"]]


# ---------- 乐观锁：并发写入不得覆盖 ----------

def _inject_external_edit_after_read(service: NovelService, store: ProjectStore, monkeypatch, mutate):
    """Apply another tab's edit right after the service reads its snapshot.

    This models the real race: the service holds an old snapshot (with the old
    ``updated_at``) while the store has already advanced. Uses a one-shot hook
    so the service's own later re-reads are unaffected.
    """
    original_get = service.get_novel
    injected = {"done": False}

    def get_then_edit(novel_id):
        snapshot = original_get(novel_id)
        if not injected["done"]:
            injected["done"] = True
            external = store.get_novel(novel_id)
            mutate(external)
            external["updated_at"] = "external-newer-timestamp"
            store.save_novel(external)
        return snapshot

    monkeypatch.setattr(service, "get_novel", get_then_edit)


def test_update_novel_rejects_stale_snapshot(tmp_path, monkeypatch):
    """A stale title edit must not overwrite a change made by another tab."""
    service, store = _service(tmp_path)
    novel = _novel(service)

    _inject_external_edit_after_read(
        service, store, monkeypatch,
        lambda external: external.update(protagonist="外部标签页写入的主角设定"),
    )
    with pytest.raises(NovelError) as exc:
        service.update_novel(novel["id"], {"title": "过期写入"})
    assert exc.value.status_code == 409

    persisted = store.get_novel(novel["id"])
    assert persisted["protagonist"] == "外部标签页写入的主角设定"
    assert persisted["title"] == "测试作品"  # stale edit rejected


def test_create_chapter_rejects_stale_snapshot(tmp_path, monkeypatch):
    service, store = _service(tmp_path)
    novel = _novel(service)

    _inject_external_edit_after_read(
        service, store, monkeypatch,
        lambda external: external.update(logline="外部写入的梗概"),
    )
    with pytest.raises(NovelError) as exc:
        _chapter(service, novel["id"], 1)
    assert exc.value.status_code == 409

    persisted = store.get_novel(novel["id"])
    assert persisted["logline"] == "外部写入的梗概"
    assert persisted["chapters"] == []  # stale chapter not appended


def test_generate_chapter_does_not_clobber_edits_during_model_call(tmp_path, monkeypatch):
    """The slow model call must not overwrite edits made while it was in flight."""
    service, store = _service(tmp_path)
    novel = _novel(service)
    chapter = _chapter(service, novel["id"])

    captured = {}

    class ConcurrentProvider:
        def generate(self, *, system, user):
            # Another tab edits the story bible AND adds a chapter while the
            # text model is "thinking".
            fresh = store.get_novel(novel["id"])
            fresh["protagonist"] = "生成期间外部修改的主角设定"
            fresh["chapters"].append({
                "id": "external-chapter",
                "chapter_number": 2,
                "title": "外部新增的第二章",
                "outline": "",
                "content": "",
                "status": "planning",
                "revisions": [],
                "created_at": fresh["updated_at"],
                "updated_at": fresh["updated_at"],
            })
            fresh["updated_at"] = "external-newer-timestamp"
            store.save_novel(fresh)
            captured["ran"] = True
            return "本次生成的正文"

    monkeypatch.setattr(
        "app.services.novels.create_text_provider",
        lambda profile, api_key: ConcurrentProvider(),
    )

    with pytest.raises(NovelError) as exc:
        service.generate_chapter(novel["id"], chapter["id"], kind="chapter", model="agnes-text")
    assert captured["ran"] is True
    assert exc.value.status_code == 409

    persisted = store.get_novel(novel["id"])
    # External edits survived.
    assert persisted["protagonist"] == "生成期间外部修改的主角设定"
    assert any(c["id"] == "external-chapter" for c in persisted["chapters"])
    # The stale generation result was discarded.
    assert persisted["chapters"][0]["content"] == ""


def test_generate_chapter_succeeds_when_no_concurrent_edit(tmp_path, monkeypatch):
    """Normal generation still saves when nothing changed in the meantime."""
    service, store = _service(tmp_path)
    novel = _novel(service)
    chapter = _chapter(service, novel["id"])

    monkeypatch.setattr(
        "app.services.novels.create_text_provider",
        lambda profile, api_key: _StaticProvider("正常生成的正文"),
    )
    result = service.generate_chapter(novel["id"], chapter["id"], kind="chapter", model="agnes-text")
    assert result["content"] == "正常生成的正文"
    persisted = store.get_novel(novel["id"])
    assert persisted["chapters"][0]["content"] == "正常生成的正文"
