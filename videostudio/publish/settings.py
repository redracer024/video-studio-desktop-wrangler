"""Local publishing settings (chunk size, quota guard, defaults).

Stored as JSON next to the app configuration — never in the catalogue database, so publishing a
backup of the library cannot carry machine-specific API limits, and never containing secrets.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..paths import config_dir
from .types import DEFAULT_CATEGORY, DEFAULT_DAILY_QUOTA, DEFAULT_DAILY_UPLOAD_LIMIT, dedupe_tags
from .uploader import DEFAULT_CHUNK_SIZE, MAX_CHUNK_SIZE, MIN_CHUNK_SIZE, normalize_chunk_size

SETTINGS_FILE = "publish-settings.json"


@dataclass
class PublishSettings:
    chunk_size: int = DEFAULT_CHUNK_SIZE
    daily_quota_units: int = DEFAULT_DAILY_QUOTA
    daily_upload_limit: int = DEFAULT_DAILY_UPLOAD_LIMIT
    default_visibility: str = "private"
    default_category: str = DEFAULT_CATEGORY
    default_tags: list[str] = field(default_factory=list)
    poll_processing: bool = True
    client_config_path: str = ""
    last_channel_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_size": self.chunk_size,
            "daily_quota_units": self.daily_quota_units,
            "daily_upload_limit": self.daily_upload_limit,
            "default_visibility": self.default_visibility,
            "default_category": self.default_category,
            "default_tags": list(self.default_tags),
            "poll_processing": self.poll_processing,
            "client_config_path": self.client_config_path,
            "last_channel_id": self.last_channel_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PublishSettings":
        settings = cls()
        try:
            settings.chunk_size = normalize_chunk_size(int(data.get("chunk_size") or DEFAULT_CHUNK_SIZE))
        except (TypeError, ValueError):
            settings.chunk_size = DEFAULT_CHUNK_SIZE
        try:
            settings.daily_quota_units = max(0, int(data.get("daily_quota_units") or DEFAULT_DAILY_QUOTA))
        except (TypeError, ValueError):
            settings.daily_quota_units = DEFAULT_DAILY_QUOTA
        try:
            settings.daily_upload_limit = max(
                0, int(data.get("daily_upload_limit") or DEFAULT_DAILY_UPLOAD_LIMIT)
            )
        except (TypeError, ValueError):
            settings.daily_upload_limit = DEFAULT_DAILY_UPLOAD_LIMIT
        visibility = str(data.get("default_visibility") or "private")
        settings.default_visibility = visibility if visibility in ("private", "unlisted", "public") else "private"
        settings.default_category = str(data.get("default_category") or DEFAULT_CATEGORY)
        settings.default_tags = dedupe_tags(data.get("default_tags") or [])
        settings.poll_processing = bool(data.get("poll_processing", True))
        settings.client_config_path = str(data.get("client_config_path") or "")
        settings.last_channel_id = str(data.get("last_channel_id") or "")
        return settings


def settings_path(path: Path | None = None) -> Path:
    return path or (config_dir() / SETTINGS_FILE)


def load(path: Path | None = None) -> PublishSettings:
    target = settings_path(path)
    if not target.is_file():
        return PublishSettings()
    try:
        data = json.loads(target.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return PublishSettings()
    return PublishSettings.from_dict(data if isinstance(data, dict) else {})


def save(settings: PublishSettings, path: Path | None = None) -> Path:
    target = settings_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
    temp.replace(target)
    return target


def chunk_bounds() -> tuple[int, int]:
    return MIN_CHUNK_SIZE, MAX_CHUNK_SIZE
