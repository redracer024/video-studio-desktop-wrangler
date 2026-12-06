"""R2 page: prefix tree, breadcrumbs, scoped search, honest totals and partial states."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from videostudio import db, r2
from videostudio.ui.state import AppState


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def state(qapp, tmp_path):
    path = tmp_path / "r2.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "BodySignal")
    app_state = AppState(conn=conn, db_path=path)
    app_state.set_project(project["id"])
    yield app_state, project["id"]
    conn.close()


def _scan(prefix: str = "", *, error: str = "") -> r2.BucketScan:
    keys = [
        "video/handbooks/angry-one/angry-one-b01-v01.mp4",
        "video/handbooks/angry-one/angry-one-b02-v01.mp4",
        "video/handbooks/martyr/martyr-b01-v01.mp4",
        "video/outros/brand-logo.mp4",
        "unrelated/notes.txt",
    ]
    objects = [{"Key": key, "Size": 10, "ETag": "", "LastModified": "2026-01-01"} for key in keys]
    return r2.BucketScan(
        bucket="bodysignal-media", root_prefix=prefix, objects=objects, pages=2, error=error
    )


def _page(state):
    from videostudio.ui.r2_page import R2Page

    page = R2Page(state[0])
    page.resize(1100, 700)
    return page


def test_scan_builds_a_full_tree_with_counts_and_totals(qapp, state):
    page = _page(state)
    page.apply_scan(_scan())
    qapp.processEvents()

    assert page.tree.topLevelItemCount() == 1
    root = page.tree.topLevelItem(0)
    labels = [root.child(i).text(0) for i in range(root.childCount())]
    assert any(label.startswith("video/") for label in labels)
    assert "5 indexed" in page.summary.text()
    assert "entire bucket" in page.summary.text()
    assert page.table.rowCount() == 5
    page.shutdown()


def test_prefix_navigation_filters_rows_and_updates_breadcrumbs(qapp, state):
    page = _page(state)
    page.apply_scan(_scan())
    page.navigate_prefix("video/handbooks/")
    qapp.processEvents()

    assert "prefix-limited" in page.summary.text()
    assert page.table.rowCount() == 3, "only the handbook subtree is shown"
    assert "handbooks" in page.breadcrumb.text()
    assert page.prefix_edit.text() == "video/handbooks/"

    page.navigate_prefix("video/handbooks/angry-one/")
    assert page.table.rowCount() == 2
    page.navigate_prefix("video/handbooks/nothing-here/")
    assert page.table.rowCount() == 0, "an empty prefix is shown as empty, not as the whole bucket"
    page.shutdown()


def test_search_is_scoped_to_the_indexed_inventory(qapp, state):
    page = _page(state)
    page.apply_scan(_scan())
    page.navigate_prefix("video/")
    page.search.setText("martyr")
    qapp.processEvents()
    assert page.table.rowCount() == 1

    page.navigate_prefix("video/outros/")
    qapp.processEvents()
    assert page.table.rowCount() == 0, "search never escapes the selected prefix"
    page.search.clear()
    qapp.processEvents()
    assert page.table.rowCount() == 1
    page.shutdown()


def test_a_partial_scan_is_never_labelled_complete(qapp, state):
    page = _page(state)
    scan = _scan(error="RuntimeError: service exploded mid-listing")
    page.apply_scan(scan)
    qapp.processEvents()

    assert "PARTIAL" in page.summary.text()
    assert "not the complete bucket inventory" in page.summary.toolTip()
    assert "partial" in page.tree_hint.text().lower()
    page.shutdown()


def test_switching_buckets_discards_the_old_inventory(qapp, state):
    page = _page(state)
    page.apply_scan(_scan())
    page.bucket_combo.setCurrentText("another-bucket")
    qapp.processEvents()

    assert page._scan is None
    assert page.table.rowCount() == 0
    assert "another-bucket" in page.breadcrumb.text()
    assert "Scan bucket" in page.tree_hint.text() or "index" in page.tree_hint.text()
    page.shutdown()


def test_browsing_never_creates_assets_or_assignments(qapp, state):
    app_state, project_id = state
    before_assets = app_state.conn.execute("SELECT COUNT(*) c FROM asset").fetchone()["c"]
    page = _page(state)
    page.apply_scan(_scan())
    page.navigate_prefix("video/")
    page.search.setText("brand")
    qapp.processEvents()

    assert app_state.conn.execute("SELECT COUNT(*) c FROM asset").fetchone()["c"] == before_assets
    assert app_state.conn.execute("SELECT COUNT(*) c FROM r2_object").fetchone()["c"] == 0
    assert app_state.conn.execute("SELECT COUNT(*) c FROM chapter_assignment").fetchone()["c"] == 0

    # Selecting an object only describes it; it does not reconcile or assign it.
    page.table.selectRow(0)
    qapp.processEvents()
    assert app_state.conn.execute("SELECT COUNT(*) c FROM asset").fetchone()["c"] == before_assets
    page.shutdown()


def test_remote_preview_never_builds_a_url_from_the_api_host(qapp, state, monkeypatch):
    app_state, _project = state
    page = _page(state)
    page.apply_scan(_scan())

    from videostudio import playback

    settings = r2.R2Settings(bucket="bodysignal-media", public_base="https://api.cloudflare.com/client/v4")
    calls: list[str] = []

    def fake_resolve(settings, key, **_kwargs):
        calls.append(key)
        return playback.PlaybackSource(url="https://signed.example/x?X-Amz-Signature=s", kind="presigned",
                                        key=key, expires_s=900, warning=playback.public_base_problem(settings.public_base))

    monkeypatch.setattr(playback, "resolve_playback_source", fake_resolve)
    monkeypatch.setattr(page.remote, "load", lambda key, autoplay=True: calls.append(key) or True)
    page._prefix = "video/"
    page._load_cached_objects()
    page.table.selectRow(0)
    qapp.processEvents()
    page.preview_remote()
    assert calls, "preview should resolve the selected object"
    assert "api.cloudflare.com" not in " ".join(calls)
    page.shutdown()


def test_preview_failure_is_reported_and_not_verified(qapp, state):
    page = _page(state)
    page.detail.setText("")
    page._remote_failed("video/x.mp4", "The object no longer exists at that key (404).\nRefresh the listing.")
    assert "Could not preview" in page.detail.text()
    assert "404" in page.detail.text()
    assert page._is_verified("video/x.mp4") is False
    page.shutdown()
