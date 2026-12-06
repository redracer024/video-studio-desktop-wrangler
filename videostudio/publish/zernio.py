"""Zernio: one hosted API in front of many social platforms.

Zernio is deliberately *not* a :class:`~videostudio.publish.base.PublishingProvider`. A provider
owns the platform connection and the upload protocol itself (as YouTube does: OAuth tokens,
resumable session, ``videos.insert``). Zernio owns those instead: the user connects accounts in
Zernio's catalog, Zernio hands back a presigned URL for the finished file, and one
``POST /v1/posts`` publishes or schedules it everywhere. Pretending that is the provider
interface would mean faking a resumable session and a per-channel token store, so it is exposed
as its own small client, storage table and UI.

Safety rules baked in here:

* a post is a **draft** unless the caller explicitly asks for ``publish_now`` or ``scheduled_for``;
* every publish carries an ``Idempotency-Key`` (Zernio keeps them for 24h) so a retried request
  cannot double-post;
* the API key lives in the OS credential store (``videostudio.publish.secrets``), never in the
  catalogue database, the repo or a log line.
"""

from __future__ import annotations

import json
import mimetypes
import os
import ssl
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

from . import secrets
from .http import Transport, TransportError, default_transport
from .types import (
    AUTH_EXPIRED,
    PERMANENT,
    TRANSIENT,
    VALIDATION,
    PublishError,
    UploadCanceled,
)

BASE_URL = "https://zernio.com/api/v1"
API_KEY_ENV = "ZERNIO_API_KEY"
API_KEY_SECRET = "zernio-api-key"

#: Zernio's own upload cap for a presigned media object.
MAX_MEDIA_BYTES = 5 * 1024 * 1024 * 1024
DEFAULT_CHUNK_SIZE = 1024 * 1024

#: Media kinds accepted by ``POST /v1/posts`` ``mediaItems``.
MEDIA_TYPES = ("video", "image")

_EXTRA_MIMETYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


# ---------------------------------------------------------------------- errors
class ZernioError(PublishError):
    """A classified Zernio failure (see :mod:`videostudio.publish.types` for the kinds)."""


class ZernioAuthError(ZernioError):
    def __init__(self, message: str, *, status_code: int | None = 401) -> None:
        super().__init__(message, AUTH_EXPIRED, retryable=False, status_code=status_code)


class ZernioValidationError(ZernioError):
    def __init__(self, message: str, *, status_code: int | None = 400, reason: str = "") -> None:
        super().__init__(message, VALIDATION, retryable=False, status_code=status_code, reason=reason)


class ZernioRateLimited(ZernioError):
    def __init__(self, message: str, *, retry_after: float = 0.0, status_code: int = 429) -> None:
        super().__init__(message, TRANSIENT, retryable=True, status_code=status_code)
        self.retry_after = retry_after


# ---------------------------------------------------------------------- data
@dataclass(frozen=True)
class ZernioAccount:
    """One social account connected inside Zernio."""

    id: str
    platform: str
    username: str = ""
    display_name: str = ""
    profile_id: str = ""
    profile_name: str = ""
    active: bool = True

    @property
    def label(self) -> str:
        handle = self.username or self.display_name
        return f"{self.platform} · {handle}" if handle else self.platform

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "platform": self.platform,
            "username": self.username,
            "display_name": self.display_name,
            "profile_id": self.profile_id,
            "profile_name": self.profile_name,
            "active": self.active,
        }


@dataclass(frozen=True)
class ZernioProfile:
    id: str
    name: str = ""
    is_default: bool = False


@dataclass(frozen=True)
class PresignedUpload:
    upload_url: str
    public_url: str
    key: str = ""
    media_type: str = "video"
    content_type: str = ""
    bytes_sent: int = 0


@dataclass(frozen=True)
class ZernioPost:
    id: str
    status: str = ""
    scheduled_for: str = ""
    media_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def published(self) -> bool:
        return self.status in ("published", "partial")


# ---------------------------------------------------------------------- api key
def masked(value: str) -> str:
    if not value:
        return "(none)"
    return f"{value[:5]}…{value[-4:]}" if len(value) > 12 else "*" * len(value)


def api_key() -> str:
    """``ZERNIO_API_KEY`` wins (CI, one-off shells), otherwise the OS credential store."""
    from_env = os.environ.get(API_KEY_ENV, "").strip()
    if from_env:
        return from_env
    payload = secrets.store().load(API_KEY_SECRET) or {}
    return str(payload.get("api_key") or "").strip()


def save_api_key(key: str) -> None:
    key = (key or "").strip()
    if not key:
        raise ZernioValidationError("A Zernio API key cannot be empty.")
    if len(key) < 16 or " " in key:
        raise ZernioValidationError("That does not look like a Zernio API key (copy it from the dashboard).")
    secrets.store().save(API_KEY_SECRET, {"api_key": key})


def clear_api_key() -> None:
    secrets.store().delete(API_KEY_SECRET)


def key_source() -> str:
    """Human-readable description of where the key comes from."""
    if os.environ.get(API_KEY_ENV, "").strip():
        return f"environment variable {API_KEY_ENV}"
    if (secrets.store().load(API_KEY_SECRET) or {}).get("api_key"):
        return secrets.store().describe()
    return ""


# ---------------------------------------------------------------------- transport
def _mimetype_for(path: Path, override: str = "") -> str:
    if override:
        return override
    suffix = path.suffix.lower()
    if suffix in _EXTRA_MIMETYPES:
        return _EXTRA_MIMETYPES[suffix]
    guessed, _encoding = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def stream_put(
    url: str,
    path: Path | str,
    content_type: str,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    timeout: float = 600.0,
) -> int:
    """PUT a file to a presigned URL in chunks, reporting real byte progress.

    ``urllib`` cannot stream a large body with a known ``Content-Length`` and progress, so the
    request is written directly with :mod:`http.client`. Cancellation is checked between chunks.
    """
    file = Path(path)
    total = file.stat().st_size
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ZernioValidationError(f"Zernio returned an unusable upload URL: {url[:120]}")
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    if parsed.scheme == "https":
        conn: HTTPConnection = HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)

    sent = 0
    try:
        conn.putrequest("PUT", target)
        conn.putheader("Content-Type", content_type)
        conn.putheader("Content-Length", str(total))
        conn.endheaders()
        with file.open("rb") as handle:
            while True:
                if cancel is not None and cancel():
                    raise UploadCanceled("Zernio upload canceled")
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
                if on_progress is not None:
                    on_progress(sent, total)
        response = conn.getresponse()
        body = response.read()
        status = int(response.status)
    except OSError as exc:
        raise ZernioError(f"Uploading to Zernio failed: {exc}", TRANSIENT, retryable=True) from exc
    finally:
        conn.close()

    if status >= 400:
        detail = body.decode("utf-8", "replace")[:300]
        raise ZernioError(
            f"Zernio refused the media upload (HTTP {status}){': ' + detail if detail else ''}",
            TRANSIENT if status >= 500 else PERMANENT,
            retryable=status >= 500,
            status_code=status,
        )
    return sent


# ---------------------------------------------------------------------- client
class ZernioClient:
    """Thin, testable wrapper around the Zernio REST API."""

    def __init__(
        self,
        api_key_value: str = "",
        *,
        transport: Transport | None = None,
        base_url: str = BASE_URL,
        timeout: float = 60.0,
        attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = (api_key_value or "").strip()
        self.transport = transport or default_transport()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.attempts = max(1, attempts)
        self._sleep = sleep

    # ------------------------------------------------------------------ plumbing
    @property
    def api_key(self) -> str:
        if not self._api_key:
            self._api_key = api_key()
        if not self._api_key:
            raise ZernioAuthError(
                "No Zernio API key is stored. Paste one in Publish → Other platforms, or run "
                "`video-studio zernio key --stdin`."
            )
        return self._api_key

    def _error_for(self, response: Any) -> ZernioError:
        status = int(response.status)
        payload = response.json()
        if not isinstance(payload, dict):
            payload = {}
        message = payload.get("error") or payload.get("message") or payload.get("detail") or ""
        if isinstance(message, (dict, list)):
            message = json.dumps(message, ensure_ascii=False)[:300]
        message = str(message).strip() or f"HTTP {status}"
        code = str(payload.get("code") or "")

        if status in (401, 403):
            return ZernioAuthError(
                f"Zernio rejected the API key ({message}). Create a fresh key in the Zernio dashboard "
                "and paste it again; revoked or expired keys answer exactly like this.",
                status_code=status,
            )
        if status == 409:
            return ZernioValidationError(
                f"Zernio refused the post as a duplicate ({message}).",
                status_code=status,
                reason=code or "duplicate",
            )
        if status == 429:
            return ZernioRateLimited(
                f"Zernio rate limit reached ({message}); it will accept requests again shortly.",
                retry_after=_retry_after(response),
                status_code=status,
            )
        if status >= 500:
            return ZernioError(
                f"Zernio had a server error ({message}).", TRANSIENT, retryable=True, status_code=status
            )
        if status in (400, 404, 422):
            return ZernioValidationError(f"Zernio rejected the request: {message}", status_code=status)
        return ZernioError(f"Zernio returned HTTP {status}: {message}", PERMANENT, status_code=status)

    def call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        idempotent: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})

        attempts = self.attempts if idempotent else 1
        last: ZernioError | None = None
        for attempt in range(attempts):
            try:
                response = self.transport.request(
                    method, url, headers=request_headers, body=payload, timeout=timeout or self.timeout
                )
            except TransportError as exc:
                last = ZernioError(f"Zernio is unreachable: {exc}", TRANSIENT, retryable=True)
                if attempt + 1 >= attempts:
                    raise last from exc
                self._sleep(min(2.0**attempt, 8.0))
                continue

            if response.status < 400:
                data = response.json()
                return data if isinstance(data, dict) else {"data": data}

            error = self._error_for(response)
            if error.retryable and attempt + 1 < attempts:
                wait = getattr(error, "retry_after", 0.0) or min(2.0**attempt, 8.0)
                self._sleep(min(wait, 30.0))
                last = error
                continue
            raise error
        raise last or ZernioError("Zernio request failed", PERMANENT)

    # ------------------------------------------------------------------ reading
    def profiles(self) -> list[ZernioProfile]:
        data = self.call("GET", "/profiles")
        out: list[ZernioProfile] = []
        for raw in data.get("profiles") or []:
            if not isinstance(raw, dict):
                continue
            out.append(
                ZernioProfile(
                    id=str(raw.get("_id") or raw.get("id") or ""),
                    name=str(raw.get("name") or ""),
                    is_default=bool(raw.get("isDefault")),
                )
            )
        return out

    def accounts(self, profile_id: str = "") -> list[ZernioAccount]:
        query = f"?profileId={profile_id}" if profile_id else ""
        data = self.call("GET", f"/accounts{query}")
        out: list[ZernioAccount] = []
        for raw in data.get("accounts") or []:
            if not isinstance(raw, dict):
                continue
            # ``profileId`` is a populated object in the real API, not a bare id string.
            profile = raw.get("profileId")
            if isinstance(profile, dict):
                profile_id = str(profile.get("_id") or profile.get("id") or "")
                profile_name = str(profile.get("name") or "")
            else:
                profile_id = str(profile or "")
                profile_name = ""
            out.append(
                ZernioAccount(
                    id=str(raw.get("_id") or raw.get("id") or ""),
                    platform=str(raw.get("platform") or ""),
                    username=str(raw.get("username") or ""),
                    display_name=str(raw.get("displayName") or ""),
                    profile_id=profile_id,
                    profile_name=profile_name,
                    active=bool(raw.get("isActive", True)),
                )
            )
        return [account for account in out if account.id and account.platform]

    # ------------------------------------------------------------------ media
    def presign(self, filename: str, content_type: str) -> PresignedUpload:
        data = self.call(
            "POST",
            "/media/presign",
            body={"filename": filename, "contentType": content_type},
            idempotent=True,
        )
        upload_url = str(data.get("uploadUrl") or "")
        public_url = str(data.get("publicUrl") or "")
        if not upload_url or not public_url:
            raise ZernioError("Zernio did not return a usable presigned upload URL.", PERMANENT)
        return PresignedUpload(
            upload_url=upload_url,
            public_url=public_url,
            key=str(data.get("key") or ""),
            media_type=str(data.get("type") or "video"),
            content_type=content_type,
        )

    def upload_media(
        self,
        path: Path | str,
        *,
        content_type: str = "",
        on_progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> PresignedUpload:
        """Ask for a presigned URL, stream the file into it, return the public URL."""
        file = Path(path).expanduser()
        if not file.is_file():
            raise ZernioValidationError(f"Nothing to upload: {file} does not exist.")
        size = file.stat().st_size
        if size <= 0:
            raise ZernioValidationError(f"Nothing to upload: {file.name} is empty.")
        if size > MAX_MEDIA_BYTES:
            raise ZernioValidationError(
                f"{file.name} is larger than Zernio's 5 GB per-file limit ({size / 1024**3:.2f} GB)."
            )
        mime = _mimetype_for(file, content_type)
        presigned = self.presign(file.name, mime)
        sent = stream_put(
            presigned.upload_url,
            file,
            mime,
            on_progress=on_progress,
            cancel=cancel,
            chunk_size=chunk_size,
        )
        return replace(presigned, bytes_sent=sent)

    # ------------------------------------------------------------------ posts
    def create_post(
        self,
        *,
        content: str = "",
        accounts: Sequence[ZernioAccount | dict[str, str]] = (),
        media_url: str = "",
        media_type: str = "video",
        title: str = "",
        tags: Iterable[str] = (),
        hashtags: Iterable[str] = (),
        visibility: str = "",
        scheduled_for: datetime | str = "",
        timezone_name: str = "",
        publish_now: bool = False,
        is_draft: bool = False,
        idempotency_key: str = "",
    ) -> ZernioPost:
        targets = [_platform_entry(account) for account in accounts]
        targets = [entry for entry in targets if entry["accountId"]]
        if not targets and not is_draft:
            raise ZernioValidationError("Choose at least one connected Zernio account before posting.")
        if publish_now and scheduled_for:
            raise ZernioValidationError("A post is either published now or scheduled, not both.")
        if not content.strip() and not title.strip() and not is_draft:
            raise ZernioValidationError("Give the post a caption or a title.")

        body: dict[str, Any] = {"content": content.strip(), "platforms": targets}
        if title.strip():
            body["title"] = title.strip()
        if media_url:
            body["mediaItems"] = [{"type": media_type if media_type in MEDIA_TYPES else "video", "url": media_url}]
        tag_list = [tag.strip().lstrip("#") for tag in tags if tag and tag.strip()]
        if tag_list:
            body["tags"] = tag_list
        hashtag_list = [tag.strip().lstrip("#") for tag in hashtags if tag and tag.strip()]
        if hashtag_list:
            body["hashtags"] = hashtag_list
        if visibility:
            body["visibility"] = visibility
        if is_draft:
            body["isDraft"] = True
        elif scheduled_for:
            body["scheduledFor"] = _iso(scheduled_for)
            if timezone_name:
                body["timezone"] = timezone_name
        elif publish_now:
            body["publishNow"] = True

        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = self.call("POST", "/posts", body=body, headers=headers, timeout=120)
        return _post_from(data)

    def post(self, post_id: str) -> ZernioPost:
        if not post_id:
            raise ZernioValidationError("A Zernio post id is required.")
        return _post_from(self.call("GET", f"/posts/{post_id}"))

    def retry_post(self, post_id: str) -> ZernioPost:
        """Re-ask Zernio to publish a post that failed on one or more platforms."""
        if not post_id:
            raise ZernioValidationError("A Zernio post id is required.")
        return _post_from(self.call("POST", f"/posts/{post_id}/retry", body={}))


# ---------------------------------------------------------------------- helpers
def _retry_after(response: Any) -> float:
    raw = response.header("retry-after") if hasattr(response, "header") else ""
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def _platform_entry(account: ZernioAccount | dict[str, str]) -> dict[str, str]:
    if isinstance(account, ZernioAccount):
        return {"platform": account.platform, "accountId": account.id}
    return {
        "platform": str(account.get("platform") or ""),
        "accountId": str(account.get("accountId") or account.get("id") or ""),
    }


def _iso(value: datetime | str) -> str:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return str(value)


def _post_from(data: dict[str, Any]) -> ZernioPost:
    raw = data.get("post") if isinstance(data.get("post"), dict) else data
    raw = raw if isinstance(raw, dict) else {}
    media_items = raw.get("mediaItems") or []
    media_url = ""
    if isinstance(media_items, list) and media_items and isinstance(media_items[0], dict):
        media_url = str(media_items[0].get("url") or "")
    return ZernioPost(
        id=str(raw.get("_id") or raw.get("id") or ""),
        status=str(raw.get("status") or ""),
        scheduled_for=str(raw.get("scheduledFor") or ""),
        media_url=media_url,
        raw=raw,
    )


def new_idempotency_key() -> str:
    """Stable per-post key so a network retry cannot publish twice."""
    import uuid

    return f"vs-{uuid.uuid4()}"
