"""BodySignal website integration for handbook clips.

Video Studio never writes to the website database directly. It submits a media
registration to the authenticated studio API (``POST /api/studio/handbook-media/register``),
and the website validates the handbook/chapter relationship against its own
guide registry before accepting the association. Uploading a file to R2 and
publishing it on the website are separate, explicit steps.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import r2 as r2_config


class WebsiteError(RuntimeError):
    pass


@dataclass
class Registration:
    clip_id: str
    pattern_slug: str
    handbook: str  # "brutal" | "recovery"
    chapter: int
    r2_key: str
    version: int | None = None
    task_id: str = ""
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    editorial_status: str = ""


def _base_url(settings: r2_config.R2Settings) -> str:
    base = (settings.backend_url or "").strip().rstrip("/")
    if not base:
        raise WebsiteError("Backend URL is missing. Set it under Settings → Cloudflare R2.")
    return base


def _request(base: str, token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - configured backend URL
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise WebsiteError(f"website rejected the request ({exc.code}): {detail}") from exc
    except OSError as exc:
        raise WebsiteError(f"could not reach the website backend: {exc}") from exc
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise WebsiteError(f"website returned a non-JSON response: {body[:200]}") from exc
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def register_clip(
    settings: r2_config.R2Settings,
    token: str,
    registration: Registration,
) -> dict[str, Any]:
    """Submit one clip for website association. Raises WebsiteError on failure."""
    ref = r2_config.parse_handbook_filename(registration.r2_key)
    if ref is None:
        raise WebsiteError(f"R2 key does not carry a recognizable handbook destination: {registration.r2_key}")
    if ref.pattern_slug != registration.pattern_slug or ref.handbook != registration.handbook or ref.chapter != registration.chapter:
        raise WebsiteError(
            "R2 key destination does not match the claimed handbook: "
            f"key says {ref.pattern_slug}/{ref.handbook}/ch.{ref.chapter}, "
            f"claim is {registration.pattern_slug}/{registration.handbook}/ch.{registration.chapter}. "
            "Brutal and Recovery clips must never be interchanged."
        )
    if not token:
        raise WebsiteError("Backend token is missing. Set it under Settings → Cloudflare R2.")
    return _request(_base_url(settings), token, "POST", "/api/studio/handbook-media/register", {
        "clip_id": registration.clip_id,
        "pattern_slug": registration.pattern_slug,
        "handbook": registration.handbook,
        "chapter": registration.chapter,
        "version": registration.version,
        "r2_key": registration.r2_key,
        "task_id": registration.task_id,
        "duration_s": registration.duration_s,
        "width": registration.width,
        "height": registration.height,
        "editorial_status": registration.editorial_status,
    })


def set_publication(
    settings: r2_config.R2Settings,
    token: str,
    *,
    pattern_slug: str,
    handbook: str,
    chapter: int,
    published: bool,
) -> dict[str, Any]:
    if not token:
        raise WebsiteError("Backend token is missing. Set it under Settings → Cloudflare R2.")
    return _request(_base_url(settings), token, "POST", "/api/studio/handbook-media/publication", {
        "pattern_slug": pattern_slug,
        "handbook": handbook,
        "chapter": chapter,
        "published": published,
    })


def coverage(
    settings: r2_config.R2Settings,
    token: str,
    *,
    pattern_slug: str,
) -> dict[str, Any]:
    from urllib.parse import quote

    if not token:
        raise WebsiteError("Backend token is missing. Set it under Settings → Cloudflare R2.")
    return _request(
        _base_url(settings), token, "GET",
        f"/api/studio/handbook-media/coverage?pattern={quote(pattern_slug)}",
    )
