from __future__ import annotations

import json
import socket
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright

import uvicorn
from app.config import Settings
from app.main import create_app
from app.providers.catalog import ModelCatalog
from app.providers.media import ImageSubmissionUncertainError
from app.providers.text import ChatResult

ROOT = Path(__file__).resolve().parents[1]


class FakeTextProvider:
    def generate(self, *, system: str, user: str) -> str:
        if "当前步骤：scenes" in system:
            shots = [{
                "shot_id": f"S{index:02d}", "duration_seconds": 10, "aspect_ratio": "9:16",
                "purpose": f"展示产品 {index}", "visual_description": "咖啡杯置于桌面",
                "voiceover": "", "screen_text": "手作咖啡", "transition": "淡入",
                "continuity": "保持杯身颜色一致", "image_prompt": "A coffee cup on a warm wooden table",
                "video_prompt": "Slow push in toward the coffee cup", "negative_prompt": "distorted logo",
            } for index in range(1, 4)]
            return json.dumps({
                "shots": shots,
                "edit_plan": {"sequence": ["S01", "S02", "S03"], "pacing": "舒缓", "transitions": "淡入"},
            }, ensure_ascii=False)
        return "模拟阶段草稿：咖啡馆会员工具的创作内容。"

    def chat(self, *, messages: list[dict], tools=None) -> ChatResult:
        return ChatResult(text="模拟助手回复：已收到并处理本轮内容。")


class FakeAsyncVideoProvider:
    ready = True

    def __init__(self):
        self.submissions = []
        self.polls = []

    def submit_video(self, *, project):
        self.submissions.append(project)
        return {"provider_task_id": f"provider-e2e-{len(self.submissions)}", "task_id": f"task-e2e-{len(self.submissions)}"}

    def poll_video(self, *, provider_task_id):
        self.polls.append(provider_task_id)
        return {"status": "processing", "provider_status": "processing"}


def start_isolated_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    video_provider=None,
    image_provider=None,
    daily_limit: int = 0,
):
    monkeypatch.setattr("app.services.chat.create_text_provider", lambda profile, api_key: FakeTextProvider())
    monkeypatch.setattr("app.services.workflow.create_text_provider", lambda profile, api_key: FakeTextProvider())
    catalog_path = ROOT / "config" / "models.json"
    catalog = ModelCatalog.load(catalog_path)
    if video_provider is not None:
        test_defaults = dict(catalog.defaults)
        test_defaults["video"] = "agnes-video"
        catalog = ModelCatalog(list(catalog.profiles.values()), test_defaults)
    settings = Settings(
        database_path=tmp_path / "e2e.db",
        model_catalog_path=catalog_path,
        model_catalog=catalog,
        api_keys={profile.api_key_env: "e2e-no-network" for profile in catalog.profiles.values()},
        media_generation_daily_limit=daily_limit,
        video_job_timeout_seconds=60,
    )
    application = create_app(
        settings=settings, video_provider=video_provider, image_provider=image_provider
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, name="browser-e2e-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("Isolated E2E server did not start")
    return f"http://127.0.0.1:{port}", server, thread, application


def test_browser_chat_workflow_archive_and_mobile_regression(tmp_path, monkeypatch):
    base, server, server_thread, _application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []
    chat_title = "E2E 附件对话已重命名"
    workflow_title = "E2E 咖啡会员流程"
    attachment_name = "e2e-notes.txt"

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            expect(page.locator("#chat-input")).to_be_visible()

            # Attachment preview, remove, upload and send through the isolated fake model.
            page.locator("#new-project").click()
            file_payload = {
                "name": attachment_name,
                "mimeType": "text/plain",
                "buffer": b"Local coffee membership renewal notes.",
            }
            page.locator("#chat-file-input").set_input_files(file_payload)
            expect(page.locator(".chat-pending-file")).to_be_visible()
            expect(page.locator("#chat-pending-attachments")).to_contain_text(attachment_name)
            page.locator("[data-remove-pending]").click()
            expect(page.locator(".chat-pending-file")).to_have_count(0)
            page.locator("#chat-file-input").set_input_files(file_payload)
            page.locator("#chat-input").fill("请结合附件内容，给我一个简短总结。")
            page.locator("#send-chat").click()
            expect(page.get_by_text("模拟助手回复：已收到并处理本轮内容。", exact=True)).to_be_visible()
            expect(page.locator(".chat-message-user").last).to_contain_text(attachment_name)
            expect(page.locator("#chat-pending-attachments")).to_be_hidden()

            chat_entry = page.locator(".project-entry").filter(has_text="请结合附件内容").first
            chat_id = chat_entry.locator(".project-link").get_attribute("data-project-id")
            chat_entry.locator("[data-rename-project]").click()
            page.locator("#rename-input").fill(chat_title)
            page.locator("#rename-dialog button[type=submit]").click()
            expect(page.locator(".project-link").filter(has_text=chat_title)).to_be_visible()
            page.locator(".project-entry").filter(has_text=chat_title).locator("[data-archive-project]").click()
            expect(page.locator("#confirm-message")).to_contain_text("聊天内容、制作记录、任务和本地媒体都会保留")
            page.locator("#confirm-accept").click()
            expect(page.locator(".project-link").filter(has_text=chat_title)).to_have_count(0)
            archived_chat = page.request.get(f"{base}/api/projects/{chat_id}").json()
            assert archived_chat["archived"] is True
            history = page.request.get(f"{base}/api/projects/{chat_id}/chat/history?limit=10").json()
            assert attachment_name in str(history)

            # Inspect usage and safely remove an attachment that was uploaded but never referenced.
            orphan_upload = page.evaluate("""async ({projectId}) => {
              const form = new FormData();
              form.append("files", new File(["unused E2E attachment"], "e2e-orphan.txt", {type: "text/plain"}));
              const response = await fetch(`/api/projects/${projectId}/chat/attachments`, {method: "POST", body: form});
              return {status: response.status, body: await response.json()};
            }""", {"projectId": chat_id})
            assert orphan_upload["status"] == 201, orphan_upload
            page.locator("#open-usage").click()
            expect(page.locator("#workspace > #usage-view")).to_be_visible()
            blocked_backup = page.request.get(
                f"{base}/api/backup/export",
                headers={"Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site"},
            )
            assert blocked_backup.status == 403
            with page.expect_download() as backup_download_info:
                page.locator("#export-backup").click()
            backup_download = backup_download_info.value
            assert backup_download.suggested_filename.startswith("agent-platform-backup-")
            with zipfile.ZipFile(backup_download.path()) as backup_archive:
                backup_names = set(backup_archive.namelist())
                assert "agent-platform.db" in backup_names
                assert any(name.startswith("media/") for name in backup_names)
                backup_manifest = json.loads(backup_archive.read("manifest.json"))
                assert backup_manifest["credentials_included"] is False
            expect(page.locator("#backup-export-status")).to_contain_text("正在生成备份")
            expect(page.locator("#usage-summary")).to_contain_text("本地保留记录")
            expect(page.locator("#storage-cleanup-list")).to_contain_text("e2e-orphan.txt")
            page.locator("#confirm-storage-cleanup").click()
            expect(page.locator("#confirm-message")).to_contain_text("1 条未引用附件记录")
            page.locator("#confirm-accept").click()
            expect(page.locator("#storage-cleanup-status")).to_contain_text("已删除 1 条附件记录")
            remaining = page.request.get(f"{base}/api/storage/cleanup/preview").json()
            assert not any(item["filename"] == "e2e-orphan.txt" for item in remaining["attachments"])

            # Create a workflow, generate and approve one stage, then archive and reopen it.
            page.locator("#new-workflow").click()
            form = page.locator("#create-form")
            form.locator('input[name="business"]').fill("帮助小型咖啡馆提高复购")
            form.locator('input[name="product"]').fill(workflow_title)
            form.locator('textarea[name="audience"]').fill("本地咖啡馆经营者")
            form.locator('input[name="platform"]').fill("短视频平台")
            form.locator('input[name="duration_seconds"]').fill("30")
            form.locator('input[name="style"]').fill("真实、温暖")
            form.locator('input[name="marketing_gate_mode"]').evaluate(
                "(node) => { node.value = 'legacy'; }"
            )
            form.locator('button[type="submit"]').click()
            expect(page.locator("#generate-stage")).to_be_visible()
            page.locator("#generate-stage").click()
            expect(page.locator("#stage-content")).to_have_value("模拟阶段草稿：咖啡馆会员工具的创作内容。")
            page.locator("#approve-stage").click()
            expect(page.locator(".project-state")).to_contain_text("当前步骤：视觉设定")
            workflow_entry = page.locator(".project-entry").filter(has_text=workflow_title)
            workflow_id = workflow_entry.locator(".project-link").get_attribute("data-project-id")
            workflow_entry.locator("[data-archive-project]").click()
            page.locator("#confirm-accept").click()
            page.locator("#open-records").click()
            # All three tracks must be selectable in the record type filter.
            assert page.locator("#record-track option").all_text_contents() == [
                "全部类型", "品牌营销", "短剧 / 漫剧", "AI 口播"
            ]
            record_card = page.locator("[data-record-card]").filter(has_text=workflow_title)
            expect(record_card).to_be_visible()
            record_card.locator(".record-open-button").click()
            expect(page.locator("#record-detail-title")).to_have_text(workflow_title)
            page.locator("#continue-production").click()
            expect(page.locator(".project-state")).to_contain_text("当前步骤：视觉设定")
            assert page.request.get(f"{base}/api/projects/{workflow_id}").json()["archived"] is True

            # Verify the real responsive layout at a narrow mobile viewport.
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#new-project").click()
            page.locator("#chat-file-input").set_input_files(file_payload)
            expect(page.locator(".chat-pending-file")).to_be_visible()
            dimensions = page.evaluate(
                "({viewport: innerWidth, document: document.documentElement.scrollWidth, body: document.body.scrollWidth})"
            )
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert dimensions["body"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_renders_usage_diagnostics_and_video_review_sheet(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    application.state.usage.record(
        project_id=None, modality="text", model_id="agnes-text", operation="chat",
        status="failed", error_category="provider_error", error_detail="invalid model",
        provider_status_code=400, provider_request_id="req-e2e-400",
    )
    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.route("**/media/**", lambda route: route.fulfill(status=200, content_type="image/png", body=b""))
            page.goto(base, wait_until="networkidle")
            page.get_by_role("button", name="用量与存储").click()
            page.evaluate("""() => {
              state.project = {};
              state.config = { model_profiles: [], defaults: {} };
              const fixture = {
                shot_id: "S99", duration_seconds: 5, aspect_ratio: "9:16",
                purpose: "复核动作连续性", visual_description: "人物操作设备",
                image: { status: "pending" },
                video: {
                  status: "ready", review_contact_sheet_url: "/media/review-sheet.png",
                  review_contact_sheet_sample_percentages: [10, 50, 90]
                }
              };
              const holder = document.createElement("div");
              holder.id = "review-sheet-fixture";
              holder.innerHTML = renderVideoShot(fixture);
              document.body.append(holder);
            }""")

            diagnostics = page.locator("#usage-summary .usage-error-details")
            expect(diagnostics.locator("summary")).to_contain_text("最近 1 条失败/状态不确定诊断")
            expect(diagnostics).to_contain_text("HTTP 400")
            expect(diagnostics).to_contain_text("req-e2e-400")
            expect(diagnostics).to_contain_text("invalid model")
            review = page.locator("#review-sheet-fixture .video-review-sheet")
            expect(review.locator("summary")).to_contain_text("10% · 50% · 90%")
            expect(review.locator("img")).to_have_attribute("alt", "S99 视频多时点抽帧总览")
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_series_assets_and_episode_setup(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []
    series_title = "E2E 雾港故事"
    episode_title = "E2E 第一集：来信"

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")

            page.get_by_role("button", name="剧集资产").click()
            expect(page.get_by_role("heading", name="剧集与创作资产")).to_be_visible()
            page.get_by_role("button", name="新建系列").click()
            create_series = page.locator("#series-create-form")
            create_series.locator('[name="title"]').fill(series_title)
            create_series.locator('[name="logline"]').fill("一封迟到的信，牵出港口小镇的旧秘密。")
            create_series.locator('[name="visual_style"]').fill("潮湿海雾、低饱和青绿、手持电影感。")
            create_series.locator('button[type="submit"]').click()
            expect(page.locator(".series-detail-heading h1")).to_have_text(series_title)
            series_id = next(item["id"] for item in application.state.series.list_series() if item["title"] == series_title)
            page.locator("#series-world-setting").fill("雾港旧仓库每逢大潮都会封闭。")
            page.locator("#series-central-theme").fill("记忆与证词的可信度。")
            page.locator("#series-update-form").locator('button[type="submit"]').click()
            expect(page.locator("#notice-text")).to_have_text("系列设定已保存。")
            continuity_form = page.locator("#new-continuity-entry")
            continuity_form.locator('[name="kind"]').select_option("open_thread")
            continuity_form.locator('[name="status"]').select_option("open")
            continuity_form.locator('[name="summary"]').fill("旧仓库的潮汐封锁与姐姐失踪之间存在联系。")
            with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(f"/api/series/{series_id}/continuity")) as continuity_response:
                continuity_form.locator('button[type="submit"]').click()
            assert continuity_response.value.status == 201, continuity_response.value.text()
            assert application.state.series.get_series(series_id)["continuity_entries"]
            continuity_entry = page.locator(".continuity-entry").filter(has_text="旧仓库的潮汐封锁")
            expect(continuity_entry).to_be_visible()
            continuity_entry.locator('[name="summary"]').fill("旧仓库的封锁记录可能被人修改。")
            continuity_entry.locator('[name="status"]').select_option("resolved")
            continuity_entry.locator('button[type="submit"]').click()
            expect(page.locator(".continuity-entry").filter(has_text="旧仓库的封锁记录可能被人修改。")).to_be_visible()
            expect(page.locator(".continuity-entry details")).to_contain_text("旧仓库的潮汐封锁与姐姐失踪之间存在联系。")

            page.locator("#show-series-asset-form").click()
            asset_form = page.locator("#new-series-asset-form")
            asset_form.locator('[name="kind"]').select_option("character")
            asset_form.locator('[name="name"]').fill("林雾")
            asset_form.locator('[name="description"]').fill("港口档案员，习惯先观察再开口。")
            asset_form.locator('[name="visual_prompt"]').fill("短黑发，墨绿色旧风衣，左眉浅疤。")
            asset_form.locator('[name="continuity_notes"]').fill("旧银色怀表始终放在外套内袋。")
            asset_form.locator('button[type="submit"]').click()
            asset_item = page.locator(".series-asset-item").filter(has_text="林雾")
            expect(asset_item).to_be_visible()
            asset_item.locator("summary").click()
            asset_edit = asset_item.locator("form")
            asset_edit.locator('[name="continuity_notes"]').fill("怀表放在外套内袋；右手腕没有饰品。")
            asset_edit.locator('[name="archived"]').check()
            asset_edit.locator('button[type="submit"]').click()
            expect(page.locator(".series-asset-item").filter(has_text="已归档")).to_be_visible()
            stored_series = application.state.series.get_series(series_id)
            stored_asset = next(asset for asset in stored_series["assets"] if asset["name"] == "林雾")
            assert stored_asset["archived"] is True
            assert stored_asset["continuity_notes"] == "怀表放在外套内袋；右手腕没有饰品。"
            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions

            page.locator("#new-series-episode").click()
            setup_dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert setup_dimensions["document"] <= setup_dimensions["viewport"] + 1, setup_dimensions
            form = page.locator("#create-form")
            form.locator('[name="business"]').fill("雾港小镇的旧秘密与一封迟来的信")
            form.locator('[name="product"]').fill(episode_title)
            form.locator('[name="audience"]').fill("喜欢悬疑、慢节奏故事的观众")
            expect(page.locator("#series-association")).to_be_visible()
            expect(form.locator('[name="series_id"]')).to_have_value(stored_series["id"])
            form.locator('[name="track"]').select_option("marketing")
            expect(page.locator("#series-association")).to_be_hidden()
            form.locator('[name="track"]').select_option("drama")
            expect(page.locator("#series-association")).to_be_visible()
            assert form.locator('[name="business"]').input_value() == "雾港小镇的旧秘密与一封迟来的信"
            assert form.locator('[name="product"]').input_value() == episode_title
            assert form.locator('[name="audience"]').input_value() == "喜欢悬疑、慢节奏故事的观众"
            form.locator('[name="episode_number"]').fill("1")
            form.locator('button[type="submit"]').click()
            expect(page.locator(".project-heading h1")).to_contain_text(episode_title)
            project_id = (
                page.locator(".project-entry").filter(has_text=episode_title)
                .locator(".project-link").get_attribute("data-project-id")
            )
            created_project = application.state.workflow.store.get(project_id)
            assert created_project["track"] == "drama"
            assert created_project["series_id"] == stored_series["id"]
            assert created_project["episode_number"] == 1

            page.locator("#open-series").click()
            page.locator(".series-list-row").filter(has_text=series_title).locator("[data-open-series]").click()
            episode_row = page.locator(".series-episode-list li").filter(has_text=episode_title)
            episode_button = episode_row.locator("[data-open-episode]")
            expect(episode_button).to_contain_text("EP01")
            outline = episode_row.locator(".episode-outline-card")
            expect(outline).to_be_visible()
            outline.locator("summary").click()
            outline.locator("textarea").fill("林雾在封闭仓库找到一封没有寄出的信。")
            with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith(f"/api/projects/{project_id}/episode-outline")) as outline_response:
                outline.get_by_role("button", name="确认大纲").click()
            assert outline_response.value.status == 200, outline_response.value.text()
            episode_row = page.locator(".series-episode-list li").filter(has_text=episode_title)
            expect(episode_row.locator(".episode-outline-card summary")).to_contain_text("作者已确认")
            episode_row.locator("[data-open-episode]").click()
            expect(page.locator("#record-detail-title")).to_have_text(episode_title)
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_longform_chapter_editor_and_mobile_layout(tmp_path, monkeypatch):
    base, server, server_thread, _application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(base, wait_until="networkidle")
            page.locator("#open-novels").click()
            page.locator("#novel-empty-create").click()
            create_form = page.locator("#novel-create-form")
            create_form.locator('[name="title"]').fill("E2E 雾港纪事")
            create_form.locator('[name="logline"]').fill("档案员追查一封迟到的信。")
            create_form.locator('button[type="submit"]').click()
            expect(page.get_by_role("heading", name="E2E 雾港纪事")).to_be_visible()

            chapter_form = page.locator("#novel-chapter-create")
            chapter_form.locator('[name="chapter_number"]').fill("1")
            chapter_form.locator('[name="title"]').fill("潮汐之后")
            chapter_form.locator('[name="outline"]').fill("林雾在封闭仓库找到一封信。")
            chapter_form.locator('button[type="submit"]').click()
            chapter = page.locator(".novel-chapter-card").first
            expect(chapter).to_contain_text("潮汐之后")
            chapter.locator("[data-novel-content]").fill("雨停后，林雾在仓库门边发现了姐姐留下的录音带。")
            chapter.locator("[data-save-novel-chapter]").click()
            expect(page.locator("#notice-text")).to_have_text("章节已保存。")
            chapter = page.locator(".novel-chapter-card").first
            expect(chapter.locator("[data-novel-content]")).to_have_value("雨停后，林雾在仓库门边发现了姐姐留下的录音带。")
            expect(chapter.locator(".section-kicker")).to_contain_text("草稿 · 待确认")

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_local_video_render_order_saved_before_assembly(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            created = page.request.post(f"{base}/api/projects", data={
                "track": "marketing", "business": "雾港调查", "product": "E2E 本地合成顺序",
                "audience": "开发者", "platform": "竖屏品牌片", "style": "克制写实",
                "duration_seconds": 30,
            })
            assert created.status == 201, created.text()
            project = created.json()
            clip_url = application.state.assets.save(b"test local MP4 bytes", ".mp4")
            keyframe_url = application.state.assets.save(
                b'<svg xmlns="http://www.w3.org/2000/svg" width="90" height="160"><rect width="90" height="160" fill="#315b50"/></svg>',
                ".svg",
            )
            project["active_stage"] = "video"
            project["updated_at"] = datetime.now(timezone.utc).isoformat()
            project["workflow"]["scenes"].update({
                "status": "approved",
                "content": json.dumps({"shots": [{"shot_id": "S01", "voiceover": "接入多家模型。"}, {"shot_id": "S02", "voiceover": "查看接入方式。"}], "edit_plan": {"sequence": ["S02", "S01"]}}, ensure_ascii=False),
            })
            project["workflow"]["video"] = {
                "status": "partial",
                "render_order": ["S02", "S01"],
                "edit_plan": {"sequence": ["S02", "S01"], "pacing": "测试"},
                "shots": [
                    {"shot_id": shot_id, "purpose": f"{shot_id} 测试镜头", "visual_description": "港口雨夜", "duration_seconds": 5, "aspect_ratio": "9:16", "image_prompt": "港口", "video_prompt": "缓慢推进", "voiceover": "接入多家模型。" if shot_id == "S01" else "查看接入方式。", "asset_ids": [], "image": {"status": "ready", "asset_url": keyframe_url}, "video": {"status": "ready", "asset_url": clip_url}}
                    for shot_id in ("S01", "S02")
                ],
            }
            application.state.workflow.store.save(project)
            page.reload(wait_until="networkidle")
            page.locator(f'.project-link[data-project-id="{project["id"]}"]').click()
            page.locator("#view-toggle").click()
            expect(page.locator(".local-assembly-card")).to_be_visible()
            expect(page.locator("#auto-finalize-marketing")).to_be_visible()
            expect(page.locator("#auto-finalize-marketing")).to_be_disabled()
            expect(page.locator("#auto-finalize-marketing")).to_contain_text("一键生成旁白并合成")
            duration_note = page.evaluate("""() => {
                const node = document.createElement("div");
                node.id = "test-duration-note";
                node.innerHTML = finalDurationNote({
                    duration_seconds: 33,
                    duration_target_seconds: 30,
                    duration_delta_seconds: 3,
                    duration_delta_percent: 10,
                }, { duration_seconds: 30 });
                document.body.append(node);
                return node.textContent;
            }""")
            assert duration_note == "目标 30.00 秒 / 成片实长 33.00 秒；多 3.00 秒（+10.0%）。"
            expect(page.locator("#test-duration-note")).to_be_visible()
            contact_sheet = page.locator(".keyframe-contact-sheet")
            expect(contact_sheet.locator("summary")).to_contain_text("2 / 2 张当前可用")
            expect(contact_sheet.locator(".keyframe-contact-grid")).to_be_hidden()
            summary = contact_sheet.locator("summary")
            summary.focus()
            summary.press("Enter")
            expect(contact_sheet.locator(".keyframe-contact-grid")).to_be_visible()
            expect(contact_sheet.locator(".keyframe-contact-grid img")).to_have_count(2)
            expect(contact_sheet.locator(".keyframe-contact-grid img").first).to_have_attribute("alt", "S01 · S01 测试镜头")
            summary.press("Enter")
            expect(contact_sheet.locator(".keyframe-contact-grid")).to_be_hidden()
            order = page.locator(".render-order-list li")
            expect(order.nth(0)).to_contain_text("S02")
            expect(order.nth(1)).to_contain_text("S01")
            page.locator('[data-order-move="up"][data-order-shot="S01"]').click()
            expect(order.nth(0)).to_contain_text("S01")
            expect(page.locator("#save-render-order")).to_be_enabled()
            expect(page.locator("#assemble-final-video")).to_be_disabled()
            with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith(f"/api/projects/{project['id']}/render-order")) as order_response:
                page.locator("#save-render-order").click()
            assert order_response.value.status == 200, order_response.value.text()
            expect(page.locator("#save-render-order")).to_be_disabled()
            expect(page.locator("#assemble-final-video")).to_be_enabled()

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_video_job_controls_and_daily_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.video_jobs.VideoJobWorker.start", lambda self: None)
    video_provider = FakeAsyncVideoProvider()
    base, server, server_thread, application = start_isolated_app(
        tmp_path, monkeypatch, video_provider=video_provider, daily_limit=1
    )
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []
    workflow_title = "E2E 视频任务控制"

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            page.locator("#new-workflow").click()
            form = page.locator("#create-form")
            form.locator('input[name="business"]').fill("帮助小型咖啡馆提高复购")
            form.locator('input[name="product"]').fill(workflow_title)
            form.locator('textarea[name="audience"]').fill("本地咖啡馆经营者")
            form.locator('input[name="platform"]').fill("短视频平台")
            form.locator('input[name="duration_seconds"]').fill("30")
            form.locator('input[name="style"]').fill("真实、温暖")
            form.locator('input[name="marketing_gate_mode"]').evaluate(
                "(node) => { node.value = 'legacy'; }"
            )
            form.locator('button[type="submit"]').click()

            for next_stage in ("视觉设定", "分镜", "镜头任务", "视频片段"):
                page.locator("#generate-stage").click()
                expect(page.locator("#stage-content")).not_to_have_value("")
                page.locator("#approve-stage").click()
                expect(page.locator(".project-state")).to_contain_text(f"当前步骤：{next_stage}")

            expect(page.locator(".production-shot-card")).to_have_count(3)
            page.locator('[data-shot-action="video"][data-shot-id="S01"]').click()
            cancel_button = page.locator('[data-shot-action="cancel-video"][data-shot-id="S01"]')
            expect(cancel_button).to_be_visible()
            cancel_button.click()
            expect(page.locator("#confirm-message")).to_contain_text("只会取消尚未提交给供应商")
            page.locator("#confirm-accept").click()
            shot_one = page.locator(".production-shot-card").filter(has_text="S01")
            expect(shot_one.locator(".shot-status")).to_have_text("本地队列已取消")
            assert video_provider.submissions == []

            page.locator('[data-shot-action="video"][data-shot-id="S02"]').click()
            expect(page.locator('[data-shot-action="cancel-video"][data-shot-id="S02"]')).to_be_visible()
            project_id = page.locator(".project-entry").filter(has_text=workflow_title).locator(".project-link").get_attribute("data-project-id")
            project = application.state.workflow.store.get(project_id)
            shot_two = next(item for item in project["workflow"]["video"]["shots"] if item["shot_id"] == "S02")
            job = application.state.workflow.store.get_video_job(shot_two["video"]["job_id"])
            timed_out_at = datetime.now(timezone.utc).isoformat()
            application.state.workflow._update_video_job(
                job,
                {
                    "status": "timed_out",
                    "provider_task_id": "provider-e2e-timeout",
                    "task_id": "task-e2e-timeout",
                    "next_poll_at": None,
                    "timed_out_at": timed_out_at,
                    "error": "本地监控期限已到",
                    "error_category": "provider_timeout",
                },
                asset_updates={
                    "status": "timed_out",
                    "task_id": "task-e2e-timeout",
                    "completed_at": timed_out_at,
                    "provider_status": "超过本地监控期限",
                    "error": "本地监控期限已到",
                    "error_category": "provider_timeout",
                },
            )
            page.locator("#open-records").click()
            record_card = page.locator("[data-record-card]").filter(has_text=workflow_title)
            expect(record_card).to_be_visible()
            record_card.locator(".record-open-button").click()
            page.locator("#continue-production").click()
            resume_button = page.locator('[data-shot-action="resume-video"][data-shot-id="S02"]')
            expect(resume_button).to_be_visible()
            resume_button.click()
            expect(page.get_by_text("已恢复状态查询；不会重新提交生成任务。", exact=True)).to_be_visible()
            assert video_provider.submissions == []
            assert video_provider.polls == []

            page.locator('[data-shot-action="video"][data-shot-id="S03"]').click()
            expect(page.get_by_text("已达到本地每日媒体生成上限", exact=False)).to_be_visible()
            assert len(http_errors) == 1 and http_errors[0][0] == 429, http_errors
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"
    assert video_provider.submissions == []
    assert video_provider.polls == []


def test_browser_series_copy_quality_revisions_and_compatibility_diagnostics(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []
    series_title = "E2E 系列迁移"
    workflow_title = "E2E 草稿修订"

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1440, "height": 1000}, accept_downloads=True
            )
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            expect(page.locator("#compatibility-status")).to_be_hidden()
            expect(page.locator("#chat-input")).to_be_visible()
            page.evaluate("showCompatibilityStatus({api_contract_version: 1, features: [], video_job_worker_running: false})")
            expect(page.locator("#compatibility-status")).to_contain_text("接口版本不兼容")
            expect(page.locator("#compatibility-status")).to_contain_text("后台工作线程未运行")
            page.evaluate("showCompatibilityStatus({api_contract_version: 19, features: ['manual_storyboard_canvas', 'series', 'series_transfer', 'story_continuity_ledger', 'quality_checks', 'video_jobs', 'content_revisions', 'production_delivery', 'production_reviews', 'review_revision_plans', 'episode_outlines', 'longform_novels', 'shot_asset_links', 'local_video_assembly', 'local_subtitles', 'assembly_presets', 'local_visual_assets', 'story_quality_review', 'scheduled_backups', 'external_video_native_media', 'reviewed_shot_keyframes', 'brand_kits', 'image_submission_uncertainty', 'video_output_localization_uncertainty', 'image_output_localization_warnings', 'audio_transcription_uncertainty_protection', 'kern_python_sandbox'], video_job_worker_running: true, app_version: '0.2.0', server_started_at: '2025-01-01T00:00:00Z', server_instance_id: 'test-instance', python_version: '3.12.0'})")
            expect(page.locator("#compatibility-status")).to_be_hidden()

            created_series = page.request.post(
                f"{base}/api/series", data={"title": series_title, "logline": "一封信改变了港口小镇。"}
            )
            assert created_series.status == 201, created_series.text()
            series = created_series.json()
            asset_response = page.request.post(
                f"{base}/api/series/{series['id']}/assets",
                data={"kind": "character", "name": "林澄", "description": "正在寻找姐姐。"},
            )
            assert asset_response.status == 201, asset_response.text()
            media_url = application.state.assets.save(b"browser series media", ".png")
            episode = application.state.workflow.create_project({
                "track": "drama", "business": "寻找失踪的姐姐。", "product": "第一集",
                "audience": "悬疑短剧观众", "platform": "竖屏短剧", "style": "克制写实",
                "duration_seconds": 60, "series_id": series["id"], "episode_number": 1,
            })
            episode["workflow"]["script"]["reference_image"] = media_url
            application.state.workflow.store.save(episode)

            page.locator("#open-series").click()
            page.locator(".series-list-row").filter(has_text=series_title).locator("[data-open-series]").click()
            expect(page.locator(".series-detail-heading h1")).to_have_text(series_title)
            with page.expect_download() as download_info:
                page.locator("#export-series").click()
            bundle_path = download_info.value.path()
            assert bundle_path
            with zipfile.ZipFile(bundle_path) as archive:
                names = set(archive.namelist())
                assert "series.json" in names
                assert "episodes/0001/project.json" in names
                assert any(name.startswith("media/") for name in names)
            bundle_bytes = Path(bundle_path).read_bytes()

            page.locator("#back-to-series-list").click()
            page.locator("#series-import-file").set_input_files({
                "name": "series-copy.zip", "mimeType": "application/zip", "buffer": bundle_bytes,
            })
            expect(page.locator("#confirm-dialog")).to_be_visible()
            page.locator("#confirm-accept").click()
            expect(page.locator(".series-detail-heading h1")).to_contain_text("导入副本")
            imported_series = next(
                item for item in application.state.series.list_series()
                if item["title"].endswith("（导入副本）")
            )
            imported_detail = application.state.series.get_series(imported_series["id"])
            assert len(imported_detail["episodes"]) == 1
            assert len(imported_detail["assets"]) == 1
            imported_episode = imported_detail["episodes"][0]
            copied_media = imported_episode["workflow"]["script"]["reference_image"]
            assert copied_media != media_url
            assert (application.state.assets.directory / Path(copied_media).name).read_bytes() == b"browser series media"

            page.locator("#new-workflow").click()
            form = page.locator("#create-form")
            expect(form.locator("#marketing-evidence")).to_be_visible()
            expect(form.locator('[name="audio_mode"]')).to_have_value("voiceover_music")
            form.locator('[name="track"]').select_option("drama")
            expect(form.locator("#marketing-evidence")).to_be_hidden()
            form.locator('[name="track"]').select_option("marketing")
            expect(form.locator("#marketing-evidence")).to_be_visible()
            form.locator('[name="business"]').fill("帮助咖啡馆提高复购")
            form.locator('[name="product"]').fill(workflow_title)
            form.locator('[name="audience"]').fill("本地咖啡馆经营者")
            form.locator('[name="platform"]').fill("短视频平台")
            form.locator('[name="duration_seconds"]').fill("30")
            form.locator('[name="style"]').fill("真实、温暖")
            form.locator('[name="product_facts"]').fill("用户已核实：会员工具支持按活动配置积分规则；来源：产品说明页。")
            form.locator('[name="demo_material"]').fill("可演示后台配置积分规则并在用户端展示积分变化。")
            form.locator('[name="cta"]').fill("访问官网预约演示")
            form.locator('button[type="submit"]').click()
            page.locator("#generate-stage").click()
            marketing_project = next(
                project for project in application.state.workflow.list_projects()
                if project.get("brief", {}).get("product") == workflow_title
            )
            assert marketing_project["brief"]["product_facts"].startswith("用户已核实")
            assert marketing_project["brief"]["demo_material"].startswith("可演示")
            assert marketing_project["brief"]["cta"] == "访问官网预约演示"
            assert marketing_project["brief"]["audio_mode"] == "voiceover_music"
            original = "模拟阶段草稿：咖啡馆会员工具的创作内容。"
            expect(page.locator("#stage-content")).to_have_value(original)
            expect(page.locator(".brief-strip")).to_contain_text("访问官网预约演示")
            edited = "第二版：主角在雨夜抵达港口，发现一张旧照片；日期待确认，先不补写未核实的事实。"
            page.locator("#stage-content").fill(edited)
            page.locator("#save-content").click()
            expect(page.locator(".stage-revision-history summary")).to_contain_text("历史草稿（1）")
            page.locator("#run-quality-check").click()
            expect(page.locator("#quality-results")).to_contain_text("发现待补充占位内容")
            page.locator(".stage-revision-history summary").click()
            page.locator("[data-revision-restore]").first.click()
            expect(page.locator("#confirm-message")).to_contain_text("当前内容会先归档")
            page.locator("#confirm-accept").click()
            expect(page.locator("#stage-content")).to_have_value(original)
            workflow_id = page.locator(".project-entry").filter(has_text=workflow_title).locator(".project-link").get_attribute("data-project-id")
            restored_project = application.state.workflow.store.get(workflow_id)
            assert restored_project["workflow"]["script"]["content"] == original
            assert restored_project["workflow"]["script"]["revisions"][-1]["content"] == edited

            page.locator("#open-usage").click()
            expect(page.locator("#video-jobs-title")).to_be_visible()
            expect(page.locator("#video-jobs-summary")).to_contain_text("后台工作线程运行中")
            expect(page.locator("#top-title")).to_contain_text("用量与存储")
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_project_copy_export_import(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    project_title = "E2E 项目副本迁移"
    project = application.state.workflow.create_project({
        "mode": "workflow",
        "track": "marketing",
        "business": "帮助咖啡馆提高复购",
        "product": project_title,
        "audience": "本地咖啡馆经营者",
        "platform": "短视频平台",
        "duration_seconds": 30,
        "style": "真实、温暖",
    })
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            page.locator("#open-records").click()
            card = page.locator("[data-record-card]").filter(has_text=project_title)
            expect(card).to_be_visible()
            card.locator(".record-open-button").click()
            expect(page.locator("#record-detail-title")).to_have_text(project_title)

            expect(page.get_by_role("link", name="下载制作交付包")).to_be_visible()
            with page.expect_download() as delivery_info:
                page.get_by_role("link", name="下载制作交付包").click()
            delivery_download = delivery_info.value
            delivery_path = tmp_path / "production-delivery.zip"
            delivery_download.save_as(delivery_path)
            with zipfile.ZipFile(delivery_path) as delivery_archive:
                assert "README.md" in delivery_archive.namelist()
                assert "production-report.json" in delivery_archive.namelist()

            with page.expect_download() as download_info:
                page.get_by_role("link", name="导出项目副本").click()
            download = download_info.value
            archive_path = tmp_path / "project-copy.zip"
            download.save_as(archive_path)
            assert archive_path.is_file() and archive_path.stat().st_size > 0

            page.locator("#back-to-records").click()
            page.locator("#project-import-file").set_input_files({
                "name": "project-copy.zip",
                "mimeType": "application/zip",
                "buffer": archive_path.read_bytes(),
            })
            expect(page.locator("#confirm-title")).to_have_text("导入为新的项目副本？")
            page.locator("#confirm-accept").click()
            expect(page.locator("#record-detail-title")).to_have_text(f"{project_title}（导入副本）")
            expect(page.locator("#notice-text")).to_contain_text("已导入新的项目副本")
            imported_projects = [
                item for item in application.state.workflow.store.list()
                if item["title"].endswith("（导入副本）")
            ]
            assert len(imported_projects) == 1
            imported = application.state.workflow.get_project(imported_projects[0]["id"])
            assert imported["id"] != project["id"]
            assert imported["title"].endswith("（导入副本）")
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_review_submission_history_and_version_navigation(tmp_path, monkeypatch):
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    project_title = "E2E 审阅版本闭环"
    project = application.state.workflow.create_project({
        "mode": "workflow",
        "track": "marketing",
        "business": "让本地咖啡馆提升复购",
        "product": project_title,
        "audience": "附近上班族",
        "platform": "短视频平台",
        "duration_seconds": 30,
        "style": "明亮、真实",
    })
    project["workflow"]["script"].update({
        "status": "ready",
        "content": "# 第一版脚本\n\n开场：今天就来试试。",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    project["active_stage"] = "script"
    application.state.workflow.store.save(project)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            page.locator(f'.project-link[data-project-id="{project["id"]}"]').click()
            expect(page.locator("#chat-form")).to_be_visible()
            page.locator("#view-toggle").click()

            review_form = page.locator('[data-review-form][data-review-target-type="script"]')
            expect(review_form).to_be_visible()
            expect(review_form.get_by_role("combobox", name="审阅结论")).to_be_enabled()
            review_form.locator('[name="note"]').fill("开场利益点不够明确，请突出复购理由。")
            with page.expect_response(
                lambda response: response.request.method == "POST" and response.url.endswith("/reviews")
            ) as review_response:
                review_form.get_by_role("button", name="保存审阅记录").click()
            assert review_response.value.status == 201, review_response.value.text()
            expect(page.locator(".review-history-item")).to_contain_text("开场利益点不够明确")
            expect(page.locator("#notice-text")).to_contain_text("审阅记录已保存")
            revision_plan = page.locator("[data-review-revision-plan]")
            expect(revision_plan).to_be_visible()
            expect(revision_plan.get_by_label("修改要求")).to_have_value("开场利益点不够明确，请突出复购理由。")
            with page.expect_response(
                lambda response: response.request.method == "PUT" and response.url.endswith("/revision-plan")
            ) as plan_response:
                revision_plan.get_by_role("button", name="确认用于下次生成").click()
            assert plan_response.value.status == 200, plan_response.value.text()
            expect(revision_plan.locator('[role="status"]')).to_contain_text("不会自动调用模型")
            expect(page.locator("#notice-text")).to_contain_text("不会自动调用模型")

            updated = application.state.workflow.store.get(project["id"])
            updated["workflow"]["script"]["content"] = "# 第二版脚本\n\n开场：加入明确的会员复购权益。"
            updated["workflow"]["script"]["updated_at"] = datetime.now(timezone.utc).isoformat()
            application.state.workflow.store.save(updated)
            page.reload(wait_until="networkidle")
            page.locator(f'.project-link[data-project-id="{project["id"]}"]').click()
            expect(page.locator("#chat-form")).to_be_visible()
            page.locator("#view-toggle").click()
            expect(page.locator(".review-history-item .review-version-badge")).to_have_text("旧版本")
            stale_plan = page.locator("[data-review-revision-plan]")
            expect(stale_plan.locator(".review-revision-plan-heading")).to_contain_text("源版本已变化")
            expect(stale_plan.get_by_role("button", name="确认用于下次生成")).to_be_disabled()

            page.locator("#open-records").click()
            card = page.locator("[data-record-card]").filter(has_text=project_title)
            card.locator(".record-open-button").click()
            timeline = page.locator(".project-review-timeline")
            expect(timeline).to_contain_text("历史版本")
            jump_button = timeline.locator('[data-review-open-target="script"]')
            expect(jump_button).to_be_visible()
            jump_button.click()
            expect(page.locator("#stage-title")).to_have_text("脚本")

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_image_studio_requires_acknowledgement_before_uncertain_retry(tmp_path, monkeypatch):
    class FakeUncertainImageProvider:
        def __init__(self):
            self.calls = 0

        def generate_image(self, **_kwargs):
            self.calls += 1
            raise ImageSubmissionUncertainError("测试供应商任务状态未知")

    image_provider = FakeUncertainImageProvider()
    base, server, server_thread, _application = start_isolated_app(
        tmp_path, monkeypatch, image_provider=image_provider
    )
    page_errors: list[str] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(base, wait_until="networkidle")
            page.get_by_role("button", name="图片创作").click()
            page.get_by_role("textbox", name="要生成什么").fill("白色陶瓷咖啡杯放在干净的桌面上")
            page.get_by_role("button", name="生成图片").click()

            expect(page.locator("#studio-note")).to_contain_text("状态不确定")
            expect(page.get_by_role("button", name="已核对，不再重试")).to_be_visible()
            assert image_provider.calls == 1

            page.once("dialog", lambda dialog: dialog.dismiss())
            page.get_by_role("button", name="生成图片").click()
            expect(page.locator("#studio-note")).to_contain_text("状态不确定")
            assert image_provider.calls == 1, "取消确认不得再次触达图片供应商"

            page.once("dialog", lambda dialog: dialog.accept())
            page.get_by_role("button", name="已核对，不再重试").click()
            expect(page.locator("#studio-note")).to_contain_text("已记录核对结果")
            expect(page.get_by_role("button", name="已核对，不再重试")).to_be_hidden()
            assert image_provider.calls == 1

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_brand_kit_library_is_keyboard_accessible_and_mobile_safe(tmp_path, monkeypatch):
    base, server, server_thread, _application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []
    external_requests: list[str] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            external_requests.append(route.request.url)
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")
            page.get_by_role("button", name="品牌资料").click()
            expect(page.get_by_role("heading", name="品牌资料包", exact=True)).to_be_visible()
            page.get_by_role("button", name="新建品牌资料").click()

            name = page.get_by_role("textbox", name="品牌名称")
            expect(name).to_be_focused()
            name.fill("Demo Brand")
            page.get_by_role("textbox", name="官网地址").fill("https://example.com")
            page.get_by_role("textbox", name="产品事实、来源与核验状态").fill(
                "统一接入示例 API | https://example.com/docs | 已核验"
            )
            page.get_by_role("button", name="创建资料包").click()
            expect(page.locator("#notice-text")).to_contain_text("品牌资料包已创建")
            detail = page.locator(".brand-kit-detail")
            expect(detail).to_have_count(1)
            summary = detail.locator("summary")
            summary.focus()
            summary.press("Enter")
            expect(detail).to_have_attribute("open", "")
            expect(page.get_by_role("button", name="上传 Demo Brand 官方 Logo")).to_be_disabled()

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not external_requests, external_requests
            assert not page_errors, page_errors
            assert not http_errors, http_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_video_studio_modes_and_preflight(tmp_path, monkeypatch):
    """视频创作台统一入口：侧栏可见、模式矩阵渲染、预检提示、移动端不溢出。"""
    base, server, server_thread, _application = start_isolated_app(tmp_path, monkeypatch)
    page_errors: list[str] = []
    http_errors: list[tuple[int, str]] = []

    def guard_route(route):
        if route.request.url.startswith(base):
            route.continue_()
        else:
            route.abort()

    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", guard_route)
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "response",
                lambda response: http_errors.append((response.status, response.url))
                if response.status >= 400 else None,
            )
            page.goto(base, wait_until="networkidle")

            expect(page.get_by_role("button", name="视频创作")).to_be_visible()
            page.get_by_role("button", name="视频创作").click()
            expect(page.locator("#vs-title")).to_be_visible()
            # 模式矩阵应渲染 6 种模式，待接入的也要如实显示。
            expect(page.locator("[data-vs-mode]")).to_have_count(6)
            expect(page.locator('[data-vs-mode="text"]')).to_contain_text("文生视频")
            expect(page.locator('[data-vs-mode="first_last"]')).to_contain_text("待接入")

            # 输入框与参数条可见。
            expect(page.locator("#vs-prompt")).to_be_visible()
            expect(page.locator("#vs-ratio")).to_be_visible()
            expect(page.locator("#vs-seconds")).to_be_visible()
            expect(page.locator("#vs-provider")).to_be_visible()
            assert page.locator("#vs-provider option").count() > 1

            # 切到待接入模式时生成按钮禁用；切回文生视频应恢复。
            page.locator('[data-vs-mode="video_continue"]').click()
            expect(page.locator("#vs-generate")).to_be_disabled()
            page.locator('[data-vs-mode="text"]').click()
            expect(page.locator("#vs-generate")).to_be_enabled()

            # 空提示词预检应给出「不可生成」提示，不触达供应商。
            page.locator("#vs-prompt").fill("!!!")
            page.get_by_role("button", name="检查能否生成").click()
            expect(page.locator(".vs-preflight")).to_contain_text("暂不可生成")

            # 有效提示词预检应展示当前供应商与可切换备选。
            page.locator("#vs-prompt").fill("一只橘猫在窗台上伸懒腰，阳光洒进房间")
            page.get_by_role("button", name="检查能否生成").click()
            expect(page.locator(".vs-preflight")).to_contain_text("可以生成")
            expect(page.locator("[data-vs-alt-provider]").first).to_be_visible()

            page.set_viewport_size({"width": 390, "height": 844})
            dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            assert dimensions["document"] <= dimensions["viewport"] + 1, dimensions
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_sidebar_pagination_and_search(tmp_path, monkeypatch):
    """侧栏历史对话：默认 10 条 + 加载更多 + 服务端查询过滤。"""
    base, server, server_thread, _application = start_isolated_app(tmp_path, monkeypatch)
    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(10_000)

            # 造 25 个对话，超过侧栏首屏 10 条。
            for index in range(25):
                response = page.request.post(
                    f"{base}/api/chat/sessions",
                    data={"title": f"侧栏分页对话 {index:02d}"},
                )
                assert response.ok, response.text()

            page.goto(base, wait_until="networkidle")
            expect(page.locator("#chat-input")).to_be_visible()

            # 默认只显示 10 条，并出现「加载更多」。
            expect(page.locator(".project-link")).to_have_count(10)
            more = page.locator("#load-more-projects")
            expect(more).to_be_visible()
            expect(more).to_contain_text("还有 15 条")
            more.click()
            expect(page.locator(".project-link")).to_have_count(20)
            expect(page.locator("#load-more-projects")).to_contain_text("还有 5 条")
            page.locator("#load-more-projects").click()
            expect(page.locator(".project-link")).to_have_count(25)
            expect(page.locator("#load-more-projects")).to_have_count(0)

            # 查询：输入关键词后只保留匹配项，加载计数重置。
            page.locator("#project-filter").fill("侧栏分页对话 07")
            expect(page.locator(".project-link")).to_have_count(1)
            expect(page.locator(".project-link").first).to_contain_text("侧栏分页对话 07")

            # 无匹配时给出提示。
            page.locator("#project-filter").fill("不存在的关键词xyz")
            expect(page.locator(".empty-projects")).to_contain_text("没有匹配")
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"


def test_browser_brand_video_provider_selector(tmp_path, monkeypatch):
    """一键品牌片面板：供应商可手动切换，费用估算随供应商刷新且不自动提交付费任务。"""
    base, server, server_thread, application = start_isolated_app(tmp_path, monkeypatch)
    try:
        with sync_playwright() as playwright_api:
            browser = playwright_api.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(10_000)
            gate_requests: list[str] = []
            page.on("request", lambda req: gate_requests.append(req.url)
                    if "/brand-video/gate" in req.url else None)

            page.goto(base, wait_until="networkidle")
            created = page.request.post(f"{base}/api/projects", data={
                "track": "marketing", "business": "精品挂耳咖啡", "product": "山野挂耳咖啡",
                "audience": "上班族", "product_facts": "每包 10g 单品豆现磨",
                "cta": "了解冲煮方式", "duration_seconds": 18,
            })
            assert created.status == 201, created.text()
            project = created.json()
            project["active_stage"] = "video"
            project["workflow"]["scenes"] = {"status": "approved"}
            project["workflow"]["product_demo"] = {"source_url": "/media/demo.mp4", "steps": []}
            project["workflow"]["video"]["shots"] = [{
                "shot_id": "S01", "asset_kind": "generated_broll", "aspect_ratio": "9:16",
                "duration_seconds": 5, "voiceover": "办公室里，也想认真冲一杯咖啡。",
                "screen_text": "想认真冲咖啡", "video_prompt": "清晨桌面与白色陶瓷杯",
            }]
            application.state.workflow.store.save(project)
            page.reload(wait_until="networkidle")
            page.locator(f'.project-link[data-project-id="{project["id"]}"]').click()
            page.locator("#view-toggle").click()

            selector = page.locator("#brand-video-provider")
            expect(selector).to_be_visible()
            assert selector.locator("option").count() > 1
            expect(page.locator(".brand-video-panel")).to_contain_text("Agnes Agent Video 2.5 Flash")

            # 手动切到付费 1080P 供应商：只读门禁应带上 profile_id 并刷新参考费用。
            selector.select_option("agnes-agent-video-3")
            expect(page.locator(".brand-video-panel")).to_contain_text("¥0.58/秒")
            assert any("profile_id=agnes-agent-video-3" in url for url in gate_requests)
            assert not any("/brand-video/render" in url for url in gate_requests)

            # 切回默认供应商，费用预估恢复限免。
            selector.select_option("")
            expect(page.locator(".brand-video-panel")).to_contain_text("参考价 ¥0.00/秒")
            browser.close()
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)

    assert not server_thread.is_alive(), "Isolated E2E server did not stop cleanly"
