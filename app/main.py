from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from app.config import Settings
from app.models import (
    AssemblySettingsUpdate,
    BrandKitCreate,
    BrandKitUpdate,
    ProjectBrandKitUpdate,
    ChatRequest,
    ChatSessionCreate,
    ContentUpdate,
    ContinuityUpdate,
    EpisodeOutlineUpdate,
    GenerateRequest,
    ModelCatalogUpdate,
    ModelUpdate,
    MarketingFinalizeRequest,
    NarrationGenerateRequest,
    TalkingHeadRenderRequest,
    NarrationPreviewRequest,
    NovelChapterCreate,
    NovelChapterGenerateRequest,
    NovelChapterUpdate,
    NovelCreate,
    NovelUpdate,
    ProjectCreate,
    ProjectTitleUpdate,
    RenderOrderUpdate,
    ReviewCreate,
    ReviewRevisionPlanUpdate,
    MarketingConceptRegister,
    SeriesAssetCreate,
    SeriesAssetUpdate,
    SeriesContinuityCreate,
    SeriesContinuityUpdate,
    SeriesCreate,
    SeriesUpdate,
    ShotAssetsUpdate,
    ShotImageApproval,
    StorageCleanupRequest,
    MediaCleanupRequest,
    StoryboardCanvasUpdate,
    ProductDemoUpdate,
    ProductDemoRenderRequest,
    StudioShotImageImport,
)
from app.providers.media import (
    AssetStore,
    AudioSubmissionUncertainError,
    ImageProvider,
    MediaProviderError,
    VideoProvider,
    create_audio_provider,
)
from app.providers.catalog import LOCAL_VIDEO_ADAPTERS, MODALITIES, SUPPORTED_ADAPTERS, ModelCatalog, ModelProfile
from app.providers.credentials import ModelCredentialStore
from app.services.attachments import (
    MAX_TOTAL_ATTACHMENT_BYTES,
    ChatAttachmentError,
    ChatAttachmentService,
)
from app.services.backup import (
    TIMESTAMPED_BACKUP_NAME,
    BackupError,
    create_backup_archive,
    restore_backup_archive,
    verify_backup_archive,
)
from app.services.backup_scheduler import BackupScheduler
from app.services.brand_kits import BrandKitError, BrandKitService
from app.services.chat import ChatConflictError, ChatService
from app.services.workflow import WorkflowError, WorkflowService
from app.services.video_jobs import VideoJobWorker
from app.services.media_gc import MediaGarbageCollector
from app.services.diagnostics import DiagnosticsService
from app.services.usage import UsageLimitExceeded, UsageService, usage_error_fields
from app.services.series import SeriesError, SeriesService
from app.services.project_transfer import ProjectTransferError, ProjectTransferService
from app.services.bgm import BgmError, BgmService
from app.services.image_studio import ImageStudioError, ImageStudioService
from app.services.video_studio import VideoStudioError, VideoStudioService
from app.services.quality import QualityService
from app.services.delivery import DeliveryPackageError, DeliveryService
from app.services.batch_export import BatchExportError, BatchExportService
from app.services.contact_sheet import ContactSheetError, ContactSheetService
from app.services.model_probe import probe_profile
from app.services.video_provider_probe import probe_video_provider
from app.services.marketing import MarketingReadinessService
from app.services.marketing_audit import MarketingAuditError, MarketingVideoAudit
from app.services.brand_video import BrandVideoError, BrandVideoService
from app.services.series_transfer import SeriesTransferService
from app.services.novels import NovelError, NovelService
from app.services.video_assembly import VideoAssemblyError, VideoAssemblyService
from app.services.talking_head import (
    LipSyncConfig,
    LocalLipSyncRenderer,
    TalkingHeadError,
    TalkingHeadService,
)
from app.providers.voice_clone import (
    VoiceCloneError,
    VoiceProfileStore,
    create_voice_clone_provider,
)
from app.services.reviews import ReviewError, ReviewService
from app.services.storyboard_canvas import StoryboardCanvasError, StoryboardCanvasService
from app.services.product_demo import ProductDemoError, ProductDemoService
from app.services.product_demo_renderer import ProductDemoRenderError, ProductDemoRenderer
from app.services.product_demo_audit import ProductDemoAudit, ProductDemoAuditError
from app.services.sandbox import KernSandboxRunner, SandboxError, public_status
from app.services.narration import (
    DEFAULT_MARKETING_RATE,
    DEFAULT_MARKETING_VOICE,
    DEFAULT_RATE,
    DEFAULT_VOICE,
    MARKETING_AUDIO_PROFILE,
    MAX_RATE,
    MIN_RATE,
    VOICE_PRESETS,
    NarrationError,
    NarrationService,
    installed_chinese_voices,
    speakable_text,
)
from app.skills.loader import SkillLoader
from app.store import ProjectStore

ROOT = Path(__file__).resolve().parent.parent
API_CONTRACT_VERSION = 19
_SECRET_PARAM_NAMES = {"api_key", "apikey", "authorization", "access_token", "refresh_token", "secret"}
# API contract: fields returned by GET /api/projects?view=summary. Kept at module
# level so the store can project them directly from SQLite and tests can assert
# the exact shape.
SUMMARY_PROJECT_FIELDS = (
    "id", "title", "mode", "track", "active_stage", "created_at", "updated_at",
)


def _contains_secret_param(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            str(key).lower().replace("-", "_") in _SECRET_PARAM_NAMES
            or _contains_secret_param(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_secret_param(item) for item in value)
    return False


VIDEO_JOB_STATUS_LABELS = {
    "queued": "排队中",
    "submitting": "提交中",
    "polling": "生成中",
    "completed": "已完成",
    "succeeded": "已完成",
    "timed_out": "已超时",
    "stalled": "疑似停滞",
    "interrupted": "已中断",
    "failed": "失败",
    "cancelled": "已取消",
}


def _elapsed_seconds(created_at: Any, updated_at: Any) -> int | None:
    try:
        started = datetime.fromisoformat(str(created_at))
    except (TypeError, ValueError):
        return None
    try:
        ended = datetime.fromisoformat(str(updated_at)) if updated_at else datetime.now(timezone.utc)
    except (TypeError, ValueError):
        ended = datetime.now(timezone.utc)
    try:
        return max(0, round((ended - started).total_seconds()))
    except TypeError:
        return None


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_same_origin_request(request: Request) -> bool:
    host = request.headers.get("host", "").lower()
    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlparse(origin)
        return parsed_origin.scheme == request.url.scheme and parsed_origin.netloc.lower() == host
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site.lower() == "same-origin"
    referer = request.headers.get("referer")
    if referer:
        parsed_referer = urlparse(referer)
        return parsed_referer.scheme == request.url.scheme and parsed_referer.netloc.lower() == host
    return False


def _build_model_catalog(
    payload: ModelCatalogUpdate, existing: ModelCatalog | None = None
) -> ModelCatalog:
    profiles: list[ModelProfile] = []
    for item in payload.models:
        data = item.model_dump(exclude={"api_key"})
        data = {key: value.strip() if isinstance(value, str) else value for key, value in data.items()}
        if not data["name"] or not data["model_id"]:
            raise ValueError("模型名称和上游 model_id 不能为空。")
        if data["adapter"] not in SUPPORTED_ADAPTERS[data["modality"]]:
            choices = ", ".join(sorted(SUPPORTED_ADAPTERS[data["modality"]]))
            raise ValueError(f"{data['modality']} 暂不支持适配器 {data['adapter']}；可用：{choices}")
        if not data["api_key_env"] and existing and data["id"] in existing.profiles:
            data["api_key_env"] = existing.profiles[data["id"]].api_key_env
        if not data["api_key_env"]:
            safe_id = re.sub(r"[^A-Z0-9]+", "_", data["id"].upper()).strip("_")
            data["api_key_env"] = f"MODEL_{safe_id}_API_KEY"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", data["api_key_env"]):
            raise ValueError("模型凭据标识无效。")
        if data["adapter"] == "anthropic":
            if data["base_url"]:
                raise ValueError("Anthropic SDK 使用官方端点；此适配器不支持自定义 base URL。")
        else:
            parsed = urlparse(data["base_url"])
            if data["adapter"] in LOCAL_VIDEO_ADAPTERS:
                host = parsed.hostname or ""
                if parsed.scheme != "http" or not _is_loopback(host) or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
                    raise ValueError("本地 ComfyUI 仅允许无凭据、无代理路径的 loopback HTTP 地址。")
            if parsed.scheme not in {"https", "http"} or not parsed.hostname:
                raise ValueError("base URL 必须是有效的 HTTPS 地址；仅 localhost 可使用 HTTP。")
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("base URL 不能包含账号、密码、查询参数或片段。")
            if parsed.scheme == "http" and not _is_loopback(parsed.hostname):
                raise ValueError("非本机服务请使用 HTTPS；HTTP 仅允许 localhost。")
        try:
            encoded_params = json.dumps(data["params"], ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("模型参数必须是有效的 JSON 对象。") from error
        if len(encoded_params) > 16000:
            raise ValueError("模型参数不能超过 16 KB。")
        if _contains_secret_param(data["params"]):
            raise ValueError("模型参数中不能保存 API Key、Token 或 Authorization。")
        profiles.append(ModelProfile.from_dict(data))

    defaults = {modality: payload.defaults.get(modality, "") for modality in MODALITIES}
    if not defaults["text"]:
        raise ValueError("请为文本模型设置一个默认模型。")
    return ModelCatalog(profiles, defaults)


def _write_model_catalog(path: Path, catalog: ModelCatalog) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(catalog.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(serialized)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _audio_suffix(filename: str | None) -> str:
    """从上传文件名推断音频后缀；不允许带路径，未知一律按 .wav。"""
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix in {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac"}:
        return suffix
    return ".wav"


def _voice_clone_params(settings: Settings) -> dict[str, Any]:
    """从环境变量读取声音克隆配置；未配置就返回空 dict，交由 provider 退本地兜底。"""
    provider = (os.getenv("VOICE_CLONE_PROVIDER") or "").strip().lower()
    base_url = (os.getenv("VOICE_CLONE_BASE_URL") or "").strip()
    api_key = (os.getenv("VOICE_CLONE_API_KEY") or "").strip()
    if not (provider or (base_url and api_key)):
        return {}
    return {
        "provider": provider or "volcengine",
        "base_url": base_url,
        "api_key": api_key,
        "clone_path": os.getenv("VOICE_CLONE_CLONE_PATH") or "/voice/clone",
        "tts_path": os.getenv("VOICE_CLONE_TTS_PATH") or "/tts",
        "voice": os.getenv("VOICE_CLONE_LOCAL_VOICE") or "Meijia",
    }


def _omnihuman_provider(settings: Settings) -> Any | None:
    """若默认视频模型是 OmniHuman 类适配器且已配置凭据，构建出镜 provider；否则 None。"""
    profile_id = settings.model_catalog.defaults.get("video")
    if not profile_id:
        return None
    profile = settings.model_catalog.profiles.get(profile_id)
    if profile is None or profile.adapter != "omnihuman_video":
        return None
    api_key = settings.api_key_for(profile)
    if not api_key:
        return None
    try:
        from app.providers.media import create_video_provider

        return create_video_provider(profile, api_key)
    except Exception:
        return None


def _performance_video_provider(settings: Settings, assets: AssetStore) -> Any | None:
    """口播半身底片使用默认视频模型；OmniHuman 仍由独立 provider 负责。"""
    profile_id = settings.model_catalog.defaults.get("video")
    if not profile_id:
        return None
    profile = settings.model_catalog.profiles.get(profile_id)
    if profile is None or profile.adapter == "omnihuman_video":
        return None
    api_key = settings.api_key_for(profile)
    if not api_key:
        return None
    try:
        from app.providers.media import create_video_provider

        return create_video_provider(profile, api_key, assets)
    except Exception:
        return None


def _explicit_video_provider(settings: Settings, assets: AssetStore, profile_id: str) -> Any:
    """按显式 profile_id 解析视频供应商，用于品牌片等需要指定通道的任务。"""
    from app.providers.media import create_video_provider

    profile = settings.model_catalog.resolve(profile_id, "video")
    if profile is None or not settings.profile_is_configured(profile):
        raise BrandVideoError(f"视频模型 {profile_id} 不存在或未配置密钥。", 503)
    return create_video_provider(profile, settings.api_key_for(profile), assets)


def create_app(
    *,
    database_path: Path | None = None,
    settings: Settings | None = None,
    video_provider: VideoProvider | None = None,
    image_provider: ImageProvider | None = None,
) -> FastAPI:
    current_settings = settings or Settings.from_env()
    if database_path is not None:
        current_settings = replace(current_settings, database_path=database_path)
    credential_store = ModelCredentialStore(current_settings.database_path.parent / "model-credentials.json")
    stored_credentials = credential_store.load()
    model_credentials: dict[str, str] = {}
    for profile in current_settings.model_catalog.profiles.values():
        if profile.id in stored_credentials:
            model_credentials[profile.id] = stored_credentials[profile.id]
        elif profile.api_key_env in stored_credentials:
            # Migrate credentials from the earlier environment-name keyed format.
            model_credentials[profile.id] = stored_credentials[profile.api_key_env]
    current_settings = replace(current_settings, model_credentials=model_credentials)
    store = ProjectStore(current_settings.database_path)
    skill_loader = SkillLoader(ROOT / "skills")
    media_path = current_settings.database_path.parent / "media"
    assets = AssetStore(media_path)
    usage = UsageService(store, current_settings.media_generation_daily_limit)
    workflow = WorkflowService(store, current_settings, skill_loader, video_provider, image_provider, assets, usage)
    video_job_worker = VideoJobWorker(
        workflow, store, lease_seconds=current_settings.video_job_lease_seconds
    )
    workflow.video_job_worker = video_job_worker
    chat_attachments = ChatAttachmentService(store, assets)
    sandbox_runner = KernSandboxRunner(
        timeout_seconds=current_settings.sandbox_timeout_seconds,
        memory_mb=current_settings.sandbox_memory_mb,
        workspace_root=current_settings.database_path.parent / "sandbox-work",
    )
    chat = ChatService(
        store,
        current_settings,
        assets,
        chat_attachments,
        usage,
        sandbox_runner=sandbox_runner,
    )
    series = SeriesService(store)
    brand_kits = BrandKitService(store)
    project_transfer = ProjectTransferService(store, assets)
    delivery = DeliveryService(store, assets)
    batch_export = BatchExportService(store, delivery)
    contact_sheet = ContactSheetService(store, assets)
    quality = QualityService(store)
    series_transfer = SeriesTransferService(store, project_transfer)
    novels = NovelService(store, current_settings, usage)
    bgm = BgmService(Path(current_settings.database_path).parent / "bgm")
    sfx = BgmService(Path(current_settings.database_path).parent / "sfx")
    video_assembly = VideoAssemblyService(
        store, assets, bgm_lookup=bgm.path_for, sfx_lookup=sfx.path_for, sfx_catalog=sfx.list_tracks
    )
    narration = NarrationService(store, assets)
    # 口播智能体：克隆音色 + 数字人出镜 + 本地兜底渲染
    voice_profiles = VoiceProfileStore(Path(current_settings.database_path).parent / "voice-profiles")
    voice_clone_provider = create_voice_clone_provider(_voice_clone_params(current_settings))
    talking_head = TalkingHeadService(
        store,
        assets,
        voice_clone_provider,
        video_provider=_omnihuman_provider(current_settings),
        performance_provider=video_provider or _performance_video_provider(current_settings, assets),
        lipsync=LocalLipSyncRenderer(LipSyncConfig.from_env()),
        default_mode="native",
    )
    # 一键品牌片：默认复用视频台默认模型（Agnes 限免通道），可按 profile_id 切换供应商
    brand_video = BrandVideoService(
        store,
        assets,
        video_provider or _performance_video_provider(current_settings, assets),
        provider_resolver=lambda profile_id: _explicit_video_provider(
            current_settings, assets, str(profile_id)
        ),
    )
    reviews = ReviewService(store)
    storyboard_canvas = StoryboardCanvasService(store)
    product_demo = ProductDemoService(store, media_path)
    product_demo_renderer = ProductDemoRenderer(assets)
    product_demo_audit = ProductDemoAudit(media_path)
    marketing_audit = MarketingVideoAudit(media_path)
    image_studio = ImageStudioService(
        settings=current_settings, assets=assets, provider=image_provider, usage=usage
    )
    # 视频创作台：统一多模式入口，复用默认视频模型；provider 在提交时按配置解析。
    video_studio = VideoStudioService(
        settings=current_settings, assets=assets, usage=usage, provider=video_provider
    )
    backup_directory = current_settings.backup_dir or (
        current_settings.database_path.parent / "backups"
    )
    backup_scheduler = BackupScheduler(
        current_settings.database_path,
        media_path,
        backup_directory,
        interval_hours=current_settings.backup_interval_hours,
        retention=current_settings.backup_retention,
    )
    media_gc = MediaGarbageCollector(store, media_path)
    diagnostics = DiagnosticsService(
        settings=current_settings,
        store=store,
        worker=video_job_worker,
        backup_scheduler=backup_scheduler,
        media_gc=media_gc,
        usage=usage,
    )

    server_started_at: str | None = datetime.now(timezone.utc).isoformat()
    server_instance_id = uuid4().hex[:12]
    audio_transcription_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        nonlocal server_started_at
        server_started_at = datetime.now(timezone.utc).isoformat()
        video_job_worker.start()
        video_studio.start_worker()
        backup_scheduler.start()
        try:
            yield
        finally:
            backup_scheduler.stop()
            video_job_worker.stop()
            video_studio.stop_worker()

    application = FastAPI(
        title="片场 · AI 视频创作台",
        version="0.2.0",
        description="支持多供应商多模态模型与对话式创作的内容平台。",
        lifespan=lifespan,
    )
    application.state.workflow = workflow
    application.state.chat = chat
    application.state.sandbox_runner = sandbox_runner
    application.state.chat_attachments = chat_attachments
    application.state.usage = usage
    application.state.series = series
    application.state.brand_kits = brand_kits
    application.state.assets = assets
    application.state.project_transfer = project_transfer
    application.state.delivery = delivery
    application.state.quality = quality
    application.state.image_studio = image_studio
    application.state.video_studio = video_studio
    application.state.series_transfer = series_transfer
    application.state.novels = novels
    application.state.video_assembly = video_assembly
    application.state.narration = narration
    application.state.talking_head = talking_head
    application.state.brand_video = brand_video
    application.state.voice_profiles = voice_profiles
    application.state.voice_clone_provider = voice_clone_provider
    application.state.bgm = bgm
    application.state.reviews = reviews
    application.state.storyboard_canvas = storyboard_canvas
    application.state.product_demo = product_demo
    application.state.product_demo_renderer = product_demo_renderer
    application.state.product_demo_audit = product_demo_audit
    application.state.marketing_audit = marketing_audit
    application.state.model_credentials = credential_store
    application.state.video_job_worker = video_job_worker
    application.state.backup_scheduler = backup_scheduler
    application.state.media_gc = media_gc
    application.state.diagnostics = diagnostics
    catalog_update_lock = threading.Lock()

    @application.exception_handler(RequestValidationError)
    async def safe_model_config_validation_error(request: Request, error: RequestValidationError):
        if request.url.path == "/api/config/models":
            details = [
                {key: item[key] for key in ("loc", "msg", "type") if key in item}
                for item in error.errors()
            ]
            return JSONResponse(status_code=422, content={"detail": details})
        return await request_validation_exception_handler(request, error)

    @application.middleware("http")
    async def reject_cross_origin_writes(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            fetch_site = request.headers.get("sec-fetch-site", "").lower()
            if (origin and not _is_same_origin_request(request)) or fetch_site == "cross-site":
                return JSONResponse(status_code=403, content={"detail": "跨来源写入请求已拒绝。"})
        return await call_next(request)

    @application.middleware("http")
    async def protect_local_media(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/media/"):
            response.headers["X-Content-Type-Options"] = "nosniff"
            if Path(request.url.path).suffix.lower() in {
                ".html", ".htm", ".xhtml", ".svg", ".xml", ".json", ".yaml", ".yml",
                ".txt", ".md", ".csv", ".log", ".pdf", ".docx", ".js", ".mjs", ".css",
            }:
                response.headers["Content-Disposition"] = "attachment"
                response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response

    @application.middleware("http")
    async def revalidate_static_assets(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        elif path.startswith("/media/"):
            # 媒体文件名是随机 uuid，内容不可变：允许浏览器长期缓存，省掉重复校验
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    application.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
    application.mount("/media", StaticFiles(directory=media_path, check_dir=False), name="media")

    def decorate_project(project: dict[str, Any], *, include_review_records: bool = True) -> dict[str, Any]:
        project = video_assembly.decorate(project)
        readiness = MarketingReadinessService.readiness(project)
        if readiness:
            project["marketing_readiness"] = readiness
        preflight = workflow.generation_preflight(project)
        if preflight:
            project.setdefault("workflow", {}).setdefault("video", {})["generation_preflight"] = preflight
        project = reviews.decorate(project, include_records=include_review_records)
        if readiness:
            project["marketing_audit"] = MarketingReadinessService.audit(
                project,
                project.get("review_count", 0),
            )
        return project

    def run(action, *args: Any, **kwargs: Any):
        try:
            return action(*args, **kwargs)
        except (
            WorkflowError,
            SeriesError,
            NovelError,
            VideoAssemblyError,
            NarrationError,
            ImageStudioError,
            VideoStudioError,
            BgmError,
            ContactSheetError,
            BatchExportError,
            BrandKitError,
            BackupError,
            ProductDemoError,
            ProductDemoRenderError,
            ProductDemoAuditError,
            MarketingAuditError,
        ) as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.get("/", include_in_schema=False)
    def home() -> FileResponse:
        return FileResponse(
            ROOT / "app" / "static" / "index.html",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @application.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "app_version": application.version,
            "api_contract_version": API_CONTRACT_VERSION,
            "server_started_at": server_started_at,
            "server_instance_id": server_instance_id,
        }

    @application.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        return {
            "status": "ok",
            "app_version": application.version,
            "api_contract_version": API_CONTRACT_VERSION,
            "server_started_at": server_started_at,
            "server_instance_id": server_instance_id,
            "python_version": sys.version.split()[0],
            "features": ["series", "series_transfer", "brand_kits", "story_continuity_ledger", "episode_outlines", "longform_novels", "shot_asset_links", "local_video_assembly", "local_subtitles", "assembly_presets", "local_visual_assets", "quality_checks", "story_quality_review", "scheduled_backups", "media_gc", "diagnostics", "schema_versioning", "video_jobs", "content_revisions", "production_delivery", "production_reviews", "review_revision_plans", "manual_storyboard_canvas", "external_video_native_media", "reviewed_shot_keyframes", "task_center", "contact_sheet", "batch_export", "model_connection_test", "reference_palette", "image_submission_uncertainty", "workflow_media_submission_uncertainty", "video_output_localization_uncertainty", "image_output_localization_warnings", "audio_transcription_uncertainty_protection", "kern_python_sandbox", "video_studio"],
            "video_job_worker_running": video_job_worker.is_running,
        }

    @application.get("/api/system/diagnostics")
    def system_diagnostics(request: Request, force: bool = False) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="系统诊断仅允许从本机工作台查看。")
        return diagnostics.snapshot(force=force)

    @application.get("/api/config")
    def get_config() -> dict:
        return {
            **workflow.config_view(),
            "sandbox": public_status(
                current_settings.sandbox_enabled,
                sandbox_runner,
            ),
        }

    @application.post("/api/config/models/{profile_id}/test")
    def test_model_connection(profile_id: str, request: Request) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="连接自检仅允许从本机工作台发起。")
        profile = current_settings.model_catalog.profiles.get(profile_id)
        if profile is None:
            raise HTTPException(status_code=404, detail="找不到这个模型档位。")
        credentials = current_settings.model_credentials or {}
        api_key = credentials.get(profile_id) or current_settings.api_keys.get(profile.api_key_env)
        return probe_profile(profile, api_key)

    @application.get("/api/video-provider/status")
    def video_provider_status(request: Request) -> dict[str, Any]:
        """视频供应商只读健康诊断：不提交任务、不产生费用。"""
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="供应商诊断仅允许从本机工作台查看。")
        profile = next(
            (
                item for item in current_settings.model_catalog.profiles.values()
                if item.adapter == "aixinghuo_grok_video"
            ),
            None,
        )
        if profile is None:
            return {
                "available": False,
                "message": "未配置 AI 星火 Grok 视频模型，跳过该诊断。",
                "generation_started": False,
                "cost": "none",
            }
        credentials = current_settings.model_credentials or {}
        api_key = credentials.get(profile.id) or current_settings.api_keys.get(profile.api_key_env)
        recent_task_id = None
        try:
            jobs = store.list_video_jobs()
            for job in reversed(jobs):
                task_id = job.get("provider_task_id") or job.get("task_id")
                if task_id:
                    recent_task_id = str(task_id)
                    break
        except Exception:  # noqa: BLE001 - 诊断不应因历史任务读取失败而 500
            recent_task_id = None
        report = probe_video_provider(
            base_url=profile.base_url, api_key=api_key, recent_task_id=recent_task_id
        )
        return {"available": True, **report}

    @application.get("/api/backup/export")
    def export_backup(request: Request) -> FileResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="备份导出仅允许从本机工作台发起。")
        temp_directory = Path(tempfile.mkdtemp(prefix="agent-platform-export-"))
        filename = f"agent-platform-backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.zip"
        output_path = temp_directory / filename
        try:
            create_backup_archive(current_settings.database_path, media_path, output_path)
        except BackupError as error:
            shutil.rmtree(temp_directory, ignore_errors=True)
            raise HTTPException(status_code=500, detail=f"创建备份失败：{error}") from error
        return FileResponse(
            output_path,
            media_type="application/zip",
            filename=filename,
            headers={"Cache-Control": "no-store, max-age=0"},
            background=BackgroundTask(shutil.rmtree, temp_directory, ignore_errors=True),
        )

    @application.get("/api/backup/status")
    def backup_status(request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="备份状态仅允许从本机工作台查看。")
        return backup_scheduler.status()

    @application.post("/api/backup/run")
    def run_backup(request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="手动备份仅允许从本机工作台发起。")
        try:
            return backup_scheduler.run_once()
        except BackupError as error:
            raise HTTPException(status_code=500, detail=f"创建备份失败：{error}") from error

    def _backup_archive_path(name: str) -> Path:
        clean = str(name or "").strip()
        if not TIMESTAMPED_BACKUP_NAME.fullmatch(clean):
            raise HTTPException(
                status_code=422,
                detail="备份名不合法：只接受定时备份目录里的 agent-platform-backup-<时间戳>.zip。",
            )
        path = backup_directory / clean
        if path.is_symlink() or not path.is_file():
            raise HTTPException(status_code=404, detail="找不到这份备份，可能已被保留策略清理。")
        return path

    @application.get("/api/backup/inspect")
    def inspect_backup(name: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="备份检查仅允许从本机工作台发起。")
        path = _backup_archive_path(name)
        try:
            summary = verify_backup_archive(path)
        except BackupError as error:
            raise HTTPException(status_code=422, detail=f"备份校验失败：{error}") from error
        return {"name": path.name, "size_bytes": path.stat().st_size, **summary}

    @application.post("/api/backup/restore")
    def restore_backup(payload: dict, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="恢复备份仅允许从本机工作台发起。")
        name = str(payload.get("name") or "").strip()
        path = _backup_archive_path(name)
        if str(payload.get("confirm") or "").strip() != path.name:
            raise HTTPException(
                status_code=422,
                detail="恢复前需要把备份名原样填入确认框，避免手误覆盖数据。",
            )
        restores_root = backup_directory.parent / "restores"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = restores_root / f"{path.stem.removeprefix('agent-platform-backup-')}-restored-{stamp}"
        if target.exists():
            raise HTTPException(status_code=409, detail="恢复目标目录已存在，不会覆盖。")
        try:
            result = restore_backup_archive(path, target)
        except BackupError as error:
            raise HTTPException(status_code=422, detail=f"恢复失败：{error}") from error
        return {
            "name": path.name,
            **result,
            "note": "已恢复到新目录，运行中的数据库与媒体目录未被改动。核对内容后，停止服务并把 DATABASE_PATH / 媒体目录指向该目录即可切换。",
        }

    @application.get("/api/usage")
    def get_usage() -> dict:
        return usage.summary()

    @application.get("/api/video-jobs")
    def list_video_jobs(scope: str = "active") -> dict[str, Any]:
        if scope not in {"active", "all"}:
            raise HTTPException(status_code=400, detail="scope 只能是 active 或 all。")
        statuses = (
            None
            if scope == "all"
            else {"queued", "submitting", "polling", "timed_out", "stalled", "interrupted", "failed"}
        )
        projects = {item["id"]: item for item in store.list()}
        jobs = []
        for job in store.list_video_jobs(statuses):
            project = projects.get(job.get("project_id"), {})
            jobs.append({
                "id": job.get("id"),
                "project_id": job.get("project_id"),
                "project_title": project.get("title", "已删除项目"),
                "project_mode": project.get("mode", "workflow"),
                "shot_id": job.get("shot_id"),
                "status": job.get("status"),
                "created_at": job.get("created_at"),
                "updated_at": job.get("updated_at"),
                "next_poll_at": job.get("next_poll_at"),
                "provider_status": job.get("provider_status"),
                "poll_count": job.get("poll_count") or 0,
                "last_polled_at": job.get("last_polled_at"),
                "error": job.get("error"),
                "provider_task_id": job.get("provider_task_id"),
                "elapsed_seconds": _elapsed_seconds(job.get("created_at"), job.get("updated_at")),
                "cancelable": job.get("status") == "queued",
                "status_label": VIDEO_JOB_STATUS_LABELS.get(
                    str(job.get("status")), str(job.get("status"))
                ),
            })
        trimmed = jobs[-100:]
        counts: dict[str, int] = {}
        for item in trimmed:
            status = str(item.get("status"))
            counts[status] = counts.get(status, 0) + 1
        return {
            "worker_running": video_job_worker.is_running,
            "scope": scope,
            "jobs": trimmed,
            "counts": counts,
            "active_count": sum(counts.get(key, 0) for key in ("queued", "submitting", "polling")),
        }

    @application.get("/api/storage/cleanup/preview")
    def preview_storage_cleanup() -> dict:
        return chat_attachments.preview_storage_cleanup()

    @application.post("/api/storage/cleanup")
    def confirm_storage_cleanup(payload: StorageCleanupRequest) -> dict:
        if not payload.confirm:
            raise HTTPException(status_code=409, detail="请先预览候选项并明确确认本地存储清理。")
        try:
            return chat_attachments.confirm_storage_cleanup(
                attachment_ids=payload.attachment_ids,
                storage_keys=payload.storage_keys,
            )
        except ChatAttachmentError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.get("/api/media/gc/preview")
    def preview_media_gc(request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="媒体清理仅允许从本机工作台查看。")
        return media_gc.preview()

    @application.post("/api/media/gc")
    def confirm_media_gc(payload: MediaCleanupRequest, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="媒体清理仅允许从本机工作台发起。")
        if not payload.names:
            raise HTTPException(status_code=409, detail="请先预览可清理文件并选择至少一个。")
        return media_gc.delete(payload.names)

    @application.get("/api/config/models/{profile_id}/credential")
    def get_model_credential(profile_id: str, request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="API Key 仅允许在本机查看。")
        try:
            profile = workflow.settings.model_catalog.resolve(profile_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail="找不到此模型配置。") from error
        return JSONResponse(
            {"api_key": workflow.settings.api_key_for(profile)},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.put("/api/config/models")
    def update_model_catalog(payload: ModelCatalogUpdate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="模型配置仅允许在本机修改。")
        try:
            catalog = _build_model_catalog(payload, workflow.settings.model_catalog)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        with catalog_update_lock:
            for project in store.list():
                model_id = project.get("model")
                if not model_id:
                    continue
                try:
                    catalog.resolve(model_id, "text")
                except ValueError as error:
                    raise HTTPException(
                        status_code=409,
                        detail=f"项目“{project.get('title', project['id'])}”仍在使用文本模型 {model_id}；请先切换该项目模型。",
                    ) from error

            active_profile_ids = set(catalog.profiles)
            try:
                previous_credentials = credential_store.load()
            except RuntimeError as error:
                raise HTTPException(status_code=500, detail="无法读取本机密钥文件；模型配置未更改。") from error
            next_credentials: dict[str, str] = {}
            for profile in catalog.profiles.values():
                if profile.id in previous_credentials:
                    next_credentials[profile.id] = previous_credentials[profile.id]
                elif profile.api_key_env in previous_credentials:
                    next_credentials[profile.id] = previous_credentials[profile.api_key_env]
            for item in payload.models:
                if item.api_key is not None:
                    if item.api_key:
                        next_credentials[item.id] = item.api_key
                    else:
                        next_credentials.pop(item.id, None)
            next_credentials = {
                profile_id: value for profile_id, value in next_credentials.items()
                if profile_id in active_profile_ids
            }
            credentials_changed = next_credentials != previous_credentials
            old_catalog = workflow.settings.model_catalog
            try:
                _write_model_catalog(workflow.settings.model_catalog_path, catalog)
                if credentials_changed:
                    credential_store.save(next_credentials)
            except (OSError, RuntimeError) as error:
                try:
                    _write_model_catalog(workflow.settings.model_catalog_path, old_catalog)
                except OSError:
                    pass
                raise HTTPException(
                    status_code=500,
                    detail="无法安全保存模型配置或本机 API Key；请检查目录权限。",
                ) from error

            old_keys = workflow.settings.api_keys
            active_env_names = {profile.api_key_env for profile in catalog.profiles.values() if profile.api_key_env}
            api_keys = {
                env_name: old_keys.get(env_name, os.getenv(env_name, ""))
                for env_name in active_env_names
            }
            updated_settings = replace(
                workflow.settings,
                model_catalog=catalog,
                api_keys=api_keys,
                model_credentials=next_credentials,
            )
            workflow.settings = updated_settings
            chat.settings = updated_settings
            application.state.settings = updated_settings
        return workflow.config_view()

    @application.get("/api/skills")
    def get_skills() -> list[dict[str, str]]:
        return skill_loader.list_skills()

    @application.get("/api/series")
    def list_series() -> list[dict]:
        return series.list_series()

    @application.post("/api/series", status_code=201)
    def create_series(payload: SeriesCreate) -> dict:
        return run(series.create_series, payload.model_dump())

    @application.get("/api/brand-kits")
    def list_brand_kits() -> list[dict[str, Any]]:
        return brand_kits.list_brand_kits()

    @application.post("/api/brand-kits", status_code=201)
    def create_brand_kit(payload: BrandKitCreate) -> dict[str, Any]:
        return run(brand_kits.create_brand_kit, payload.model_dump())

    @application.get("/api/brand-kits/{brand_kit_id}")
    def get_brand_kit(brand_kit_id: str) -> dict[str, Any]:
        return run(brand_kits.get_brand_kit, brand_kit_id)

    @application.put("/api/brand-kits/{brand_kit_id}")
    def update_brand_kit(brand_kit_id: str, payload: BrandKitUpdate) -> dict[str, Any]:
        return run(
            brand_kits.update_brand_kit,
            brand_kit_id,
            payload.model_dump(exclude_unset=True, exclude_none=True),
        )

    @application.post("/api/brand-kits/{brand_kit_id}/logo")
    async def upload_brand_kit_logo(
        brand_kit_id: str,
        request: Request,
        file: UploadFile = File(...),
        expected_updated_at: str = Form(...),
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="品牌 Logo 上传仅允许从本机工作台发起。")
        content = await file.read(5 * 1024 * 1024 + 1)
        await file.close()
        if not content:
            raise HTTPException(status_code=422, detail="不能上传空文件。")
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="品牌 Logo 不能超过 5 MiB。")
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix, mime_type = ".png", "image/png"
        elif content.startswith(b"\xff\xd8\xff"):
            suffix, mime_type = ".jpg", "image/jpeg"
        elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            suffix, mime_type = ".webp", "image/webp"
        else:
            raise HTTPException(status_code=415, detail="仅支持有效的 PNG、JPEG 或 WebP Logo。")
        filename = (file.filename or "brand-logo").replace("\\", "/").rsplit("/", 1)[-1]
        filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip()[:180] or "brand-logo"
        asset_url = assets.save(content, suffix)
        logo_asset = {
            "asset_url": asset_url,
            "filename": filename,
            "mime_type": mime_type,
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        try:
            return run(brand_kits.set_logo, brand_kit_id, logo_asset, expected_updated_at)
        except Exception:
            (assets.directory / Path(asset_url).name).unlink(missing_ok=True)
            raise

    @application.get("/api/series/{series_id}")
    def get_series(series_id: str) -> dict:
        return run(series.get_series, series_id)

    @application.get("/api/series/{series_id}/export")
    def export_series(series_id: str, request: Request) -> FileResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="系列导出仅允许从本机工作台发起。")
        temp_directory = Path(tempfile.mkdtemp(prefix="agent-platform-series-export-"))
        output_path = temp_directory / f"agent-platform-series-{series_id[:12]}.zip"
        try:
            series_transfer.create_export(series_id, output_path)
        except ProjectTransferError as error:
            shutil.rmtree(temp_directory, ignore_errors=True)
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return FileResponse(
            output_path,
            media_type="application/zip",
            filename=output_path.name,
            headers={"Cache-Control": "no-store, max-age=0"},
            background=BackgroundTask(shutil.rmtree, temp_directory, ignore_errors=True),
        )

    @application.post("/api/series/import", status_code=201)
    def import_series(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="系列导入仅允许从本机工作台发起。")
        if file.size is not None and file.size > 512 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="系列导入包超过 512 MiB 限制。")
        try:
            return series_transfer.import_bundle(file.file)
        except ProjectTransferError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.put("/api/series/{series_id}")
    def update_series(series_id: str, payload: SeriesUpdate) -> dict:
        return run(series.update_series, series_id, payload.model_dump(exclude_unset=True, exclude_none=True))

    @application.post("/api/series/{series_id}/continuity", status_code=201)
    def create_series_continuity(series_id: str, payload: SeriesContinuityCreate) -> dict:
        return run(series.create_continuity_entry, series_id, payload.model_dump())

    @application.put("/api/series/{series_id}/continuity/{entry_id}")
    def update_series_continuity(series_id: str, entry_id: str, payload: SeriesContinuityUpdate) -> dict:
        return run(
            series.update_continuity_entry,
            series_id,
            entry_id,
            payload.model_dump(exclude_unset=True, exclude_none=True),
        )

    @application.post("/api/series/{series_id}/assets", status_code=201)
    def create_series_asset(series_id: str, payload: SeriesAssetCreate) -> dict:
        return run(series.create_asset, series_id, payload.model_dump())

    @application.put("/api/series/{series_id}/assets/{asset_id}")
    def update_series_asset(series_id: str, asset_id: str, payload: SeriesAssetUpdate) -> dict:
        return run(
            series.update_asset,
            series_id,
            asset_id,
            payload.model_dump(exclude_unset=True, exclude_none=True),
        )

    @application.post("/api/series/{series_id}/assets/{asset_id}/media")
    async def upload_series_asset_media(
        series_id: str,
        asset_id: str,
        request: Request,
        files: list[UploadFile] = File(...),
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="系列资产图片上传仅允许从本机工作台发起。")
        if len(files) > 8:
            raise HTTPException(status_code=413, detail="每次最多上传 8 张图片。")
        asset = store.get_series_asset(series_id, asset_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="找不到这个系列资产。")
        existing_media = asset.get("media") or []
        if len(existing_media) + len(files) > 8:
            raise HTTPException(status_code=413, detail="每个系列资产最多关联 8 张本地参考图。")
        created_urls: list[str] = []
        records: list[dict[str, Any]] = []
        try:
            for upload in files:
                content = await upload.read(20 * 1024 * 1024 + 1)
                if not content:
                    raise HTTPException(status_code=422, detail="不能上传空文件。")
                if len(content) > 20 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="单张参考图不能超过 20 MiB。")
                if content.startswith(b"\x89PNG\r\n\x1a\n"):
                    suffix, mime_type = ".png", "image/png"
                elif content.startswith(b"\xff\xd8\xff"):
                    suffix, mime_type = ".jpg", "image/jpeg"
                elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
                    suffix, mime_type = ".webp", "image/webp"
                else:
                    raise HTTPException(status_code=415, detail="仅支持有效的 PNG、JPEG 或 WebP 图片。")
                original_name = (upload.filename or "reference-image").replace("\\", "/").rsplit("/", 1)[-1]
                original_name = re.sub(r"[\x00-\x1f\x7f]", "", original_name).strip()[:180] or "reference-image"
                asset_url = assets.save(content, suffix)
                created_urls.append(asset_url)
                records.append({
                    "asset_url": asset_url,
                    "filename": original_name,
                    "mime_type": mime_type,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                })
            return run(series.add_asset_media, series_id, asset_id, records)
        except Exception:
            for asset_url in created_urls:
                (assets.directory / Path(asset_url).name).unlink(missing_ok=True)
            raise
        finally:
            for upload in files:
                await upload.close()

    @application.get("/api/novels")
    def list_novels() -> list[dict[str, Any]]:
        return novels.list_novels()

    @application.post("/api/novels", status_code=201)
    def create_novel(payload: NovelCreate) -> dict[str, Any]:
        return run(novels.create_novel, payload.model_dump())

    @application.get("/api/novels/{novel_id}")
    def get_novel(novel_id: str) -> dict[str, Any]:
        return run(novels.get_novel, novel_id)

    @application.put("/api/novels/{novel_id}")
    def update_novel(novel_id: str, payload: NovelUpdate) -> dict[str, Any]:
        return run(novels.update_novel, novel_id, payload.model_dump(exclude_unset=True, exclude_none=True))

    @application.post("/api/novels/{novel_id}/chapters", status_code=201)
    def create_novel_chapter(novel_id: str, payload: NovelChapterCreate) -> dict[str, Any]:
        return run(novels.create_chapter, novel_id, payload.model_dump())

    @application.put("/api/novels/{novel_id}/chapters/{chapter_id}")
    def update_novel_chapter(novel_id: str, chapter_id: str, payload: NovelChapterUpdate) -> dict[str, Any]:
        return run(
            novels.update_chapter, novel_id, chapter_id,
            payload.model_dump(exclude_unset=True, exclude_none=True),
        )

    @application.post("/api/novels/{novel_id}/chapters/{chapter_id}/generate")
    def generate_novel_chapter(
        novel_id: str, chapter_id: str, payload: NovelChapterGenerateRequest
    ) -> dict[str, Any]:
        return run(novels.generate_chapter, novel_id, chapter_id, kind=payload.kind, model=payload.model)

    @application.post("/api/novels/{novel_id}/chapters/{chapter_id}/approve")
    def approve_novel_chapter(novel_id: str, chapter_id: str) -> dict[str, Any]:
        return run(novels.approve_chapter, novel_id, chapter_id)

    @application.get("/api/projects")
    def list_projects(view: str = "full") -> list[dict]:
        if str(view or "").strip().lower() == "summary":
            # Only project identity fields are needed; project them in SQLite so
            # large scripts/storyboards are never parsed into Python objects.
            rows = workflow.list_project_summaries(SUMMARY_PROJECT_FIELDS)
            return [
                {**{key: row.get(key) for key in SUMMARY_PROJECT_FIELDS},
                 "archived": bool(row.get("archived"))}
                for row in rows
            ]
        projects = workflow.list_projects()
        return [decorate_project(project, include_review_records=False) for project in projects]

    @application.get("/api/projects/query")
    def query_projects(
        q: str = "",
        status: str = "all",
        track: str = "all",
        mode: str = "workflow",
        sort: str = "updated_desc",
        page: int = 1,
        page_size: int = 12,
    ) -> dict:
        result = workflow.query_projects(
            query=q,
            status=status,
            track=track,
            mode=mode,
            sort=sort,
            page=page,
            page_size=page_size,
        )
        result["items"] = [
            decorate_project(project, include_review_records=False) for project in result["items"]
        ]
        return result

    @application.post("/api/projects", status_code=201)
    def create_project(payload: ProjectCreate) -> dict:
        return decorate_project(run(workflow.create_project, payload.model_dump()))

    @application.post("/api/chat/sessions", status_code=201)
    def create_chat_session(payload: ChatSessionCreate) -> dict:
        return decorate_project(run(workflow.create_project, {**payload.model_dump(), "mode": "chat"}))

    @application.get("/api/projects/{project_id}")
    def get_project(project_id: str) -> dict:
        return decorate_project(run(workflow.get_project, project_id))

    @application.get("/api/projects/{project_id}/cost-estimate")
    def estimate_project_cost(project_id: str) -> dict:
        """生成前的付费调用预估；只读，不发起任何供应商调用。"""
        return run(workflow.estimate_cost, project_id)

    @application.put("/api/projects/{project_id}/brand-kit")
    def update_project_brand_kit(
        project_id: str, payload: ProjectBrandKitUpdate, request: Request
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="品牌资料关联仅允许从本机工作台发起。")
        project = run(
            workflow.set_brand_kit,
            project_id,
            payload.brand_kit_id,
            payload.expected_updated_at,
        )
        return decorate_project(project)

    @application.post("/api/projects/{project_id}/continuity")
    def update_project_continuity(project_id: str, payload: ContinuityUpdate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="镜头承接方式仅允许从本机工作台切换。")
        project = run(workflow.set_continuity, project_id, payload.continuity_mode)
        return decorate_project(project)

    @application.put("/api/projects/{project_id}/storyboard-canvas")
    def update_storyboard_canvas(project_id: str, payload: StoryboardCanvasUpdate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="分镜画布仅允许从本机工作台保存。")
        try:
            project = storyboard_canvas.update(project_id, payload.expected_updated_at, payload.cards)
        except StoryboardCanvasError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return decorate_project(project)

    @application.get("/api/projects/{project_id}/product-demo")
    def get_product_demo(project_id: str) -> dict | None:
        try:
            return product_demo.get(project_id)
        except ProductDemoError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.put("/api/projects/{project_id}/product-demo")
    def save_product_demo(project_id: str, payload: ProductDemoUpdate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="产品演示序列仅允许从本机工作台保存。")
        try:
            project = product_demo.save(
                project_id,
                payload.model_dump(),
                payload.expected_updated_at,
            )
        except ProductDemoError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return decorate_project(project)

    @application.post("/api/projects/{project_id}/product-demo/upload", status_code=201)
    async def upload_product_demo(
        project_id: str,
        request: Request,
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="产品录屏仅允许从本机工作台上传。")
        project = store.get(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="找不到这个创作项目。")
        try:
            content = await file.read(ProductDemoService.MAX_UPLOAD_BYTES + 1)
            return product_demo.save_upload(
                project_id,
                file.filename or "product-demo",
                content,
            )
        except ProductDemoError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        finally:
            await file.close()

    @application.get("/api/projects/{project_id}/product-demo/timeline")
    def get_product_demo_timeline(project_id: str) -> dict[str, Any]:
        project = run(workflow.get_project, project_id)
        try:
            return product_demo_renderer.plan(project)
        except ProductDemoRenderError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.get("/api/projects/{project_id}/product-demo/audit")
    def audit_product_demo(project_id: str) -> dict[str, Any]:
        project = run(workflow.get_project, project_id)
        try:
            result = product_demo_audit.audit(project)
        except ProductDemoAuditError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        demo = project.setdefault("workflow", {}).setdefault("product_demo", {})
        demo["source_audit"] = result
        project["updated_at"] = datetime.now(timezone.utc).isoformat()
        workflow.store.save(project)
        return result

    @application.post("/api/projects/{project_id}/product-demo/render")
    def render_product_demo(
        project_id: str,
        payload: ProductDemoRenderRequest,
        request: Request,
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="产品演示渲染仅允许从本机工作台发起。")
        project = run(workflow.get_project, project_id)
        try:
            rendered = product_demo_renderer.render(
                project_id,
                project,
                expected_updated_at=payload.expected_updated_at,
            )
            project = rendered["project"]
            project["workflow"]["product_demo"]["rendered_timeline"] = rendered["timeline"]
            project["updated_at"] = rendered["timeline"]["rendered_at"]
            if not workflow.store.save_if_updated_at(project, payload.expected_updated_at):
                Path(rendered["output_path"]).unlink(missing_ok=True)
                raise HTTPException(
                    status_code=409,
                    detail="项目刚刚被其他操作更新；产品片段未保存，请刷新后重试。",
                )
            return decorate_project(project)
        except ProductDemoRenderError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.post("/api/projects/{project_id}/marketing-audit")
    def audit_marketing_video(
        project_id: str,
        payload: dict[str, str],
        request: Request,
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="成片审计仅允许从本机工作台发起。")
        media_url = str(payload.get("media_url") or "")
        project = run(workflow.get_project, project_id)
        try:
            result = marketing_audit.audit(media_url, project)
        except MarketingAuditError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        project.setdefault("workflow", {})["marketing_audit"] = result
        project["updated_at"] = datetime.now(timezone.utc).isoformat()
        workflow.store.save(project)
        return decorate_project(project)

    @application.put("/api/projects/{project_id}/marketing-concept")
    def register_marketing_concept(
        project_id: str, payload: MarketingConceptRegister, request: Request
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="视觉方向样片仅允许从本机工作台登记。")
        project = run(workflow.get_project, project_id)
        try:
            project = MarketingReadinessService.register_concept(project, payload.model_dump())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        project["updated_at"] = datetime.now(timezone.utc).isoformat()
        workflow.store.save(project)
        return decorate_project(project)

    @application.post("/api/projects/{project_id}/reviews", status_code=201)
    def create_project_review(project_id: str, payload: ReviewCreate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="审阅记录仅允许从本机工作台提交。")
        project = decorate_project(run(workflow.get_project, project_id))
        try:
            reviews.add_review(project, payload.model_dump())
        except ReviewError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        updated = run(workflow.get_project, project_id)
        return decorate_project(updated)

    @application.put("/api/projects/{project_id}/reviews/{review_id}/revision-plan")
    def update_project_review_revision_plan(
        project_id: str, review_id: str, payload: ReviewRevisionPlanUpdate, request: Request
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="审阅修订计划仅允许从本机工作台更新。")
        try:
            project = reviews.update_revision_plan(project_id, review_id, payload.model_dump())
        except ReviewError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return decorate_project(project)

    @application.get("/api/projects/{project_id}/export")
    def export_project(project_id: str, request: Request) -> FileResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="项目导出仅允许从本机工作台发起。")
        temp_directory = Path(tempfile.mkdtemp(prefix="agent-platform-project-export-"))
        filename = f"agent-platform-project-{project_id[:12]}.zip"
        output_path = temp_directory / filename
        try:
            project_transfer.create_export(project_id, output_path)
        except ProjectTransferError as error:
            shutil.rmtree(temp_directory, ignore_errors=True)
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return FileResponse(
            output_path,
            media_type="application/zip",
            filename=filename,
            headers={"Cache-Control": "no-store, max-age=0"},
            background=BackgroundTask(shutil.rmtree, temp_directory, ignore_errors=True),
        )

    @application.get("/api/projects/{project_id}/delivery")
    def export_delivery_package(project_id: str, request: Request) -> FileResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="制作交付包仅允许从本机工作台下载。")
        temp_directory = Path(tempfile.mkdtemp(prefix="agent-platform-delivery-"))
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", project_id)[:12] or "project"
        filename = f"agent-platform-delivery-{safe_id}.zip"
        output_path = temp_directory / filename
        try:
            delivery.create_package(project_id, output_path)
        except DeliveryPackageError as error:
            shutil.rmtree(temp_directory, ignore_errors=True)
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return FileResponse(
            output_path,
            media_type="application/zip",
            filename=filename,
            headers={"Cache-Control": "no-store, max-age=0"},
            background=BackgroundTask(shutil.rmtree, temp_directory, ignore_errors=True),
        )

    @application.post("/api/projects/import", status_code=201)
    def import_project(request: Request, file: UploadFile = File(...)) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="项目导入仅允许从本机工作台发起。")
        if file.size is not None and file.size > 512 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="项目导入包超过 512 MiB 限制。")
        try:
            return project_transfer.import_bundle(file.file)
        except ProjectTransferError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    @application.put("/api/projects/{project_id}/title")
    def rename_project(project_id: str, payload: ProjectTitleUpdate) -> dict:
        return run(workflow.rename_project, project_id, payload.title)

    @application.post("/api/projects/{project_id}/archive")
    def archive_project(project_id: str) -> dict:
        return run(workflow.archive_project, project_id)

    @application.delete("/api/projects/{project_id}")
    def delete_project(project_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="删除项目仅允许从本机工作台操作。")
        return run(workflow.delete_project, project_id)

    @application.get("/api/images/presets")
    def image_studio_presets() -> dict[str, Any]:
        return run(image_studio.describe)

    @application.get("/api/images")
    def list_studio_images(limit: int = 30, offset: int = 0, preset: str | None = None,
                           q: str | None = None) -> dict[str, Any]:
        return run(image_studio.list_images, limit=limit, offset=offset, preset=preset, query=q)

    @application.post("/api/images/generate", status_code=201)
    def generate_studio_images(payload: dict, request: Request) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="图片生成仅允许从本机工作台发起。")
        confirm_uncertain = payload.get("confirm_uncertain", False)
        if not isinstance(confirm_uncertain, bool):
            raise HTTPException(status_code=422, detail="confirm_uncertain 必须是布尔值。")
        reference_url = payload.get("reference_url")
        reference_image_id = str(payload.get("reference_image_id") or "").strip()
        if reference_url and reference_image_id:
            raise HTTPException(status_code=422, detail="参考图只能选一种来源：作品集图片或本地素材链接。")
        if reference_image_id:
            reference_url = image_studio.get_image(reference_image_id).get("asset_url")
        return run(
            image_studio.generate,
            prompt=payload.get("prompt", ""),
            preset=str(payload.get("preset") or "product_main"),
            style=str(payload.get("style") or "photoreal"),
            aspect_ratio=payload.get("aspect_ratio"),
            reference_url=reference_url,
            count=payload.get("count", 1),
            confirm_uncertain=confirm_uncertain,
        )

    # ---------- 视频创作台（统一多模式入口）----------

    @application.get("/api/video-studio/modes")
    def video_studio_modes() -> dict[str, Any]:
        return run(video_studio.describe)

    @application.post("/api/video-studio/preflight")
    def video_studio_preflight(payload: dict) -> dict[str, Any]:
        return run(
            video_studio.preflight,
            mode=str(payload.get("mode") or "text"),
            prompt=str(payload.get("prompt") or ""),
            reference_images=payload.get("reference_images") or [],
            source_video=payload.get("source_video") or "",
            seconds=payload.get("seconds", 5),
            profile_id=payload.get("profile_id") or None,
        )

    @application.get("/api/video-studio/clips")
    def video_studio_clips(limit: int = 30, offset: int = 0, mode: str | None = None) -> dict[str, Any]:
        return run(video_studio.list_clips, limit=limit, offset=offset, mode=mode)

    @application.get("/api/video-studio/jobs")
    def video_studio_jobs() -> dict[str, Any]:
        return run(video_studio.list_jobs)

    @application.post("/api/video-studio/generate", status_code=201)
    def generate_video_studio(payload: dict, request: Request) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="视频生成仅允许从本机工作台发起。")
        return run(
            video_studio.generate,
            mode=str(payload.get("mode") or "text"),
            prompt=str(payload.get("prompt") or ""),
            aspect_ratio=str(payload.get("aspect_ratio") or "16:9"),
            resolution=str(payload.get("resolution") or "720p"),
            reference_images=payload.get("reference_images") or [],
            source_video=str(payload.get("source_video") or ""),
            seconds=payload.get("seconds", 5),
            profile_id=payload.get("profile_id") or None,
        )

    @application.post("/api/images/uncertain/resolve")
    def resolve_uncertain_studio_image_submission(request: Request) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="图片生成状态核对仅允许从本机工作台操作。")
        return run(image_studio.resolve_uncertain_submission)

    @application.delete("/api/images/{image_id}")
    def delete_studio_image(image_id: str, request: Request) -> dict[str, Any]:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="删除图片仅允许从本机工作台操作。")
        return run(image_studio.delete_image, image_id)

    @application.post("/api/projects/batch-export")
    def batch_export_projects(payload: dict, request: Request) -> FileResponse:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="批量导出仅允许从本机工作台发起。")
        ids = payload.get("ids")
        temp_directory = Path(tempfile.mkdtemp(prefix="agent-platform-batch-export-"))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
        filename = f"agent-platform-batch-{stamp}.zip"
        output_path = temp_directory / filename
        try:
            batch_export.build(ids if isinstance(ids, list) else [], output_path)
        except BatchExportError as error:
            shutil.rmtree(temp_directory, ignore_errors=True)
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return FileResponse(
            output_path,
            media_type="application/zip",
            filename=filename,
            headers={"Cache-Control": "no-store, max-age=0"},
            background=BackgroundTask(shutil.rmtree, temp_directory, ignore_errors=True),
        )

    @application.post("/api/projects/batch-delete")
    def batch_delete_projects(payload: dict, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="删除项目仅允许从本机工作台操作。")
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise HTTPException(status_code=400, detail="请提供要删除的项目 id 列表。")
        if len(raw_ids) > 200:
            raise HTTPException(status_code=400, detail="一次最多删除 200 个项目。")
        return run(workflow.delete_projects, [str(item) for item in raw_ids])

    @application.post("/api/projects/{project_id}/model")
    def update_model(project_id: str, payload: ModelUpdate) -> dict:
        return run(workflow.set_model, project_id, payload.model)

    @application.post("/api/projects/{project_id}/generate/{stage}")
    def generate(project_id: str, stage: str, payload: GenerateRequest | None = None) -> dict:
        return decorate_project(
            run(
                workflow.generate,
                project_id,
                stage,
                payload.model if payload else None,
                payload.confirm_uncertain if payload else False,
            )
        )

    @application.put("/api/projects/{project_id}/episode-outline")
    def update_episode_outline(project_id: str, payload: EpisodeOutlineUpdate) -> dict:
        return run(workflow.update_episode_outline, project_id, payload.content, payload.status)

    @application.post("/api/projects/{project_id}/episode-outline/generate")
    def generate_episode_outline(project_id: str, payload: GenerateRequest | None = None) -> dict:
        return run(workflow.generate_episode_outline, project_id, payload.model if payload else None)

    @application.put("/api/projects/{project_id}/shots/{shot_id}/assets")
    def update_shot_assets(project_id: str, shot_id: str, payload: ShotAssetsUpdate) -> dict:
        return decorate_project(run(workflow.set_shot_assets, project_id, shot_id, payload.asset_ids))

    @application.put("/api/projects/{project_id}/render-order")
    def update_render_order(project_id: str, payload: RenderOrderUpdate) -> dict:
        return run(video_assembly.set_order, project_id, payload.shot_ids)

    @application.put("/api/projects/{project_id}/assembly-settings")
    def update_assembly_settings(project_id: str, payload: AssemblySettingsUpdate, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="本地合成设置仅允许从本机工作台修改。")
        return run(video_assembly.update_settings, project_id, **payload.model_dump())

    @application.get("/api/projects/{project_id}/subtitles.{subtitle_format}")
    def download_project_subtitles(project_id: str, subtitle_format: str, request: Request) -> Response:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host):
            raise HTTPException(status_code=403, detail="字幕文件仅允许从本机工作台下载。")
        content = run(video_assembly.generate_subtitles, project_id, subtitle_format)
        media_type = "application/x-subrip" if subtitle_format == "srt" else "text/plain"
        return Response(
            content=content,
            media_type=f"{media_type}; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="project-subtitles.{subtitle_format}"'},
        )

    @application.post("/api/projects/{project_id}/contact-sheet")
    def build_contact_sheet(project_id: str, request: Request, payload: dict | None = None) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="联系表仅允许从本机工作台生成。")
        columns = (payload or {}).get("columns")
        return run(contact_sheet.build, project_id, columns=columns)

    @application.post("/api/projects/{project_id}/marketing-finalize")
    def auto_finalize_marketing_video(
        project_id: str, request: Request, payload: MarketingFinalizeRequest
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="品牌片自动合成仅允许从本机工作台发起。")
        project = run(workflow.get_project, project_id)
        if project.get("track") != "marketing":
            raise HTTPException(status_code=409, detail="一键旁白合成仅适用于品牌推广项目。")
        if payload.audio_mode != "voiceover_music":
            raise HTTPException(status_code=422, detail="一键旁白合成要求声音方案为“旁白 + 配乐”。")
        if not payload.bgm_id or bgm.path_for(payload.bgm_id) is None:
            raise HTTPException(status_code=422, detail="请先导入并选择一首背景音乐，再开始一键合成。")
        scenes = (project.get("workflow") or {}).get("scenes") or {}
        if scenes.get("status") != "approved":
            raise HTTPException(status_code=409, detail="请先确认镜头计划，再进行一键合成。")
        shots = ((project.get("workflow") or {}).get("video") or {}).get("shots") or []
        if not shots:
            raise HTTPException(status_code=409, detail="项目还没有可合成的镜头片段。")
        if not any(
            speakable_text(shot.get("dialogue") or "") or speakable_text(shot.get("voiceover") or "")
            for shot in shots
        ):
            raise HTTPException(status_code=422, detail="镜头计划没有可朗读的台词或旁白，请先补充逐镜口播。")
        not_ready = [
            str(shot.get("shot_id") or "镜头")
            for shot in shots
            if (shot.get("video") or {}).get("status") != "ready"
            or not (shot.get("video") or {}).get("asset_url")
            or (shot.get("video") or {}).get("stale_reason")
            or shot.get("stale")
        ]
        if not_ready:
            raise HTTPException(
                status_code=409,
                detail=f"镜头素材尚未全部就绪或已过期：{'、'.join(not_ready[:6])}。",
            )
        run(
            video_assembly.update_settings,
            project_id,
            **payload.model_dump(exclude={"voice", "rate"}),
        )
        run(narration.generate, project_id, payload.voice, payload.rate)
        return decorate_project(run(video_assembly.assemble, project_id))

    @application.post("/api/projects/{project_id}/assemble")
    def assemble_project_video(project_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="本地视频合成仅允许从本机工作台发起。")
        return run(video_assembly.assemble, project_id)

    @application.post("/api/projects/{project_id}/scenes/normalize")
    def normalize_scene_metadata(project_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="镜头计划校准仅允许从本机工作台发起。")
        return decorate_project(run(workflow.normalize_scene_metadata, project_id))

    @application.get("/api/narration/voices")
    def list_narration_voices() -> dict:
        available = installed_chinese_voices()
        return {
            "default_voice": DEFAULT_VOICE,
            "default_rate": DEFAULT_RATE,
            "marketing_default_voice": DEFAULT_MARKETING_VOICE,
            "marketing_default_rate": DEFAULT_MARKETING_RATE,
            "marketing_audio_profile": MARKETING_AUDIO_PROFILE,
            "min_rate": MIN_RATE,
            "max_rate": MAX_RATE,
            "presets": [
                {"voice": name, "label": label, "available": name in available}
                for name, label in VOICE_PRESETS
            ],
            "installed": available,
        }

    @application.post("/api/narration/preview")
    def preview_narration(payload: NarrationPreviewRequest, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="旁白试听仅允许从本机工作台发起。")
        return run(narration.preview, payload.text, payload.voice, payload.rate)

    @application.get("/api/audio/bgm")
    def list_bgm_tracks() -> dict:
        return {"tracks": bgm.list_tracks()}

    @application.post("/api/audio/bgm")
    async def upload_bgm_track(request: Request, file: UploadFile = File(...)) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="背景音乐导入仅允许从本机工作台发起。")
        try:
            content = await file.read(24 * 1024 * 1024 + 1)
            return run(bgm.save_track, file.filename, content)
        finally:
            await file.close()

    @application.delete("/api/audio/bgm/{track_id}")
    def delete_bgm_track(track_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="背景音乐删除仅允许从本机工作台发起。")
        run(bgm.delete_track, track_id)
        return {"deleted": track_id}

    @application.get("/api/audio/sfx")
    def list_sfx_tracks() -> dict:
        return {"tracks": sfx.list_tracks()}

    @application.post("/api/audio/sfx")
    async def upload_sfx_track(request: Request, file: UploadFile = File(...)) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="环境声导入仅允许从本机工作台发起。")
        try:
            content = await file.read(24 * 1024 * 1024 + 1)
            return run(sfx.save_track, file.filename, content)
        finally:
            await file.close()

    @application.delete("/api/audio/sfx/{track_id}")
    def delete_sfx_track(track_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="环境声删除仅允许从本机工作台发起。")
        run(sfx.delete_track, track_id)
        return {"deleted": track_id}

    @application.post("/api/projects/{project_id}/narration")
    def generate_narration(project_id: str, request: Request,
                           payload: NarrationGenerateRequest | None = None) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="旁白生成仅允许从本机工作台发起。")
        voice = payload.voice if payload else None
        rate = payload.rate if payload else None
        voice_map = payload.voice_map if payload else None
        return decorate_project(run(narration.generate, project_id, voice, rate, voice_map))

    # ---------- 口播智能体：音色克隆与数字人出镜 ----------

    @application.get("/api/voice-profiles")
    def list_voice_profiles() -> dict:
        profiles = [profile.to_public() for profile in voice_profiles.list()]
        return {
            "profiles": profiles,
            "provider": "simulated" if voice_clone_provider.simulated else "volcengine",
        }

    @application.post("/api/voice-profiles/clone")
    async def clone_voice_profile(request: Request, name: str = Form(...),
                                  file: UploadFile = File(...)) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="声音克隆仅允许从本机工作台发起。")
        try:
            sample = await file.read(20 * 1024 * 1024 + 1)
        finally:
            await file.close()
        if len(sample) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="声音样本过大，请控制在 20 MB 以内。")
        try:
            profile = voice_clone_provider.clone_voice(
                sample=sample, name=name, sample_mime=file.content_type or "audio/wav"
            )
        except VoiceCloneError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        # 样本只落本机媒体目录，档案里仅记标识
        profile.sample_asset_url = assets.save(sample, _audio_suffix(file.filename))
        voice_profiles.save(profile)
        return profile.to_public()

    @application.delete("/api/voice-profiles/{voice_id}")
    def delete_voice_profile(voice_id: str, request: Request) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="删除音色档案仅允许从本机工作台发起。")
        deleted = voice_profiles.delete(voice_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="找不到这个音色档案。")
        return {"deleted": voice_id}

    @application.post("/api/projects/{project_id}/talking-head/portrait")
    async def upload_talking_head_portrait(project_id: str, request: Request,
                                           file: UploadFile = File(...)) -> dict:
        """上传口播出镜人像，写入项目的 portrait_asset_url。"""
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="出镜人像上传仅允许从本机工作台发起。")
        project = run(workflow.get_project, project_id)
        if not project:
            raise HTTPException(status_code=404, detail="找不到这个项目。")
        try:
            content = await file.read(20 * 1024 * 1024 + 1)
        finally:
            await file.close()
        if not content:
            raise HTTPException(status_code=422, detail="不能上传空图片。")
        if len(content) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="出镜人像不能超过 20 MiB。")
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif content.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            suffix = ".webp"
        else:
            raise HTTPException(status_code=415, detail="仅支持 PNG、JPEG 或 WebP 人像图片。")
        portrait_url = assets.save(content, suffix)
        project["portrait_asset_url"] = portrait_url
        project["updated_at"] = datetime.now(timezone.utc).isoformat()
        workflow.store.save(project)
        return {
            "portrait_asset_url": portrait_url,
            "project": decorate_project(run(workflow.get_project, project_id)),
        }

    @application.post("/api/projects/{project_id}/talking-head/render")
    def render_talking_head(project_id: str, request: Request,
                            payload: TalkingHeadRenderRequest) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="口播视频生成仅允许从本机工作台发起。")
        try:
            result = run(talking_head.render, project_id, payload.voice_id, mode=payload.mode)
        except TalkingHeadError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return {**result, "project": decorate_project(run(workflow.get_project, project_id))}

    @application.get("/api/projects/{project_id}/brand-video/gate")
    def brand_video_gate(project_id: str, profile_id: str | None = None) -> dict:
        """一键品牌片生成前检查：只读门禁，不调用任何付费模型。"""
        project = run(workflow.get_project, project_id)
        if not project:
            raise HTTPException(status_code=404, detail="找不到这个项目。")
        try:
            provider = brand_video.resolve_provider(profile_id)
        except BrandVideoError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return BrandVideoService.gate(project, provider=provider)

    @application.post("/api/projects/{project_id}/brand-video/render")
    def render_brand_video(project_id: str, request: Request) -> dict:
        """一键品牌片：逐镜用指定视频模型生成画面与音轨，烧字幕后拼接。"""
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="品牌片生成仅允许从本机工作台发起。")
        profile_id = (request.query_params.get("profile_id") or "").strip() or None
        try:
            result = run(brand_video.render, project_id, profile_id)
        except BrandVideoError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        return {**result, "project": decorate_project(run(workflow.get_project, project_id))}

    @application.post("/api/projects/{project_id}/shots/{shot_id}/image")
    def generate_shot_image(
        project_id: str, shot_id: str, confirm_uncertain: bool = False
    ) -> dict:
        return decorate_project(
            run(
                workflow.generate_shot_image,
                project_id,
                shot_id,
                confirm_uncertain=confirm_uncertain,
            )
        )

    @application.post("/api/projects/{project_id}/shots/{shot_id}/image/import")
    async def import_shot_image(
        project_id: str,
        shot_id: str,
        request: Request,
        expected_updated_at: str = Form(...),
        file: UploadFile = File(...),
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="镜头关键帧导入仅允许从本机工作台发起。")
        try:
            content = await file.read(20 * 1024 * 1024 + 1)
            return decorate_project(run(
                workflow.import_shot_image,
                project_id,
                shot_id,
                content,
                file.filename,
                expected_updated_at,
            ))
        finally:
            await file.close()

    @application.post("/api/projects/{project_id}/shots/{shot_id}/image/from-studio")
    def import_shot_image_from_studio(
        project_id: str,
        shot_id: str,
        payload: StudioShotImageImport,
        request: Request,
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="从图片创作导入关键帧仅允许从本机工作台发起。")
        content, filename = run(image_studio.read_local, payload.image_id)
        project = run(workflow.get_project, project_id)
        expected = payload.expected_updated_at or str(project.get("updated_at") or "")
        return decorate_project(run(
            workflow.import_shot_image,
            project_id,
            shot_id,
            content,
            filename,
            expected,
            "studio",
        ))

    @application.post("/api/projects/{project_id}/shots/{shot_id}/image/approve")
    def approve_shot_image(
        project_id: str,
        shot_id: str,
        payload: ShotImageApproval,
        request: Request,
    ) -> dict:
        client_host = request.client.host if request.client else ""
        if not _is_loopback(client_host) or not _is_same_origin_request(request):
            raise HTTPException(status_code=403, detail="确认镜头关键帧仅允许从本机工作台发起。")
        return decorate_project(run(
            workflow.approve_shot_image,
            project_id,
            shot_id,
            payload.expected_updated_at,
        ))

    @application.post("/api/projects/{project_id}/shots/{shot_id}/video", response_model=None)
    def generate_shot_video(
        project_id: str, shot_id: str, confirm_uncertain: bool = False
    ) -> dict | JSONResponse:
        result = decorate_project(run(
            workflow.generate_shot_video,
            project_id,
            shot_id,
            confirm_uncertain=confirm_uncertain,
        ))
        shot = next(
            item for item in result["workflow"]["video"]["shots"]
            if item.get("shot_id") == shot_id
        )
        if shot.get("video", {}).get("status") == "queued":
            return JSONResponse(status_code=202, content=result)
        return result

    @application.post("/api/projects/{project_id}/shots/{shot_id}/video/cancel")
    def cancel_shot_video(project_id: str, shot_id: str) -> dict:
        return decorate_project(run(workflow.cancel_queued_shot_video, project_id, shot_id))

    @application.post("/api/projects/{project_id}/shots/{shot_id}/video/resume")
    def resume_shot_video_polling(project_id: str, shot_id: str) -> dict:
        return decorate_project(run(workflow.resume_shot_video_polling, project_id, shot_id))

    @application.post("/api/projects/{project_id}/shots/{shot_id}/video/reconcile")
    def reconcile_shot_video(project_id: str, shot_id: str) -> dict[str, Any]:
        """核对供应商任务状态：已完成就收片，仍在跑就恢复查询，失败就照实标失败。"""
        result = run(workflow.reconcile_shot_video, project_id, shot_id)
        result["project"] = decorate_project(result["project"])
        return result

    @application.get("/api/projects/{project_id}/content/{stage}/revisions")
    def list_content_revisions(project_id: str, stage: str) -> dict[str, Any]:
        project = run(workflow.get_project, project_id)
        if stage not in project.get("workflow", {}):
            raise HTTPException(status_code=404, detail="未知的创作步骤。")
        revisions = project["workflow"][stage].get("revisions", [])
        return {"project_id": project_id, "stage": stage, "revisions": revisions}

    @application.post("/api/projects/{project_id}/content/{stage}/revisions/{revision_id}/restore")
    def restore_content_revision(project_id: str, stage: str, revision_id: str) -> dict:
        return decorate_project(run(workflow.restore_revision, project_id, stage, revision_id))

    @application.post("/api/projects/{project_id}/quality/{stage}")
    def check_content_quality(project_id: str, stage: str) -> dict[str, Any]:
        try:
            return quality.check(project_id, stage)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.put("/api/projects/{project_id}/content/{stage}")
    def update_content(project_id: str, stage: str, payload: ContentUpdate) -> dict:
        return decorate_project(run(workflow.update_content, project_id, stage, payload.content))

    @application.post("/api/projects/{project_id}/rollback/{stage}")
    def rollback_stage(project_id: str, stage: str) -> dict:
        return decorate_project(run(workflow.rollback_to_stage, project_id, stage))

    @application.post("/api/projects/{project_id}/approve/{stage}")
    def approve(project_id: str, stage: str) -> dict:
        return decorate_project(run(workflow.approve, project_id, stage))

    @application.get("/api/projects/{project_id}/chat")
    def chat_history(project_id: str) -> list[dict]:
        try:
            return chat.history(project_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get("/api/projects/{project_id}/chat/history")
    def chat_history_page(
        project_id: str,
        limit: int = Query(default=10, ge=1, le=100),
        before: str | None = Query(default=None, max_length=128),
    ) -> dict:
        try:
            return chat.history_page(project_id, limit=limit, before=before)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/api/projects/{project_id}/chat/attachments", status_code=201)
    async def upload_chat_attachments(
        project_id: str,
        files: list[UploadFile] = File(...),
    ) -> list[dict]:
        uploaded = []

        def discard_partial_uploads() -> None:
            for item in uploaded:
                try:
                    chat_attachments.discard_upload(project_id, item["id"])
                except Exception:
                    pass

        try:
            workflow.get_project(project_id)
            if not files or len(files) > 8:
                raise ChatAttachmentError("一次最多上传 8 个附件。")
            total_size = 0
            for file in files:
                content = await file.read(20 * 1024 * 1024 + 1)
                total_size += len(content)
                if total_size > MAX_TOTAL_ATTACHMENT_BYTES:
                    raise ChatAttachmentError("单条消息的附件总大小不能超过 40 MB。")
                uploaded.append(chat_attachments.upload(project_id, file.filename, content))
            return uploaded
        except WorkflowError as error:
            discard_partial_uploads()
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error
        except ChatAttachmentError as error:
            discard_partial_uploads()
            raise HTTPException(status_code=422, detail=str(error)) from error
        except Exception:
            discard_partial_uploads()
            raise

    @application.post("/api/projects/{project_id}/chat")
    def send_chat(project_id: str, payload: ChatRequest) -> list[dict]:
        try:
            return chat.send(project_id, payload.message, payload.model, attachment_ids=payload.attachment_ids)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (ValueError, ChatAttachmentError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except ChatConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    @application.post("/api/projects/{project_id}/chat/stream")
    def stream_chat(project_id: str, payload: ChatRequest) -> StreamingResponse:
        events: queue.Queue[Any] = queue.Queue()
        finished = object()

        def worker() -> None:
            try:
                chat.send(
                    project_id,
                    payload.message,
                    payload.model,
                    attachment_ids=payload.attachment_ids,
                    on_event=events.put,
                )
                events.put({
                    "type": "done",
                    "messages": chat.history(project_id, limit=10),
                    "project": workflow.get_project(project_id),
                })
            except KeyError as error:
                events.put({"type": "error", "message": str(error)})
            except (ValueError, RuntimeError, WorkflowError) as error:
                events.put({"type": "error", "message": str(error)})
            except Exception:
                events.put({"type": "error", "message": "对话请求失败，请稍后重试。"})
            finally:
                events.put(finished)

        def event_stream():
            threading.Thread(target=worker, daemon=True).start()
            yield ": connected\n\n"
            while True:
                event = events.get()
                if event is finished:
                    break
                if event is not None:
                    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    yield f"data: {data}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @application.post("/api/audio/transcriptions")
    async def transcribe_audio(
        audio_file: UploadFile = File(...),
        model: str | None = Form(default=None),
        confirm_uncertain: bool = Form(default=False),
    ) -> dict[str, str]:
        profiles = workflow.settings.model_catalog.list("audio")
        profile = None
        if model:
            try:
                profile = workflow.settings.model_catalog.resolve(model, "audio")
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
        else:
            profile = next((item for item in profiles if item.params.get("operation") == "transcription"), None)
        if not profile or profile.params.get("operation") != "transcription":
            raise HTTPException(status_code=503, detail="没有配置音频转写模型。")
        if not workflow.settings.profile_is_configured(profile):
            raise HTTPException(status_code=503, detail="音频转写模型未配置 API Key，请在模型配置中填写。")
        audio_content = await audio_file.read()
        if not audio_content:
            raise HTTPException(status_code=422, detail="上传的音频文件为空；本次未提交给供应商。")
        try:
            provider = create_audio_provider(
                profile,
                workflow.settings.api_key_for(profile),
                assets,
            )
        except MediaProviderError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

        operation = "audio.transcriptions"
        with audio_transcription_lock:
            previous = store.latest_usage_event(modality="audio", operation=operation)
            pending_statuses = {"started", "uncertain", "interrupted", "timed_out", "stalled"}
            pending = bool(previous and previous.get("status") in pending_statuses)
            if pending and not confirm_uncertain:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "上一条音频转写请求结果未知；请先核对供应商任务和账单。"
                        "确认后如需重试，请提交 confirm_uncertain=true；可能产生重复费用。"
                    ),
                )
            try:
                event = usage.begin_media_call(
                    project_id=None,
                    modality="audio",
                    model_id=profile.id,
                    operation=operation,
                    resolution="explicit_retry" if pending else None,
                    resolves_event_id=str(previous.get("id")) if pending and previous else None,
                )
            except UsageLimitExceeded as error:
                raise HTTPException(status_code=429, detail=str(error)) from error

            started_at = time.monotonic()
            resolution = "explicit_retry" if pending else None
            resolves_event_id = str(previous.get("id")) if pending and previous else None

            def record_transcription(status: str, error: BaseException | None = None) -> None:
                error_category = None
                error_fields: dict[str, Any] = {}
                if error is not None:
                    error_category = getattr(error, "error_category", None)
                    if error_category is None:
                        error_category = "provider_error" if status == "failed" else "submission_uncertain"
                    error_fields = usage_error_fields(error)
                usage.record(
                    project_id=None,
                    modality="audio",
                    model_id=profile.id,
                    operation=operation,
                    status=status,
                    duration_ms=int((time.monotonic() - started_at) * 1000),
                    error_category=error_category,
                    resolution=resolution,
                    resolves_event_id=resolves_event_id,
                    event_id=event["id"],
                    created_at=event["created_at"],
                    **error_fields,
                )

            try:
                transcript = provider.transcribe(
                    filename=audio_file.filename or "audio.bin",
                    content=audio_content,
                )
            except AudioSubmissionUncertainError as error:
                record_transcription("uncertain", error)
                raise HTTPException(status_code=502, detail=str(error)) from error
            except MediaProviderError as error:
                record_transcription("failed", error)
                raise HTTPException(status_code=502, detail=str(error)) from error
            except Exception as error:
                record_transcription("uncertain", error)
                raise HTTPException(
                    status_code=502,
                    detail=(
                        "音频转写请求发生未知错误，供应商是否已处理无法确认；"
                        "请核对供应商任务和账单后再决定是否重试。"
                    ),
                ) from error
            record_transcription("succeeded")
            return {"text": transcript, "model": profile.id}

    return application


app = create_app()
