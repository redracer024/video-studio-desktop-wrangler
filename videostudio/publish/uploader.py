"""Resumable upload plumbing that is independent of the transport used.

Two session implementations exist:

* :class:`GoogleUploadSession` wraps the official ``googleapiclient`` request returned by
  ``videos().insert(..., media_body=MediaFileUpload(..., resumable=True))`` and drives it with
  ``next_chunk()``;
* :class:`HttpUploadSession` speaks the documented resumable protocol directly
  (``POST`` to obtain a session URI, then ``PUT`` with ``Content-Range``). It is used to
  *resume* a session that outlived the process, and as the fallback transport when the Google
  client library is not installed.

Both share one retry/backoff driver, so the error taxonomy, progress reporting and session
persistence behave identically no matter which one runs.
"""

from __future__ import annotations

import json
import mimetypes
import random
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from .http import HttpResponse, Transport, TransportError, default_transport
from .types import (
    AUTH_EXPIRED,
    SESSION_EXPIRED,
    TRANSIENT,
    PublishError,
    SessionExpired,
    UploadCanceled,
    UploadOutcome,
    UploadProgress,
    ProgressTracker,
    backoff_delay,
    classify_http_error,
)

UPLOAD_ENDPOINT = "https://www.googleapis.com/upload/youtube/v3/videos"
THUMBNAIL_ENDPOINT = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
API_ENDPOINT = "https://www.googleapis.com/youtube/v3"
CHUNK_QUANTUM = 256 * 1024
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
MIN_CHUNK_SIZE = 256 * 1024
MAX_CHUNK_SIZE = 64 * 1024 * 1024


def normalize_chunk_size(value: int | None) -> int:
    """Clamp to Google's supported range and round down to a 256 KiB multiple."""
    size = int(value or DEFAULT_CHUNK_SIZE)
    size = max(MIN_CHUNK_SIZE, min(MAX_CHUNK_SIZE, size))
    return size - (size % CHUNK_QUANTUM)


class UploadSession(Protocol):
    """A resumable upload in progress."""

    bytes_sent: int
    bytes_total: int
    session_uri: str

    def next_chunk(self) -> tuple[float, dict[str, Any] | None]: ...


# ---------------------------------------------------------------------- google client
class GoogleUploadSession:
    """Drive the official client's ``HttpRequest`` one chunk at a time."""

    def __init__(self, request: Any) -> None:
        self._request = request
        self.bytes_total = int(getattr(request, "resumable", None).size() if getattr(request, "resumable", None) else 0)
        self.bytes_sent = 0
        self.session_uri = ""

    def next_chunk(self) -> tuple[float, dict[str, Any] | None]:
        try:
            status, response = self._request.next_chunk(num_retries=0)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise _translate_client_error(exc) from exc
        resumable = getattr(self._request, "resumable", None)
        uri = getattr(resumable, "_resumable_uri", "") or getattr(resumable, "resumable_uri", "")
        if uri:
            self.session_uri = str(uri)
        if status is not None:
            self.bytes_sent = int(getattr(status, "resumable_progress", self.bytes_sent) or self.bytes_sent)
            if not self.bytes_total:
                self.bytes_total = int(getattr(status, "total_size", 0) or 0)
        if response is not None:
            self.bytes_sent = self.bytes_total or self.bytes_sent
            return 1.0, dict(response)
        fraction = (self.bytes_sent / self.bytes_total) if self.bytes_total else 0.0
        return min(0.99, fraction), None


def _translate_client_error(exc: Exception) -> PublishError:
    if isinstance(exc, PublishError):
        return exc
    status = getattr(getattr(exc, "resp", None), "status", None)
    content = getattr(exc, "content", None)
    if status is not None:
        return classify_http_error(int(status), content)
    name = exc.__class__.__name__.lower()
    if "timeout" in name or "socket" in name or "connection" in name or "ssl" in name:
        return PublishError(f"Network error during upload: {exc}", TRANSIENT, retryable=True)
    return PublishError(f"Upload failed: {exc}", TRANSIENT, retryable=True)


# ---------------------------------------------------------------------- direct protocol
class HttpUploadSession:
    """Resumable upload driven over the documented ``Content-Range`` protocol."""

    def __init__(
        self,
        transport: Transport,
        access_token: str,
        session_uri: str,
        path: Path | str,
        *,
        bytes_total: int,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        mimetype: str = "video/*",
        token_refresh: Callable[[], str] | None = None,
    ) -> None:
        self._transport = transport
        self._token = access_token
        self._token_refresh = token_refresh
        self.session_uri = session_uri
        self.path = Path(path)
        self.bytes_total = int(bytes_total)
        self.chunk_size = normalize_chunk_size(chunk_size)
        self.mimetype = mimetype
        self.bytes_sent = 0
        self._offset_known = False
        self._done: dict[str, Any] | None = None

    # ------------------------------------------------------------------ session control
    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": self.mimetype}
        headers.update(extra or {})
        return headers

    def _put(self, body: bytes, content_range: str) -> HttpResponse:
        for attempt in (0, 1):
            response = self._transport.request(
                "PUT",
                self.session_uri,
                headers=self._headers({"Content-Range": content_range, "Content-Length": str(len(body))}),
                body=body,
            )
            if response.status == 401 and attempt == 0 and self._token_refresh is not None:
                self._token = self._token_refresh()
                continue
            return response
        return response  # pragma: no cover - loop always returns

    def discover_offset(self) -> int:
        """Ask the server how much it already has (``Content-Range: bytes */total``)."""
        response = self._put(b"", f"bytes */{self.bytes_total}")
        if response.status in (200, 201):
            self._done = response.json() if response.body else {}
            self.bytes_sent = self.bytes_total
            self._offset_known = True
            return self.bytes_total
        if response.status == 308:
            self.bytes_sent = _range_end(response) + 1
            self._offset_known = True
            return self.bytes_sent
        if response.status in (404, 410):
            raise SessionExpired()
        raise classify_http_error(response.status, response.body, context="resumable session lookup")

    def next_chunk(self) -> tuple[float, dict[str, Any] | None]:
        if self._done is not None:
            return 1.0, self._done
        if not self._offset_known:
            offset = self.discover_offset()
            if self._done is not None:
                return 1.0, self._done
        else:
            offset = self.bytes_sent
        if offset >= self.bytes_total:
            # Everything is on the server; query once more for the resource.
            self._done = None
            self.discover_offset()
            return 1.0, self._done

        with open(self.path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read(self.chunk_size)
        if not chunk:
            raise PublishError("Source file ended before the declared length.", SESSION_EXPIRED, retryable=False)
        end = offset + len(chunk) - 1
        try:
            response = self._put(chunk, f"bytes {offset}-{end}/{self.bytes_total}")
        except PublishError:
            self._offset_known = False
            raise
        if response.status in (200, 201):
            payload = response.json() if response.body else {}
            self._done = payload if isinstance(payload, dict) else {}
            self.bytes_sent = self.bytes_total
            return 1.0, self._done
        if response.status == 308:
            self.bytes_sent = _range_end(response) + 1
            self._offset_known = True
            fraction = (self.bytes_sent / self.bytes_total) if self.bytes_total else 0.0
            return min(0.99, fraction), None
        if response.status in (404, 410):
            raise SessionExpired()
        error = classify_http_error(response.status, response.body, context="chunk upload")
        if error.retryable:
            # A 5xx may still have stored the chunk, so the next attempt must re-ask the server
            # where it is instead of blindly resending the same range.
            self._offset_known = False
        raise error


def _range_end(response: HttpResponse) -> int:
    header = response.header("Range") or ""
    if "=" in header:
        _, _, span = header.partition("=")
        _, _, end = span.partition("-")
        try:
            return int(end)
        except ValueError:
            return -1
    return -1


def initiate_session(
    metadata_body: dict[str, Any],
    path: Path | str,
    *,
    access_token: str,
    transport: Transport | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    token_refresh: Callable[[], str] | None = None,
) -> HttpUploadSession:
    """``videos.insert`` in resumable mode: returns a session ready for chunked ``PUT``s."""
    target = Path(path)
    total = target.stat().st_size
    mimetype = mimetypes.guess_type(target.name)[0] or "video/*"
    transport = transport or default_transport()
    url = f"{UPLOAD_ENDPOINT}?uploadType=resumable&part=snippet,status"
    payload = json.dumps(metadata_body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(total),
        "X-Upload-Content-Type": mimetype,
    }
    response = transport.request("POST", url, headers=headers, body=payload)
    if response.status == 401 and token_refresh is not None:
        token = token_refresh()
        headers["Authorization"] = f"Bearer {token}"
        response = transport.request("POST", url, headers=headers, body=payload)
        access_token = token
    if response.status not in (200, 201):
        error = classify_http_error(response.status, response.body, context="videos.insert")
        # Older API revisions reject status.containsSyntheticMedia; retry once without it.
        if "containsSyntheticMedia" in (response.text or "") and "status" in metadata_body:
            retry_body = json.loads(json.dumps(metadata_body))
            retry_body.get("status", {}).pop("containsSyntheticMedia", None)
            return initiate_session(
                retry_body,
                target,
                access_token=access_token,
                transport=transport,
                chunk_size=chunk_size,
                token_refresh=token_refresh,
            )
        raise error
    session_uri = response.header("Location")
    if not session_uri:
        raise PublishError(
            "YouTube did not return a resumable session URI.", TRANSIENT, retryable=True, status_code=response.status
        )
    return HttpUploadSession(
        transport,
        access_token,
        session_uri,
        target,
        bytes_total=total,
        chunk_size=chunk_size,
        mimetype=mimetype,
        token_refresh=token_refresh,
    )


def resume_session(
    session_uri: str,
    path: Path | str,
    *,
    access_token: str,
    bytes_total: int | None = None,
    transport: Transport | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    token_refresh: Callable[[], str] | None = None,
) -> HttpUploadSession:
    target = Path(path)
    total = int(bytes_total or target.stat().st_size)
    return HttpUploadSession(
        transport or default_transport(),
        access_token,
        session_uri,
        target,
        bytes_total=total,
        chunk_size=chunk_size,
        token_refresh=token_refresh,
    )


# ---------------------------------------------------------------------- retry driver
ProgressCallback = Callable[[UploadProgress], None]
SessionCallback = Callable[[str, int], None]


def upload_with_retries(
    session: UploadSession,
    *,
    tracker: ProgressTracker | None = None,
    on_progress: ProgressCallback | None = None,
    on_session: SessionCallback | None = None,
    cancel: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 5,
    base_delay: float = 1.0,
    cap_delay: float = 32.0,
    jitter: float = 0.25,
    refresh_access_token: Callable[[], None] | None = None,
    rng: random.Random | None = None,
) -> UploadOutcome:
    """Upload until finished, retrying only transient failures with bounded backoff.

    * auth failures trigger one token refresh, never a silent retry loop;
    * quota, validation and permanent errors abort immediately;
    * cancellation is checked between chunks;
    * every completed chunk reports progress and persists the session pointer.
    """
    tracker = tracker or ProgressTracker(getattr(session, "bytes_total", 0))
    random_source = rng or random.Random()
    attempt = 0
    refreshed = False

    def report(status: str = "uploading") -> None:
        if on_progress is not None:
            on_progress(tracker.update(getattr(session, "bytes_sent", 0), status, attempt + 1))

    report("starting")
    while True:
        if cancel is not None and cancel():
            raise UploadCanceled()
        try:
            _fraction, resource = session.next_chunk()
        except UploadCanceled:
            raise
        except SessionExpired:
            raise
        except PublishError as exc:
            if exc.kind == AUTH_EXPIRED and refresh_access_token is not None and not refreshed:
                refreshed = True
                refresh_access_token()
                continue
            if exc.retryable and attempt < max_attempts:
                attempt += 1
                delay = backoff_delay(attempt, base=base_delay, cap=cap_delay)
                delay *= 1.0 + (random_source.random() * 2 - 1) * jitter
                if on_progress is not None:
                    on_progress(tracker.update(getattr(session, "bytes_sent", 0), "retrying", attempt))
                sleep(max(0.0, delay))
                continue
            raise
        except TransportError as exc:
            if attempt < max_attempts:
                attempt += 1
                delay = backoff_delay(attempt, base=base_delay, cap=cap_delay)
                sleep(max(0.0, delay))
                continue
            raise PublishError(str(exc), TRANSIENT, retryable=True) from exc

        if on_session is not None and getattr(session, "session_uri", ""):
            on_session(session.session_uri, getattr(session, "bytes_sent", 0))
        if resource is not None:
            video_id = str(resource.get("id") or "")
            if on_progress is not None:
                on_progress(tracker.update(tracker.bytes_total, "processing", attempt + 1))
            return UploadOutcome(
                video_id=video_id,
                url=f"https://youtu.be/{video_id}" if video_id else "",
                status="processing",
                response=dict(resource),
                bytes_sent=getattr(session, "bytes_sent", 0),
            )
        report()
