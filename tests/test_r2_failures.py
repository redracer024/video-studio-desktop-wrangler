"""R2 failure modes: missing/invalid credentials, denied access, network errors, a listing that
dies mid-pagination, and the promise that none of it damages what was already verified.

The S3 transport is faked at the ``boto3`` boundary (the same seam the real client uses); every
assertion about the catalogue, the inventory and the editorial decisions is made against a real
SQLite database.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from videostudio import coverage, db, manifest, r2
from videostudio.publish import secrets

SECRET = "sk-live-SUPERSECRET-do-not-log-9f2a"
ACCESS_KEY = "AKIAIOSFODNN7EXAMPLE"
KEY = "video/handbooks/angry-one/angry-one-b04-v01.mp4"


class _Boom(Exception):
    """Stands in for botocore's ClientError / EndpointConnectionError."""


def _install_client(monkeypatch, client) -> None:
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: client  # noqa: ARG005
    botocore = types.ModuleType("botocore")
    config = types.ModuleType("botocore.config")

    class Config:  # noqa: D401 - signature only
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

    config.Config = Config
    botocore.config = config
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", config)


class _Paginator:
    def __init__(self, pages, error: Exception | None = None) -> None:
        self.pages = pages
        self.error = error

    def paginate(self, **kwargs):  # noqa: ARG002
        for page in self.pages:
            yield page
        if self.error is not None:
            raise self.error


class _Client:
    def __init__(self, pages=None, error=None, head_error: Exception | None = None) -> None:
        self.pages = pages or []
        self.error = error
        self.head_error = head_error

    def get_paginator(self, name: str):  # noqa: ARG002
        return _Paginator(self.pages, self.error)

    def head_bucket(self, Bucket):  # noqa: N803 - boto3 API
        if self.head_error is not None:
            raise self.head_error
        return {}


def _settings() -> r2.R2Settings:
    return r2.R2Settings(
        account_id="0123456789abcdef0123456789abcdef",
        access_key_id=ACCESS_KEY,
        bucket="bodysignal-media",
        public_base="https://pub-example.r2.dev",
    )


def _store_secret(secret: str = SECRET) -> None:
    secrets.store().save(r2.R2_SECRET_KEY, {"access_key_id": ACCESS_KEY, "secret_access_key": secret})


def _page(*keys: str) -> dict:
    return {
        "Contents": [
            {"Key": key, "Size": 1024, "ETag": '"abc"', "LastModified": "2026-12-01T00:00:00Z"}
            for key in keys
        ]
    }


def _seed(conn, project_id: str) -> str:
    """One real inventory row plus an approved chapter, i.e. what a working sync leaves behind."""
    r2.reconcile_objects(
        conn,
        [r2.R2Object(key=KEY, size_bytes=1024, etag="abc", ref=r2.parse_handbook_filename(KEY))],
        bucket="bodysignal-media",
        project_id=project_id,
    )
    coverage.choose(conn, project_id, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY)
    coverage.approve(conn, project_id, pattern="Angry One", handbook="brutal", chapter=4)
    return KEY


def _state(conn, project_id: str) -> tuple[int, str, str]:
    objects = conn.execute(
        "SELECT COUNT(*) c FROM r2_object WHERE project_id = ?", (project_id,)
    ).fetchone()["c"]
    row = conn.execute(
        "SELECT status, r2_key FROM chapter_assignment WHERE project_id = ?", (project_id,)
    ).fetchone()
    return objects, str(row["status"]), str(row["r2_key"])


def test_missing_credentials_are_reported_without_reading_them(monkeypatch, conn):
    _install_client(monkeypatch, _Client())
    project = db.get_or_create_project(conn, "NoCreds")
    empty = r2.R2Settings(bucket="bodysignal-media")  # no account id, no key, no secret
    with pytest.raises(RuntimeError) as excinfo:
        list(r2.R2Client(empty).list_objects())
    message = str(excinfo.value)
    assert "credentials are missing" in message
    assert SECRET not in message and ACCESS_KEY not in message
    # Nothing was written into the database just to try the connection either.
    assert conn.execute("SELECT COUNT(*) c FROM app_setting WHERE key LIKE 'r2.%'").fetchone()["c"] == 0
    assert db.current_version(conn) == db.SCHEMA_VERSION
    assert project


def test_denied_bucket_reports_the_error_without_the_secret(monkeypatch, conn):
    _store_secret()
    _install_client(monkeypatch, _Client(head_error=_Boom("AccessDenied: bucket not authorised")))
    with pytest.raises(Exception) as excinfo:  # noqa: PT011 - provider error type is botocore's
        r2.R2Client(_settings()).test_connection()
    assert SECRET not in str(excinfo.value)
    hints = "\n".join(r2.diagnostics_hint(_settings()))
    assert SECRET not in hints
    assert "AKIA" not in hints.split("access key id")[1].splitlines()[0] or "…" in hints


def test_manifest_and_export_never_contain_credentials(monkeypatch, conn):
    _store_secret()
    project = db.get_or_create_project(conn, "BodySignal")
    pid = str(project["id"])
    r2.save_settings(conn, _settings(), secret_access_key=SECRET)
    _seed(conn, pid)
    payload = manifest.build_manifest(conn, pid, bucket="bodysignal-media").payload
    text = json.dumps(payload)
    assert SECRET not in text
    assert ACCESS_KEY not in text
    assert payload["storage"]["bucket"] == "bodysignal-media"


def test_partial_pagination_failure_keeps_the_previous_inventory(monkeypatch, tmp_path):
    """The sync lists everything before it writes anything: a stall on page 2 changes nothing."""
    db_path = tmp_path / "sync.sqlite3"
    conn = db.open_database(db_path)
    project = db.get_or_create_project(conn, "BodySignal")
    pid = str(project["id"])
    r2.save_settings(conn, _settings(), secret_access_key=SECRET)
    _seed(conn, pid)
    before = _state(conn, pid)
    conn.close()

    _install_client(
        monkeypatch,
        _Client(
            pages=[_page("video/handbooks/angry-one/angry-one-b04-v02.mp4")],
            error=_Boom("EndpointConnectionError: connection reset while listing"),
        ),
    )

    from videostudio.ui.r2_page import SyncWorker

    worker = SyncWorker(db_path, pid)
    failures: list[str] = []
    done: list[object] = []
    worker.failed.connect(failures.append)
    worker.finished_ok.connect(done.append)
    worker.run()  # QThread worker body, called directly so the assertion is deterministic

    assert done == []
    assert len(failures) == 1
    assert "connection reset" in failures[0]
    assert SECRET not in failures[0]

    after_conn = db.open_database(db_path)
    assert _state(after_conn, pid) == before  # nothing lost, nothing half-written
    assert after_conn.execute("SELECT COUNT(*) c FROM r2_transfer").fetchone()["c"] == 0
    after_conn.close()


def test_interrupted_sync_does_not_erase_assignments(monkeypatch, tmp_path):
    db_path = tmp_path / "sync2.sqlite3"
    conn = db.open_database(db_path)
    project = db.get_or_create_project(conn, "BodySignal")
    pid = str(project["id"])
    r2.save_settings(conn, _settings(), secret_access_key=SECRET)
    _seed(conn, pid)
    before = _state(conn, pid)

    # A listing that succeeds but returns an empty prefix (e.g. wrong prefix configured) must not
    # be read as "everything was deleted".
    _install_client(monkeypatch, _Client(pages=[_page()]))
    from videostudio.ui.r2_page import SyncWorker

    worker = SyncWorker(db_path, pid)
    summaries: list[dict] = []
    worker.finished_ok.connect(summaries.append)
    worker.run()
    assert summaries and summaries[0]["total"] == 0
    assert _state(conn, pid) == before
    conn.close()


def test_truncated_inventory_never_deletes_verified_objects(conn):
    project = db.get_or_create_project(conn, "BodySignal")
    pid = str(project["id"])
    key = _seed(conn, pid)
    # A second, partial reconcile that knows nothing about a previously verified object.
    r2.reconcile_objects(
        conn,
        [r2.R2Object(key="video/handbooks/angry-one/angry-one-b09-v01.mp4", size_bytes=2)],
        bucket="bodysignal-media",
        project_id=pid,
    )
    keys = {
        row["key"]
        for row in conn.execute("SELECT key FROM r2_object WHERE project_id = ?", (pid,)).fetchall()
    }
    assert key in keys
    row = conn.execute(
        "SELECT status, r2_key FROM chapter_assignment WHERE project_id = ?", (pid,)
    ).fetchone()
    assert (row["status"], row["r2_key"]) == ("approved", key)
