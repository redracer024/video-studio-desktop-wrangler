"""YouTube publishing provider.

Uploads follow Google's documented resumable protocol and, when the official
``google-api-python-client`` is installed, use ``videos.insert`` with
``MediaFileUpload(resumable=True)`` exactly as the guide shows. A dependency-free REST client
covers the same calls so the feature keeps working (and stays testable) without the library.

Nothing here writes to source media: files are opened read-only, probed with ffprobe, and the
upload targets the exact path the user confirmed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable

from .. import db
from . import oauth, secrets, store
from .base import PublishingProvider
from .http import Transport, default_transport
from .oauth import DesktopClientConfig, TokenSet, YOUTUBE_SCOPES
from .types import (
    AUTH_EXPIRED,
    PERMANENT,
    TRANSIENT,
    UNCERTAIN,
    VALIDATION,
    Channel,
    PublishError,
    SessionExpired,
    UploadMetadata,
    UploadOutcome,
    ProgressTracker,
    classify_http_error,
    thumbnail_mimetype,
    thumbnail_problem,
)
from .uploader import (
    API_ENDPOINT,
    DEFAULT_CHUNK_SIZE,
    THUMBNAIL_ENDPOINT,
    GoogleUploadSession,
    UploadSession,
    initiate_session,
    normalize_chunk_size,
    resume_session,
    upload_with_retries,
)


def google_client_available() -> bool:
    try:
        import googleapiclient.discovery  # noqa: F401
    except Exception:  # noqa: BLE001 - optional dependency
        return False
    return True


def row_field(row: Any, key: str, default: Any = None) -> Any:
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def channel_from_api(payload: dict[str, Any]) -> Channel:
    items = payload.get("items") or []
    if not items:
        raise PublishError(
            "This Google account has no YouTube channel. Create one at youtube.com first, "
            "then reconnect.",
            PERMANENT,
        )
    item = items[0]
    snippet = item.get("snippet") or {}
    return Channel(
        channel_id=str(item.get("id") or ""),
        title=str(snippet.get("title") or ""),
        handle=str(snippet.get("customUrl") or ""),
        provider="youtube",
        status="connected",
    )


class YouTubeApi:
    """The slice of the YouTube Data API this app needs."""

    def fetch_channel(self) -> dict[str, Any]:
        raise NotImplementedError

    def fetch_video_status(self, video_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def start_session(self, body: dict[str, Any], path: Path, chunk_size: int) -> UploadSession:
        raise NotImplementedError

    def resume(self, session_uri: str, path: Path, bytes_total: int, chunk_size: int) -> UploadSession:
        raise NotImplementedError

    def set_thumbnail(self, video_id: str, path: Path) -> dict[str, Any]:
        raise NotImplementedError


class RestYouTubeApi(YouTubeApi):
    """Dependency-free implementation over :class:`~videostudio.publish.http.Transport`."""

    def __init__(
        self,
        access_token: str,
        *,
        transport: Transport | None = None,
        token_refresh: Callable[[], str] | None = None,
    ) -> None:
        self.transport = transport or default_transport()
        self._token = access_token
        self._token_refresh = token_refresh

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        from urllib.parse import urlencode

        url = f"{API_ENDPOINT}{path}?{urlencode(params)}"
        for attempt in (0, 1):
            response = self.transport.request(
                "GET", url, headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
            )
            if response.status == 401 and attempt == 0 and self._token_refresh is not None:
                self._token = self._token_refresh()
                continue
            if response.status != 200:
                raise classify_http_error(response.status, response.body, context=path)
            payload = response.json()
            return payload if isinstance(payload, dict) else {}
        raise PublishError("YouTube rejected the access token.", AUTH_EXPIRED)  # pragma: no cover

    def fetch_channel(self) -> dict[str, Any]:
        return self._get("/channels", {"part": "snippet,contentDetails", "mine": "true"})

    def fetch_video_status(self, video_id: str) -> dict[str, Any]:
        return self._get("/videos", {"part": "status,processingDetails,snippet", "id": video_id})

    def start_session(self, body: dict[str, Any], path: Path, chunk_size: int) -> UploadSession:
        return initiate_session(
            body,
            path,
            access_token=self._token,
            transport=self.transport,
            chunk_size=chunk_size,
            token_refresh=self._token_refresh,
        )

    def resume(self, session_uri: str, path: Path, bytes_total: int, chunk_size: int) -> UploadSession:
        return resume_session(
            session_uri,
            path,
            access_token=self._token,
            bytes_total=bytes_total,
            transport=self.transport,
            chunk_size=chunk_size,
            token_refresh=self._token_refresh,
        )

    def set_thumbnail(self, video_id: str, path: Path) -> dict[str, Any]:
        """``thumbnails.set`` with ``uploadType=media``: the image is the request body."""
        from urllib.parse import urlencode

        if not video_id:
            raise PublishError("Cannot attach a thumbnail without a video id.", VALIDATION)
        problem = thumbnail_problem(path)
        if problem:
            raise PublishError(problem, VALIDATION)
        data = Path(path).read_bytes()
        url = f"{THUMBNAIL_ENDPOINT}?{urlencode({'videoId': video_id, 'uploadType': 'media'})}"
        mimetype = thumbnail_mimetype(path)
        for attempt in (0, 1):
            response = self.transport.request(
                "POST",
                url,
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": mimetype},
                body=data,
            )
            if response.status == 401 and attempt == 0 and self._token_refresh is not None:
                self._token = self._token_refresh()
                continue
            if response.status not in (200, 201):
                raise classify_http_error(response.status, response.body, context="thumbnails.set")
            payload = response.json()
            return payload if isinstance(payload, dict) else {}
        raise PublishError("YouTube rejected the access token.", AUTH_EXPIRED)  # pragma: no cover


class GoogleClientYouTubeApi(YouTubeApi):
    """Official ``google-api-python-client`` implementation (``videos.insert`` + confidence)."""

    def __init__(
        self,
        tokens: TokenSet,
        *,
        on_token: Callable[[str, float], None] | None = None,
        transport: Transport | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        self.transport = transport or default_transport()
        self._on_token = on_token
        self._chunk_size = chunk_size
        self._tokens = tokens
        self._creds = Credentials(
            token=tokens.access_token,
            refresh_token=tokens.refresh_token or None,
            token_uri=tokens.token_uri,
            client_id=tokens.client_id,
            client_secret=tokens.client_secret,
            scopes=tokens.scopes or list(YOUTUBE_SCOPES),
        )
        # ``static_discovery`` uses the discovery document bundled with the client: no network
        # round-trip (and no failure) before the first API call.
        self._service = build(
            "youtube", "v3", credentials=self._creds, cache_discovery=False, static_discovery=True
        )

    # ------------------------------------------------------------------ helpers
    def _execute(self, request: Any) -> dict[str, Any]:
        from googleapiclient.errors import HttpError

        try:
            payload = request.execute(num_retries=0)
        except HttpError as exc:
            raise classify_http_error(int(getattr(exc.resp, "status", 0) or 0), getattr(exc, "content", b"")) from exc
        self._sync_token()
        return payload if isinstance(payload, dict) else {}

    def _sync_token(self) -> None:
        token = getattr(self._creds, "token", "")
        if not token or token == self._tokens.access_token or self._on_token is None:
            return
        expiry = getattr(self._creds, "expiry", None)
        expires_at = expiry.timestamp() if expiry is not None else 0.0
        self._tokens.access_token = token
        self._on_token(token, expires_at)

    # ------------------------------------------------------------------ API
    def fetch_channel(self) -> dict[str, Any]:
        return self._execute(self._service.channels().list(part="snippet,contentDetails", mine=True))

    def fetch_video_status(self, video_id: str) -> dict[str, Any]:
        return self._execute(
            self._service.videos().list(part="status,processingDetails,snippet", id=video_id)
        )

    def start_session(self, body: dict[str, Any], path: Path, chunk_size: int) -> UploadSession:
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(str(path), chunksize=normalize_chunk_size(chunk_size), resumable=True)
        request = self._service.videos().insert(part="snippet,status", body=body, media_body=media)
        return GoogleUploadSession(request)

    def resume(self, session_uri: str, path: Path, bytes_total: int, chunk_size: int) -> UploadSession:
        # The session URI is protocol-level, so continuation is identical for both clients.
        token = getattr(self._creds, "token", "") or self._tokens.access_token
        return resume_session(
            session_uri,
            path,
            access_token=token,
            bytes_total=bytes_total,
            transport=self.transport,
            chunk_size=chunk_size,
        )

    def set_thumbnail(self, video_id: str, path: Path) -> dict[str, Any]:
        from googleapiclient.http import MediaFileUpload

        problem = thumbnail_problem(path)
        if problem:
            raise PublishError(problem, VALIDATION)
        media = MediaFileUpload(str(path), mimetype=thumbnail_mimetype(path), resumable=False)
        return self._execute(self._service.thumbnails().set(videoId=video_id, media_body=media))


def build_api(
    tokens: TokenSet,
    *,
    transport: Transport | None = None,
    token_refresh: Callable[[], str] | None = None,
    on_token: Callable[[str, float], None] | None = None,
    prefer_google: bool = True,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> YouTubeApi:
    if prefer_google and google_client_available():
        try:
            return GoogleClientYouTubeApi(
                tokens, on_token=on_token, transport=transport, chunk_size=chunk_size
            )
        except Exception as exc:  # noqa: BLE001 - fall back rather than block publishing
            if isinstance(exc, PublishError):
                raise
    return RestYouTubeApi(tokens.access_token, transport=transport, token_refresh=token_refresh)


class YouTubeProvider(PublishingProvider):
    slug = "youtube"
    display_name = "YouTube"
    scopes = YOUTUBE_SCOPES
    supports_thumbnails = True

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        transport: Transport | None = None,
        credential_store: secrets.CredentialStore | None = None,
        api_factory: Callable[..., YouTubeApi] | None = None,
        open_browser: Callable[[str], bool] | None = None,
        authorizer: Callable[..., TokenSet] | None = None,
    ) -> None:
        super().__init__(conn)
        self.transport = transport or default_transport()
        self._store = credential_store
        self._api_factory = api_factory or build_api
        self._open_browser = open_browser
        # Injection seam for headless/automated authorization; production uses the real flow.
        self._authorize = authorizer or oauth.authorize

    # ------------------------------------------------------------------ helpers
    @property
    def store(self) -> secrets.CredentialStore:
        return self._store or secrets.store()

    def _tokens(self, account_row: sqlite3.Row) -> TokenSet:
        key = str(account_row["token_key"] or "")
        if not key:
            raise PublishError("This account has no stored credentials; reconnect it.", AUTH_EXPIRED)
        payload = self.store.load(key)
        if not payload:
            store.set_account_status(self.conn, account_row["id"], "revoked", error="no stored credentials")
            raise PublishError("Stored credentials are missing; reconnect the YouTube account.", AUTH_EXPIRED)
        tokens = TokenSet.from_dict(payload)
        if not tokens.client_id:
            tokens.client_id = str(payload.get("client_id") or "")
        if tokens.expired():
            try:
                tokens = oauth.refresh_tokens(tokens, transport=self.transport)
            except PublishError as exc:
                store.set_account_status(self.conn, account_row["id"], "revoked", error=str(exc))
                raise PublishError(
                    "YouTube authorization expired or was revoked; reconnect the account.", AUTH_EXPIRED
                ) from exc
            self.store.save(key, tokens.to_dict())
            db.audit(self.conn, "publish.token.refreshed", account_row["channel_id"], {})
        return tokens

    def _persist_tokens(self, account_row: sqlite3.Row, tokens: TokenSet) -> None:
        self.store.save(str(account_row["token_key"]), tokens.to_dict())

    def _refresh_callback(self, account_row: sqlite3.Row, tokens: TokenSet) -> Callable[[], str]:
        def refresh() -> str:
            refreshed = oauth.refresh_tokens(tokens, transport=self.transport)
            tokens.access_token = refreshed.access_token
            tokens.expires_at = refreshed.expires_at
            if refreshed.refresh_token:
                tokens.refresh_token = refreshed.refresh_token
            self._persist_tokens(account_row, tokens)
            return tokens.access_token

        return refresh

    def _api(self, account_row: sqlite3.Row, tokens: TokenSet) -> YouTubeApi:
        refresh = self._refresh_callback(account_row, tokens)

        def on_token(access_token: str, expires_at: float) -> None:
            tokens.access_token = access_token
            if expires_at:
                tokens.expires_at = expires_at
            self._persist_tokens(account_row, tokens)

        return self._api_factory(
            tokens,
            transport=self.transport,
            token_refresh=refresh,
            on_token=on_token,
        )

    # ------------------------------------------------------------------ accounts
    def connect(
        self,
        client_config_path: Path | str,
        *,
        open_browser: Callable[[str], bool] | None = None,
        timeout: float = 240.0,
        login_hint: str = "",
        state: str | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Channel:
        """Run the installed-app flow and store the resulting channel.

        ``cancel`` is polled while waiting for the browser redirect so a worker thread can be
        stopped without waiting out the full timeout.
        """
        config = DesktopClientConfig.from_file(client_config_path)
        tokens = self._authorize(
            config,
            self.scopes,
            transport=self.transport,
            open_browser=open_browser or self._open_browser or oauth.webbrowser.open,
            timeout=timeout,
            login_hint=login_hint,
            state=state,
            cancel=cancel,
        )
        tokens.client_id = config.client_id
        tokens.client_secret = config.client_secret
        tokens.token_uri = config.token_uri
        provisional = TokenSet.from_dict(tokens.to_dict())
        api = self._api_factory(provisional, transport=self.transport, token_refresh=lambda: tokens.access_token)
        channel = channel_from_api(api.fetch_channel())
        key = secrets.token_key(self.slug, channel.channel_id)
        self.store.save(key, tokens.to_dict())
        row = store.upsert_account(
            self.conn,
            self.slug,
            channel.channel_id,
            title=channel.title,
            handle=channel.handle,
            token_key=key,
            scopes=tokens.scopes or list(self.scopes),
            status="connected",
        )
        channel.account_id = row["id"]
        db.audit(self.conn, "publish.connected", row["id"], {"channel": channel.channel_id})
        return channel

    def accounts(self) -> list[Channel]:
        out: list[Channel] = []
        for row in store.account_rows(self.conn, self.slug):
            out.append(
                Channel(
                    channel_id=row["channel_id"],
                    title=row["channel_title"],
                    handle=row["channel_handle"],
                    provider=row["provider"],
                    account_id=row["id"],
                    status=row["status"],
                    detail=row["last_error"],
                )
            )
        return out

    def disconnect(self, account_id: str, *, revoke_remote: bool = True) -> None:
        row = store.account(self.conn, account_id)
        if row is None:
            return
        key = str(row["token_key"] or "")
        if key:
            payload = self.store.load(key)
            if payload and revoke_remote:
                try:
                    oauth.revoke(TokenSet.from_dict(payload), transport=self.transport)
                except Exception:  # noqa: BLE001 - local cleanup matters more than the remote call
                    pass
            self.store.delete(key)
        store.delete_account(self.conn, account_id)

    def test_connection(self, account_id: str) -> Channel:
        row = store.account(self.conn, account_id)
        if row is None:
            raise PublishError("Unknown publishing account.", PERMANENT)
        tokens = self._tokens(row)
        api = self._api(row, tokens)
        try:
            channel = channel_from_api(api.fetch_channel())
        except PublishError as exc:
            status = "revoked" if exc.kind == AUTH_EXPIRED else "error"
            store.set_account_status(self.conn, account_id, status, error=str(exc))
            raise
        if channel.channel_id and channel.channel_id != row["channel_id"]:
            raise PublishError(
                f"The authorized account now reports channel {channel.channel_id} but this entry is "
                f"{row['channel_id']}; reconnect to re-link it.",
                PERMANENT,
            )
        store.upsert_account(
            self.conn,
            self.slug,
            row["channel_id"],
            title=channel.title,
            handle=channel.handle,
            token_key=row["token_key"],
            status="connected",
        )
        channel.account_id = account_id
        return channel

    # ------------------------------------------------------------------ uploads
    def upload(
        self,
        job: Any,
        *,
        metadata: UploadMetadata | None = None,
        chunk_size: int | None = None,
        on_progress: Callable[[Any], None] | None = None,
        on_session: Callable[[str, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> UploadOutcome:
        account_id = str(row_field(job, "account_id", "") or "")
        account_row = store.account(self.conn, account_id)
        if account_row is None:
            raise PublishError("The publishing account for this job no longer exists; reconnect YouTube.", AUTH_EXPIRED)

        metadata = metadata or store.job_metadata(job)
        metadata.require_valid()
        source = Path(str(row_field(job, "source_path", "")))
        target = store.validate_target(
            source,
            kind=str(row_field(job, "source_kind", "original") or "original"),
            asset_id=str(row_field(job, "asset_id", "") or ""),
            render_id=str(row_field(job, "render_id", "") or ""),
        )

        tokens = self._tokens(account_row)
        chunk = normalize_chunk_size(chunk_size)
        api = self._api(account_row, tokens)
        tracker = ProgressTracker(target.size_bytes)
        session_uri = str(row_field(job, "session_uri", "") or "")
        bytes_total = target.size_bytes

        active: dict[str, UploadSession | None] = {"session": None}

        def run(body: dict[str, Any], session: UploadSession) -> UploadOutcome:
            active["session"] = session
            return upload_with_retries(
                session,
                tracker=tracker,
                on_progress=on_progress,
                on_session=on_session,
                cancel=cancel,
                refresh_access_token=self._refresh_callback(account_row, tokens),
            )

        def fresh_session() -> tuple[UploadSession, UploadOutcome]:
            session = api.start_session(metadata.to_api_body(), target.path, chunk)
            return session, run(metadata.to_api_body(), session)

        def complete(result: UploadOutcome) -> UploadOutcome:
            """Post-upload steps: the video exists, so metadata extras are best-effort."""
            return self._apply_thumbnail(api, job, metadata, result)

        def finish(exc: PublishError) -> UploadOutcome | None:
            """Never leave an ambiguous upload looking like a clean failure.

            If the session had already sent bytes, ask YouTube whether it produced a video
            before reporting failure — an uncertain response must not cause a duplicate upload.
            """
            session = active["session"]
            uri = str(getattr(session, "session_uri", "") or "")
            if uri and int(getattr(session, "bytes_sent", 0) or 0) > 0:
                found = self.reconcile(account_id, uri, str(target.path), bytes_total)
                if found and found.get("id"):
                    video_id = str(found["id"])
                    store.record_event(
                        self.conn,
                        str(row_field(job, "id", "")),
                        "upload.reconciled",
                        f"recovered remote video {video_id} after: {exc}",
                    )
                    return complete(
                        UploadOutcome(
                            video_id=video_id,
                            url=self.watch_url(video_id),
                            status="processing",
                            response=dict(found),
                            bytes_sent=bytes_total,
                        )
                    )
                if exc.kind in (TRANSIENT, UNCERTAIN):
                    raise PublishError(
                        "The connection dropped mid-upload and YouTube could not confirm the result. "
                        "Check YouTube Studio before retrying so the video is not uploaded twice.",
                        UNCERTAIN,
                    ) from exc
            return None

        outcome: UploadOutcome | None = None
        try:
            if session_uri:
                try:
                    outcome = run(metadata.to_api_body(), api.resume(session_uri, target.path, bytes_total, chunk))
                except SessionExpired:
                    store.record_event(self.conn, str(row_field(job, "id", "")), "session.expired", session_uri[:120])
                    outcome = None
            if outcome is None:
                _session, outcome = fresh_session()
        except PublishError as exc:
            recovered = finish(exc)
            if recovered is not None:
                return recovered
            if exc.kind == VALIDATION and "containsSyntheticMedia" in str(exc) and metadata.synthetic_disclosure:
                # Older API revisions do not know the disclosure field; retry without it once.
                metadata.synthetic_disclosure = False
                _session, outcome = fresh_session()
            else:
                raise
        assert outcome is not None
        outcome.bytes_sent = outcome.bytes_sent or bytes_total
        return complete(outcome)

    def _apply_thumbnail(
        self, api: YouTubeApi, job: Any, metadata: UploadMetadata, outcome: UploadOutcome
    ) -> UploadOutcome:
        """Attach the custom thumbnail; a rejection never invalidates the published video."""
        if not metadata.thumbnail_path:
            return outcome
        job_id = str(row_field(job, "id", "") or "")
        try:
            api.set_thumbnail(outcome.video_id, Path(metadata.thumbnail_path))
        except PublishError as exc:
            outcome.thumbnail_status = "failed"
            outcome.thumbnail_error = str(exc)
            if job_id:
                store.record_event(self.conn, job_id, "thumbnail.failed", str(exc))
            return outcome
        outcome.thumbnail_status = "set"
        if job_id:
            store.record_event(self.conn, job_id, "thumbnail.set", outcome.video_id)
        return outcome

    def reconcile(self, account_id: str, session_uri: str, source_path: str, bytes_total: int) -> dict[str, Any] | None:
        """Ask YouTube whether an interrupted session already produced a video."""
        if not session_uri:
            return None
        account_row = store.account(self.conn, account_id)
        if account_row is None:
            return None
        tokens = self._tokens(account_row)
        api = self._api(account_row, tokens)
        try:
            session = api.resume(session_uri, Path(source_path), int(bytes_total), DEFAULT_CHUNK_SIZE)
            fraction, resource = session.next_chunk()
        except PublishError:
            return None
        if resource and resource.get("id"):
            return dict(resource)
        return None

    def video_status(self, account_id: str, video_id: str) -> dict[str, Any]:
        account_row = store.account(self.conn, account_id)
        if account_row is None:
            raise PublishError("Unknown publishing account.", PERMANENT)
        tokens = self._tokens(account_row)
        api = self._api(account_row, tokens)
        payload = api.fetch_video_status(video_id)
        items = payload.get("items") or []
        if not items:
            return {"id": video_id, "processing_status": "unknown", "privacy": "", "upload_status": ""}
        item = items[0]
        status = item.get("status") or {}
        processing = item.get("processingDetails") or {}
        return {
            "id": str(item.get("id") or video_id),
            "processing_status": str(processing.get("processingStatus") or status.get("uploadStatus") or ""),
            "upload_status": str(status.get("uploadStatus") or ""),
            "privacy": str(status.get("privacyStatus") or ""),
            "title": str((item.get("snippet") or {}).get("title") or ""),
            "raw": item,
        }

    def watch_url(self, video_id: str) -> str:
        return f"https://www.youtube.com/watch?v={video_id}" if video_id else ""

    def studio_url(self, video_id: str) -> str:
        return f"https://studio.youtube.com/video/{video_id}/edit" if video_id else ""
