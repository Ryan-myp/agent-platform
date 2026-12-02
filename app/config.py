from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from app.providers.catalog import ModelCatalog, ModelProfile, env_api_keys

ROOT = Path(__file__).resolve().parent.parent


def _int_env(name: str, default: int) -> int:
    value = os.getenv(name, str(default))
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be an integer; received {value!r}.") from error


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{name} must be a boolean; received {value!r}.")


@dataclass(frozen=True)
class Settings:
    database_path: Path
    model_catalog_path: Path
    model_catalog: ModelCatalog
    api_keys: dict[str, str]
    model_credentials: dict[str, str] = field(default_factory=dict)
    media_generation_daily_limit: int = 0
    video_job_timeout_seconds: int = 300
    video_job_lease_seconds: int = 900
    backup_dir: Path | None = None
    backup_interval_hours: int = 0
    backup_retention: int = 7
    sandbox_enabled: bool = False
    sandbox_timeout_seconds: int = 20
    sandbox_memory_mb: int = 256

    @classmethod
    def from_env(cls) -> "Settings":
        catalog_path = Path(os.getenv("MODEL_CATALOG_PATH", str(ROOT / "config" / "models.json")))
        catalog = ModelCatalog.load(catalog_path)
        database_path = Path(os.getenv("DATABASE_PATH", "data/agent-platform.db"))
        return cls(
            database_path=database_path,
            model_catalog_path=catalog_path,
            model_catalog=catalog,
            api_keys=env_api_keys(catalog),
            media_generation_daily_limit=max(0, _int_env("MEDIA_GENERATION_DAILY_LIMIT", 0)),
            video_job_timeout_seconds=max(60, _int_env("VIDEO_JOB_TIMEOUT_SECONDS", 300)),
            video_job_lease_seconds=max(60, _int_env("VIDEO_JOB_LEASE_SECONDS", 900)),
            backup_dir=Path(os.getenv("BACKUP_DIR", str(database_path.parent / "backups"))),
            backup_interval_hours=max(0, _int_env("BACKUP_INTERVAL_HOURS", 24)),
            backup_retention=max(1, _int_env("BACKUP_RETENTION", 7)),
            sandbox_enabled=_bool_env("AGENT_KERN_SANDBOX_ENABLED", False),
            sandbox_timeout_seconds=max(1, min(_int_env("AGENT_KERN_SANDBOX_TIMEOUT_SECONDS", 20), 60)),
            sandbox_memory_mb=max(64, min(_int_env("AGENT_KERN_SANDBOX_MEMORY_MB", 256), 2048)),
        )

    def api_key(self, env_name: str) -> str:
        return self.api_keys.get(env_name, "")

    def api_key_for(self, profile: ModelProfile) -> str:
        return self.model_credentials.get(profile.id) or self.api_key(profile.api_key_env)

    def profile_is_configured(self, profile: ModelProfile) -> bool:
        return profile.is_configured(self.api_keys, self.model_credentials)
