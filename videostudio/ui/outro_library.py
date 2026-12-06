"""Outro library browser for one project.

Shows every outro the project knows about with a poster, duration and aspect ratio, lets the
user import more, preview them, and edit the editorial around each entry (name, variant, tags,
favourite, cut). Removing an entry only drops the reference; the media file is left exactly where
it is, and the dialog says so before doing it.

The dialog returns one of three outcomes:

* a library row (``selected_row``) — use it as this assembly's ending;
* ``None`` with ``explicit_no_outro`` true — the No Outro choice;
* the dialog was cancelled and nothing should change.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import db, outro_library, transitions
from .model import ThumbnailLoader
from .player import VideoPlayer
from .state import AppState

THUMB = QSize(72, 48)
ENTRY_ROLE = Qt.UserRole + 1
PATH_ROLE = Qt.UserRole + 2


class OutroLibraryDialog(QDialog):
    """Browse, preview and manage the project's outro videos."""

    def __init__(
        self,
        parent: QWidget | None,
        state: AppState,
        *,
        platform: str = "youtube",
        current_library_id: str = "",
    ) -> None:
        super().__init__(parent)
        self.state = state
        self.platform = outro_library.platform_key(platform)
        self.selected_row = None
        self.explicit_no_outro = False
        self._rows: list[dict] = []
        self._current_id = ""
        self._current_path = ""
        self._loading = False
        self._thumb_paths: dict[str, str] = {}

        self.setWindowTitle("Outro library")
        self.setObjectName("OutroLibrary")
        self.resize(1080, 700)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Brand outro library")
        title.setObjectName("Title")
        header.addWidget(title)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search name, variant, tag or filename…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.reload)
        header.addWidget(self.search, 1)
        self.variant_filter = QComboBox()
        self.variant_filter.currentIndexChanged.connect(self.reload)
        header.addWidget(self.variant_filter)
        self.favorites_only = QCheckBox("★ Favourites")
        self.favorites_only.toggled.connect(self.reload)
        header.addWidget(self.favorites_only)
        import_button = QPushButton("Import videos…")
        import_button.setToolTip("Reference more outro videos in this project (files are never copied)")
        import_button.clicked.connect(self.import_videos)
        header.addWidget(import_button)
        self.discover_button = QPushButton("Rediscover")
        self.discover_button.setToolTip(
            "Rescan the outro folders and every registered ending path. Files are only listed."
        )
        self.discover_button.clicked.connect(lambda: self.reload())
        header.addWidget(self.discover_button)
        root.addLayout(header)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        self.list.setIconSize(QSize(72, 48))
        self.list.setAlternatingRowColors(True)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.currentItemChanged.connect(lambda *_: self._load_current())
        self.list.itemDoubleClicked.connect(lambda *_: self.accept_current())
        left_layout.addWidget(self.list, 1)
        self.count_label = QLabel("")
        self.count_label.setObjectName("Meta")
        left_layout.addWidget(self.count_label)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        self.preview = VideoPlayer()
        self.preview.setMinimumHeight(280)
        right_layout.addWidget(self.preview, 1)

        meta = QLabel("")
        meta.setObjectName("Meta")
        meta.setWordWrap(True)
        self.meta = meta
        right_layout.addWidget(meta)

        form = QFormLayout()
        form.setHorizontalSpacing(12)
        self.name = QLineEdit()
        form.addRow("Name", self.name)
        self.variant = QComboBox()
        self.variant.setEditable(True)
        for suggestion in outro_library.VARIANT_SUGGESTIONS:
            self.variant.addItem(suggestion)
        form.addRow("Variant", self.variant)
        self.tags = QLineEdit()
        self.tags.setPlaceholderText("cinematic, short, launch — comma separated")
        form.addRow("Tags", self.tags)
        self.favorite = QCheckBox("Favourite this outro")
        form.addRow("", self.favorite)

        cut_row = QWidget()
        cut_layout = QHBoxLayout(cut_row)
        cut_layout.setContentsMargins(0, 0, 0, 0)
        self.transition = QComboBox()
        self.transition.addItem("Cut (hard)", "none")
        for entry in transitions.items():
            self.transition.addItem(entry.label, entry.key)
        self.transition.currentIndexChanged.connect(self._cut_changed)
        cut_layout.addWidget(self.transition, 1)
        self.cut_seconds = QDoubleSpinBox()
        self.cut_seconds.setRange(transitions.MIN_DURATION, transitions.MAX_DURATION)
        self.cut_seconds.setSingleStep(0.05)
        self.cut_seconds.setDecimals(2)
        self.cut_seconds.setSuffix(" s")
        self.cut_seconds.setValue(0.6)
        cut_layout.addWidget(self.cut_seconds)
        form.addRow("Default cut", cut_row)
        right_layout.addLayout(form)

        platform_row = QWidget()
        platform_layout = QHBoxLayout(platform_row)
        platform_layout.setContentsMargins(0, 0, 0, 0)
        self.default_button = QPushButton("Set as default")
        self.default_button.setToolTip("Remember this outro as the default for one platform in this project")
        self.default_button.clicked.connect(self.set_platform_default)
        platform_layout.addWidget(self.default_button)
        self.default_platform = QComboBox()
        for slug, label in outro_library.PLATFORMS:
            self.default_platform.addItem(label, slug)
        index = self.default_platform.findData(self.platform)
        if index >= 0:
            self.default_platform.setCurrentIndex(index)
        platform_layout.addWidget(self.default_platform)
        self.no_outro_default = QPushButton("Default: No Outro")
        self.no_outro_default.setToolTip("Make the explicit No Outro the default for this platform")
        self.no_outro_default.clicked.connect(self.set_no_outro_default)
        platform_layout.addWidget(self.no_outro_default)
        platform_layout.addStretch(1)
        right_layout.addWidget(platform_row)

        buttons = QDialogButtonBox()
        self.save_button = buttons.addButton("Save details", QDialogButtonBox.ActionRole)
        self.save_button.clicked.connect(self.save_details)
        self.remove_button = buttons.addButton("Remove from library", QDialogButtonBox.DestructiveRole)
        self.remove_button.setToolTip("Forget this entry. The video file itself is not deleted.")
        self.remove_button.clicked.connect(self.remove_current)
        self.use_button = buttons.addButton("Use ending", QDialogButtonBox.AcceptRole)
        self.use_button.setObjectName("Primary")
        self.use_button.clicked.connect(self.accept_current)
        no_button = buttons.addButton("No Outro", QDialogButtonBox.ActionRole)
        no_button.setToolTip("End this assembly after the final clip")
        no_button.clicked.connect(self.choose_no_outro)
        buttons.rejected.connect(self.reject)
        right_layout.addWidget(buttons)

        splitter.addWidget(right)
        splitter.setSizes([380, 680])
        root.addWidget(splitter, 1)

        self._thumb_loader = ThumbnailLoader(self)
        self._thumb_loader.ready.connect(self._thumb_ready)
        self.reload(select_id=current_library_id)

    # ------------------------------------------------------------------ data
    def _variant_choices(self) -> None:
        current = self.variant_filter.currentData()
        self.variant_filter.blockSignals(True)
        self.variant_filter.clear()
        self.variant_filter.addItem("All variants", "")
        if self.state.project_id:
            for variant in db.outro_variants(self.state.conn, self.state.project_id):
                self.variant_filter.addItem(variant, variant)
        index = self.variant_filter.findData(current)
        self.variant_filter.setCurrentIndex(max(0, index))
        self.variant_filter.blockSignals(False)

    def reload(self, *_args, select_id: str = "", select_path: str = "") -> None:
        """Rebuild the list from the discovery union (library + presets + folders).

        Every unused outro already on disk appears here, so a second outro can be selected without
        importing it by hand first. Nothing is registered until the user picks one.
        """
        if not self.state.project_id:
            self.list.clear()
            self.count_label.setText("Open a project to keep outros.")
            return
        self._variant_choices()
        wanted_id = select_id or self._current_id
        wanted_path = select_path or self._current_path
        self._rows = []
        self.list.blockSignals(True)
        self.list.clear()
        text = (self.search.text() or "").strip().lower()
        variant = str(self.variant_filter.currentData() or "")
        favorites = self.favorites_only.isChecked()
        entries = outro_library.discover_outros(self.state.conn, self.state.project_id)
        for entry in entries:
            haystack = " ".join(str(entry.get(key) or "") for key in ("name", "variant", "tags", "path")).lower()
            if text and text not in haystack:
                continue
            if variant and entry.get("variant") != variant:
                continue
            if favorites and not entry.get("favorite"):
                continue
            self._rows.append(entry)
            item = QListWidgetItem(self._label(entry))
            item.setData(ENTRY_ROLE, entry.get("library_id") or "")
            item.setData(PATH_ROLE, entry["path"])
            tooltip = f"{entry['path']}\n{outro_library.SOURCE_LABELS.get(entry['source'], entry['source'])}"
            if not entry.get("exists"):
                tooltip += "\n⚠ The source file is missing — it cannot be previewed or rendered"
            item.setToolTip(tooltip)
            self.list.addItem(item)
            self._request_thumb(item, entry)
        self.list.blockSignals(False)
        defaults = db.outro_defaults(self.state.conn, self.state.project_id)
        default_names = []
        for slug, outro_id in defaults.items():
            outro = db.get_outro_clip(self.state.conn, outro_id) if outro_id else None
            if outro is not None:
                default_names.append(f"{outro_library.platform_label(slug)}: {outro['name']}")
            elif slug:
                default_names.append(f"{outro_library.platform_label(slug)}: No Outro")
        registered = sum(1 for entry in self._rows if entry.get("library_id"))
        missing = sum(1 for entry in self._rows if not entry.get("exists"))
        self.count_label.setText(
            f"{len(self._rows)} available outro(s) · {registered} in the library"
            + (f" · {missing} missing on disk" if missing else "")
            + ((" · default " + " · ".join(default_names)) if default_names else "")
        )
        if self.list.count():
            target = 0
            for index in range(self.list.count()):
                item = self.list.item(index)
                if wanted_id and item.data(ENTRY_ROLE) == wanted_id:
                    target = index
                    break
                if wanted_path and item.data(PATH_ROLE) == wanted_path:
                    target = index
                    break
            self.list.setCurrentRow(target)
        else:
            self._load_current()

    @staticmethod
    def _label(entry: dict) -> str:
        star = "★ " if entry.get("favorite") else ""
        moment = f"{entry.get('duration_s') or 0:.2f}s" if entry.get("duration_s") else "duration unknown"
        bits = [moment]
        if entry.get("aspect"):
            bits.append(str(entry["aspect"]))
        if entry.get("width") and entry.get("height"):
            bits.append(f"{entry['width']}×{entry['height']}")
        if entry.get("variant"):
            bits.append(str(entry["variant"]))
        if entry.get("tags"):
            bits.append(str(entry["tags"]))
        kind = entry.get("source") or "library"
        if kind != "library":
            bits.append("not registered")
        if not entry.get("exists"):
            bits.append("⚠ missing")
        return f"{star}{entry.get('name', '')}\n" + " · ".join(bits)

    def _request_thumb(self, item: QListWidgetItem, entry: dict) -> None:
        path = str(entry["path"])
        try:
            stamp = Path(path).stat().st_mtime_ns
        except OSError:
            return
        pixmap = self._thumb_loader.request(path, stamp)
        if pixmap is not None:
            item.setIcon(QIcon(pixmap))
        self._thumb_paths[path] = path

    def _thumb_ready(self, path: str, cache_file: str) -> None:
        if not cache_file or path not in self._thumb_paths:
            return
        pixmap = QPixmap(cache_file)
        if pixmap.isNull():
            return
        for index in range(self.list.count()):
            item = self.list.item(index)
            if item.data(PATH_ROLE) == path:
                item.setIcon(QIcon(pixmap.scaled(THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation)))
                break

    # ------------------------------------------------------------------ current entry
    def _current_entry(self) -> dict | None:
        item = self.list.currentItem()
        if item is None:
            return None
        wanted_path = item.data(PATH_ROLE)
        return next((row for row in self._rows if row["path"] == wanted_path), None)

    def _load_current(self) -> None:
        entry = self._current_entry()
        self._loading = True
        try:
            if entry is None:
                self._current_id = ""
                self._current_path = ""
                self.preview.clear()
                self.meta.setText("No outro videos found. Import one, or put files in the outro folder.")
                for widget in (self.name, self.tags):
                    widget.clear()
                self.favorite.setChecked(False)
                self.save_button.setEnabled(False)
                self.remove_button.setEnabled(False)
                self.use_button.setEnabled(False)
                return
            registered = bool(entry.get("library_id"))
            self._current_id = str(entry.get("library_id") or "")
            self._current_path = str(entry.get("path") or "")
            self.save_button.setEnabled(registered)
            self.remove_button.setEnabled(registered)
            self.use_button.setEnabled(bool(entry.get("exists")))
            self.name.setText(str(entry.get("name") or ""))
            index = self.variant.findText(str(entry.get("variant") or ""))
            if index < 0:
                self.variant.setEditText(str(entry.get("variant") or ""))
            else:
                self.variant.setCurrentIndex(index)
            self.tags.setText(str(entry.get("tags") or ""))
            self.favorite.setChecked(bool(entry.get("favorite")))
            cut = self.transition.findData(str(entry.get("transition") or "none"))
            self.transition.setCurrentIndex(max(0, cut))
            self.cut_seconds.setValue(float(entry.get("transition_duration_s") or 0.6))
            self.cut_seconds.setEnabled(
                transitions.get(str(entry.get("transition") or "none")).engine != "cut"
            )
            path = Path(str(entry.get("path") or ""))
            exists = path.is_file()
            self._probe_entry(entry)
            details = [f"{float(entry.get('duration_s') or 0):.2f}s"]
            if entry.get("aspect"):
                details.append(str(entry["aspect"]))
            if entry.get("width") and entry.get("height"):
                details.append(f"{entry['width']}×{entry['height']}")
            if entry.get("variant"):
                details.append(str(entry["variant"]))
            source = outro_library.SOURCE_LABELS.get(entry.get("source"), entry.get("source") or "library")
            details.append(source)
            if not exists:
                details.append("⚠ file missing — cannot be previewed or rendered")
            self.meta.setText(f"{path.name} · " + " · ".join(details) + f"\n{path}")
            if exists:
                QTimer.singleShot(0, lambda p=str(path): self.preview.set_source(p, autoplay=False))
            else:
                self.preview.clear()
                self.preview.show_error("The source file is missing. Restore it, or choose another outro.")
        finally:
            self._loading = False

    def _probe_entry(self, entry: dict) -> None:
        """Fill in duration/aspect for a file that is not registered yet (once per selection)."""
        if entry.get("duration_s") and entry.get("aspect"):
            return
        path = Path(str(entry.get("path") or ""))
        if not path.is_file():
            return
        try:
            info = outro_library.probe_outro(path)
        except Exception:  # noqa: BLE001 - a broken file shows as unknown, never crashes the dialog
            return
        entry["duration_s"] = float(info.duration_s or 0.0)
        entry["width"] = info.width
        entry["height"] = info.height
        entry["aspect"] = outro_library.aspect_label(info.width, info.height)

    def _cut_changed(self) -> None:
        entry = transitions.get(str(self.transition.currentData() or "none"))
        self.cut_seconds.setEnabled(entry.engine != "cut")

    # ------------------------------------------------------------------ actions
    def import_videos(self) -> None:
        if not self.state.project_id:
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Import outro videos",
            str(Path.home()),
            "Videos (*.mp4 *.mov *.webm *.m4v)",
        )
        if not paths:
            return
        result = outro_library.import_outros(self.state.conn, self.state.project_id, paths)
        self.reload(select_id=str(result.imported[0]["id"]) if result.imported else "")
        if result.errors:
            detail = "\n".join(f"{name}: {reason}" for name, reason in result.errors[:8])
            QMessageBox.warning(self, "Import outros", f"Some files were skipped:\n{detail}")
        if result.imported:
            self.state.message(f"Added {len(result.imported)} outro(s) to the library")

    def save_details(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if not entry.get("library_id"):
            self.state.message("Pick the file to add it to the library first")
            return
        key = str(self.transition.currentData() or "none")
        try:
            db.update_outro_clip(
                self.state.conn,
                str(entry["library_id"]),
                name=self.name.text(),
                variant=self.variant.currentText().strip(),
                tags=", ".join(
                    part.strip().lower() for part in self.tags.text().split(",") if part.strip()
                ),
                favorite=self.favorite.isChecked(),
                transition=key,
                transition_duration_s=0.0 if key == "none" else self.cut_seconds.value(),
                transition_direction=transitions.get(key).default_direction,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Outro", str(exc))
            return
        self.reload(select_id=str(entry["library_id"]))
        self.state.message("Outro details saved")

    def remove_current(self) -> None:
        entry = self._current_entry()
        if entry is None or not entry.get("library_id"):
            self.state.message("This file is not in the library yet")
            return
        answer = QMessageBox.question(
            self,
            "Remove from library",
            f"Remove “{entry['name']}” from this project's library?\n\n"
            f"The video file stays where it is:\n{entry['path']}\n\n"
            "Existing assemblies keep their own outro settings.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        db.delete_outro_clip(self.state.conn, str(entry["library_id"]))
        self.reload()
        self.state.message("Removed from the library (file kept)")

    def set_platform_default(self) -> None:
        entry = self._current_entry()
        if entry is None or not self.state.project_id:
            return
        if not entry.get("library_id"):
            self.state.message("Add this file to the library before making it a default")
            return
        platform = str(self.default_platform.currentData() or self.platform)
        db.set_outro_default(self.state.conn, self.state.project_id, platform, str(entry["library_id"]))
        self.reload(select_id=str(entry["library_id"]))
        self.state.message(
            f"“{entry['name']}” is now the {outro_library.platform_label(platform)} default"
        )

    def set_no_outro_default(self) -> None:
        if not self.state.project_id:
            return
        platform = str(self.default_platform.currentData() or self.platform)
        db.set_outro_default(self.state.conn, self.state.project_id, platform, "")
        self.reload(select_id=self._current_id)
        self.state.message(f"{outro_library.platform_label(platform)} default is now No Outro")

    def accept_current(self) -> None:
        entry = self._current_entry()
        if entry is None:
            self.state.message("Choose an outro first")
            return
        if not entry.get("exists"):
            QMessageBox.warning(
                self,
                "Outro unavailable",
                f"“{entry.get('name')}” has no file at\n{entry.get('path')}\n\n"
                "Restore the file or choose another outro. Nothing was changed.",
            )
            return
        if not entry.get("library_id"):
            # Referencing a discovered file is the only write: the media itself stays untouched.
            result = outro_library.import_outros(
                self.state.conn, self.state.project_id, [entry["path"]]
            )
            if not result.imported:
                reason = result.errors[0][1] if result.errors else "the file could not be read"
                QMessageBox.warning(self, "Outro", f"Could not use this file:\n{reason}")
                return
            self._current_id = str(result.imported[0]["id"])
            self.selected_row = result.imported[0]
        else:
            row = db.get_outro_clip(self.state.conn, str(entry["library_id"]))
            if row is None:
                self.state.message("That library entry no longer exists")
                return
            self.selected_row = row
        self.explicit_no_outro = False
        self.accept()

    def choose_no_outro(self) -> None:
        self.selected_row = None
        self.explicit_no_outro = True
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.preview.stop()
        super().closeEvent(event)
