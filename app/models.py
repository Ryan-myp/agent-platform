from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class ProjectCreate(BaseModel):
    track: Literal["marketing", "drama", "talking_head"] = "marketing"
    brand_kit_id: str | None = Field(default=None, max_length=64)
    business: str = Field(min_length=1, max_length=300)
    product: str = Field(min_length=1, max_length=300)
    audience: str = Field(min_length=1, max_length=500)
    product_facts: str = Field(default="", max_length=2000)
    demo_material: str = Field(default="", max_length=1200)
    cta: str = Field(default="", max_length=300)
    audio_mode: Literal["voiceover_music", "music_only", "silent"] = "voiceover_music"
    platform: str = Field(default="抖音 / Reels / Shorts", max_length=100)
    style: str = Field(default="真实、清晰、有记忆点", max_length=300)
    duration_seconds: int = Field(default=30, ge=3, le=180)
    model: str | None = None
    series_id: str | None = Field(default=None, max_length=64)
    episode_number: int | None = Field(default=None, ge=1, le=9999)
    output_aspect_ratio: Literal["9:16", "16:9", "1:1", "4:3", "3:4", "2:3", "3:2", "21:9"] = "9:16"
    output_frame_mode: Literal["pad", "crop"] = "pad"
    output_preset: Literal["compact", "standard", "quality"] = "standard"
    continuity_mode: Literal["cut", "chain"] = "cut"
    marketing_gate_mode: Literal["strict", "legacy"] = "strict"
    product_demo_steps: str = Field(default="", max_length=4000)


class ContinuityUpdate(BaseModel):
    continuity_mode: Literal["cut", "chain"]


class AssemblySettingsUpdate(BaseModel):
    output_aspect_ratio: Literal["9:16", "16:9", "1:1", "4:3", "3:4", "2:3", "3:2", "21:9"]
    output_frame_mode: Literal["pad", "crop"] = "pad"
    output_preset: Literal["compact", "standard", "quality"] = "standard"
    output_transition: Literal["cut", "dissolve", "fadeblack"] = "cut"
    # 是否直接把字幕烧进画面；关闭后只产出可下载的 SRT/ASS，画面保持干净
    burn_subtitles: bool = True
    bgm_id: str | None = Field(default=None, max_length=40)
    bgm_volume: float = Field(default=0.25, ge=0.0, le=1.0)
    bgm_ducking: bool = True
    # 环境声（雨、风、街道底噪等）：与背景音乐分开，不参与旁白闪避
    sfx_id: str | None = Field(default=None, max_length=40)
    sfx_volume: float = Field(default=0.35, ge=0.0, le=1.0)
    audio_mode: Literal["voiceover_music", "music_only", "silent"] | None = None
    product_demo_placement: str = Field(
        default="auto",
        pattern=r"^(auto|start|(?:before|after):[A-Za-z0-9_-]{1,40})$",
    )


class NarrationGenerateRequest(BaseModel):
    voice: str | None = Field(default=None, max_length=40)
    rate: int | None = Field(default=None, ge=90, le=300)
    # 说话人 → 音色：让同一集的旁白与角色台词用不同声音
    voice_map: dict[str, str] | None = Field(default=None)


class TalkingHeadRenderRequest(BaseModel):
    """口播视频生成请求。

    默认走服务注入的出片模式（工作台为纯文生视频 ``native``，用模型原生音轨，
    不需要克隆音色）；显式传 ``mode=hybrid`` 才需要 ``voice_id``。
    """

    voice_id: str | None = Field(default=None, max_length=120)
    mode: Literal["native", "hybrid"] | None = None


class MarketingFinalizeRequest(AssemblySettingsUpdate):
    voice: str | None = Field(default=None, max_length=40)
    rate: int | None = Field(default=None, ge=90, le=300)


class NarrationPreviewRequest(BaseModel):
    text: str = Field(min_length=1, max_length=400)
    voice: str | None = Field(default=None, max_length=40)
    rate: int | None = Field(default=None, ge=90, le=300)


class ChatSessionCreate(BaseModel):
    title: str = Field(default="新对话", min_length=1, max_length=100)
    model: str | None = None


class GenerateRequest(BaseModel):
    model: str | None = None
    confirm_uncertain: StrictBool = False


class EpisodeOutlineUpdate(BaseModel):
    content: str = Field(min_length=1, max_length=12000)
    status: Literal["draft", "approved"] = "draft"


class ShotAssetsUpdate(BaseModel):
    asset_ids: list[str] = Field(default_factory=list, max_length=20)


class ShotImageApproval(BaseModel):
    expected_updated_at: str = Field(min_length=20, max_length=80)


class StudioShotImageImport(BaseModel):
    image_id: str = Field(min_length=8, max_length=64)
    expected_updated_at: str | None = Field(default=None, max_length=80)


class RenderOrderUpdate(BaseModel):
    shot_ids: list[str] = Field(min_length=1, max_length=24)


class StoryboardCanvasCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    shot_id: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
    title: str = Field(default="", max_length=120)
    duration_seconds: int = Field(default=5, ge=1, le=12)
    purpose: str = Field(default="", max_length=500)
    visual_description: str = Field(default="", max_length=2000)
    camera: str = Field(default="", max_length=500)
    voiceover: str = Field(default="", max_length=1200)
    screen_text: str = Field(default="", max_length=500)
    transition: str = Field(default="", max_length=300)
    continuity: str = Field(default="", max_length=1200)


class StoryboardCanvasUpdate(BaseModel):
    expected_updated_at: str = Field(min_length=20, max_length=80)
    cards: list[StoryboardCanvasCard] = Field(max_length=24)


class ProductDemoStep(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    start_seconds: float = Field(ge=0, le=180)
    end_seconds: float = Field(gt=0, le=180)
    focus: dict[str, float] | None = None


class ProductDemoUpdate(BaseModel):
    expected_updated_at: str = Field(min_length=20, max_length=80)
    source_url: str = Field(pattern=r"^/media/[A-Za-z0-9._-]+$", max_length=200)
    source_type: Literal["recording"] = "recording"
    version: int = Field(default=1, ge=1, le=10000)
    steps: list[ProductDemoStep] = Field(min_length=1, max_length=12)


class ProductDemoRenderRequest(BaseModel):
    expected_updated_at: str = Field(min_length=20, max_length=80)


class NovelCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    logline: str = Field(default="", max_length=3000)
    genre: str = Field(default="", max_length=300)
    world_setting: str = Field(default="", max_length=5000)
    central_theme: str = Field(default="", max_length=2000)
    protagonist: str = Field(default="", max_length=3000)
    character_arcs: str = Field(default="", max_length=5000)
    ending: str = Field(default="", max_length=3000)
    tone: str = Field(default="", max_length=1000)
    content_boundaries: str = Field(default="", max_length=2000)


class NovelUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    logline: str | None = Field(default=None, max_length=3000)
    genre: str | None = Field(default=None, max_length=300)
    world_setting: str | None = Field(default=None, max_length=5000)
    central_theme: str | None = Field(default=None, max_length=2000)
    protagonist: str | None = Field(default=None, max_length=3000)
    character_arcs: str | None = Field(default=None, max_length=5000)
    ending: str | None = Field(default=None, max_length=3000)
    tone: str | None = Field(default=None, max_length=1000)
    content_boundaries: str | None = Field(default=None, max_length=2000)


class NovelChapterCreate(BaseModel):
    chapter_number: int = Field(ge=1, le=9999)
    title: str = Field(min_length=1, max_length=160)
    outline: str = Field(default="", max_length=12000)


class NovelChapterUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    outline: str | None = Field(default=None, max_length=12000)
    content: str | None = Field(default=None, max_length=100000)


class NovelChapterGenerateRequest(BaseModel):
    kind: Literal["outline", "chapter"] = "chapter"
    model: str | None = None


class ModelUpdate(BaseModel):
    model: str


class ProjectTitleUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class MarketingConceptRegister(BaseModel):
    asset_url: str = Field(pattern=r"^/media/[A-Za-z0-9._-]+$", max_length=200)
    poster_url: str | None = Field(default=None, pattern=r"^/media/[A-Za-z0-9._-]+$", max_length=200)
    duration_seconds: float = Field(gt=0, le=1800)
    label: str = Field(default="视觉方向样片", min_length=1, max_length=80)
    note: str = Field(default="本机概念片，不是供应商成片。", max_length=500)


class ProjectBrandKitUpdate(BaseModel):
    brand_kit_id: str | None = Field(default=None, max_length=64)
    expected_updated_at: str = Field(min_length=20, max_length=80)


class BrandFactInput(BaseModel):
    claim: str = Field(min_length=1, max_length=500)
    source_url: str = Field(min_length=1, max_length=2000)
    confirmed_by_user: bool = False


class BrandKitCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    website_url: str = Field(default="", max_length=2000)
    positioning: str = Field(default="", max_length=2000)
    voice_style: str = Field(default="", max_length=1200)
    visual_guidelines: str = Field(default="", max_length=2000)
    facts: list[BrandFactInput] = Field(default_factory=list, max_length=40)


class BrandKitUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    website_url: str | None = Field(default=None, max_length=2000)
    positioning: str | None = Field(default=None, max_length=2000)
    voice_style: str | None = Field(default=None, max_length=1200)
    visual_guidelines: str | None = Field(default=None, max_length=2000)
    facts: list[BrandFactInput] | None = Field(default=None, max_length=40)
    archived: bool | None = None
    expected_updated_at: str = Field(min_length=20, max_length=80)


class ModelProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    name: str = Field(min_length=1, max_length=100)
    modality: Literal["text", "image", "video", "audio"]
    adapter: str = Field(min_length=1, max_length=80)
    model_id: str = Field(min_length=1, max_length=200)
    base_url: str = Field(default="", max_length=2000)
    api_key_env: str = Field(default="", max_length=100, pattern=r"^$|^[A-Z][A-Z0-9_]*$")
    api_key: str | None = Field(default=None, max_length=4096)
    params: dict[str, Any] = Field(default_factory=dict)


class ModelCatalogUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defaults: dict[Literal["text", "image", "video", "audio"], str]
    models: list[ModelProfileConfig] = Field(min_length=1, max_length=64)


class ContentUpdate(BaseModel):
    content: str = Field(min_length=1, max_length=50000)


class ReviewCreate(BaseModel):
    target_type: Literal["script", "storyboard", "clip", "final_video"]
    target_id: str = Field(default="", max_length=80)
    target_revision: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
    decision: Literal["approved", "revision_requested", "comment"]
    category: Literal["general", "story", "continuity", "visual", "audio", "editing", "subtitle", "technical", "other"] = "general"
    note: str = Field(default="", max_length=2000)
    timecode: str | None = Field(default=None, max_length=6)


class ReviewRevisionPlanUpdate(BaseModel):
    expected_updated_at: str = Field(min_length=20, max_length=80)
    instruction: str = Field(min_length=1, max_length=2000)
    status: Literal["draft", "queued"]


class ChatRequest(BaseModel):
    message: str = Field(default="", max_length=10000)
    model: str | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=8)


class SeriesCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    logline: str = Field(default="", max_length=3000)
    genre: str = Field(default="", max_length=300)
    world_setting: str = Field(default="", max_length=5000)
    central_theme: str = Field(default="", max_length=2000)
    season_arc: str = Field(default="", max_length=5000)
    character_arcs: str = Field(default="", max_length=5000)
    ending: str = Field(default="", max_length=3000)
    tone: str = Field(default="", max_length=1000)
    content_boundaries: str = Field(default="", max_length=2000)
    visual_style: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=5000)


class SeriesUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    logline: str | None = Field(default=None, max_length=3000)
    genre: str | None = Field(default=None, max_length=300)
    world_setting: str | None = Field(default=None, max_length=5000)
    central_theme: str | None = Field(default=None, max_length=2000)
    season_arc: str | None = Field(default=None, max_length=5000)
    character_arcs: str | None = Field(default=None, max_length=5000)
    ending: str | None = Field(default=None, max_length=3000)
    tone: str | None = Field(default=None, max_length=1000)
    content_boundaries: str | None = Field(default=None, max_length=2000)
    visual_style: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=5000)
    archived: bool | None = None


class SeriesContinuityCreate(BaseModel):
    kind: Literal["fact", "event", "relationship", "clue", "open_thread", "constraint"]
    summary: str = Field(min_length=1, max_length=1200)
    status: Literal["confirmed", "open", "resolved", "archived"] = "confirmed"
    source_project_id: str | None = Field(default=None, max_length=64)
    source_stage: Literal["script", "prompt", "storyboard", "scenes"] | None = None
    source_excerpt: str | None = Field(default=None, max_length=1000)


class SeriesContinuityUpdate(BaseModel):
    summary: str | None = Field(default=None, min_length=1, max_length=1200)
    status: Literal["confirmed", "open", "resolved", "archived"] | None = None


class SeriesAssetCreate(BaseModel):
    kind: Literal["character", "location", "prop"]
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=3000)
    visual_prompt: str = Field(default="", max_length=3000)
    continuity_notes: str = Field(default="", max_length=3000)


class SeriesAssetUpdate(BaseModel):
    kind: Literal["character", "location", "prop"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=3000)
    visual_prompt: str | None = Field(default=None, max_length=3000)
    continuity_notes: str | None = Field(default=None, max_length=3000)
    archived: bool | None = None


class StorageCleanupRequest(BaseModel):
    confirm: bool = False
    attachment_ids: list[str] = Field(default_factory=list, max_length=1000)
    storage_keys: list[str] = Field(default_factory=list, max_length=1000)


class MediaCleanupRequest(BaseModel):
    names: list[str] = Field(default_factory=list, max_length=5000)
