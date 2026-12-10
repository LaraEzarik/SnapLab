from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

SECONDS_PER_DAY = 86_400


def _parse_bool(value: str, default: bool = False) -> bool:
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_origins(value: str) -> List[str]:
    if not value:
        return ["*"]
    origins = [item.strip() for item in value.split(",") if item.strip()]
    return origins or ["*"]


def _resolve_ttl_seconds(seconds_env: str, days_env: str, default_days: int) -> int:
    raw_seconds = os.getenv(seconds_env)
    if raw_seconds is not None and raw_seconds.strip():
        return int(raw_seconds)
    raw_days = os.getenv(days_env)
    days = int(raw_days) if raw_days is not None and raw_days.strip() else default_days
    return days * SECONDS_PER_DAY


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables."""

    media_dir: Path = Path("data/media")
    database_path: Path = Path("data/snaplab.db")
    default_ttl_seconds: int = 3 * SECONDS_PER_DAY  # 3 days
    min_ttl_seconds: int = 1 * SECONDS_PER_DAY      # 1 day
    max_ttl_seconds: int = 30 * SECONDS_PER_DAY     # 30 days
    max_upload_bytes: int = 10 * 1024 * 1024        # 10 MiB
    max_queue_size: int = 50
    cors_origins: List[str] = field(default_factory=lambda: ["*"])
    debug: bool = False
    admin_username: str = "admin"
    admin_password: str = "changeme"
    auth_secret: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    admin_session_ttl_seconds: int = 7 * SECONDS_PER_DAY

    @classmethod
    def from_env(cls) -> "Settings":
        media_dir = os.getenv("SNAPLAB_MEDIA_DIR") or os.getenv("SNAPLAB_UPLOAD_DIR") or "data/media"
        auth_secret = os.getenv("SNAPLAB_AUTH_SECRET") or secrets.token_urlsafe(32)
        return cls(
            media_dir=Path(media_dir),
            database_path=Path(os.getenv("SNAPLAB_DB_PATH", "data/snaplab.db")),
            default_ttl_seconds=_resolve_ttl_seconds(
                "SNAPLAB_DEFAULT_TTL_SECONDS", "SNAPLAB_DEFAULT_TTL_DAYS", 3
            ),
            min_ttl_seconds=_resolve_ttl_seconds(
                "SNAPLAB_MIN_TTL_SECONDS", "SNAPLAB_MIN_TTL_DAYS", 1
            ),
            max_ttl_seconds=_resolve_ttl_seconds(
                "SNAPLAB_MAX_TTL_SECONDS", "SNAPLAB_MAX_TTL_DAYS", 30
            ),
            max_upload_bytes=int(os.getenv("SNAPLAB_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))),
            max_queue_size=int(os.getenv("SNAPLAB_MAX_QUEUE_SIZE", "50")),
            cors_origins=_parse_origins(os.getenv("SNAPLAB_CORS_ORIGINS", "*")),
            debug=_parse_bool(os.getenv("SNAPLAB_DEBUG", "false")),
            admin_username=os.getenv("SNAPLAB_ADMIN_USERNAME", "admin"),
            admin_password=os.getenv("SNAPLAB_ADMIN_PASSWORD", "changeme"),
            auth_secret=auth_secret,
            admin_session_ttl_seconds=int(
                os.getenv("SNAPLAB_ADMIN_SESSION_TTL_SECONDS", str(7 * SECONDS_PER_DAY))
            ),
        )
