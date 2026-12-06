"""Viewer file browser: search, filters, sorting, selection persistence, filtered navigation."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from videostudio import db, library
from videostudio.ui.state import AppState

CLIPS = (
    # filename, pattern, guide, chapter, duration, status, r2, exists
    ("angry-one-b01-v01.mp4", "The Angry One", "Brutal", "Ch.1: The Grenade", 12.0, "approved", True, True),
    ("angry-one-b02-v01.mp4", "The Angry One", "Brutal", "Ch.2: The Aftermath", 9.0, "needs_review", False, True),
    ("martyr-r01-v01.mp4", "Martyr", "Recovery", "Ch.1: The Ledger", 15.0, "rejected", True, True),
    ("defensive-one-b03.mp4", "The Defensive One", "Brutal", "Ch.3: The Drawbridge", 7.5, "imported", False, False),
    ("stray-clip-without-identity.mp4", "", "", "", 3.0, "imported", False, False),
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def state(qapp, tmp_path):
    path = tmp_path / "viewer.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "BodySignal")
    now = db.utc_now()
    root = tmp_path / "clips"
    root.mkdir()
    root_id = db.new_id()
    batch_id = db.new_id()
    conn.execute(
        "INSERT INTO source_root (id, project_id, path, label, added_at) VALUES (?, ?, ?, 'clips', ?)",
        (root_id, project["id"], str(root), now),
    )
    conn.execute(
        "INSERT INTO source_batch (id, root_id, rel_path, path, label, discovered_at)"
        " VALUES (?, ?, 'clips', ?, 'clips', ?)",
        (batch_id, root_id, str(root), now),
    )
    for index, (filename, pattern, guide, chapter, duration, status, linked, exists) in enumerate(CLIPS):
        clip = root / filename
        if exists:
            clip.write_bytes(b"not really a video")  # thumbnails fail harmlessly in the background
        prompt_id = None
        if pattern:
            prompt_id = db.new_id()
            conn.execute(
                "INSERT INTO prompt_record (id, batch_id, prompt_text, prompt_number, pattern, guide,"
                " chapter, first_seen_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (prompt_id, batch_id, f"{pattern} prompt", index + 1, pattern, guide, chapter, now, now),
            )
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " batch_id, prompt_record_id, pattern, guide, chapter, review_status, duration_s,"
            " width, height, r2_key, r2_status, imported_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 100, 0, ?, ?, ?, ?, ?, ?, ?, 1080, 1920, ?, ?, ?, ?)",
            (
                db.new_id(), project["id"], str(clip), filename, filename,
                batch_id if prompt_id else None, prompt_id,
                pattern, guide, chapter, status, duration,
                f"video/handbooks/{filename}" if linked else "",
                "uploaded" if linked else "local-only", now, now,
            ),
        )
    conn.commit()
    app_state = AppState(conn=conn, db_path=path)
    app_state.set_project(project["id"])
    yield app_state, project["id"], root
    conn.close()


def _browser(state):
    from videostudio.ui.viewer_browser import ViewerBrowser

    browser = ViewerBrowser(state)
    browser.resize(360, 600)
    return browser


def test_browser_lists_every_clip_with_counts(qapp, state):
    app_state, _project, _root = state
    browser = _browser(app_state)
    assert browser.model.rowCount() == len(CLIPS)
    assert "5 of 5" in browser.count_label.text()
    assert browser.model.rows[0]["filename"] == "angry-one-b01-v01.mp4"  # filename order by default
    browser.deleteLater()


def test_search_covers_filename_pattern_handbook_chapter_and_folder(qapp, state):
    app_state, _project, _root = state
    browser = _browser(app_state)

    browser.search.setText("martyr")
    browser.reload()
    assert [row["filename"] for row in browser.model.rows] == ["martyr-r01-v01.mp4"]

    browser.search.setText("Ch.2")
    browser.reload()
    assert [row["filename"] for row in browser.model.rows] == ["angry-one-b02-v01.mp4"]

    browser.search.setText("Recovery")
    browser.reload()
    assert [row["filename"] for row in browser.model.rows] == ["martyr-r01-v01.mp4"]

    browser.search.setText("clips")  # the folder column
    browser.reload()
    assert browser.model.rowCount() == len(CLIPS)
    browser.deleteLater()


def test_availability_and_status_filters(qapp, state):
    app_state, _project, _root = state
    browser = _browser(app_state)

    browser.file_filter.setCurrentIndex(browser.file_filter.findData("r2"))
    see = {row["filename"] for row in browser.model.rows}
    assert see == {"angry-one-b01-v01.mp4", "martyr-r01-v01.mp4"}

    browser.file_filter.setCurrentIndex(browser.file_filter.findData("missing"))
    assert {row["filename"] for row in browser.model.rows} == {
        "defensive-one-b03.mp4", "stray-clip-without-identity.mp4"
    }

    browser.file_filter.setCurrentIndex(0)
    browser.status_filter.setCurrentIndex(browser.status_filter.findData("approved"))
    assert {row["filename"] for row in browser.model.rows} == {"angry-one-b01-v01.mp4"}

    browser.status_filter.setCurrentIndex(browser.status_filter.findData("unresolved"))
    assert {row["filename"] for row in browser.model.rows} == {"stray-clip-without-identity.mp4"}
    browser.deleteLater()


def test_sorting_covers_filename_import_pattern_chapter_and_duration(qapp, state):
    app_state, _project, _root = state
    browser = _browser(app_state)

    browser.sort_combo.setCurrentIndex(browser.sort_combo.findData("duration"))
    durations = [row["duration_s"] for row in browser.model.rows]
    assert durations == sorted(durations)

    browser.sort_combo.setCurrentIndex(browser.sort_combo.findData("chapter"))
    chapters = [row["chapter"] for row in browser.model.rows]
    assert chapters[0].startswith("Ch.1")  # numbered chapters first, unnumbered rows last
    assert chapters[-1] == ""

    browser.sort_combo.setCurrentIndex(browser.sort_combo.findData("pattern"))
    patterns = [row["pattern"] for row in browser.model.rows]
    assert patterns == sorted(patterns, key=lambda value: value or "~")
    browser.deleteLater()


def test_selection_survives_reload_and_filters_keep_it_reachable(qapp, state):
    app_state, _project, _root = state
    browser = _browser(app_state)
    browser.view.setCurrentIndex(browser.model.index(2, 0))
    chosen = browser.current_id()
    assert chosen

    browser.reload()
    assert browser.current_id() == chosen
    assert app_state.viewer_asset_id in ("", chosen)

    # A filter that hides the clip falls back to the first visible row instead of vanishing.
    browser.search.setText("martyr")
    browser.reload()
    assert browser.current_id() == browser.model.rows[0]["id"]
    browser.deleteLater()


def test_browser_order_matches_the_viewer_queue(qapp, state):
    app_state, _project, _root = state
    from videostudio.ui.viewer_page import ViewerPage

    page = ViewerPage(app_state)
    page.resize(1100, 700)
    page.load_queue()
    assert page.order == page.browser.asset_ids()
    first = page.order[0]
    page.next()
    assert page.order[page.position] != first
    assert page.browser.current_id() == page.order[page.position]
    page.stop()
    page.deleteLater()


def test_wide_search_is_opt_in_for_the_library(qapp, state):
    app_state, project_id, _root = state
    default = library.query(app_state.conn, library.AssetFilter(project_id=project_id, search="Ch.2"))
    wide = library.query(app_state.conn, library.AssetFilter(project_id=project_id, wide_search="Ch.2"))
    assert default == []
    assert [row["filename"] for row in wide] == ["angry-one-b02-v01.mp4"]
