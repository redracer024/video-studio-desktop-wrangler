"""Fakes for the publishing tests.

``FakeUploadServer`` speaks the real resumable protocol (session ``POST``, ``308`` + ``Range``
progress, terminal ``200`` with a video resource) so the production upload loop is exercised
rather than stubbed.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

from videostudio.publish import store
from videostudio.publish.base import PublishingProvider
from videostudio.publish.http import HttpResponse, Transport
from videostudio.publish.types import (
    Channel,
    PublishError,
    UploadMetadata,
    UploadOutcome,
    UploadProgress,
    ProgressTracker,
)


def json_response(status: int, payload: Any, headers: dict[str, str] | None = None) -> HttpResponse:
    body = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
    return HttpResponse(status=status, body=body, headers=headers or {})


class FakeTransport(Transport):
    """Records every request and defers the answer to ``handler``."""

    def __init__(self, handler: Callable[[str, str, dict[str, str], bytes], HttpResponse] | None = None) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 120.0,
    ) -> HttpResponse:
        record = {"method": method, "url": url, "headers": dict(headers or {}), "body": body or b""}
        self.requests.append(record)
        if self.handler is None:
            return json_response(500, {"error": {"message": "no handler"}})
        return self.handler(method, url, record["headers"], record["body"])

    # ------------------------------------------------------------------ helpers
    def of(self, method: str, fragment: str = "") -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == method and fragment in r["url"]]


class FakeUploadServer:
    """A scriptable stand-in for the YouTube resumable upload endpoint."""

    def __init__(
        self,
        total_bytes: int,
        *,
        video_id: str = "VID123abc",
        session_found: bool = True,
        failures: list[int] | None = None,
        fail_first_put_with_401: bool = False,
        body_override: bytes | None = None,
    ) -> None:
        self.total = total_bytes
        self.video_id = video_id
        self.session_found = session_found
        self.failures = list(failures or [])
        self.fail_first_put_with_401 = fail_first_put_with_401
        self.received = 0
        self.sessions = 0
        self.session_uri = "https://upload.googleapis.example/session/abc123"
        self.body_override = body_override          # returned by the terminal response
        self.metadata: dict[str, Any] | None = None
        self.requests: list[dict[str, Any]] = []
        self.initiation_status = 200
        self.puts = 0

    # ------------------------------------------------------------------ server
    def handler(self, method: str, url: str, headers: dict[str, str], body: bytes) -> HttpResponse:
        self.requests.append({"method": method, "url": url, "headers": headers, "body": body})
        if method == "POST" and "/upload/" in url:
            self.sessions += 1
            if self.initiation_status != 200:
                return json_response(
                    self.initiation_status, {"error": {"message": "insert rejected", "errors": [{"reason": "invalidTitle"}]}}
                )
            try:
                self.metadata = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.metadata = {}
            return json_response(200, {}, {"Location": self.session_uri})
        if method == "PUT":
            return self._put(headers, body)
        return json_response(404, {"error": {"message": f"unexpected {method} {url}"}})

    def _put(self, headers: dict[str, str], body: bytes) -> HttpResponse:
        self.puts += 1
        if not self.session_found:
            return json_response(404, {"error": {"message": "session gone"}})
        if self.fail_first_put_with_401 and self.puts == 1:
            return json_response(401, {"error": {"message": "Invalid Credentials"}})
        if self.failures:
            status = self.failures.pop(0)
            return json_response(_failure_body(status), _failure_payload(status))
        content_range = headers.get("Content-Range", "")
        if content_range.startswith("bytes */"):
            if self.received >= self.total:
                return self._terminal()
            return HttpResponse(status=308, headers={"Range": f"bytes=0-{self.received - 1}" if self.received else ""})
        span, _, _total = content_range.partition("/")
        start_text = span.split(" ")[-1]
        start = int(start_text.split("-")[0])
        if start != self.received:
            return json_response(400, {"error": {"message": f"offset mismatch: sent {start}, expected {self.received}"}})
        self.received += len(body)
        if self.received >= self.total:
            return self._terminal()
        return HttpResponse(status=308, headers={"Range": f"bytes=0-{self.received - 1}"})

    def _terminal(self) -> HttpResponse:
        payload = self.body_override or json.dumps(
            {"id": self.video_id, "status": {"uploadStatus": "uploaded", "privacyStatus": "private"}}
        ).encode("utf-8")
        return HttpResponse(status=200, body=payload, headers={"Content-Type": "application/json"})


def _failure_payload(status: int) -> dict[str, Any]:
    if status == 403:
        return {"error": {"message": "quota", "errors": [{"reason": "quotaExceeded"}]}}
    if status == 401:
        return {"error": {"message": "Invalid Credentials"}}
    if status == 400:
        return {"error": {"message": "bad metadata", "errors": [{"reason": "invalidTitle"}]}}
    return {"error": {"message": f"server error {status}"}}


def _failure_body(status: int) -> int:
    return status


class FakeYouTubeTransport:
    """Routes token, channel, status and upload traffic for provider tests."""

    def __init__(self, upload: FakeUploadServer, *, channel_title: str = "BodySignal Studio",
                 channel_id: str = "UC_test_channel", access_token: str = "access-1",
                 has_channel: bool = True) -> None:
        self.upload = upload
        self.channel_title = channel_title
        self.channel_id = channel_id
        self.has_channel = has_channel
        self.access_token = access_token
        self.code_exchanges = 0
        self.refreshes = 0
        self.requests: list[dict[str, Any]] = []
        self.token_expires_in = 3600
        # ``thumbnails.set`` is recorded separately so tests can assert exactly what was sent.
        self.thumbnails: list[dict[str, Any]] = []
        self.thumbnail_status = 200

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 120.0,
    ) -> HttpResponse:
        headers = dict(headers or {})
        self.requests.append({"method": method, "url": url, "headers": headers, "body": body or b""})
        if "oauth2.googleapis.com/token" in url:
            params = dict(
                pair.split("=", 1) for pair in (body or b"").decode("utf-8").split("&") if "=" in pair
            )
            if params.get("grant_type") == "refresh_token":
                self.refreshes += 1
                return json_response(
                    200,
                    {
                        "access_token": f"access-refreshed-{self.refreshes}",
                        "expires_in": self.token_expires_in,
                        "token_type": "Bearer",
                        "scope": "https://www.googleapis.com/auth/youtube.upload",
                    },
                )
            self.code_exchanges += 1
            return json_response(
                200,
                {
                    "access_token": self.access_token,
                    "refresh_token": "refresh-1",
                    "expires_in": self.token_expires_in,
                    "token_type": "Bearer",
                    "scope": "https://www.googleapis.com/auth/youtube.upload",
                },
            )
        if "oauth2.googleapis.com/revoke" in url:
            return json_response(200, {})
        if "/youtube/v3/channels" in url:
            if not self.has_channel:
                return json_response(200, {"items": []})
            return json_response(
                200,
                {
                    "items": [
                        {
                            "id": self.channel_id,
                            "snippet": {"title": self.channel_title, "customUrl": "@bodysignal"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU_test"}},
                        }
                    ]
                },
            )
        if "/youtube/v3/videos" in url and method == "GET":
            video_id = "VID123abc"
            for pair in url.split("?")[-1].split("&"):
                if pair.startswith("id="):
                    video_id = pair.split("=", 1)[1]
            return json_response(
                200,
                {
                    "items": [
                        {
                            "id": video_id,
                            "snippet": {"title": "Uploaded title"},
                            "status": {"uploadStatus": "uploaded", "privacyStatus": "private"},
                            "processingDetails": {"processingStatus": "processing"},
                        }
                    ]
                },
            )
        if "/thumbnails/set" in url:
            self.thumbnails.append({"method": method, "url": url, "headers": headers, "body": body or b""})
            if self.thumbnail_status != 200:
                return json_response(
                    self.thumbnail_status,
                    {
                        "error": {
                            "message": "The user is not allowed to upload custom thumbnails for this channel.",
                            "errors": [{"reason": "forbidden", "message": "forbidden"}],
                        }
                    },
                )
            return json_response(
                200,
                {
                    "kind": "youtube#thumbnailSetResponse",
                    "items": [{"default": "https://i.ytimg.com/vi/VID123abc/maxresdefault.jpg"}],
                },
            )
        if "/upload/" in url or "/session/" in url:
            return self.upload.handler(method, url, headers, body or b"")
        return json_response(404, {"error": {"message": f"unexpected {method} {url}"}})


class FakePublishProvider(PublishingProvider):
    """Deterministic provider used by queue tests; records what was asked of it."""

    slug = "youtube"
    display_name = "Fake YouTube"
    scopes = ()

    def __init__(self, conn: sqlite3.Connection, *, outcome: str = "ok", fail_with: PublishError | None = None) -> None:
        super().__init__(conn)
        self.outcome = outcome
        self.fail_with = fail_with
        self.uploads: list[dict[str, Any]] = []
        self.status_checks: list[str] = []
        # Mirrors what a real provider reports after ``thumbnails.set``.
        self.thumbnail_status = ""
        self.thumbnail_error = ""

    def connect(self, client_config_path, **kwargs: Any) -> Channel:  # pragma: no cover - unused
        raise NotImplementedError

    def accounts(self) -> list[Channel]:
        return []

    def disconnect(self, account_id: str, *, revoke_remote: bool = True) -> None:  # pragma: no cover
        return None

    def test_connection(self, account_id: str) -> Channel:  # pragma: no cover
        raise NotImplementedError

    def upload(
        self,
        job,
        *,
        metadata: UploadMetadata | None = None,
        chunk_size: int | None = None,
        on_progress=None,
        on_session=None,
        cancel=None,
    ) -> UploadOutcome:
        self.uploads.append({"job_id": job["id"], "source": job["source_path"], "chunk": chunk_size})
        total = int(job["source_bytes"] or 1000)
        tracker = ProgressTracker(total)
        for sent in (total // 2, total):
            if on_progress is not None:
                on_progress(tracker.update(sent))
        if self.fail_with is not None:
            raise self.fail_with
        return UploadOutcome(
            video_id=f"VID{len(self.uploads):03d}",
            url="https://youtu.be/x",
            status="processing",
            thumbnail_status=self.thumbnail_status,
            thumbnail_error=self.thumbnail_error,
        )

    def video_status(self, account_id: str, video_id: str) -> dict[str, Any]:
        self.status_checks.append(video_id)
        return {"id": video_id, "processing_status": "processing", "privacy": "private"}


class MemoryCredentialStore:
    """In-memory stand-in for the OS credential store."""

    name = "memory"

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    def save(self, key: str, payload: dict[str, Any]) -> None:
        self.data[key] = dict(payload)

    def load(self, key: str) -> dict[str, Any] | None:
        return dict(self.data[key]) if key in self.data else None

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def describe(self) -> str:
        return "in-memory test store"


def make_asset(conn: sqlite3.Connection, path, *, project_id: str | None = None, title: str = "Clip") -> str:
    """Insert a minimal asset row so publishing jobs have something to reference."""
    from pathlib import Path

    from videostudio import db

    file = Path(path)
    if project_id is None:
        project = db.get_or_create_project(conn, "Publish Tests")
        project_id = project["id"]
    asset_id = db.new_id()
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns, title,"
        " review_status, imported_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            project_id,
            str(file),
            file.name,
            file.name,
            file.stat().st_size if file.exists() else 1,
            file.stat().st_mtime_ns if file.exists() else 0,
            title,
            "approved",
            now,
            now,
        ),
    )
    return asset_id


def make_account(conn: sqlite3.Connection, *, channel_id: str = "UC_test_channel") -> sqlite3.Row:
    return store.upsert_account(
        conn,
        "youtube",
        channel_id,
        title="BodySignal Studio",
        token_key=f"youtube:{channel_id}",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
