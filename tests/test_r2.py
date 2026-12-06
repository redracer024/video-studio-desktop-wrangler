"""R2 integration tests: filename parsing, reconciliation and idempotency.

All tests run offline. The saved website listing
(``content-import/media/r2-handbook-videos-listing.json`` in the BodySignal
checkout) is used as a realistic fixture when present; boto3 is never required
for these tests.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from videostudio import db, library, r2
from videostudio.r2 import HandbookRef, R2Object, canonical_key, parse_handbook_filename, reconcile_objects


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("angry-one-b04-v01.mp4", HandbookRef("angry-one", "brutal", 4, 1)),
        ("angry-one-r04-v01.mp4", HandbookRef("angry-one", "recovery", 4, 1)),
        ("batch4__prompt-090__angry-one-b04-v01.mp4", HandbookRef("angry-one", "brutal", 4, 1)),
        ("batch4__prompt-097__angry-one-r04-v01.mp4", HandbookRef("angry-one", "recovery", 4, 1)),
        ("controller-b01.mp4", HandbookRef("controller", "brutal", 1, None)),
        ("boundary-less-one-b01-p01-v03.mp4", HandbookRef("boundary-less-one", "brutal", 1, 3)),
        ("im-not-angry-one-r12-v02.mp4", HandbookRef("im-not-angry-one", "recovery", 12, 2)),
    ],
)
def test_parse_handbook_filename_valid(filename, expected):
    assert parse_handbook_filename(filename) == expected


@pytest.mark.parametrize(
    "filename",
    [
        "clip.mp4",
        "angry-one-b04-v01.mov",
        "angry-one-x04-v01.mp4",
        "angry-one-b00-v01.mp4",
        "notes.txt",
        "",
    ],
)
def test_parse_handbook_filename_rejects_ambiguous(filename):
    assert parse_handbook_filename(filename) is None


def test_batch_prefix_is_generation_metadata_not_chapter():
    """prompt-090 must not be mistaken for chapter 90."""
    ref = parse_handbook_filename("batch4__prompt-090__angry-one-b04-v01.mp4")
    assert ref is not None and ref.chapter == 4


def test_brutal_and_recovery_never_interchanged():
    assert parse_handbook_filename("x-b04-v01.mp4").handbook == "brutal"
    assert parse_handbook_filename("x-r04-v01.mp4").handbook == "recovery"


def test_canonical_key_round_trip():
    ref = HandbookRef("angry-one", "brutal", 4, 1)
    key = canonical_key(ref)
    assert key == "video/handbooks/angry-one/angry-one-b04-v01.mp4"
    assert parse_handbook_filename(key) == ref


def _insert_asset(conn, project_id, *, pattern="", guide="", chapter="", r2_key=""):
    now = db.utc_now()
    asset_id = db.new_id()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " pattern, guide, chapter, r2_key, r2_status, imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 10, 0, ?, ?, ?, ?, 'local-only', ?, ?)",
        (asset_id, project_id, f"/clips/{asset_id}.mp4", f"{asset_id}.mp4", f"{asset_id}.mp4",
         pattern, guide, chapter, r2_key, now, now),
    )
    return asset_id


def test_migration_6_adds_r2_columns_and_tables(conn):
    assert db.current_version(conn) >= 6
    cols = {row[1] for row in conn.execute("PRAGMA table_info(asset)").fetchall()}
    assert {"r2_key", "r2_status", "r2_error", "website_status", "website_url"} <= cols
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"r2_object", "r2_transfer"} <= tables


def test_reconcile_exact_key_and_metadata(conn):
    project = db.get_or_create_project(conn, "R2")
    exact_id = _insert_asset(conn, project["id"], r2_key="video/handbooks/angry-one/angry-one-b04-v01.mp4")
    meta_id = _insert_asset(conn, project["id"], pattern="Angry One", guide="Brutal",
                            chapter="Chapter 4: The Fuse")
    objects = [
        R2Object(key="video/handbooks/angry-one/angry-one-b04-v01.mp4", size_bytes=5,
                 ref=HandbookRef("angry-one", "brutal", 4, 1)),
        R2Object(key="video/handbooks/angry-one/batch9__x__angry-one-b04-v02.mp4", size_bytes=6,
                 ref=HandbookRef("angry-one", "brutal", 4, 2)),
        R2Object(key="video/handbooks/angry-one/mystery.mp4"),
    ]
    report = reconcile_objects(conn, objects, bucket="bodysignal-media")
    assert report.total == 3
    assert report.matched == 2
    assert len(report.unmatched) == 1
    assert conn.execute("SELECT r2_status FROM asset WHERE id = ?", (exact_id,)).fetchone()[0] == "uploaded"
    assert conn.execute("SELECT r2_key FROM asset WHERE id = ?", (meta_id,)).fetchone()[0] == \
        "video/handbooks/angry-one/batch9__x__angry-one-b04-v02.mp4"


def test_leading_article_in_pattern_name_does_not_block_matching(conn):
    """The catalogue says "The Self-Righteous One"; the key says ``self-righteous-one``."""
    project = db.get_or_create_project(conn, "Articles")
    asset_id = _insert_asset(conn, project["id"], pattern="The Self-Righteous One",
                             guide="Brutal", chapter="Ch.2 Offer a Test")
    key = "video/handbooks/self-righteous-one/self-righteous-one-b02-v01.mp4"
    report = reconcile_objects(
        conn,
        [R2Object(key=key, size_bytes=9, ref=parse_handbook_filename(key))],
        bucket="bodysignal-media",
        project_id=project["id"],
    )
    assert report.matched == 1
    assert conn.execute("SELECT r2_key FROM asset WHERE id = ?", (asset_id,)).fetchone()[0] == key


def test_reconcile_is_idempotent(conn):
    project = db.get_or_create_project(conn, "R2B")
    _insert_asset(conn, project["id"], pattern="Controller", guide="Brutal", chapter="Chapter 1: X")
    objects = [R2Object(key="video/handbooks/controller/controller-b01.mp4",
                        ref=HandbookRef("controller", "brutal", 1, None))]
    first = reconcile_objects(conn, objects)
    second = reconcile_objects(conn, objects)
    assert (first.matched, first.total) == (second.matched, second.total) == (1, 1)
    assert conn.execute("SELECT COUNT(*) c FROM r2_object").fetchone()["c"] == 1


def test_live_client_inventory_and_chapter_assignment_offline(conn):
    """Prove the real S3 client code lists keys and then assigns a chapter.

    The S3 endpoint is stubbed, so this exercises the production read path (pagination, ETag and
    timestamp parsing, filename metadata) without network credentials.
    """
    from datetime import datetime, timezone

    botocore_stub = pytest.importorskip("botocore.stub")
    settings = r2.R2Settings(account_id="acct", access_key_id="KEY", bucket="bodysignal-media")
    client = r2.R2Client(settings, secret="SECRET")
    s3 = client._boto()
    stubber = botocore_stub.Stubber(s3)
    stamp = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    stubber.add_response("head_bucket", {}, {"Bucket": "bodysignal-media"})
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [
                {
                    "Key": "video/handbooks/angry-one/angry-one-b04-v01.mp4",
                    "Size": 1234,
                    "ETag": '"abc123"',
                    "LastModified": stamp,
                }
            ],
            "IsTruncated": False,
        },
        {"Bucket": "bodysignal-media", "Prefix": "video/handbooks/"},
    )
    with stubber:
        connection = client.test_connection()
        objects = client.list_handbook_objects()
    assert connection["bucket"] == "bodysignal-media"
    assert len(objects) == 1
    assert objects[0].key == "video/handbooks/angry-one/angry-one-b04-v01.mp4"
    assert objects[0].etag == "abc123"
    assert objects[0].ref == HandbookRef("angry-one", "brutal", 4, 1)

    project = db.get_or_create_project(conn, "LiveR2")
    asset = _insert_asset(conn, project["id"], pattern="Angry One", guide="Brutal",
                         chapter="Chapter 4: The Fuse")
    report = reconcile_objects(conn, objects, bucket="bodysignal-media")
    assert (report.matched, report.total) == (1, 1)
    row = conn.execute("SELECT r2_key, r2_status FROM asset WHERE id = ?", (asset,)).fetchone()
    assert row["r2_key"] == "video/handbooks/angry-one/angry-one-b04-v01.mp4"
    assert row["r2_status"] == "uploaded"


def test_reconcile_ambiguous_records_conflict(conn):
    project = db.get_or_create_project(conn, "R2C")
    _insert_asset(conn, project["id"], pattern="Controller", guide="Brutal", chapter="Chapter 1: X")
    _insert_asset(conn, project["id"], pattern="Controller", guide="Brutal", chapter="Chapter 1: Y")
    objects = [R2Object(key="video/handbooks/controller/controller-b01.mp4",
                        ref=HandbookRef("controller", "brutal", 1, None))]
    report = reconcile_objects(conn, objects)
    assert report.matched == 0
    assert len(report.ambiguous) == 1
    assert conn.execute("SELECT COUNT(*) c FROM conflict WHERE kind = 'r2_ambiguous'").fetchone()["c"] == 1


def test_settings_round_trip_without_secrets_in_db(conn):
    settings = r2.load_settings(conn)
    settings.account_id = "abc123"
    settings.access_key_id = "KEYID"
    settings.bucket = "bodysignal-media"
    r2.save_settings(conn, settings, secret_access_key="SECRET")
    reloaded = r2.load_settings(conn)
    assert reloaded.account_id == "abc123"
    assert reloaded.access_key_id == "KEYID"
    dumped = conn.execute("SELECT key, value FROM app_setting").fetchall()
    assert not any("SECRET" in row["value"] for row in dumped)


def test_website_saved_listing_fixture_parses():
    """Mirrors the website's own rule: b/r parse, bs/rs are reported, never guessed."""
    from videostudio.r2 import HANDBOOK_NAME_RE  # noqa: F401
    listing = Path.home() / "cure yourlife" / "cure-your-life-" / "content-import" / "media" / "r2-handbook-videos-listing.json"
    if not listing.exists():
        pytest.skip("BodySignal checkout listing not present")
    data = json.loads(listing.read_text())
    keys = [o["key"] for o in data["objects"] if o["key"].endswith(".mp4")]
    assert len(keys) > 300
    parsed = [k for k in keys if parse_handbook_filename(k) is not None]
    assert len(parsed) > 250
    # bs/rs are unrecognized modes on the website too (reported, never guessed).
    unparsed = [k for k in keys if parse_handbook_filename(k) is None]
    assert unparsed, "expected the known bs/rs objects to stay unparsed"
    assert all(re.search(r"-(bs|rs)\d", k) for k in unparsed)


# ---------------------------------------------------------------- integrity + page
class _FakeR2Client:
    def __init__(self, remote_size: int | None) -> None:
        self.remote_size = remote_size
        self.uploads: list[str] = []

    def upload_file(self, local_path, key, *, progress=None, cancel=None) -> None:
        self.uploads.append(key)

    def download_file(self, key, local_path, *, progress=None, cancel=None) -> None:
        raise AssertionError("not under test")

    def head_size(self, key: str) -> int | None:
        return self.remote_size


def _worker_and_item(tmp_path, name: str = "clip.mp4"):
    pytest.importorskip("PySide6", reason="PySide6 is an optional dependency")
    from PySide6.QtWidgets import QApplication  # noqa: E402

    from videostudio.ui.r2_page import TransferWorker, _TransferItem  # noqa: E402

    QApplication.instance() or QApplication([])
    local = tmp_path / name
    local.write_bytes(b"x" * 64)
    worker = TransferWorker(tmp_path / "t.sqlite3", [])
    item = _TransferItem("upload", "asset-1", str(local), "video/handbooks/x/x-b01-v01.mp4", name)
    return worker, item


def test_upload_verifies_remote_byte_count(conn, tmp_path):
    worker, item = _worker_and_item(tmp_path)
    worker._transfer_one(_FakeR2Client(remote_size=64), item, "t1", conn)  # must not raise


def test_upload_size_mismatch_is_never_marked_done(conn, tmp_path):
    worker, item = _worker_and_item(tmp_path)
    with pytest.raises(RuntimeError, match="integrity check failed"):
        worker._transfer_one(_FakeR2Client(remote_size=63), item, "t1", conn)


def test_r2_page_offers_render_upload_and_missing_remote_count(conn, tmp_path):
    pytest.importorskip("PySide6", reason="PySide6 is an optional dependency")
    from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

    from videostudio.ui.r2_page import R2Page  # noqa: E402
    from videostudio.ui.state import AppState  # noqa: E402

    QApplication.instance() or QApplication([])
    project = db.get_or_create_project(conn, "R2UI")
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " review_status, imported_at, updated_at) VALUES ('a1', ?, '/c/a.mp4', 'a.mp4', 'a.mp4',"
        " 10, 0, 'approved', ?, ?)",
        (project["id"], now, now),
    )
    state = AppState(conn=conn, db_path=tmp_path / "ui.sqlite3")
    state.set_project(project["id"])
    page = R2Page(state)
    try:
        labels = [b.text() for b in page.findChildren(QPushButton)]
        assert "Upload render…" in labels
        assert "Sync remote" in labels
        assert "Link to handbook" in labels
        page.reload()
        assert "not yet on R2" in page.summary.text()
    finally:
        page.shutdown()
        page.close()
