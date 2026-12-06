"""A/B comparison for outro videos and the cut that joins them.

Rendering a full assembly per idea would make experimenting expensive, so every candidate here is
rendered as a deliberately short clip: the tail of the last source clip, the chosen transition and
the head of the chosen outro. The result is a real FFmpeg render through the same ``Renderer`` as
the final export, not a simulated preview.

The winner can be applied to this assembly, to a hand-picked set of saved assemblies, or to all of
them. Rotation through the selected outros is deterministic and opt-in; shuffling is a separate,
explicit choice.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import db, edl, outro_library, render, transitions
from ..paths import cache_dir, require_toolchain
from .player import VideoPlayer
from .state import AppState

MAX_COMBOS = 6


class CompareWorker(QThread):
    """Render every candidate short preview, one after another, off the UI thread."""

    progress = Signal(int, int, str)
    combo_done = Signal(int, str, str)  # index, path, error

    def __init__(self, source: edl.EditPlan, combos: list[outro_library.Combination], out_dir: Path, parent=None) -> None:
        super().__init__(parent)
        self.source = source
        self.combos = combos
        self.out_dir = out_dir
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:  # noqa: D102 - QThread API
        try:
            tools = require_toolchain()
            self.out_dir.mkdir(parents=True, exist_ok=True)
            renderer = render.Renderer(
                conn=None,
                tools=tools,
                options=render.RenderOptions(
                    output_dir=self.out_dir,
                    validate=False,
                    keep_log=False,
                    extra_ffmpeg_args=["-preset", "veryfast", "-crf", "25"],
                ),
            )
        except Exception as exc:  # noqa: BLE001 - reported per candidate
            for index in range(len(self.combos)):
                self.combo_done.emit(index, "", str(exc)[:400])
            return
        total = len(self.combos)
        for index, combo in enumerate(self.combos):
            if self._cancel:
                self.combo_done.emit(index, "", "canceled")
                continue
            self.progress.emit(index, total, f"Rendering {index + 1} of {total}: {combo.label}")
            try:
                plan = outro_library.comparison_plan(self.source, combo)
                result = renderer.render(plan, output_dir=self.out_dir)
            except Exception as exc:  # noqa: BLE001 - one bad combination is not fatal
                self.combo_done.emit(index, "", str(exc)[:400])
                continue
            if result.status == "ok" and result.path:
                self.combo_done.emit(index, str(result.path), "")
            else:
                self.combo_done.emit(index, "", (result.error or "render failed")[:400])
        self.progress.emit(total, total, "Done")


class OutroCompareDialog(QDialog):
    """Pick outros and cuts, watch them, then apply the winning ending."""

    def __init__(
        self,
        parent: QWidget | None,
        state: AppState,
        plan: edl.EditPlan,
        *,
        plan_id: str | None = None,
        apply_current=None,
        platform: str = "youtube",
    ) -> None:
        super().__init__(parent)
        self.state = state
        self.plan = plan
        self.plan_id = plan_id
        self.apply_current = apply_current
        self.platform = outro_library.platform_key(platform)
        self.worker: CompareWorker | None = None
        self.combos: list[outro_library.Combination] = []
        self.paths: dict[int, str] = {}
        self.applied = False

        self.setWindowTitle("Outro A/B comparison")
        self.setObjectName("OutroCompare")
        self.resize(1180, 760)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(8)

        title = QLabel("Compare endings")
        title.setObjectName("Title")
        root.addWidget(title)
        source_label = QLabel(self._source_text())
        source_label.setObjectName("Meta")
        source_label.setWordWrap(True)
        root.addWidget(source_label)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        # ---------------------------------------------------------------- choices
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("Outros (check up to three)"))
        self.outro_list = QListWidget()
        self.outro_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.outro_list.setAlternatingRowColors(True)
        self.outro_list.itemChanged.connect(self._update_estimate)
        left_layout.addWidget(self.outro_list, 2)

        left_layout.addWidget(QLabel("Transitions into the outro"))
        self.transition_list = QListWidget()
        self.transition_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.transition_list.setAlternatingRowColors(True)
        self.transition_list.itemChanged.connect(self._update_estimate)
        left_layout.addWidget(self.transition_list, 1)

        self.estimate = QLabel("")
        self.estimate.setObjectName("Meta")
        self.estimate.setWordWrap(True)
        left_layout.addWidget(self.estimate)

        buttons = QHBoxLayout()
        self.render_button = QPushButton("Render previews")
        self.render_button.setObjectName("Primary")
        self.render_button.clicked.connect(self.start)
        buttons.addWidget(self.render_button)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        buttons.addWidget(self.stop_button)
        left_layout.addLayout(buttons)
        splitter.addWidget(left)

        # ---------------------------------------------------------------- results
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.preview = VideoPlayer()
        self.preview.setMinimumHeight(300)
        right_layout.addWidget(self.preview, 1)
        self.results = QListWidget()
        self.results.setMaximumHeight(140)
        self.results.currentRowChanged.connect(self._show_result)
        right_layout.addWidget(self.results)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        right_layout.addWidget(self.progress)
        self.status = QLabel("Choose endings, then render short previews of each cut.")
        self.status.setObjectName("Meta")
        self.status.setWordWrap(True)
        right_layout.addWidget(self.status)
        splitter.addWidget(right)
        splitter.setSizes([340, 820])
        root.addWidget(splitter, 1)

        # ---------------------------------------------------------------- apply
        apply_row = QHBoxLayout()
        self.rotate = QCheckBox("Rotate through the checked outros")
        self.rotate.setToolTip(
            "Batch targets receive the checked outros in order. Order is deterministic unless you "
            "also ask to shuffle."
        )
        apply_row.addWidget(self.rotate)
        self.shuffle = QCheckBox("Shuffle rotation")
        self.shuffle.setToolTip("Only shuffles when rotation is on; never the default")
        self.shuffle.setEnabled(False)
        self.rotate.toggled.connect(self.shuffle.setEnabled)
        apply_row.addWidget(self.shuffle)
        apply_row.addStretch(1)
        self.apply_here = QPushButton("Apply to this assembly")
        self.apply_here.setObjectName("Primary")
        self.apply_here.clicked.connect(self.apply_to_current)
        apply_row.addWidget(self.apply_here)
        selected = QPushButton("Apply to selected assemblies…")
        selected.clicked.connect(self.apply_to_selected)
        apply_row.addWidget(selected)
        every = QPushButton("Apply to all assemblies…")
        every.clicked.connect(self.apply_to_all)
        apply_row.addWidget(every)
        root.addLayout(apply_row)

        footer = QDialogButtonBox(QDialogButtonBox.Close)
        footer.rejected.connect(self.reject)
        root.addWidget(footer)

        self._load_choices()

    # ------------------------------------------------------------------ setup
    def _source_text(self) -> str:
        if not self.plan.segments:
            return "Add a clip first: comparisons need a final clip to cut from."
        last = self.plan.segments[-1]
        name = Path(last.path).name if last.path else "clip"
        return (
            f"Source: the last {outro_library.COMPARISON_LEAD_S:.1f}s of {name} → transition → "
            f"{outro_library.COMPARISON_OUTRO_S:.0f}s of the outro. "
            f"Target: {outro_library.platform_label(self.platform)}. Clips are never modified."
        )

    def _load_choices(self) -> None:
        self.outro_list.blockSignals(True)
        self.outro_list.clear()
        rows = db.list_outro_clips(self.state.conn, self.state.project_id) if self.state.project_id else []
        preferred = {
            db.get_outro_default(self.state.conn, self.state.project_id, self.platform)
            if self.state.project_id
            else ""
        }
        checked = 0
        for row in rows:
            exists = Path(str(row["path"])).is_file()
            label = str(row["name"])
            if row["variant"]:
                label += f" · {row['variant']}"
            label += f"  ({float(row['duration_s'] or 0):.2f}s"
            if row["aspect"]:
                label += f", {row['aspect']}"
            label += ")"
            if not exists:
                label += "  ⚠ missing"
            item = QListWidgetItem(("★ " if row["favorite"] else "") + label)
            item.setData(Qt.UserRole, dict(row))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            want = exists and checked < 3 and (
                str(row["id"]) in preferred or checked == 0
            )
            item.setCheckState(Qt.Checked if want else Qt.Unchecked)
            if want:
                checked += 1
            self.outro_list.addItem(item)
        self.outro_list.blockSignals(False)

        self.transition_list.blockSignals(True)
        self.transition_list.clear()
        current = transitions.get(self.plan.outro.transition)
        chosen = 0
        for entry in transitions.items():
            item = QListWidgetItem(entry.label)
            item.setData(Qt.UserRole, entry.key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            want = entry.key == current.key if current.engine != "cut" else chosen == 0
            item.setCheckState(Qt.Checked if (want and chosen < 2) else Qt.Unchecked)
            if want and chosen < 2:
                chosen += 1
            self.transition_list.addItem(item)
        if chosen == 0:
            for index in range(min(2, self.transition_list.count())):
                self.transition_list.item(index).setCheckState(Qt.Checked)
        self.transition_list.blockSignals(False)
        self._update_estimate()

    def _checked_outros(self) -> list[dict]:
        out = []
        for index in range(self.outro_list.count()):
            item = self.outro_list.item(index)
            if item.checkState() == Qt.Checked:
                out.append(item.data(Qt.UserRole))
        return out

    def _checked_transitions(self) -> list[str]:
        out = []
        for index in range(self.transition_list.count()):
            item = self.transition_list.item(index)
            if item.checkState() == Qt.Checked:
                out.append(str(item.data(Qt.UserRole)))
        return out or ["none"]

    def _update_estimate(self, *_args) -> None:
        self.combos = outro_library.combinations(
            self._checked_outros(), self._checked_transitions()
        )
        count = len(self.combos)
        if not count:
            self.estimate.setText("Check at least one outro.")
        elif count > MAX_COMBOS:
            self.estimate.setText(
                f"{count} combinations — that would render {count} clips. Uncheck some to stay "
                f"at {MAX_COMBOS} or fewer."
            )
        else:
            self.estimate.setText(
                f"{count} combination(s) · each about "
                f"{outro_library.COMPARISON_LEAD_S + 1.0 + outro_library.COMPARISON_OUTRO_S:.0f}s"
            )

    # ------------------------------------------------------------------ render
    def start(self) -> None:
        if self.worker is not None:
            return
        if not self.plan.segments:
            QMessageBox.warning(self, "Compare endings", "Add at least one clip first.")
            return
        if not self.combos:
            self._update_estimate()
        if not self.combos:
            QMessageBox.warning(self, "Compare endings", "Check at least one outro and transition.")
            return
        if len(self.combos) > MAX_COMBOS:
            QMessageBox.warning(
                self,
                "Too many combinations",
                f"Uncheck some options: {len(self.combos)} previews is more than {MAX_COMBOS}.",
            )
            return
        try:
            require_toolchain()
        except RuntimeError as exc:
            QMessageBox.critical(self, "FFmpeg missing", str(exc))
            return
        out_dir = cache_dir() / "outro-comparisons"
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in out_dir.glob("*.mp4"):
            stale.unlink(missing_ok=True)
        self.paths.clear()
        self.results.clear()
        for combo in self.combos:
            item = QListWidgetItem(f"… {combo.label}")
            self.results.addItem(item)
        source = edl.EditPlan.from_json(self.plan.to_json())
        self.worker = CompareWorker(source, self.combos, out_dir, self)
        self.worker.progress.connect(self._on_progress)
        self.worker.combo_done.connect(self._on_combo)
        self.worker.finished.connect(self._on_finished)
        self.progress.setRange(0, len(self.combos))
        self.progress.setValue(0)
        self.render_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.status.setText("Rendering short previews…")
        self.worker.start()

    def stop(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self.status.setText("Stopping after the current preview…")

    def _on_progress(self, done: int, total: int, message: str) -> None:
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(done)
        self.status.setText(message)

    def _on_combo(self, index: int, path: str, error: str) -> None:
        if not (0 <= index < self.results.count()):
            return
        item = self.results.item(index)
        combo = self.combos[index]
        if path:
            self.paths[index] = path
            item.setText(f"▶ {combo.label}")
            self.progress.setValue(self.progress.value() + 1)
            if len(self.paths) == 1 and self.results.currentRow() < 0:
                self.results.setCurrentRow(index)
        else:
            item.setText(f"✕ {combo.label} — {error}")

    def _on_finished(self) -> None:
        self.render_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        total = len(self.combos)
        ok = len(self.paths)
        self.progress.setValue(self.progress.maximum())
        self.status.setText(f"{ok} of {total} preview(s) ready. Pick one to watch it.")
        self.state.message(f"Compared {total} ending(s)")
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()

    def _show_result(self, row: int) -> None:
        path = self.paths.get(row, "")
        if not path:
            return
        self.preview.set_source(path, autoplay=True)
        self.status.setText(f"Playing {Path(path).name}")

    # ------------------------------------------------------------------ apply
    def _winner(self) -> outro_library.Combination | None:
        row = self.results.currentRow()
        if row not in self.paths:
            QMessageBox.information(self, "Compare endings", "Render and select a preview first.")
            return None
        return self.combos[row]

    def _winner_row(self):
        row = self.results.currentRow()
        if row not in self.paths:
            return None
        return db.get_outro_clip(self.state.conn, self.combos[row].outro_id)

    def apply_to_current(self) -> None:
        combo = self._winner()
        if combo is None:
            return
        if callable(self.apply_current):
            self.apply_current(combo)
            self.applied = True
            self.state.message(f"Applied the winning ending: {combo.label}")
            self.accept()
        else:
            QMessageBox.information(self, "Compare endings", "No editor is attached to this dialog.")

    def _plan_choices(self) -> list[tuple[str, str]]:
        if not self.state.project_id:
            return []
        rows = edl.list_plans(self.state.conn, self.state.project_id)
        return [(str(row["id"]), str(row["name"])) for row in rows if str(row["id"]) != self.plan_id]

    def apply_to_selected(self) -> None:
        combo = self._winner()
        if combo is None:
            return
        choices = self._plan_choices()
        if not choices:
            QMessageBox.information(self, "Apply ending", "Save another assembly first.")
            return
        dialog = _PlanPicker(choices, self)
        if dialog.exec() != QDialog.Accepted:
            return
        self._apply_batch(combo, dialog.selected_ids())

    def apply_to_all(self) -> None:
        combo = self._winner()
        if combo is None:
            return
        choices = self._plan_choices()
        if not choices:
            QMessageBox.information(self, "Apply ending", "Save another assembly first.")
            return
        answer = QMessageBox.question(
            self,
            "Apply ending",
            f"Replace the ending in {len(choices)} other assembly(ies)? Their clips stay unchanged.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._apply_batch(combo, [plan_id for plan_id, _name in choices])

    def _apply_batch(self, combo: outro_library.Combination, plan_ids: list[str]) -> None:
        if not plan_ids:
            return
        rows = []
        if self.rotate.isChecked():
            rows = [db.get_outro_clip(self.state.conn, item["id"]) for item in self._checked_outros()]
            rows = [row for row in rows if row is not None]
        if not rows:
            row = self._winner_row()
            if row is None:
                QMessageBox.warning(
                    self,
                    "Apply ending",
                    "That outro is no longer in the library. Re-render the comparison first.",
                )
                return
            rows = [row]
        entry = transitions.get(combo.transition)
        changed = outro_library.batch_apply(
            self.state.conn,
            self.state.project_id,
            plan_ids,
            rows,
            transition=entry.key,
            transition_duration_s=combo.transition_duration_s,
            transition_direction=combo.transition_direction,
            rotate=self.rotate.isChecked() and len(rows) > 1,
            shuffle=self.shuffle.isChecked(),
        )
        self.applied = True
        self.state.message(f"Applied the ending to {changed} assembly(ies)")
        QMessageBox.information(self, "Apply ending", f"Updated {changed} assembly(ies).")

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.preview.stop()
        if self.worker is not None:
            self.worker.cancel()
            self.worker.wait(2000)
        super().closeEvent(event)


class _PlanPicker(QDialog):
    """Multi-select list of saved assemblies."""

    def __init__(self, choices: list[tuple[str, str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Choose assemblies")
        self.resize(460, 420)
        layout = QVBoxLayout(self)
        hint = QLabel("Endings change; clips and settings are left alone.")
        hint.setObjectName("Meta")
        layout.addWidget(hint)
        self.list = QListWidget()
        for plan_id, name in choices:
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, plan_id)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.list.addItem(item)
        layout.addWidget(self.list, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_ids(self) -> list[str]:
        return [
            str(self.list.item(index).data(Qt.UserRole))
            for index in range(self.list.count())
            if self.list.item(index).checkState() == Qt.Checked
        ]
