"""Sequential publishing queue.

One upload at a time (YouTube's quota and processing pipelines reward that), with pause/resume,
per-job cancel, retry of failures that can actually succeed, and a local quota guard so a bulk
selection cannot silently burn through the daily API budget.

The worker thread opens its own SQLite connection, mirroring the import and render workers, so
no connection is ever shared across threads.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .. import db, library
from . import store
from .base import PublishingProvider, provider as default_provider
from .types import (
    AUTH_EXPIRED,
    CANCELED,
    DEFAULT_DAILY_QUOTA,
    DEFAULT_DAILY_UPLOAD_LIMIT,
    PERMANENT,
    QUOTA,
    UNCERTAIN,
    VALIDATION,
    PublishError,
    SessionExpired,
    UploadCanceled,
    UploadProgress,
)
from .uploader import DEFAULT_CHUNK_SIZE, normalize_chunk_size

ProviderFactory = Callable[[sqlite3.Connection], PublishingProvider]


@dataclass
class QueueOptions:
    chunk_size: int = DEFAULT_CHUNK_SIZE
    daily_quota_units: int = DEFAULT_DAILY_QUOTA
    daily_upload_limit: int = DEFAULT_DAILY_UPLOAD_LIMIT
    enforce_quota: bool = True
    poll_processing: bool = True
    max_attempts: int = 5
    progress_interval_s: float = 0.75


@dataclass
class QueueSnapshot:
    running: bool = False
    paused: bool = False
    current_job_id: str = ""
    completed: list[str] = field(default_factory=list)
    summary: store.QueueSummary = field(default_factory=store.QueueSummary)


class PublishQueue:
    """Drives :mod:`store` jobs through a provider, one at a time."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        db_path: Path | str | None = None,
        provider_factory: ProviderFactory | None = None,
        provider_slug: str = "youtube",
        options: QueueOptions | None = None,
        project_id: str | None = None,
        owner: str | None = None,
        on_job: Callable[[str], None] | None = None,
        on_progress: Callable[[str, UploadProgress], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.conn = conn
        self.db_path = Path(db_path) if db_path else None
        self.provider_slug = provider_slug
        self.project_id = project_id
        self.owner = owner or db.current_owner("publish-queue")
        self._lease_lost: set[str] = set()
        self._last_lease_refresh = 0.0
        self._provider_factory = provider_factory
        self.options = options or QueueOptions()
        self.on_job = on_job
        self.on_progress = on_progress
        self.on_log = on_log
        self._sleep = sleep
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._canceled: set[str] = set()
        self._current: str = ""
        self._last_progress_emit = 0.0
        self.completed: list[str] = []

    # ------------------------------------------------------------------ control
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def current_job_id(self) -> str:
        return self._current

    def log(self, message: str) -> None:
        if self.on_log is not None:
            self.on_log(message)

    def start(self) -> None:
        if self.running:
            return
        if self.db_path is None:
            raise RuntimeError(
                "Starting the publishing queue in the background needs db_path: SQLite connections "
                "cannot be shared across threads. Use run_once() for synchronous execution."
            )
        self._stop.clear()
        self._paused.clear()
        self._thread = threading.Thread(target=self._loop, name="publish-queue", daemon=True)
        self._thread.start()

    def stop(self, *, wait: bool = True, timeout: float = 30.0) -> None:
        self._stop.set()
        self._paused.clear()
        thread = self._thread
        if wait and thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None

    def pause(self) -> None:
        self._paused.set()
        self.log("Queue paused; the current upload will finish.")

    def resume(self) -> None:
        self._paused.clear()
        self._maybe_start()

    def ensure_started(self) -> None:
        """Start the background loop when a private connection is available.

        Without ``db_path`` the queue can only be driven explicitly (``run_once``), which is how
        the CLI and tests use it.
        """
        if self.db_path is not None and not self.running and not self.paused:
            self.start()

    # Backwards-compatible alias used internally.
    _maybe_start = ensure_started

    def snapshot(self) -> QueueSnapshot:
        return QueueSnapshot(
            running=self.running,
            paused=self.paused,
            current_job_id=self._current,
            completed=list(self.completed),
            summary=store.QueueSummary.from_rows(
                store.jobs(self.conn, limit=500, project_id=self.project_id)
            ),
        )

    # ------------------------------------------------------------------ job control
    def enqueue(self, job_ids: Sequence[str]) -> int:
        queued = 0
        for job_id in job_ids:
            row = store.job(self.conn, job_id)
            if row is None:
                continue
            if row["status"] not in ("pending", "failed", "blocked_quota", "needs_auth"):
                continue
            if row["status"] != "pending":
                store.set_status(self.conn, job_id, "pending", error_kind="", error_message="")
            queued += 1
        if queued:
            self._maybe_start()
        return queued

    def cancel(self, job_id: str, *, remove: bool = False) -> str:
        row = store.job(self.conn, job_id)
        if row is None:
            return ""
        status = str(row["status"])
        if status == "pending":
            store.set_status(self.conn, job_id, "canceled")
            if remove:
                self.remove(job_id)
            return "canceled"
        if status in ("uploading",):
            with self._lock:
                self._canceled.add(job_id)
            self.log("Canceling the active upload after the current chunk…")
            return "canceling"
        if status in ("failed", "unverified", "blocked_quota", "needs_auth"):
            store.set_status(self.conn, job_id, "canceled")
            return "canceled"
        return status

    def retry(self, job_id: str, *, force: bool = False) -> str:
        row = store.job(self.conn, job_id)
        if row is None:
            return ""
        status = str(row["status"])
        if status == "published":
            raise PublishError(
                "This job is already published; create a new upload instead of retrying it.", PERMANENT
            )
        if status not in ("failed", "unverified", "needs_auth", "blocked_quota", "canceled", "pending"):
            return status
        kind = str(row["error_kind"] or "")
        if kind in (VALIDATION, PERMANENT) and not force:
            raise PublishError(
                "This failure will not fix itself (invalid metadata or a permanent rejection). "
                "Edit the details, then retry with force.",
                PERMANENT,
            )
        resume = kind not in (VALIDATION, PERMANENT)
        fields: dict[str, Any] = {
            "status": "pending",
            "progress": 0.0 if not resume else float(row["progress"] or 0.0),
            "bytes_sent": int(row["bytes_sent"] or 0) if resume else 0,
            "error_kind": "",
            "error_message": "",
            "finished_at": None,
        }
        if not resume:
            fields["session_uri"] = ""
        store.update_job(self.conn, job_id, **fields)
        store.record_event(self.conn, job_id, "retry", kind or status)
        self._maybe_start()
        return "pending"

    def remove(self, job_id: str) -> None:
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM publish_job WHERE id = ?", (job_id,))

    def is_canceled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._canceled or job_id in self._lease_lost or self._stop.is_set()

    # ------------------------------------------------------------------ execution
    def _loop(self) -> None:
        conn = self.conn
        owned: sqlite3.Connection | None = None
        if self.db_path is not None:
            owned = db.open_database(self.db_path)
            conn = owned
        try:
            while not self._stop.is_set():
                if self._paused.is_set():
                    self._sleep(0.5)
                    continue
                pending = store.queued_jobs(conn, project_id=self.project_id)
                if not pending:
                    break
                for job in pending:
                    if self._stop.is_set() or self._paused.is_set():
                        break
                    self._process(conn, job["id"])
        finally:
            if owned is not None:
                owned.close()

    def run_once(self, limit: int | None = None) -> list[str]:
        """Drain the queue synchronously (used by the CLI and by tests)."""
        done: list[str] = []
        for job in store.queued_jobs(self.conn, project_id=self.project_id):
            if limit is not None and len(done) >= limit:
                break
            done.append(self._process(self.conn, job["id"]))
        return done

    def _provider(self, conn: sqlite3.Connection) -> PublishingProvider:
        if self._provider_factory is not None:
            return self._provider_factory(conn)
        return default_provider(conn, self.provider_slug)

    def _process(self, conn: sqlite3.Connection, job_id: str) -> str:
        row = store.job(conn, job_id)
        if row is None:
            return job_id
        if str(row["status"]) != "pending":
            return job_id
        if self._stop.is_set():
            return job_id

        allowed, reason = (True, "")
        if self.options.enforce_quota:
            allowed, reason = store.can_upload_now(
                conn,
                self.options.daily_quota_units,
                self.options.daily_upload_limit,
                thumbnail=bool(row["thumbnail_path"]),
            )
        if not allowed:
            store.set_status(conn, job_id, "blocked_quota", error_kind=QUOTA, error_message=reason)
            self.log(reason)
            if self.on_job:
                self.on_job(job_id)
            return job_id

        # Atomic claim: exactly one worker across all windows and processes may own this
        # job. Losers return quietly; the winner's lease proves ownership and is refreshed
        # on progress so a crashed uploader's job becomes recoverable instead of stuck.
        if not db.claim_publish_job(conn, job_id, self.owner):
            self.log(f"Job {job_id[:8]} is already owned; skipping.")
            return job_id
        row = store.job(conn, job_id) or row
        self._current = job_id
        self._last_lease_refresh = time.time()
        store.update_job(conn, job_id, error_kind="", error_message="")
        store.record_event(conn, job_id, "upload.started", str(row["source_path"]))
        if self.on_job:
            self.on_job(job_id)

        provider = self._provider(conn)
        chunk = normalize_chunk_size(self.options.chunk_size)

        def progress(update: UploadProgress) -> None:
            now = time.time()
            should_emit = self.on_progress is not None and (
                now - self._last_progress_emit >= self.options.progress_interval_s or update.fraction >= 1.0
            )
            if should_emit:
                self._last_progress_emit = now
            # Heartbeat the lease (at most once a minute) so a long upload never looks
            # crashed. If the lease is gone, someone else owns this job: stop sending bytes.
            if now - self._last_lease_refresh >= 60.0:
                self._last_lease_refresh = now
                try:
                    alive = db.refresh_publish_lease(conn, job_id, self.owner)
                except Exception:  # noqa: BLE001 - a failed heartbeat must not kill the upload
                    alive = True
                if not alive:
                    with self._lock:
                        self._lease_lost.add(job_id)
                    self.log(f"Lost ownership of job {job_id[:8]}; stopping the upload.")
            store.update_job(
                conn,
                job_id,
                progress=float(update.fraction),
                bytes_sent=int(update.bytes_sent),
                bytes_total=int(update.bytes_total or row["bytes_total"] or 0),
            )
            if should_emit and self.on_progress is not None:
                self.on_progress(job_id, update)

        def session(uri: str, sent: int) -> None:
            store.update_job(conn, job_id, session_uri=uri, bytes_sent=int(sent))

        def cancel() -> bool:
            return self.is_canceled(job_id)

        attempts_left = 1
        while True:
            try:
                outcome = provider.upload(
                    row,
                    chunk_size=chunk,
                    on_progress=progress,
                    on_session=session,
                    cancel=cancel,
                )
                break
            except SessionExpired:
                if attempts_left <= 0:
                    store.append_error(conn, job_id, UNCERTAIN, "Upload session expired twice; retry to start over.")
                    store.set_status(conn, job_id, "unverified", error_kind=UNCERTAIN)
                    self._finish(job_id)
                    return job_id
                attempts_left -= 1
                store.update_job(conn, job_id, session_uri="", bytes_sent=0, progress=0.0)
                row = store.job(conn, job_id) or row
                continue
            except UploadCanceled:
                with self._lock:
                    lease_lost = job_id in self._lease_lost
                    self._lease_lost.discard(job_id)
                    self._canceled.discard(job_id)
                if lease_lost:
                    # Someone else owns this job now; leave its status alone.
                    self.log("Upload stopped after losing job ownership.")
                else:
                    store.set_status(conn, job_id, "canceled", error_kind=CANCELED)
                    self.log("Upload canceled.")
                self._finish(job_id)
                return job_id
            except PublishError as exc:
                self._fail(conn, job_id, exc)
                return job_id

        video_id = outcome.video_id
        # The upload finished but the lease may have lapsed on a stalled network: only the
        # current owner may mark the job, otherwise an uncertain response double-publishes.
        current = store.job(conn, job_id)
        if current is None or (str(current["owner"] or "") and str(current["owner"]) != self.owner):
            self.log(f"Job {job_id[:8]} changed owner during upload; leaving its status alone.")
            self._finish(job_id)
            return job_id
        store.update_job(
            conn,
            job_id,
            status="processing",
            progress=1.0,
            bytes_sent=outcome.bytes_sent or int(row["bytes_total"] or 0),
            bytes_total=int(row["bytes_total"] or 0),
            remote_video_id=video_id,
            remote_url=provider.watch_url(video_id) or outcome.url,
            session_uri="",
            error_kind="",
            error_message="",
        )
        store.record_event(conn, job_id, "upload.completed", video_id)

        thumbnail_status = str(getattr(outcome, "thumbnail_status", "") or "")
        if thumbnail_status:
            store.update_job(conn, job_id, thumbnail_status=thumbnail_status[:500])
            if thumbnail_status == "failed":
                self.log(
                    "Published, but YouTube rejected the custom thumbnail: "
                    f"{getattr(outcome, 'thumbnail_error', '') or 'unknown reason'}"
                )

        processing_status = ""
        if self.options.poll_processing and video_id:
            try:
                status = provider.video_status(str(row["account_id"] or ""), video_id)
                processing_status = str(status.get("processing_status") or "")
            except PublishError as exc:
                self.log(f"Uploaded, but the status check failed: {exc}")
                store.record_event(conn, job_id, "status.poll_failed", str(exc))

        store.update_job(
            conn,
            job_id,
            status="published",
            processing_status=processing_status,
            finished_at=db.utc_now(),
        )
        store.record_event(conn, job_id, "status.published", processing_status)
        self._mark_asset_published(conn, row)
        self.completed.append(job_id)
        self.log(f"Published {video_id or 'video'} to YouTube.")
        self._finish(job_id)
        return job_id

    def _mark_asset_published(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        asset_id = str(row["asset_id"] or "")
        if not asset_id:
            return
        current = conn.execute("SELECT review_status FROM asset WHERE id = ?", (asset_id,)).fetchone()
        if current is not None and current["review_status"] != "published":
            library.update_asset(conn, asset_id, review_status="published")

    def _fail(self, conn: sqlite3.Connection, job_id: str, exc: PublishError) -> None:
        kind = exc.kind
        status = {
            AUTH_EXPIRED: "needs_auth",
            QUOTA: "blocked_quota",
            UNCERTAIN: "unverified",
            CANCELED: "canceled",
        }.get(kind, "failed")
        store.append_error(conn, job_id, kind, str(exc))
        store.set_status(conn, job_id, status, error_kind=kind, error_message=str(exc))
        if kind == AUTH_EXPIRED:
            account_id = conn.execute("SELECT account_id FROM publish_job WHERE id = ?", (job_id,)).fetchone()
            if account_id and account_id["account_id"]:
                store.set_account_status(conn, account_id["account_id"], "revoked", error=str(exc))
        self.log(f"{status.replace('_', ' ')}: {exc}")
        self._finish(job_id)

    def _finish(self, job_id: str) -> None:
        if self._current == job_id:
            self._current = ""
        if self.on_job:
            self.on_job(job_id)


def queue_summary(
    conn: sqlite3.Connection, project_id: str | None = None
) -> store.QueueSummary:
    return store.QueueSummary.from_rows(store.jobs(conn, limit=1000, project_id=project_id))


def pending_titles(conn: sqlite3.Connection, job_ids: Iterable[str]) -> list[str]:
    out: list[str] = []
    for job_id in job_ids:
        row = store.job(conn, job_id)
        if row is not None:
            out.append(str(row["title"] or row["source_path"]))
    return out
