"""Resizable workspaces: per-workspace splitter persistence, reset, and the candidate list."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication, QSplitter, QWidget

from videostudio import coverage, db
from videostudio.ui.state import AppState


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def state(qapp, tmp_path):
    path = tmp_path / "layout.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "BodySignal")
    app_state = AppState(conn=conn, db_path=path)
    app_state.set_project(project["id"])
    yield app_state, project["id"]
    conn.close()


def _ratio(sizes: list[int]) -> float:
    total = sum(sizes) or 1
    return sizes[0] / total


def _splitter(name: str) -> QSplitter:
    splitter = QSplitter()
    splitter.setObjectName(name)
    left, right = QWidget(), QWidget()
    left.setMinimumWidth(40)
    right.setMinimumWidth(40)
    splitter.addWidget(left)
    splitter.addWidget(right)
    splitter.setSizes([200, 400])
    return splitter


def test_splitter_positions_are_saved_per_workspace_and_restored(qapp, state):
    from videostudio.ui.layout import SplitterWorkspace

    app_state, _project = state
    viewer = _splitter("viewer-main")
    coverage_split = _splitter("coverage-main")
    group = SplitterWorkspace(
        None, app_state, "viewer", {"main": viewer}, defaults={"main": [200, 400]}
    )
    other = SplitterWorkspace(
        None, app_state, "coverage", {"main": coverage_split}, defaults={"main": [200, 400]}
    )
    viewer.setSizes([90, 510])
    coverage_split.setSizes([300, 300])
    group.save()
    other.save()

    restored_viewer = _splitter("viewer-main")
    SplitterWorkspace(None, app_state, "viewer", {"main": restored_viewer})
    assert _ratio(restored_viewer.sizes()) == pytest.approx(_ratio([90, 510]), abs=0.01)

    # Independently scoped: the coverage split is not affected by the viewer's position.
    restored_coverage = _splitter("coverage-main")
    SplitterWorkspace(None, app_state, "coverage", {"main": restored_coverage})
    assert _ratio(restored_coverage.sizes()) == pytest.approx(0.5, abs=0.01)
    assert restored_viewer.sizes() != restored_coverage.sizes()


def test_reset_restores_defaults_and_forgets_the_saved_position(qapp, state):
    from videostudio.ui.layout import SplitterWorkspace

    app_state, _project = state
    splitter = _splitter("viewer-main")
    group = SplitterWorkspace(
        None, app_state, "viewer", {"main": splitter}, defaults={"main": [200, 400]}
    )
    splitter.setSizes([80, 520])
    group.save()
    group.reset()
    assert _ratio(splitter.sizes()) == pytest.approx(_ratio([200, 400]), abs=0.01)

    # A fresh widget restores the defaults, not the discarded drag.
    again = _splitter("viewer-main")
    SplitterWorkspace(None, app_state, "viewer", {"main": again}, defaults={"main": [200, 400]})
    assert _ratio(again.sizes()) == pytest.approx(_ratio([200, 400]), abs=0.01)


def test_layout_is_scoped_per_project(qapp, state):
    from videostudio.ui.layout import SplitterWorkspace

    app_state, _project = state
    second = db.get_or_create_project(app_state.conn, "Second")
    first_widget = _splitter("viewer-main")
    group = SplitterWorkspace(None, app_state, "viewer", {"main": first_widget}, defaults={"main": [200, 400]})
    first_widget.setSizes([120, 480])
    group.save()

    app_state.set_project(second["id"])
    second_widget = _splitter("viewer-main")
    SplitterWorkspace(None, app_state, "viewer", {"main": second_widget}, defaults={"main": [210, 410]})
    assert _ratio(second_widget.sizes()) == pytest.approx(_ratio([210, 410]), abs=0.01)

    app_state.set_project(_project)
    back = _splitter("viewer-main")
    SplitterWorkspace(None, app_state, "viewer", {"main": back}, defaults={"main": [200, 400]})
    assert _ratio(back.sizes()) == pytest.approx(_ratio([120, 480]), abs=0.01)


def _five_candidates(tmp_path):
    files = []
    for index in range(1, 5):
        file = tmp_path / f"angry-one-b01-v{index:02d}.mp4"
        file.write_bytes(b"stub")
        files.append(file)
    candidates = [
        coverage.Candidate(
            key=f"video/handbooks/angry-one/angry-one-b01-v{index:02d}.mp4",
            filename=f"angry-one-b01-v{index:02d}.mp4",
            source="remote",
            duration_s=8.0 + index,
            size_bytes=1000 * index,
            version=index,
            confidence=0.9,
        )
        for index in range(1, 5)
    ]
    candidates.append(
        coverage.Candidate(
            asset_id="local-1",
            filename="angry-one-b01-local.mp4",
            local_path=str(files[0]),
            source="local",
            duration_s=8.0,
        )
    )
    return coverage.ChapterRow(
        pattern_slug="angry-one",
        pattern_name="Angry One",
        handbook="brutal",
        chapter=1,
        candidates=candidates,
    )


def test_all_five_candidates_are_listed_selectable_and_never_approved_by_viewing(qapp, state, tmp_path):
    app_state, project_id = state
    from videostudio.ui.coverage_page import CoveragePage

    page = CoveragePage(app_state)
    page.resize(1100, 640)
    row = _five_candidates(tmp_path)
    page._current = row
    page._load_chapter(row)
    qapp.processEvents()

    assert page.candidate_table.rowCount() == 5
    assert "5 candidate(s)" == page.candidate_count.text()
    assert page.candidate_position.text() == "1 of 5"
    assert page.candidate_table.verticalScrollBar().maximum() >= 0

    seen = []
    for index in range(5):
        page.select_candidate(index)
        qapp.processEvents()
        assert page._candidate_index() == index
        assert page.candidate_position.text() == f"{index + 1} of 5"
        seen.append(page.selected_candidate().version)
    assert seen == [1, 2, 3, 4, None]  # the local-only take last

    page.next_candidate()
    qapp.processEvents()
    assert page._candidate_index() == 4  # clamped at the last candidate
    page.previous_candidate()
    assert page.candidate_position.text() == "4 of 5"

    # Browsing is not approving: no assignment was written by selecting.
    assert app_state.conn.execute("SELECT COUNT(*) c FROM chapter_assignment").fetchone()["c"] == 0
    assert page._current.status != "approved"
    page.shutdown()


def test_the_candidate_list_can_be_resized_and_selection_survives(qapp, state, tmp_path):
    app_state, _project = state
    from videostudio.ui.coverage_page import CoveragePage

    page = CoveragePage(app_state)
    page.resize(1200, 700)
    row = _five_candidates(tmp_path)
    page._current = row
    page._load_chapter(row)
    page.select_candidate(2)
    qapp.processEvents()
    chosen = page.selected_candidate().key

    page.panes.setSizes([120, 560])
    page._candidate_splitter.setSizes([180, 260])
    page.work.setSizes([320, 700])
    qapp.processEvents()

    assert page.selected_candidate().key == chosen
    assert page.candidate_position.text() == "3 of 5"
    page.shutdown()


def test_coverage_minimum_width_fits_a_1366_screen(qapp, state):
    app_state, _project = state
    from videostudio.ui.coverage_page import CoveragePage

    page = CoveragePage(app_state)
    # The sidebar (224) + page margins must still leave room for every control.
    assert page.minimumSizeHint().width() <= 1000
    page.shutdown()
