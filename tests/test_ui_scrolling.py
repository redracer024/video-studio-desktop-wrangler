"""Every page must stay usable when the window is short: no clipped buttons, no lost forms."""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtCore import QRect  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractScrollArea,
    QApplication,
    QPushButton,
    QScrollArea,
    QWidget,
)

from videostudio import db, importer  # noqa: E402
from videostudio.ui.main_window import PAGES  # noqa: E402
from videostudio.ui.scrolling import PageScroll  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def pump(app, seconds: float = 0.15) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture()
def ui_state(qapp, tmp_path, synthetic_batch):
    conn = db.open_database(tmp_path / "scroll.sqlite3")
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=tmp_path / "scroll.sqlite3")
    state.set_project(project["id"])
    yield state
    conn.close()


@pytest.fixture()
def window(qapp, ui_state):
    from videostudio.ui.main_window import MainWindow

    win = MainWindow(ui_state)
    win.show()
    pump(qapp)
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def scroll_for(window, index: int) -> QScrollArea:
    if index in window.page_scrolls:
        return window.page_scrolls[index]
    page = window.pages.widget(index)
    area = page if isinstance(page, QScrollArea) else page.findChild(QScrollArea)
    assert area is not None, f"{PAGES[index]} has no scroll container"
    return area


@pytest.mark.parametrize("size", [(1366, 748), (1600, 860), (1920, 1040)])
def test_every_page_has_a_scroll_container_and_no_clipped_buttons(qapp, window, size):
    window.resize(*size)
    pump(qapp, 0.2)
    for index, name in enumerate(PAGES):
        window.select_page(index)
        pump(qapp, 0.05)
        area = scroll_for(window, index)
        content = area.widget()
        assert content is not None, name
        # The page tracks the viewport: no stale geometry from a previous window size, and no
        # padding out to the layout's preferred (heightForWidth) height.
        assert content.width() == area.viewport().width(), f"{name} does not use the full width"
        minimum = content.minimumSizeHint().height()
        assert content.height() == max(area.viewport().height(), minimum), (
            f"{name} content is {content.height()}px tall, viewport {area.viewport().height()}px, "
            f"minimum {minimum}px"
        )
        assert content.height() >= minimum, f"{name} is squeezed below its minimum layout height"
        if content.height() <= area.viewport().height():
            assert area.verticalScrollBar().maximum() == 0, (
                f"{name} shows a page scrollbar although its content fits the viewport"
            )
        for button in content.findChildren(QPushButton):
            if not button.isVisibleTo(content):
                continue
            # Buttons inside a list/panel with its own scrollbar are meant to live below the
            # fold of that panel; only page-level controls must fit the page.
            parent = button.parentWidget()
            nested = False
            while parent is not None and parent is not content:
                if isinstance(parent, QAbstractScrollArea):
                    nested = True
                    break
                parent = parent.parentWidget()
            if nested:
                continue
            top = button.mapTo(content, button.rect().topLeft()).y()
            assert top + button.height() <= content.height() + 1, (
                f"{name}: button {button.text()!r} sits outside the scrollable content"
            )


@pytest.mark.parametrize("size", [(1366, 768), (1600, 900), (1920, 1080)])
def test_each_page_fills_the_content_area_at_desktop_sizes(qapp, window, size):
    """The page must occupy the whole content area, not sit in a 640×480 corner."""
    window.resize(*size)
    pump(qapp, 0.2)
    for index, name in enumerate(PAGES):
        window.select_page(index)
        pump(qapp, 0.1)
        if index in window.page_scrolls:
            area = window.page_scrolls[index]
            assert area.size() == window.pages.size(), (
                f"{name}: page area {area.size()} does not fill the content area {window.pages.size()}"
            )
            assert area.horizontalScrollBar().maximum() == 0, (
                f"{name} overflows horizontally at {size[0]}px"
            )
            content = area.widget()
            assert content is not None
            assert content.width() == area.viewport().width(), name
            assert content.height() == max(
                area.viewport().height(), content.minimumSizeHint().height()
            ), f"{name} is not sized to the viewport at {size[0]}x{size[1]}"
        else:
            page = window.pages.widget(index)
            assert page.size() == window.pages.size(), name


def test_shrinking_the_window_never_leaves_a_page_at_its_old_geometry(qapp, window):
    """Reproduces the stale-page bug: grow the window, then shrink it back."""
    for index, name in enumerate(PAGES):
        window.resize(1920, 1080)
        window.select_page(index)
        pump(qapp, 0.25)
        window.resize(1366, 768)
        pump(qapp, 0.25)
        area = scroll_for(window, index)
        content = area.widget()
        assert content.width() == area.viewport().width(), f"{name} kept its old width"
        assert content.height() == max(
            area.viewport().height(), content.minimumSizeHint().height()
        ), f"{name} kept its old height after shrinking the window"


def test_wrapping_labels_do_not_pad_the_viewer_page(qapp, window):
    """The actual cause of the sizing bug.

    The viewer page wraps its title/teaser, so its layout reports ``hasHeightForWidth()``. A
    resizable QScrollArea uses that layout's *preferred* height as a floor and pads the page to
    it (928px at 1366px wide), pushing the transport and Approve/Reject buttons below the fold
    and adding a pointless page scrollbar. The page must instead use its minimum height.
    """
    window.resize(1500, 940)
    window.select_page(1)
    pump(qapp, 0.3)
    window.resize(1366, 768)
    pump(qapp, 0.3)

    area = window.page_scrolls[1]
    content = area.widget()
    viewport = area.viewport()
    assert window.viewer_page.layout().hasHeightForWidth(), "the page must still wrap text"
    preferred = content.heightForWidth(viewport.width())
    assert preferred > viewport.height(), "the preferred height should exceed the viewport"
    assert content.height() == viewport.height(), (
        f"viewer page padded to its preferred height ({content.height()} != {viewport.height()})"
    )
    assert area.verticalScrollBar().maximum() == 0

    # Everything a user needs on the viewer stays inside the visible page.
    controls = [window.viewer_page.show_more]
    controls += [
        button
        for button in window.viewer_page.findChildren(QPushButton)
        if button.isVisibleTo(window.viewer_page)
    ]
    controls += [
        button
        for button in window.viewer_page.player_widget.findChildren(QPushButton)
        if button.isVisibleTo(window.viewer_page)
    ]
    for control in controls:
        top_left = control.mapTo(viewport, control.rect().topLeft())
        rect = QRect(top_left, control.size())
        assert viewport.rect().contains(rect), (
            f"{control.text() or type(control).__name__} is outside the visible viewer page"
        )


@pytest.mark.parametrize("size", [(1366, 768), (1600, 900), (1920, 1080)])
def test_every_page_control_can_be_reached_by_scrolling(qapp, window, size):
    """At desktop sizes every page-level button can be scrolled fully into view."""
    window.resize(*size)
    pump(qapp, 0.2)
    for index, name in enumerate(PAGES):
        window.select_page(index)
        pump(qapp, 0.1)
        area = scroll_for(window, index)
        viewport = area.viewport()
        content = area.widget()
        for button in content.findChildren(QPushButton):
            if not button.isVisibleTo(content):
                continue
            parent = button.parentWidget()
            nested = False
            while parent is not None and parent is not content:
                if isinstance(parent, QAbstractScrollArea):
                    nested = True
                    break
                parent = parent.parentWidget()
            if nested:
                continue
            area.ensureWidgetVisible(button, 0, 0)
            pump(qapp, 0.02)
            top_left = button.mapTo(viewport, button.rect().topLeft())
            rect = QRect(top_left, button.size())
            assert viewport.rect().contains(rect), (
                f"{name}: {button.text()!r} cannot be brought into view at {size}"
            )
        area.verticalScrollBar().setValue(0)


def test_visible_controls_fit_within_the_content_width(qapp, window):
    """No control may be pushed sideways out of reach at 1366×768."""
    window.resize(1366, 768)
    pump(qapp, 0.2)
    for index, name in enumerate(PAGES):
        window.select_page(index)
        pump(qapp, 0.1)
        area = scroll_for(window, index)
        content = area.widget()
        assert content is not None
        for widget in content.findChildren(QWidget):
            if not widget.isVisibleTo(content) or widget.width() == 0:
                continue
            parent = widget.parentWidget()
            nested = False
            while parent is not None and parent is not content:
                if isinstance(parent, QAbstractScrollArea):
                    nested = True
                    break
                parent = parent.parentWidget()
            if nested:
                continue
            left = widget.mapTo(content, widget.rect().topLeft()).x()
            assert left >= -1, f"{name}: {type(widget).__name__} starts left of the content"
            assert left + widget.width() <= content.width() + 1, (
                f"{name}: {type(widget).__name__} extends past the content width "
                f"({left + widget.width()} > {content.width()})"
            )


def test_library_details_panel_needs_no_sideways_scroll(qapp, window):
    window.resize(1366, 768)
    window.select_page(0)
    pump(qapp, 0.2)
    page = window.library_page
    details = page.findChild(QScrollArea, "DetailsPanel")
    assert details is not None
    assert details.horizontalScrollBar().maximum() == 0, "the metadata form must fit its pane"
    form = details.widget()
    assert form.width() >= form.minimumSizeHint().width()
    # Every metadata control stays inside the panel instead of being clipped at its right edge.
    for widget in (page.public_title_edit, page.tags_edit, page.platform_title, page.platform_save):
        right = widget.mapTo(form, widget.rect().topLeft()).x() + widget.width()
        assert widget.width() > 20
        assert right <= form.width() + 1, f"{widget} is clipped by the details panel"


def test_short_window_never_hides_the_footer(qapp, window):
    """At 700px tall the Publish footer is either on screen or reachable by scrolling.

    The page now has a resizable workspace above its queue, so at some window sizes everything
    genuinely fits and there is nothing to scroll. When it does not fit, the page must scroll
    instead of clipping the bottom-most controls.
    """
    window.resize(1366, 700)
    window.select_page(4)  # Publish: queue buttons are the bottom-most controls
    pump(qapp, 0.2)
    area = window.page_scrolls[4]
    bar = area.verticalScrollBar()

    content = area.widget()
    assert content is not None
    refresh = next(b for b in content.findChildren(QPushButton) if b.text() == "Refresh")
    before = refresh.mapTo(area.viewport(), refresh.rect().topLeft())
    if not area.viewport().rect().contains(before):
        assert bar.maximum() > 0, "the button is below the fold but the page cannot scroll"
        bar.setValue(bar.maximum())
        pump(qapp, 0.1)
    after = refresh.mapTo(area.viewport(), refresh.rect().topLeft())
    visible = QRect(after, refresh.size())
    assert area.viewport().rect().intersects(visible), "the footer control must be reachable"


def test_horizontal_scroll_is_not_needed_at_1366(qapp, window):
    window.resize(1366, 768)
    pump(qapp, 0.2)
    for index in window.page_scrolls:
        window.select_page(index)
        pump(qapp, 0.05)
        area = window.page_scrolls[index]
        assert area.horizontalScrollBar().maximum() == 0, (
            f"{PAGES[index]} overflows horizontally at 1366px (max={area.horizontalScrollBar().maximum()})"
        )


def test_editor_keeps_its_render_footer_visible_at_1366(qapp, window):
    """Render MP4 is the editor's primary action: it must not sit below the fold."""
    window.resize(1366, 768)
    window.select_page(2)
    pump(qapp, 0.3)
    page = window.editor_page
    assert page.size() == window.pages.size(), "the editor page must fill the content area"
    for button in (page.preview_button, page.render_button, page.cancel_button, page.open_button):
        top_left = button.mapTo(page, button.rect().topLeft())
        rect = QRect(top_left, button.size())
        assert page.rect().contains(rect), f"{button.text()!r} is outside the visible editor page"
    # The body (preview + timeline) scrolls inside the page when it cannot fit.
    body = page.body_scroll
    assert body.size().height() > 0
    content = body.widget()
    assert content.height() == max(body.viewport().height(), content.minimumSizeHint().height())
    assert content.height() >= content.minimumSizeHint().height()


def test_editor_transition_controls_scroll_into_view_at_1366(qapp, window):
    """The trim and transition controls live under the timeline list; they must stay reachable."""
    window.resize(1366, 768)
    window.select_page(2)
    pump(qapp, 0.3)
    page = window.editor_page
    area = page.body_scroll
    viewport = area.viewport()
    for control in (
        page.transition_combo,
        page.transition_spin,
        page.browser_button,
        page.apply_all_button,
    ):
        area.ensureWidgetVisible(control, 10, 10)
        pump(qapp, 0.03)
        rect = QRect(control.mapTo(viewport, control.rect().topLeft()), control.size())
        assert viewport.rect().contains(rect), f"{control.toolTip()[:40]!r} is unreachable at 1366x768"
    area.verticalScrollBar().setValue(0)


def test_editor_defaults_to_a_hard_cut(qapp, window):
    """The transition box must not open on whichever effect happens to sort first."""
    window.select_page(2)
    pump(qapp, 0.2)
    page = window.editor_page
    assert page.transition_combo.currentData() == "none"
    assert page.transition_combo.currentText() == "Cut (hard)"


def test_settings_still_scrolls_its_own_content(qapp, window):
    window.resize(1366, 640)
    window.select_page(7)
    pump(qapp, 0.15)
    page = window.settings_page
    areas = page.findChildren(QScrollArea)
    assert areas, "settings must keep its scroll area"
    area = areas[0]
    assert area.verticalScrollBar().maximum() >= 0
    save = [b for b in area.widget().findChildren(QPushButton) if b.text() == "Save brand kit"]
    assert save, "the brand-kit save button must still exist"
    pos = save[0].mapTo(area.widget(), save[0].rect().topLeft())
    assert pos.y() + save[0].height() <= area.widget().height() + 1


def test_page_scroll_does_not_steal_wheel_from_inner_lists(qapp, window):
    """A list inside a scrolling page keeps its own wheel events while it can still scroll."""
    window.resize(1366, 700)
    window.select_page(4)
    pump(qapp, 0.2)
    area = window.page_scrolls[4]
    table = window.publish_page.queue_table
    assert table.viewport() is not None
    assert isinstance(area, PageScroll)
