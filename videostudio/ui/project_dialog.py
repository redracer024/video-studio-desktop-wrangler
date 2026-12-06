"""Project Manager: create, open, rename, archive, export and back up projects.

One catalogue database holds every project; this dialog treats a project as a unit without
ever touching another project's rows. Deleting a project removes its catalogue rows only:
shared original media files on disk are never deleted, and media identities stay because
other projects may reference the same bytes.
"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import db
from .. import projects as project_lib
from ..publish import store as publish_store
from .state import AppState


def _clips(conn, project_id: str) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM asset WHERE project_id = ?", (project_id,)).fetchone()
    return int(row["c"]) if row else 0


def _open_jobs(conn, project_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM publish_job WHERE project_id = ?"
        " AND status IN ('pending', 'uploading', 'processing')",
        (project_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


class ProjectEditDialog(QDialog):
    """Create a project from a template, or rename / redescribe an existing one."""

    def __init__(self, parent: QWidget | None = None, *, name: str = "", template: str = "general",
                 description: str = "", creating: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle("New project" if creating else "Project details")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit(name or "")
        self.name_edit.setPlaceholderText("e.g. Satirical Comedy")
        form.addRow("Name", self.name_edit)
        self.template_combo = QComboBox()
        for template_id in project_lib.template_ids():
            info = project_lib.TEMPLATES[template_id]
            self.template_combo.addItem(info["label"] + " — " + info["description"], template_id)
        index = self.template_combo.findData(template)
        self.template_combo.setCurrentIndex(max(0, index))
        self.template_combo.setEnabled(creating)
        form.addRow("Template", self.template_combo)
        self.desc_edit = QPlainTextEdit(description or "")
        self.desc_edit.setPlaceholderText("Optional description")
        self.desc_edit.setFixedHeight(64)
        form.addRow("Description", self.desc_edit)
        layout.addLayout(form)
        note = QLabel(
            "The template seeds metadata fields, publishing defaults and the R2 prefix."
            " It never alters the shared application or other projects."
        )
        note.setObjectName("Meta")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> dict:
        return {
            "name": self.name_edit.text().strip(),
            "template": str(self.template_combo.currentData() or "general"),
            "description": self.desc_edit.toPlainText().strip(),
        }


class DestinationDialog(QDialog):
    """Per-project accounts and destinations: which channel, bucket and defaults this project uses."""

    def __init__(self, state: AppState, project_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.project_id = project_id
        project = state.conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        self.setWindowTitle("Destinations — " + (project["name"] if project else project_id[:8]))
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)

        youtube = db.get_project_destination(state.conn, project_id, "youtube")
        youtube_defaults = db.destination_defaults(youtube)
        assigned = youtube["account_id"] if youtube and youtube["account_id"] else ""
        accounts = publish_store.account_rows(state.conn, "youtube")

        form = QFormLayout()
        self.account_combo = QComboBox()
        self.account_combo.addItem("(none — uploads disabled for this project)", "")
        for row in accounts:
            label = str(row["channel_title"] or row["channel_id"]) + " (" + str(row["channel_id"]) + ")"
            self.account_combo.addItem(label, row["id"])
        index = self.account_combo.findData(assigned)
        self.account_combo.setCurrentIndex(max(0, index))
        form.addRow("YouTube channel", self.account_combo)
        hint = QLabel(
            "Only channels assigned here can receive this project's uploads."
            " A channel stays with its project until explicitly reassigned."
        )
        hint.setObjectName("Meta")
        hint.setWordWrap(True)
        form.addRow("", hint)

        self.visibility_combo = QComboBox()
        for value, label in (("private", "Private"), ("unlisted", "Unlisted"), ("public", "Public")):
            self.visibility_combo.addItem(label, value)
        vis = str(youtube_defaults.get("visibility") or "private")
        self.visibility_combo.setCurrentIndex(max(0, self.visibility_combo.findData(vis)))
        form.addRow("Default visibility", self.visibility_combo)
        self.category_edit = QLineEdit(str(youtube_defaults.get("category") or ""))
        self.category_edit.setPlaceholderText("YouTube category id, e.g. 22")
        form.addRow("Default category", self.category_edit)
        tags = youtube_defaults.get("tags") or []
        self.tags_edit = QLineEdit(", ".join(tags) if isinstance(tags, list) else str(tags))
        self.tags_edit.setPlaceholderText("Comma separated default tags")
        form.addRow("Default tags", self.tags_edit)

        r2 = db.get_project_destination(state.conn, project_id, "r2")
        self.bucket_edit = QLineEdit(r2["bucket"] if r2 else "")
        self.bucket_edit.setPlaceholderText("e.g. bodysignal-media (blank = global fallback)")
        form.addRow("R2 bucket", self.bucket_edit)
        self.prefix_edit = QLineEdit(r2["prefix"] if r2 and r2["prefix"] else "")
        self.prefix_edit.setPlaceholderText("e.g. video/comedy/")
        form.addRow("R2 prefix", self.prefix_edit)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        account_id = str(self.account_combo.currentData() or "") or None
        tags = [tag.strip() for tag in self.tags_edit.text().split(",") if tag.strip()]
        with db.transaction(self.state.conn):
            db.set_project_destination(
                self.state.conn, self.project_id, "youtube",
                account_id=account_id,
                defaults={
                    "visibility": str(self.visibility_combo.currentData() or "private"),
                    "category": self.category_edit.text().strip(),
                    "tags": tags,
                },
            )
            db.set_project_destination(
                self.state.conn, self.project_id, "r2",
                bucket=self.bucket_edit.text().strip(),
                prefix=self.prefix_edit.text().strip(),
            )
            db.audit(self.state.conn, "project.destinations", self.project_id, {})
        self.state.message("Destinations saved")
        self.accept()


class ProjectManagerDialog(QDialog):
    """List every project with lifecycle actions. Emits nothing; callers re-read state."""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("Project Manager")
        self.setMinimumSize(640, 420)
        layout = QVBoxLayout(self)

        title = QLabel("Projects")
        title.setObjectName("Title")
        layout.addWidget(title)

        self.list = QListWidget()
        self.list.itemSelectionChanged.connect(self._selection_changed)
        self.list.itemDoubleClicked.connect(lambda _item: self._open_here())
        layout.addWidget(self.list, 1)

        self.detail = QLabel("")
        self.detail.setObjectName("Meta")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)

        buttons = QHBoxLayout()
        self.new_button = QPushButton("New…")
        self.new_button.clicked.connect(self._new)
        buttons.addWidget(self.new_button)
        self.open_button = QPushButton("Open")
        self.open_button.setObjectName("Primary")
        self.open_button.clicked.connect(self._open_here)
        buttons.addWidget(self.open_button)
        self.rename_button = QPushButton("Rename…")
        self.rename_button.clicked.connect(self._rename)
        buttons.addWidget(self.rename_button)
        self.archive_button = QPushButton("Archive")
        self.archive_button.clicked.connect(self._toggle_archive)
        buttons.addWidget(self.archive_button)
        self.dest_button = QPushButton("Destinations…")
        self.dest_button.clicked.connect(self._destinations)
        buttons.addWidget(self.dest_button)
        buttons.addStretch(1)
        self.export_button = QPushButton("Export…")
        self.export_button.clicked.connect(self._export)
        buttons.addWidget(self.export_button)
        self.delete_button = QPushButton("Delete…")
        self.delete_button.clicked.connect(self._delete)
        buttons.addWidget(self.delete_button)
        layout.addLayout(buttons)

        bottom = QHBoxLayout()
        self.backup_button = QPushButton("Back up catalogue…")
        self.backup_button.clicked.connect(self._backup)
        bottom.addWidget(self.backup_button)
        bottom.addStretch(1)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom)

        self.refresh()

    def selected_id(self) -> str:
        item = self.list.currentItem()
        return str(item.data(Qt.UserRole)) if item else ""

    def refresh(self) -> None:
        current = self.selected_id() or self.state.project_id
        self.list.clear()
        for entry in project_lib.list_projects(self.state.conn, include_archived=True):
            status = "" if entry["status"] == "active" else " [" + entry["status"] + "]"
            template = project_lib.template_label(entry.get("template") or "general")
            text = entry["name"] + status + "  ·  " + template + "  ·  " + str(entry["clips"]) + " clips"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, entry["id"])
            self.list.addItem(item)
            if entry["id"] == current:
                self.list.setCurrentItem(item)
        self._selection_changed()

    def _selection_changed(self) -> None:
        project_id = self.selected_id()
        has = bool(project_id)
        for button in (self.open_button, self.rename_button, self.archive_button,
                       self.dest_button, self.export_button, self.delete_button):
            button.setEnabled(has)
        if not has:
            self.detail.setText("")
            self.archive_button.setText("Archive")
            return
        row = self.state.conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            self.detail.setText("")
            return
        self.archive_button.setText("Unarchive" if row["status"] == "archived" else "Archive")
        dest_youtube = db.get_project_destination(self.state.conn, project_id, "youtube")
        dest_r2 = db.get_project_destination(self.state.conn, project_id, "r2")
        channel = ""
        if dest_youtube and dest_youtube["account_id"]:
            account = publish_store.account(self.state.conn, str(dest_youtube["account_id"]))
            channel = (account["channel_title"] or account["channel_id"]) if account else "(missing)"
        detail = (
            "Template: " + project_lib.template_label(row["template"] or "general")
            + "  ·  " + str(_clips(self.state.conn, project_id)) + " clips"
            + "  ·  " + str(_open_jobs(self.state.conn, project_id)) + " open upload(s)"
            + "\nYouTube: " + (channel or "(no channel assigned)")
            + "  ·  R2: " + ((dest_r2["bucket"] + " / " + dest_r2["prefix"]) if dest_r2 and dest_r2["bucket"] else "(global fallback)")
        )
        if row["description"]:
            detail += "\n" + row["description"]
        self.detail.setText(detail)

    def _new(self) -> None:
        dialog = ProjectEditDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if not values["name"]:
            QMessageBox.warning(self, "New project", "Give the project a name.")
            return
        try:
            row = project_lib.create_project(
                self.state.conn, values["name"], template=values["template"],
                description=values["description"],
            )
        except ValueError as exc:
            QMessageBox.warning(self, "New project", str(exc))
            return
        self.state.message("Created project " + row["name"])
        self.refresh()

    def _open_here(self) -> None:
        project_id = self.selected_id()
        if project_id:
            self.state.set_project(project_id)
            db.push_recent_project(self.state.conn, project_id)
            self.accept()

    def _rename(self) -> None:
        project_id = self.selected_id()
        if not project_id:
            return
        row = self.state.conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        dialog = ProjectEditDialog(
            self, name=row["name"], template=row["template"] or "general",
            description=row["description"] or "", creating=False,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if not values["name"]:
            QMessageBox.warning(self, "Rename", "Give the project a name.")
            return
        project_lib.rename_project(self.state.conn, project_id, values["name"])
        self.state.conn.execute(
            "UPDATE project SET description = ? WHERE id = ?", (values["description"], project_id)
        )
        self.refresh()

    def _toggle_archive(self) -> None:
        project_id = self.selected_id()
        if not project_id:
            return
        row = self.state.conn.execute("SELECT status FROM project WHERE id = ?", (project_id,)).fetchone()
        if row["status"] == "archived":
            project_lib.unarchive_project(self.state.conn, project_id)
        else:
            if project_id == self.state.project_id:
                QMessageBox.information(
                    self, "Archive", "Switch to another project first — the open project cannot be archived."
                )
                return
            project_lib.archive_project(self.state.conn, project_id)
        self.refresh()

    def _destinations(self) -> None:
        project_id = self.selected_id()
        if project_id and DestinationDialog(self.state, project_id, self).exec() == QDialog.Accepted:
            self.refresh()

    def _export(self) -> None:
        project_id = self.selected_id()
        if not project_id:
            return
        row = self.state.conn.execute("SELECT name, slug FROM project WHERE id = ?", (project_id,)).fetchone()
        path, _ = QFileDialog.getSaveFileName(
            self, "Export project", (row["slug"] or "project") + "-export.json", "JSON (*.json)"
        )
        if not path:
            return
        snapshot = project_lib.export_project(self.state.conn, project_id)
        Path(path).write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
        QMessageBox.information(
            self, "Export",
            "Exported " + row["name"] + " to " + path + "."
            + "\nSecrets are never included: reconnected channels re-link by channel id.",
        )

    def _delete(self) -> None:
        project_id = self.selected_id()
        if not project_id:
            return
        total = self.state.conn.execute("SELECT COUNT(*) AS c FROM project").fetchone()["c"]
        if total <= 1:
            QMessageBox.information(
                self, "Delete", "The last project cannot be deleted. Create another one first."
            )
            return
        if project_id == self.state.project_id:
            QMessageBox.information(
                self, "Delete", "Switch to another project first — the open project cannot be deleted."
            )
            return
        row = self.state.conn.execute("SELECT name FROM project WHERE id = ?", (project_id,)).fetchone()
        clips = _clips(self.state.conn, project_id)
        answer = QMessageBox.warning(
            self, "Delete project",
            "Delete '" + row["name"] + "' (" + str(clips) + " clips) and all of its publishing history?"
            + "\n\nThe original video files on disk are kept, and other projects are untouched."
            + " This cannot be undone — export first if you might need the metadata.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        project_lib.delete_project(self.state.conn, project_id)
        self.state.message("Deleted project " + row["name"])
        self.refresh()

    def _backup(self) -> None:
        try:
            result = project_lib.backup_catalog(self.state.db_path)
        except Exception as exc:
            QMessageBox.warning(self, "Back up catalogue", "Backup failed: " + str(exc))
            return
        QMessageBox.information(
            self, "Back up catalogue",
            "Verified backup written to\n" + result["backup"] + "\nCounts recorded in\n" + result["counts"],
        )


class ActivityDialog(QDialog):
    """Global activity monitor: every running job across all projects, one glance."""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("Activity")
        self.setMinimumSize(560, 360)
        layout = QVBoxLayout(self)
        title = QLabel("Activity across all projects")
        title.setObjectName("Title")
        layout.addWidget(title)
        self.text = QLabel("")
        self.text.setObjectName("Meta")
        self.text.setWordWrap(True)
        self.text.setAlignment(Qt.AlignTop)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.text, 1)
        row = QHBoxLayout()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        row.addWidget(refresh)
        row.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        row.addWidget(buttons)
        layout.addLayout(row)
        self.refresh()

    def refresh(self) -> None:
        conn = self.state.conn
        names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM project")}
        lines: list = []
        uploads = conn.execute(
            "SELECT project_id, status, COUNT(*) AS c FROM publish_job"
            " WHERE status IN ('pending', 'uploading', 'processing') GROUP BY project_id, status"
        ).fetchall()
        if uploads:
            lines.append("YouTube uploads:")
            for row in uploads:
                lines.append("  - " + names.get(row["project_id"], "(unknown)") + ": " + row["status"] + " x " + str(row["c"]))
        transfers = conn.execute(
            "SELECT project_id, status, COUNT(*) AS c FROM r2_transfer"
            " WHERE status IN ('pending', 'running') GROUP BY project_id, status"
        ).fetchall()
        if transfers:
            lines.append("R2 transfers:")
            for row in transfers:
                lines.append("  - " + names.get(row["project_id"], "(unknown)") + ": " + row["status"] + " x " + str(row["c"]))
        imports = conn.execute(
            "SELECT r.project_id, COUNT(*) AS c FROM import_run i"
            " JOIN source_root r ON r.id = i.root_id WHERE i.status = 'running' GROUP BY r.project_id"
        ).fetchall()
        if imports:
            lines.append("Imports:")
            for row in imports:
                lines.append("  - " + names.get(row["project_id"], "(unknown)") + ": running x " + str(row["c"]))
        owners = conn.execute(
            "SELECT owner, COUNT(*) AS c FROM publish_job WHERE status = 'uploading' AND owner <> ''"
            " GROUP BY owner"
        ).fetchall()
        if owners:
            lines.append("Upload owners:")
            for row in owners:
                lines.append("  - " + row["owner"] + ": " + str(row["c"]) + " job(s)")
        self.text.setText("\n".join(lines) if lines else "Idle — no running jobs in any project.")
