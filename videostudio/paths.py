"""Filesystem locations and external-binary discovery."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import APP_SLUG


def _xdg(env: str, default: str) -> Path:
    value = os.environ.get(env, "").strip()
    return Path(value) if value else Path.home() / default


def data_dir() -> Path:
    """Where the catalog database and app-owned artifacts live."""
    override = os.environ.get("VIDEO_STUDIO_DATA_DIR", "").strip()
    return Path(override) if override else _xdg("XDG_DATA_HOME", ".local/share") / APP_SLUG


def config_dir() -> Path:
    override = os.environ.get("VIDEO_STUDIO_CONFIG_DIR", "").strip()
    return Path(override) if override else _xdg("XDG_CONFIG_HOME", ".config") / APP_SLUG


def cache_dir() -> Path:
    override = os.environ.get("VIDEO_STUDIO_CACHE_DIR", "").strip()
    return Path(override) if override else _xdg("XDG_CACHE_HOME", ".cache") / APP_SLUG


def default_db_path() -> Path:
    return data_dir() / "library.sqlite3"


def default_render_dir() -> Path:
    return data_dir() / "renders"


def thumbnail_dir() -> Path:
    return cache_dir() / "thumbnails"


def ensure_app_dirs() -> None:
    for path in (data_dir(), config_dir(), cache_dir(), default_render_dir(), thumbnail_dir()):
        path.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffprobe: str

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe)


def find_tool(name: str) -> str:
    """Resolve an external binary, honouring explicit *_BIN environment overrides."""
    override = os.environ.get(f"VIDEO_STUDIO_{name.upper()}_BIN", "").strip()
    if override:
        return override
    found = shutil.which(name)
    if found:
        return found
    # Common per-user install locations (the batch scripts on this machine use ~/bin).
    for candidate in (Path.home() / "bin" / name, Path("/usr/local/bin") / name, Path("/usr/bin") / name):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def toolchain() -> Toolchain:
    return Toolchain(ffmpeg=find_tool("ffmpeg"), ffprobe=find_tool("ffprobe"))


def require_toolchain() -> Toolchain:
    tc = toolchain()
    missing = [name for name, path in (("ffmpeg", tc.ffmpeg), ("ffprobe", tc.ffprobe)) if not path]
    if missing:
        raise RuntimeError(
            "Missing required tool(s): "
            + ", ".join(missing)
            + ". Install ffmpeg or set VIDEO_STUDIO_FFMPEG_BIN / VIDEO_STUDIO_FFPROBE_BIN."
        )
    return tc
