"""Main window: sidebar navigation and page wiring."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from .. import db, library
from .. import projects as project_lib
from . import theme
from .editor_page import EditorPage
from .help import ShortcutsDialog, apply_layout, load_layout, save_layout
from .project_dialog import ActivityDialog, ProjectEditDialog, ProjectManagerDialog
from .coverage_page import CoveragePage
from .imports_page import ImportsPage
from .library_page import LibraryPage
from .publish_page import PublishPage
from .r2_page import R2Page
from .scrolling import PageScroll
from .settings_page import SettingsPage
from .state import AppState
from .viewer_page import ViewerPage

PAGES = ("Library", "Viewer", "Editor", "Imports", "Publish", "R2", "Coverage", "Settings")


class MainWindow(QMainWindow):
    def __init__(self, state: AppState) -> None:
        super().__init__()
        self.state = state
        self._activity_dialog: ActivityDialog | None = None
        self._update_title()
        self.resize(1500, 940)
        self.setMinimumSize(1024, 640)
        self._build_file_menu()

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.pages = QStackedWidget()
        self.library_page = LibraryPage(state, self)
        self.viewer_page = ViewerPage(state, self)
        self.editor_page = EditorPage(state, self)
        self.imports_page = ImportsPage(state, self)
        self.publish_page = PublishPage(state, self)
        self.r2_page = R2Page(state, self)
        self.coverage_page = CoveragePage(state, self)
        self.settings_page = SettingsPage(state, self)
        # Most pages are wrapped so a short window scrolls the page instead of hiding whichever
        # control happens to be last in the layout. Settings scrolls itself, and the editor keeps
        # its render footer pinned while only its preview/timeline body scrolls, so neither needs
        # an outer scroll container.
        self.page_scrolls: dict[int, PageScroll] = {}
        for index, page in enumerate(
            (
                self.library_page,
                self.viewer_page,
                self.editor_page,
                self.imports_page,
                self.publish_page,
                self.r2_page,
                self.coverage_page,
                self.settings_page,
            )
        ):
            if page is self.editor_page or page is self.settings_page:
                self.pages.addWidget(page)
                continue
            wrapper = PageScroll(page)
            self.page_scrolls[index] = wrapper
            self.pages.addWidget(wrapper)

        self.sidebar = self._build_sidebar()
        layout.addWidget(self.sidebar)
        layout.addWidget(self.pages, 1)
        self.setCentralWidget(central)

        status = QStatusBar()
        self.setStatusBar(status)
        self.state.hub.status_message.connect(lambda text: status.showMessage(text, 6000))
        self.state.hub.open_in_viewer.connect(self._open_viewer)
        self.state.hub.add_to_assembly.connect(self._add_to_assembly)
        self.state.hub.library_changed.connect(self._refresh_footer)
        self.imports_page.conflicts_changed.connect(self._refresh_footer)
        self.state.hub.project_changed.connect(lambda _pid: self._refresh_footer())
        self.library_page.open_viewer.connect(self._open_viewer)
        self.library_page.add_to_assembly.connect(self._add_to_assembly)
        self.library_page.publish_requested.connect(self._publish_asset)
        self.library_page.r2_requested.connect(self._open_r2_asset)
        self.viewer_page.open_library.connect(self._open_asset_in_library)
        self.viewer_page.library_changed.connect(self.library_page.reload)
        self.publish_page.open_settings.connect(lambda: self.select_page(PAGES.index("Settings")))
        self.editor_page.open_library_requested.connect(lambda: self.select_page(0))
        self.editor_page.publish_requested.connect(self._publish_rendered)
        self.publish_page.library_changed.connect(self.library_page.reload)
        self.viewer_page.fullscreen_changed.connect(self._viewer_fullscreen)

        for index, key in enumerate(tuple(f"Ctrl+{number}" for number in range(1, len(PAGES) + 1))):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(lambda idx=index: self.select_page(idx))

        # Ctrl+S saves the assembly recipe while the editor is open; elsewhere it is a no-op.
        save_plan = QShortcut(QKeySequence("Ctrl+S"), self)
        save_plan.activated.connect(self._save_current_plan)

        self.library_page.reload(reset_view=True)
        self.imports_page.reload()
        self.settings_page.load_brand_kit()
        self._refresh_footer()

        # Restore the window size, active page and panel positions from this project's session.
        self.splitters = self.findChildren(QSplitter)
        restored_page = apply_layout(
            self, self.splitters, load_layout(self.state.conn, self.state.project_id)
        )
        self.select_page(restored_page if restored_page is not None else 0)
        self.state.hub.project_changed.connect(lambda _pid: self._update_title())

        help_shortcut = QShortcut(QKeySequence("F1"), self)
        help_shortcut.activated.connect(self.show_shortcuts)

        reset_shortcut = QShortcut(QKeySequence("Ctrl+0"), self)
        reset_shortcut.activated.connect(self.reset_layout)
        self._build_view_menu()

    # ------------------------------------------------------------------ widgets
    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(224)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 18, 14, 14)
        layout.setSpacing(8)

        brand = QLabel("Video Studio")
        brand.setObjectName("Title")
        layout.addWidget(brand)
        subtitle = QLabel("local-first clip studio")
        subtitle.setObjectName("Meta")
        layout.addWidget(subtitle)
        layout.addSpacing(10)

        self.project_combo = QComboBox()
        self._refresh_project_combo()
        index = self.project_combo.findData(self.state.project_id)
        if index >= 0:
            self.project_combo.setCurrentIndex(index)
        self.project_combo.currentIndexChanged.connect(self._project_changed)
        layout.addWidget(self.project_combo)
        layout.addSpacing(12)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for index, name in enumerate(PAGES):
            button = QPushButton(name)
            button.setObjectName("Nav")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _=False, idx=index: self.select_page(idx))
            self.nav_group.addButton(button, index)
            layout.addWidget(button)
        layout.addStretch(1)

        self.footer = QLabel("")
        self.footer.setObjectName("Meta")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)

        hint = QLabel("A approve · R reject · F favorite\nCtrl+E add to assembly\n↑↓ navigate · ←→ pattern")
        hint.setObjectName("Meta")
        layout.addWidget(hint)
        shortcuts = QPushButton("Keyboard shortcuts (F1)")
        shortcuts.setToolTip("Show every shortcut, including playback and editor keys")
        shortcuts.clicked.connect(self.show_shortcuts)
        layout.addWidget(shortcuts)
        return sidebar

    # ------------------------------------------------------------------ navigation
    def select_page(self, index: int) -> None:
        if not (0 <= index < self.pages.count()):
            return
        self.pages.setCurrentIndex(index)
        button = self.nav_group.button(index)
        if button is not None:
            button.setChecked(True)
        if index == 0:
            self.library_page.reload()
        elif index == 1:
            # Return to the clip the viewer was last on, not to the first row of the catalog.
            asset_id = self.state.viewer_asset_id or self.library_page.current_id
            self.viewer_page.load_queue()
            if asset_id:
                self.viewer_page.show_asset(asset_id)
        elif index == 2:
            self.editor_page.load_brand_defaults()
        elif index == 3:
            self.imports_page.reload()
        elif index == 4:
            self.publish_page.reload()
        elif index == 5:
            self.r2_page.reload()
        elif index == 6:
            self.coverage_page.reload()
        elif index == 7:
            self.settings_page.load_brand_kit()
            self.settings_page.refresh_accounts()

    def show_shortcuts(self) -> None:
        ShortcutsDialog(self).exec()

    # ------------------------------------------------------------------ layout
    def _build_view_menu(self) -> None:
        menu = self.menuBar().addMenu("&View")
        reset = QAction("Reset layout for this workspace", self)
        reset.setShortcut(QKeySequence("Ctrl+0"))
        reset.setToolTip("Restore the default panel sizes on the current page")
        reset.triggered.connect(self.reset_layout)
        menu.addAction(reset)
        reset_all = QAction("Reset every workspace layout", self)
        reset_all.triggered.connect(self.reset_all_layouts)
        menu.addAction(reset_all)

    def _current_page_widget(self) -> QWidget:
        page = self.pages.currentWidget()
        if isinstance(page, PageScroll):
            return page.content
        return page

    def reset_layout(self) -> None:
        """Reset only the workspace that is on screen; other pages keep their layout."""
        page = self._current_page_widget()
        reset = getattr(page, "reset_layout", None)
        if callable(reset):
            reset()
            self.state.message("Layout reset for this workspace")
        else:
            self.state.message("This workspace has no adjustable panels")

    def reset_all_layouts(self) -> None:
        for page in (
            self.library_page, self.viewer_page, self.editor_page, self.imports_page,
            self.publish_page, self.r2_page, self.coverage_page, self.settings_page,
        ):
            reset = getattr(page, "reset_layout", None)
            if callable(reset):
                reset()
        self.state.message("Every workspace layout was reset")

    def _save_current_plan(self) -> None:
        if self.pages.currentIndex() == 2:
            self.editor_page.save_plan()

    def _refresh_project_combo(self) -> None:
        """Sidebar switcher lists active projects; archived ones live in the Manager."""
        self.project_combo.blockSignals(True)
        try:
            current = self.project_combo.currentData() if hasattr(self, "project_combo") else ""
            self.project_combo.clear()
            for project in project_lib.list_projects(self.state.conn):
                self.project_combo.addItem(project["name"], project["id"])
            index = self.project_combo.findData(self.state.project_id or current)
            self.project_combo.setCurrentIndex(max(0, index))
        finally:
            self.project_combo.blockSignals(False)

    def _project_changed(self) -> None:
        project_id = self.project_combo.currentData()
        if project_id:
            self.state.set_project(project_id)
            self.library_page.reload(reset_view=True)
            self.imports_page.reload()
            self.settings_page.load_brand_kit()
            self._refresh_footer()
            self._update_title()

    def _open_viewer(self, asset_id: str) -> None:
        self.select_page(1)
        self.viewer_page.show_asset(asset_id)

    def _open_asset_in_library(self, asset_id: str) -> None:
        self.select_page(0)
        row = self.state.asset(asset_id)
        if row is None:
            return
        self.library_page.reload()
        position = self.library_page.model.index_of(asset_id)
        if position >= 0:
            index = self.library_page.model.index(position, 0)
            self.library_page.view.setCurrentIndex(index)
            self.library_page.view.scrollTo(index)

    def _add_to_assembly(self, asset_id: str) -> None:
        self.editor_page.add_asset(asset_id)
        self.select_page(2)

    def _publish_asset(self, asset_id: str) -> None:
        self.select_page(4)
        self.publish_page.focus_asset(asset_id)

    def _publish_rendered(self, render_id: str) -> None:
        """Open Publishing with the finished render selected as the upload source."""
        self.select_page(PAGES.index("Publish"))
        try:
            self.publish_page.reload()
            if self.publish_page.select_render_source(render_id):
                self.state.message("Publishing the rendered video")
            else:
                self.state.message("That render is no longer in the catalogue")
        except (AttributeError, RuntimeError) as exc:
            self.state.message(f"Could not open Publishing: {exc}")

    def _open_r2_asset(self, asset_id: str) -> None:
        self.select_page(5)
        self.r2_page.focus_asset(asset_id)

    def _viewer_fullscreen(self, active: bool) -> None:
        """Hide the chrome so fullscreen playback is actually fullscreen."""
        self.sidebar.setVisible(not active)
        self.statusBar().setVisible(not active)
        if not active:
            self.select_page(1)

    def _refresh_footer(self) -> None:
        counts = library.status_counts(self.state.conn, self.state.project_id or None)
        total = sum(counts.values())
        approved = counts.get("approved", 0)
        findings = len(library.conflicts(self.state.conn))
        self.footer.setText(f"{total} clips · {approved} approved\n{findings} open finding(s)")

    # ------------------------------------------------------------------ file menu / windows
    def _update_title(self) -> None:
        name = self.state.project_name or "Video Studio"
        self.setWindowTitle(f"{name} — Video Studio")

    def _build_file_menu(self) -> None:
        from . import windows as window_registry

        menu = self.menuBar().addMenu("&File")
        new_action = QAction("&New Project…", self)
        new_action.triggered.connect(self._new_project)
        menu.addAction(new_action)
        open_action = QAction("&Open Project…", self)
        open_action.triggered.connect(self._open_project_here)
        menu.addAction(open_action)

        self.new_window_menu = QMenu("Open in &New Window", self)
        menu.addMenu(self.new_window_menu)
        self.recent_menu = QMenu("Recent Projects", self)
        menu.addMenu(self.recent_menu)
        menu.aboutToShow.connect(self._refresh_window_menus)

        manager_action = QAction("Project &Manager…", self)
        manager_action.triggered.connect(self._open_manager)
        menu.addAction(manager_action)
        activity_action = QAction("Activity…", self)
        activity_action.triggered.connect(self._open_activity)
        menu.addAction(activity_action)
        menu.addSeparator()
        close_action = QAction("&Close Project", self)
        close_action.setShortcut(QKeySequence("Ctrl+W"))
        close_action.triggered.connect(self.close)
        menu.addAction(close_action)
        self._window_registry = window_registry

    def _refresh_window_menus(self) -> None:
        from . import windows as window_registry

        self.new_window_menu.clear()
        for project in project_lib.list_projects(self.state.conn):
            action = QAction(project["name"], self)
            action.triggered.connect(
                lambda _=False, pid=project["id"]: window_registry.open_project_window(
                    self.state.db_path, pid
                )
            )
            self.new_window_menu.addAction(action)
        if not project_lib.list_projects(self.state.conn):
            empty = QAction("(no projects)", self)
            empty.setEnabled(False)
            self.new_window_menu.addAction(empty)

        self.recent_menu.clear()
        known = {project["id"]: project["name"] for project in self.state.projects()}
        recent = [pid for pid in db.get_recent_projects(self.state.conn) if pid in known]
        for project_id in recent:
            action = QAction(known[project_id], self)
            action.triggered.connect(lambda _=False, pid=project_id: self._switch_project(pid))
            self.recent_menu.addAction(action)
        if not recent:
            empty = QAction("(empty)", self)
            empty.setEnabled(False)
            self.recent_menu.addAction(empty)

    def _switch_project(self, project_id: str) -> None:
        index = self.project_combo.findData(project_id)
        if index >= 0:
            self.project_combo.setCurrentIndex(index)
        else:
            self.state.set_project(project_id)
            self._refresh_project_combo()
            self._project_changed()

    def _new_project(self) -> None:
        dialog = ProjectEditDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if not values["name"]:
            QMessageBox.warning(self, "New project", "Give the project a name.")
            return
        try:
            row = project_lib.create_project(
                self.state.conn, values["name"],
                template=values["template"], description=values["description"],
            )
        except ValueError as exc:
            QMessageBox.warning(self, "New project", str(exc))
            return
        choice = QMessageBox.question(
            self, "Project created",
            f"“{row['name']}” is ready. Open it in this window or a new one?",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
        )
        # Yes = here, No = new window, Cancel = stay (project kept for later).
        if choice == QMessageBox.Yes:
            self._refresh_project_combo()
            self._switch_project(row["id"])
        elif choice == QMessageBox.No:
            from . import windows as window_registry

            window_registry.open_project_window(self.state.db_path, row["id"])
        self._refresh_project_combo()

    def _open_project_here(self) -> None:
        dialog = ProjectManagerDialog(self.state, self)
        if dialog.exec() == QDialog.Accepted:
            self._refresh_project_combo()
            self._project_changed()

    def _open_manager(self) -> None:
        dialog = ProjectManagerDialog(self.state, self)
        dialog.exec()
        self._refresh_project_combo()
        self._project_changed()

    def _open_activity(self) -> None:
        if self._activity_dialog is None:
            self._activity_dialog = ActivityDialog(self.state, self)
        self._activity_dialog.refresh()
        self._activity_dialog.show()
        self._activity_dialog.raise_()
        self._activity_dialog.activateWindow()

    def _own_jobs_running(self) -> str:
        notes: list[str] = []
        try:
            if self.publish_page.queue.running or self.publish_page.queue.current_job_id:
                notes.append("a YouTube upload")
        except (AttributeError, RuntimeError):
            pass
        try:
            if self.r2_page._transfer_worker is not None:
                notes.append("an R2 transfer")
        except (AttributeError, RuntimeError):
            pass
        try:
            if self.imports_page.worker is not None:
                notes.append("an import scan")
        except (AttributeError, RuntimeError):
            pass
        return " and ".join(notes)

    def closeEvent(self, event) -> None:  # noqa: N802
        running = self._own_jobs_running()
        if running:
            answer = QMessageBox.question(
                self, "Close project",
                f"This window has {running} in progress. Closing stops this window's workers;"
                " other windows keep running. Close anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
        self.viewer_page.stop()
        try:
            self.publish_page.shutdown()
        except (AttributeError, RuntimeError):
            pass
        try:
            self.r2_page.shutdown()
        except (AttributeError, RuntimeError):
            pass
        try:
            self.coverage_page.shutdown()
        except (AttributeError, RuntimeError):
            pass
        for page in (
            self.library_page, self.viewer_page, self.editor_page, self.imports_page,
            self.publish_page, self.r2_page, self.settings_page,
        ):
            group = getattr(page, "layout_group", None)
            if group is not None:
                try:
                    group.save()
                except (RuntimeError, AttributeError):
                    pass
        save_layout(
            self.state.conn, self, self.findChildren(QSplitter),
            self.pages.currentIndex(), self.state.project_id,
        )
        try:
            self._window_registry.unregister(self)
        except AttributeError:
            pass
        try:
            self.state.conn.close()
        except Exception:  # noqa: BLE001 - closing is best-effort at shutdown
            pass
        super().closeEvent(event)
