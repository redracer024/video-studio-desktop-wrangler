"""Resolve a playable URL for a remote R2 object, and explain failures honestly.

The app used to build a preview URL by concatenating the configured "public base" with the key.
When that base was a Cloudflare *API* host (``api.cloudflare.com/client/v4``) or the authenticated
S3 endpoint, the player was handed a URL that can never serve bytes — the "Could not open file"
symptom. This module refuses those hosts, prefers a real public delivery domain when one is
configured, and otherwise signs a short-lived GET URL for the private bucket with the same
credentials the rest of the R2 integration uses.

Secret keys never appear here: a presigned URL is returned to the player, and anything written to
the interface is redacted by :func:`redact_url`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from . import r2 as r2_config

#: Longest lifetime we hand out for a signed GET; short-lived by design.
MAX_PRESIGN_S = 3600
DEFAULT_PRESIGN_S = 900

#: HTTP statuses with a precise, actionable meaning.
STATUS_KINDS = {
    400: "invalid-url",
    401: "access-denied",
    403: "access-denied",
    404: "missing",
    410: "missing",
    416: "invalid-url",
    429: "network",
}


class PlaybackError(RuntimeError):
    """A remote source that cannot be played, with a stable ``kind`` for tests and messages."""

    def __init__(self, kind: str, message: str, *, detail: str = "", key: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.detail = detail
        self.key = key

    def user_message(self) -> str:
        base = self.message
        return f"{base}\n{self.detail}" if self.detail else base


@dataclass(frozen=True)
class PlaybackSource:
    url: str
    kind: str  # "public" | "presigned"
    key: str = ""
    expires_s: int = 0
    warning: str = ""

    @property
    def label(self) -> str:
        if self.kind == "presigned":
            return f"presigned GET (private bucket, valid {max(1, self.expires_s // 60)} min)"
        return "public delivery domain"

    @property
    def safe_url(self) -> str:
        return redact_url(self.url)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    kind: str = ""  # missing | access-denied | invalid-url | network | unsupported
    message: str = ""
    status: int = 0
    content_type: str = ""


# ---------------------------------------------------------------------- public base validation
def public_base_problem(base: str) -> str:
    """Why ``base`` cannot be used as a public media base ('' when it can).

    A public base must be an http(s) delivery origin — an ``r2.dev`` development URL or a custom
    domain. Cloudflare's API and S3 endpoints are rejected explicitly instead of producing a URL
    that only fails later inside the media player.
    """
    text = (base or "").strip()
    if not text:
        return "no public base URL is configured"
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "the public base URL is not an http(s) URL"
    if "/client/v4" in (parsed.path or "") or "api.cloudflare.com" in text.lower():
        return "the public base URL points at the Cloudflare API, which never serves video bytes"
    if r2_config.is_api_host(text):
        return "the public base URL points at an R2 S3 endpoint, which requires signed requests"
    return ""


def normalise_public_base(base: str) -> str:
    """The usable public base, or '' when the value is not a delivery URL."""
    if public_base_problem(base):
        return ""
    return base.strip().rstrip("/")


# ---------------------------------------------------------------------- resolution
def resolve_playback_source(
    settings: r2_config.R2Settings,
    key: str,
    *,
    client: r2_config.R2Client | None = None,
    expires_s: int = DEFAULT_PRESIGN_S,
) -> PlaybackSource:
    """Return a URL that can actually serve ``key``.

    Prefers a validated public delivery base (no signing, works for public buckets). Otherwise
    signs a short-lived GET with the configured credentials. Raising :class:`PlaybackError` with a
    specific kind is better than handing the player a URL that cannot work.
    """
    clean = (key or "").strip().lstrip("/")
    if not clean:
        raise PlaybackError("no-key", "Select a remote object first.")
    problem = public_base_problem(settings.public_base or "")
    if not problem:
        base = normalise_public_base(settings.public_base)
        return PlaybackSource(url=r2_config.public_url(base, clean), kind="public", key=clean)
    warning = problem
    if not settings.bucket:
        raise PlaybackError(
            "invalid-url",
            "No public playback URL is available for this object.",
            detail=f"{warning}. Configure an R2 public domain or a bucket with credentials.",
            key=clean,
        )
    expires = max(60, min(MAX_PRESIGN_S, int(expires_s or DEFAULT_PRESIGN_S)))
    try:
        signer = client or r2_config.R2Client(settings)
        url = signer.presigned_get_url(clean, expires_s=expires)
    except Exception as exc:  # noqa: BLE001 - map every signing failure to a clear message
        raise PlaybackError(
            "no-credentials",
            "This object is in a private bucket and a signed URL could not be created.",
            detail=f"{warning}. Signing failed: {type(exc).__name__}: {str(exc)[:200]}",
            key=clean,
        ) from exc
    if not url:
        raise PlaybackError(
            "no-credentials",
            "This object is in a private bucket and a signed URL could not be created.",
            detail=warning,
            key=clean,
        )
    return PlaybackSource(url=url, kind="presigned", key=clean, expires_s=expires, warning=warning)


# ---------------------------------------------------------------------- probing
def redact_url(url: str) -> str:
    """Drop the query string (which carries signature material) from a URL for display."""
    parsed = urlparse(url or "")
    if not parsed.netloc:
        return url or ""
    path = parsed.path or ""
    suffix = "?…" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{suffix}"


def classify_status(status: int) -> tuple[str, str]:
    kind = STATUS_KINDS.get(int(status), "network" if status >= 500 or status == 0 else "invalid-url")
    if kind == "missing":
        return kind, "The object no longer exists at that key (404)."
    if kind == "access-denied":
        return kind, "Access was denied (403/401). The bucket is private, or the URL has expired."
    if kind == "invalid-url":
        return kind, f"The storage service rejected the request (HTTP {status})."
    return kind, f"The storage service returned HTTP {status}."


def probe_url(url: str, *, timeout: float = 8.0, opener=None) -> ProbeResult:
    """Request the first bytes of a media URL and classify the outcome.

    A 2xx/206 with a video content type means the URL is usable. Everything else becomes a
    specific kind, so the UI can distinguish a deleted object from an expired signature, a bad
    URL or a network problem — and no preview is ever called "verified" before it plays.
    """
    if not url:
        return ProbeResult(ok=False, kind="invalid-url", message="There is no URL to open.")
    if not url.lower().startswith(("http://", "https://")):
        return ProbeResult(ok=False, kind="invalid-url", message="The URL is not an http(s) URL.")
    request = Request(url, headers={"Range": "bytes=0-1", "Accept": "video/*,*/*"})
    try:
        response = (opener or urlopen)(request, timeout=timeout)
        try:
            status = int(getattr(response, "status", 0) or 0)
            content_type = str(response.headers.get("Content-Type", "") if response.headers else "")
            response.read(2)
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    except HTTPError as exc:
        kind, message = classify_status(int(exc.code or 0))
        return ProbeResult(ok=False, kind=kind, message=message, status=int(exc.code or 0))
    except URLError as exc:
        reason = getattr(exc, "reason", exc)
        return ProbeResult(
            ok=False,
            kind="network",
            message=f"Could not reach the storage service: {str(reason)[:200]}",
        )
    except (TimeoutError, OSError) as exc:
        return ProbeResult(
            ok=False, kind="network", message=f"The request failed: {type(exc).__name__}: {str(exc)[:160]}"
        )
    if status and status not in (200, 206):
        kind, message = classify_status(status)
        return ProbeResult(ok=False, kind=kind, message=message, status=status)
    lowered = content_type.lower()
    if lowered.startswith("text/") or "xml" in lowered or "json" in lowered:
        return ProbeResult(
            ok=False,
            kind="invalid-url",
            message="The URL returned a text/XML response instead of video (it is not a media URL).",
            status=status,
            content_type=content_type,
        )
    if lowered and not (lowered.startswith("video/") or lowered == "application/octet-stream"):
        return ProbeResult(
            ok=False,
            kind="unsupported",
            message=f"The server returned {content_type or 'an unknown type'} instead of video.",
            status=status,
            content_type=content_type,
        )
    return ProbeResult(ok=True, status=status, content_type=content_type)


ADVICE = {
    "missing": "The object is not in the bucket at this key. Refresh the prefix listing to confirm.",
    "access-denied": "The bucket is private and this request was not authorised. A fresh signed URL is needed; bucket permissions were not changed.",
    "invalid-url": "This URL cannot serve media. Set a real R2 public domain under Settings (or configure credentials for signed playback).",
    "no-credentials": "Add the R2 credentials (access key ID and secret) under Settings so a signed GET URL can be created.",
    "network": "The storage service could not be reached. Check the network connection and retry.",
    "unsupported": "The server did not return a video stream. The object may not be a playable video file.",
    "no-key": "Select a remote object first.",
}


def failure_advice(kind: str) -> str:
    return ADVICE.get(kind, "Playback failed. See the details for the exact response.")


def describe_candidate_failure(candidate: Any) -> str:
    """Human summary for a coverage candidate whose media is not locally available."""
    key = getattr(candidate, "key", "") or ""
    local = getattr(candidate, "local_path", "") or ""
    if local:
        return f"local file missing: {local}"
    if key:
        return f"remote object: {key}"
    return "no media recorded for this candidate"


__all__ = [
    "DEFAULT_PRESIGN_S",
    "MAX_PRESIGN_S",
    "PlaybackError",
    "PlaybackSource",
    "ProbeResult",
    "classify_status",
    "describe_candidate_failure",
    "failure_advice",
    "normalise_public_base",
    "probe_url",
    "public_base_problem",
    "redact_url",
    "resolve_playback_source",
]
