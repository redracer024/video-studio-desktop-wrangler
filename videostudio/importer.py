"""Read-only batch import: discovery, association, probing and resumable cataloguing.

Guarantees
----------
* Source folders are opened read-only. The importer never writes, renames, moves or deletes
  anything inside a chosen root, and it never edits ``batch_state.json`` or
  ``completed_videos.txt``.
* Progress is committed per file, and unchanged files are skipped on the next run, so an
  interrupted import (Ctrl-C, crash, reboot) continues where it stopped.
* Nothing is collapsed silently: duplicates, ambiguous matches and missing files are recorded
  as conflicts for review instead of being dropped.

Association priority (PRD F1.2): task id > explicit bracketed id > same-batch prompt index >
curated/manual match.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Sequence

from . import agnes, db, media
from .paths import Toolchain, toolchain

ProgressFn = Callable[[str, int, int, str], None]

AUTO_CONFLICT_KINDS = (
    "duplicate_bytes",
    "duplicate_task_id",
    "reused_identifier",
    "unmatched_media",
    "ambiguous_match",
    "missing_media",
    "duration_mismatch",
    "invalid_media",
    "source_changed",
    "duplicate_prompt_media",
    "near_duplicate",
    "duplicate_filename",
)

FALLBACK_STATUS = "imported"


@dataclass
class ImportOptions:
    project_id: str
    hash_media: bool = True
    fingerprint: bool = False
    workers: int = 3
    limit: int | None = None
    include_hidden: bool = False
    toolchain: Toolchain | None = None


@dataclass
class ImportStats:
    root_id: str = ""
    run_id: str = ""
    batches: int = 0
    prompts_new: int = 0
    prompts_updated: int = 0
    media_scanned: int = 0
    assets_new: int = 0
    assets_updated: int = 0
    assets_skipped: int = 0
    conflicts: int = 0
    probe_failures: int = 0
    skipped_partial: int = 0
    copies_linked: int = 0
    restored_available: int = 0
    duplicate_names: int = 0
    duration_s: float = 0.0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.assets_new} new, {self.assets_updated} updated, "
            f"{self.assets_skipped} unchanged, {self.prompts_new} prompts, {self.conflicts} conflicts"
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "batches": self.batches,
            "prompts_new": self.prompts_new,
            "prompts_updated": self.prompts_updated,
            "media_scanned": self.media_scanned,
            "assets_new": self.assets_new,
            "assets_updated": self.assets_updated,
            "assets_skipped": self.assets_skipped,
            "conflicts": self.conflicts,
            "probe_failures": self.probe_failures,
            "skipped_partial": self.skipped_partial,
            "copies_linked": self.copies_linked,
            "restored_available": self.restored_available,
            "duplicate_names": self.duplicate_names,
            "duration_s": round(self.duration_s, 2),
            "errors": self.errors[:20],
        }


@dataclass
class MediaTask:
    path: Path
    rel_path: str
    batch_id: str | None
    collection: str
    # Previous catalog state, read on the main thread so worker threads never touch SQLite.
    previous_id: str | None = None
    previous_size: int = -1
    previous_mtime: int = -1
    previous_probe_status: str = ""


@dataclass
class PreparedFile:
    task: MediaTask
    size_bytes: int
    mtime_ns: int
    info: media.MediaInfo | None = None
    sha256: str = ""
    fingerprint: str = ""
    error: str = ""
    changed: bool = False
    previous_id: str | None = None


def _walk(root: Path, include_hidden: bool) -> tuple[list[Path], list[Path], int]:
    """Return (directories, media files, ignored partial downloads) under root."""
    directories: list[Path] = []
    files: list[Path] = []
    ignored = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if include_hidden or not d.startswith(".") and d != "__pycache__"
        )
        current = Path(dirpath)
        directories.append(current)
        for name in sorted(filenames):
            if not include_hidden and name.startswith("."):
                continue
            candidate = current / name
            if agnes.is_media_file(candidate):
                files.append(candidate)
            elif candidate.suffix.lower() in agnes.PARTIAL_SUFFIXES or agnes.is_partial(candidate):
                ignored += 1
    return directories, files, ignored


def _nearest_batch(path: Path, batch_dirs: dict[Path, str]) -> tuple[str | None, str]:
    """Find the closest ancestor batch directory and derive a collection name."""
    for parent in path.parents:
        batch_id = batch_dirs.get(parent)
        if batch_id:
            try:
                relative = path.parent.relative_to(parent)
            except ValueError:
                return batch_id, ""
            collection = agnes.collection_for(relative)
            return batch_id, collection
    return None, agnes.collection_for(path.parent.name)


class Importer:
    def __init__(self, conn: sqlite3.Connection, options: ImportOptions) -> None:
        self.conn = conn
        self.options = options
        self.tools = options.toolchain or toolchain()
        self.stats = ImportStats()
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._global_index: dict[str, object] = {"by_task": {}, "by_key": {}}

    # ------------------------------------------------------------------ public API
    def cancel(self) -> None:
        self._cancel.set()

    def run(self, root_id: str, progress: ProgressFn | None = None) -> ImportStats:
        started = db.utc_now()
        root = self.conn.execute("SELECT * FROM source_root WHERE id = ?", (root_id,)).fetchone()
        if root is None:
            raise ValueError(f"unknown source root {root_id}")
        root_path = Path(root["path"])
        if not root_path.is_dir():
            raise FileNotFoundError(f"source folder is not available: {root_path}")

        self.stats.root_id = root_id
        # Guard: one live scan per source folder across every window and process. A stale
        # run (crashed owner) is marked interrupted here and the scan proceeds; a live one
        # refuses so two imports can never write the same assets twice.
        run_id = db.try_begin_import(self.conn, root_id, db.current_owner("import"))
        if run_id is None:
            raise RuntimeError(
                f"Source folder is already being scanned by a live worker: {root_path}"
            )
        self.stats.run_id = run_id
        loop_start = os.times().elapsed
        try:
            self._run_inner(root_id, root_path, progress)
        except BaseException as exc:
            with db.transaction(self.conn):
                self.conn.execute(
                        "UPDATE import_run SET finished_at = ?, status = 'failed', stats = ?, message = ? WHERE id = ?",
                        (db.utc_now(), json.dumps(self.stats.as_dict()), str(exc)[:500], run_id),
                    )
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self.stats.errors.append(str(exc))
            raise
        else:
            self.stats.duration_s = os.times().elapsed - loop_start
            with db.transaction(self.conn):
                self.conn.execute(
                        "UPDATE import_run SET finished_at = ?, status = 'finished', stats = ?, message = ? WHERE id = ?",
                        (
                            db.utc_now(),
                            json.dumps(self.stats.as_dict()),
                            self.stats.summary(),
                            run_id,
                        ),
                    )
                self.conn.execute("UPDATE source_root SET last_scan_at = ? WHERE id = ?", (db.utc_now(), root_id))
                db.audit(self.conn, "import.finished", root_id, self.stats.as_dict())
        return self.stats

    # ------------------------------------------------------------------ internals
    def _progress(self, phase: str, done: int, total: int, detail: str, sink: ProgressFn | None) -> None:
        if sink:
            sink(phase, done, total, detail)
        # Heartbeat at most once a minute so a second process can tell a live scan from a
        # crashed one without the database write slowing the import.
        now = time.monotonic()
        if now - getattr(self, "_last_heartbeat", 0.0) >= 60.0:
            self._last_heartbeat = now
            try:
                if self.stats.run_id:
                    db.heartbeat_import(self.conn, self.stats.run_id)
            except Exception:  # noqa: BLE001 - heartbeat failure must not fail the import
                pass

    def _run_inner(self, root_id: str, root_path: Path, progress: ProgressFn | None) -> None:
        self._progress("scan", 0, 0, f"scanning {root_path}", progress)
        directories, files, ignored_partials = _walk(root_path, self.options.include_hidden)
        self.stats.skipped_partial = ignored_partials
        if self.options.limit:
            files = files[: self.options.limit]

        batch_dirs = self._upsert_batches(root_id, root_path, directories, progress)
        self.stats.batches = len(batch_dirs)
        # Clear the previous run's auto findings before re-deriving them.
        self._clear_auto_conflicts(root_id)
        self._progress("manifests", 0, len(batch_dirs), "reading exports", progress)

        indexes: dict[str, dict[str, object]] = {}
        for position, (dir_path, batch_id) in enumerate(sorted(batch_dirs.items(), key=lambda kv: str(kv[0])), start=1):
            if self._cancel.is_set():
                break
            self._import_manifests(dir_path, batch_id)
            indexes[batch_id] = self._build_index(batch_id)
            self._progress("manifests", position, len(batch_dirs), dir_path.name, progress)

        existing = {
            row["path"]: row
            for row in self.conn.execute(
                "SELECT path, id, size_bytes, mtime_ns, probe_status FROM asset WHERE project_id = ?",
                (self.options.project_id,),
            )
        }
        tasks = []
        for path in files:
            task = self._media_task(path, root_path, batch_dirs)
            previous = existing.get(str(path))
            if previous is not None:
                task.previous_id = previous["id"]
                task.previous_size = int(previous["size_bytes"])
                task.previous_mtime = int(previous["mtime_ns"])
                task.previous_probe_status = str(previous["probe_status"])
            tasks.append(task)
        self._global_index = self._build_global_index()
        self.stats.media_scanned = len(tasks)
        self._import_media(tasks, indexes, progress)

        self._progress("conflicts", 0, 1, "checking for duplicates and gaps", progress)
        self._detect_duplicates(root_id)
        self._detect_duplicate_names(root_id)
        self._detect_missing_media(root_id)
        # New folders may hold byte-identical copies of videos whose origin vanished. Link them
        # by content so availability returns without disturbing any identity or chapter decision.
        from . import locations

        linked = locations.reconcile(self.conn, self.options.project_id)
        self.stats.copies_linked = int(linked["linked"])
        self.stats.restored_available = len(linked["restored"])
        self._progress("conflicts", 1, 1, "done", progress)

    def _upsert_batches(
        self, root_id: str, root_path: Path, directories: Sequence[Path], progress: ProgressFn | None
    ) -> dict[Path, str]:
        batch_dirs: dict[Path, str] = {}
        for index, directory in enumerate(directories, start=1):
            if self._cancel.is_set():
                break
            if not agnes.is_batch_dir(directory):
                continue
            rel = "." if directory == root_path else str(directory.relative_to(root_path))
            existing = self.conn.execute(
                "SELECT * FROM source_batch WHERE root_id = ? AND rel_path = ?", (root_id, rel)
            ).fetchone()
            label = agnes.display_name(directory.name if directory != root_path else root_path.name)
            collection = self._ensure_collection(label)
            if existing:
                batch_id = existing["id"]
                with db.transaction(self.conn):
                    self.conn.execute(
                        "UPDATE source_batch SET path = ?, label = ?, collection_id = ? WHERE id = ?",
                        (str(directory), label, collection, batch_id),
                    )
            else:
                batch_id = db.new_id()
                with db.transaction(self.conn):
                    self.conn.execute(
                        "INSERT INTO source_batch (id, root_id, rel_path, path, label, collection_id, discovered_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (batch_id, root_id, rel, str(directory), label, collection, db.utc_now()),
                    )
            batch_dirs[directory] = batch_id
            self._progress("scan", index, len(directories), directory.name, progress)
        if not batch_dirs:
            # A plain folder of videos with no exports still needs a batch anchor.
            batch_id = self.conn.execute(
                "SELECT id FROM source_batch WHERE root_id = ? AND rel_path = '.'", (root_id,)
            ).fetchone()
            if batch_id is None:
                new_batch = db.new_id()
                with db.transaction(self.conn):
                    self.conn.execute(
                        "INSERT INTO source_batch (id, root_id, rel_path, path, label, collection_id, discovered_at)"
                        " VALUES (?, ?, '.', ?, ?, ?, ?)",
                        (
                            new_batch,
                            root_id,
                            str(root_path),
                            agnes.display_name(root_path.name),
                            self._ensure_collection(agnes.display_name(root_path.name)),
                            db.utc_now(),
                        ),
                    )
                batch_dirs[root_path] = new_batch
            else:
                batch_dirs[root_path] = str(batch_id["id"])
        return batch_dirs

    def _ensure_collection(self, name: str) -> str:
        row = db.get_or_create_collection(self.conn, self.options.project_id, name or "unsorted")
        return str(row["id"])

    def _import_manifests(self, directory: Path, batch_id: str) -> None:
        manifest = agnes.parse_batch_directory(directory)
        if manifest.manifests:
            with db.transaction(self.conn):
                self.conn.execute(
                    "UPDATE source_batch SET manifest_kinds = ? WHERE id = ?",
                    (",".join(sorted(set(manifest.manifests))), batch_id),
                )
        task_owners: dict[str, str] = {}
        for record in self.conn.execute(
            "SELECT id, task_id, bracketed_id, prompt_number FROM prompt_record WHERE batch_id = ?", (batch_id,)
        ):
            if record["task_id"]:
                task_owners[record["task_id"]] = record["id"]

        for entry in manifest.entries:
            existing = None
            if entry.prompt_number is not None:
                existing = self.conn.execute(
                    "SELECT * FROM prompt_record WHERE batch_id = ? AND prompt_number = ?",
                    (batch_id, entry.prompt_number),
                ).fetchone()
            if existing is None and entry.bracketed_id:
                existing = self.conn.execute(
                    "SELECT * FROM prompt_record WHERE batch_id = ? AND bracketed_id = ?",
                    (batch_id, entry.bracketed_id),
                ).fetchone()
            # Task ids are unique per provider across the whole catalog, because the same task
            # can appear in more than one export folder. A collision is reported and the
            # duplicate view is stored without the id rather than losing the prompt text.
            owner_row = None
            if entry.task_id:
                owner_row = self.conn.execute(
                    "SELECT id, prompt_number, batch_id FROM prompt_record WHERE provider = 'agnes' AND task_id = ?",
                    (entry.task_id,),
                ).fetchone()
            if owner_row is not None and (existing is None or owner_row["id"] != existing["id"]):
                same_batch = owner_row["batch_id"] == batch_id
                self._add_conflict(
                    "duplicate_task_id",
                    "warning",
                    f"Task id {entry.task_id} is already used by another prompt"
                    + (" in this batch" if same_batch else " in a different batch"),
                    detail=(
                        f"kept on prompt {owner_row['prompt_number']}, also referenced by prompt"
                        f" {entry.prompt_number} ({entry.title[:60]})"
                    ),
                    prompt_record_id=str(owner_row["id"]),
                    batch_id=batch_id,
                )
                entry = dataclasses.replace(entry, task_id="")

            now = db.utc_now()
            sources = ",".join(sorted(entry.sources))
            if existing is None:
                if entry.prompt_number is None and not entry.task_id and not entry.bracketed_id:
                    continue
                new_id = db.new_id()
                with db.transaction(self.conn):
                    self.conn.execute(
                        "INSERT INTO prompt_record (id, batch_id, provider, prompt_number, bracketed_id, task_id, url,"
                        " prompt_text, title, pattern, guide, chapter, part, status, error, sources, first_seen_at,"
                        " updated_at) VALUES (?, ?, 'agnes', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            new_id,
                            batch_id,
                            entry.prompt_number,
                            entry.bracketed_id,
                            entry.task_id,
                            entry.url,
                            entry.prompt_text,
                            entry.title,
                            entry.pattern,
                            entry.guide,
                            entry.chapter,
                            entry.part,
                            entry.status,
                            entry.error,
                            sources,
                            now,
                            now,
                        ),
                    )
                self.stats.prompts_new += 1
                if entry.task_id:
                    task_owners[entry.task_id] = new_id
            else:
                updates: dict[str, object] = {}
                if entry.task_id and not existing["task_id"]:
                    updates["task_id"] = entry.task_id
                if entry.url and existing["url"] != entry.url:
                    updates["url"] = entry.url
                if entry.prompt_text and len(entry.prompt_text) > len(existing["prompt_text"] or ""):
                    updates["prompt_text"] = entry.prompt_text
                if entry.bracketed_id and not existing["bracketed_id"]:
                    updates["bracketed_id"] = entry.bracketed_id
                if entry.status and entry.status != existing["status"]:
                    updates["status"] = entry.status
                if entry.error and entry.error != existing["error"]:
                    updates["error"] = entry.error
                if entry.title and (not existing["title"] or len(entry.title) > len(existing["title"])):
                    updates["title"] = entry.title
                for extra in ("pattern", "guide", "chapter", "part"):
                    if getattr(entry, extra) and not existing[extra]:
                        updates[extra] = getattr(entry, extra)
                merged_sources = ",".join(sorted(set((existing["sources"] or "").split(",")) | entry.sources)) if entry.sources else ""
                if merged_sources and merged_sources != existing["sources"]:
                    updates["sources"] = merged_sources
                if updates:
                    updates["updated_at"] = now
                    assignments = ", ".join(f"{key} = ?" for key in updates)
                    with db.transaction(self.conn):
                        self.conn.execute(
                            f"UPDATE prompt_record SET {assignments} WHERE id = ?",
                            (*updates.values(), existing["id"]),
                        )
                    self.stats.prompts_updated += 1
                    if entry.task_id:
                        task_owners[entry.task_id] = str(existing["id"])

    def _build_index(self, batch_id: str) -> dict[str, object]:
        by_task: dict[str, str] = {}
        by_number: dict[int, str] = {}
        by_key: dict[str, list[str]] = defaultdict(list)
        by_code: dict[str, list[str]] = defaultdict(list)
        for row in self.conn.execute(
            "SELECT id, prompt_number, bracketed_id, task_id FROM prompt_record WHERE batch_id = ?",
            (batch_id,),
        ):
            if row["task_id"]:
                by_task[row["task_id"]] = row["id"]
            if row["prompt_number"] is not None:
                by_number[int(row["prompt_number"])] = row["id"]
            if row["bracketed_id"]:
                key = agnes.normalize_key(row["bracketed_id"])
                if len(key) >= 4:
                    by_key[key].append(row["id"])
        # Codes are derived from the prompt text, so index them from the text itself.
        for row in self.conn.execute(
            "SELECT id, title, prompt_text FROM prompt_record WHERE batch_id = ?", (batch_id,)
        ):
            _title, code, _family = agnes.derive_title_and_code(row["prompt_text"] or "")
            if code:
                by_code[agnes.normalize_key(code)].append(row["id"])
        return {"by_task": by_task, "by_number": by_number, "by_key": by_key, "by_code": by_code}

    def _build_global_index(self) -> dict[str, object]:
        """Catalog-wide identity index used when a clip sits outside its own batch folder."""
        by_task: dict[str, str] = {}
        by_key: dict[str, list[str]] = defaultdict(list)
        for row in self.conn.execute(
            "SELECT p.id, p.task_id, p.bracketed_id FROM prompt_record p"
            " JOIN source_batch b ON b.id = p.batch_id JOIN source_root r ON r.id = b.root_id"
            " WHERE r.project_id = ?",
            (self.options.project_id,),
        ):
            if row["task_id"]:
                by_task.setdefault(row["task_id"], row["id"])
            if row["bracketed_id"]:
                key = agnes.normalize_key(row["bracketed_id"])
                if len(key) >= 4:
                    by_key[key].append(row["id"])
        return {"by_task": by_task, "by_key": by_key}

    def _match_global(self, hints: agnes.MediaHints, stem_key: str) -> tuple[str | None, str, float]:
        """Exact, unambiguous matches only: task id or a unique bracketed identifier."""
        by_task: dict[str, str] = self._global_index["by_task"]  # type: ignore[assignment]
        by_key: dict[str, list[str]] = self._global_index["by_key"]  # type: ignore[assignment]
        for task in hints.task_ids:
            if task in by_task:
                return by_task[task], "global_task_id", 0.9
        candidates: set[str] = set()
        for key, ids in by_key.items():
            if key in stem_key:
                candidates.update(ids)
        if len(candidates) == 1:
            return next(iter(candidates)), "global_bracketed_id", 0.85
        return None, "unmatched", 0.0

    def _media_task(self, path: Path, root_path: Path, batch_dirs: dict[Path, str]) -> MediaTask:
        batch_id, collection = _nearest_batch(path, batch_dirs)
        try:
            rel = str(path.relative_to(root_path))
        except ValueError:
            rel = str(path)
        return MediaTask(path=path, rel_path=rel, batch_id=batch_id, collection=collection)

    def _match(self, hints: agnes.MediaHints, index: dict[str, object], stem_key: str) -> tuple[str | None, str, float]:
        by_task: dict[str, str] = index["by_task"]  # type: ignore[assignment]
        by_number: dict[int, str] = index["by_number"]  # type: ignore[assignment]
        by_key: dict[str, list[str]] = index["by_key"]  # type: ignore[assignment]
        by_code: dict[str, list[str]] = index["by_code"]  # type: ignore[assignment]
        for task in hints.task_ids:
            if task in by_task:
                return by_task[task], "task_id", 1.0
        best_key = ""
        best_ids: list[str] = []
        for key, ids in by_key.items():
            if key and key in stem_key and len(key) > len(best_key):
                best_key, best_ids = key, ids
        if best_ids:
            if len(set(best_ids)) == 1:
                return best_ids[0], "bracketed_id", 0.95
            self._pending_ambiguous = (best_ids, f"identifier {best_key}")
            return best_ids[0], "bracketed_id_ambiguous", 0.5
        best_code = ""
        best_code_ids: list[str] = []
        for key, ids in by_code.items():
            if key and key in stem_key and len(key) > len(best_code):
                best_code, best_code_ids = key, ids
        if best_code_ids:
            if len(set(best_code_ids)) == 1:
                return best_code_ids[0], "prompt_code", 0.75
            self._pending_ambiguous = (best_code_ids, f"code {best_code}")
            return best_code_ids[0], "prompt_code_ambiguous", 0.5
        if hints.prompt_number is not None and hints.prompt_number in by_number:
            return by_number[hints.prompt_number], "prompt_index", 0.8
        return None, "unmatched", 0.0

    def _import_media(
        self,
        tasks: Sequence[MediaTask],
        indexes: dict[str, dict[str, object]],
        progress: ProgressFn | None,
    ) -> None:
        total = len(tasks)
        done = 0
        # prompt_record_id -> (batch_id, filenames) so variants of one prompt are visible.
        prompt_media: dict[str, tuple[str | None, list[str]]] = {}
        pending_ambiguous: list[tuple[MediaTask, list[str], str]] = []
        with ThreadPoolExecutor(max_workers=max(1, self.options.workers)) as pool:
            futures = {pool.submit(self._prepare, task): task for task in tasks}
            for future in as_completed(futures):
                task = futures[future]
                done += 1
                try:
                    prepared = future.result()
                except Exception as exc:  # pragma: no cover - defensive
                    self.stats.errors.append(f"{task.rel_path}: {exc}")
                    continue
                if prepared is None:
                    continue
                self._write_asset(prepared, indexes, prompt_media, pending_ambiguous)
                if done % 25 == 0 or done == total:
                    self._progress("media", done, total, task.path.name, progress)
        self._progress("media", total, total, "media done", progress)
        for task, ids, description in pending_ambiguous:
            self._add_conflict(
                "ambiguous_match",
                "warning",
                f"Several prompts match {Path(task.rel_path).name} ({description})",
                detail=f"chose the best candidate; other candidates: {', '.join(ids[1:])}",
                batch_id=task.batch_id,
            )
        for prompt_id, (batch_id, names) in prompt_media.items():
            if len(names) > 1:
                self._add_conflict(
                    "duplicate_prompt_media",
                    "info",
                    f"{len(names)} media files map to one prompt in the same batch",
                    detail=", ".join(sorted(names)[:10]),
                    prompt_record_id=prompt_id,
                    batch_id=batch_id,
                )

    def _prepare(self, task: MediaTask) -> PreparedFile | None:
        """Runs in a worker thread: filesystem and ffprobe only, never SQLite."""
        path = task.path
        try:
            stat = path.stat()
        except OSError:
            return None
        if stat.st_size == 0:
            return None
        prepared = PreparedFile(task=task, size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
        if task.previous_id:
            prepared.previous_id = task.previous_id
            if (
                task.previous_size == stat.st_size
                and task.previous_mtime == stat.st_mtime_ns
                and task.previous_probe_status == "ok"
            ):
                return prepared  # unchanged: no probing or hashing needed
            prepared.changed = True
        try:
            prepared.info = media.probe(path, self.tools)
        except (media.MediaError, OSError) as exc:
            prepared.error = str(exc)[:300]
        if self.options.hash_media and not prepared.error:
            try:
                prepared.sha256 = media.sha256_file(path)
            except OSError as exc:
                prepared.error = f"hash failed: {exc}"
        if self.options.fingerprint and not prepared.error:
            try:
                prepared.fingerprint = media.dhash(path, self.tools)
            except Exception:  # pragma: no cover - optional enrichment
                prepared.fingerprint = ""
        return prepared

    def _write_asset(
        self,
        prepared: PreparedFile,
        indexes: dict[str, dict[str, object]],
        prompt_media: dict[str, tuple[str | None, list[str]]],
        pending: list[tuple[MediaTask, list[str], str]],
    ) -> None:
        task = prepared.task
        path = task.path
        if prepared.previous_id and not prepared.changed:
            self.stats.assets_skipped += 1
            self._link_if_missing(prepared.previous_id, task, indexes, prompt_media, pending)
            return

        hints = agnes.media_hints(path.name)
        prompt_id: str | None = None
        method = "unmatched"
        confidence = 0.0
        if task.batch_id and task.batch_id in indexes:
            stem_key = agnes.normalize_key(path.stem)
            prompt_id, method, confidence = self._match(hints, indexes[task.batch_id], stem_key)
            ambiguous = getattr(self, "_pending_ambiguous", None)
            if ambiguous:
                pending.append((task, ambiguous[0], ambiguous[1]))
                self._pending_ambiguous = None
            if prompt_id is None:
                prompt_id, method, confidence = self._match_global(hints, stem_key)
        elif hints.task_ids:
            row = self.conn.execute(
                "SELECT id FROM prompt_record WHERE task_id = ?", (hints.task_ids[0],)
            ).fetchone()
            if row:
                prompt_id, method, confidence = row["id"], "task_id", 1.0

        info = prepared.info
        collection_id = self._ensure_collection(task.collection) if task.collection else None
        now = db.utc_now()
        created_at = None
        try:
            created_at = datetime.fromtimestamp(path.stat().st_ctime, timezone.utc).isoformat(timespec="seconds")
        except OSError:
            created_at = None

        if prepared.error:
            self.stats.probe_failures += 1
            self._add_conflict(
                "invalid_media",
                "error",
                f"Unreadable media: {path.name}",
                detail=prepared.error,
                batch_id=task.batch_id,
            )

        pattern = ""
        guide = ""
        chapter = ""
        prompt_title = ""
        if prompt_id:
            row = self.conn.execute(
                "SELECT prompt_text, title, pattern, guide, chapter FROM prompt_record WHERE id = ?", (prompt_id,)
            ).fetchone()
            if row:
                pattern = row["pattern"] or ""
                guide = row["guide"] or ""
                chapter = row["chapter"] or ""
                prompt_title = (row["title"] or "").strip()
                if not prompt_title and row["prompt_text"]:
                    prompt_title, _code, _family = agnes.derive_title_and_code(row["prompt_text"])
                if not pattern:
                    _title, _code, family = agnes.derive_title_and_code(row["prompt_text"] or "")
                    pattern = family
        # Project mapping rule: filename -> metadata. Fills only blank fields, so prompt
        # matches and user edits always win over filename inference.
        mapped_title = ""
        if not pattern or not guide or not chapter:
            try:
                from . import metadata as _metadata

                mapped = _metadata.apply_filename(
                    self.conn,
                    self.options.project_id,
                    path.name,
                    current={"pattern": pattern, "guide": guide, "chapter": chapter},
                )
            except Exception:  # noqa: BLE001 - mapping must never break an import
                mapped = {}
            pattern = pattern or mapped.get("pattern", "")
            guide = guide or mapped.get("guide", "")
            chapter = chapter or mapped.get("chapter", "")
            mapped_title = mapped.get("title", "")
        if not pattern:
            pattern = self._pattern_from_filename(path.name)

        if method == 'unmatched':
            # Per-project: a manual link in another project stays there.
            previous = self.conn.execute(
                "SELECT prompt_record_id, match_method FROM asset WHERE path = ? AND project_id = ?",
                (str(path), self.options.project_id),
            ).fetchone()
            if previous and previous["prompt_record_id"] and previous["match_method"] in ("manual", "bracketed_id_manual"):
                prompt_id, method, confidence = previous["prompt_record_id"], "manual", 1.0

        values = {
            "project_id": self.options.project_id,
            "collection_id": collection_id,
            "batch_id": task.batch_id,
            "prompt_record_id": prompt_id,
            "path": str(path),
            "rel_path": task.rel_path,
            "filename": path.name,
            "size_bytes": prepared.size_bytes,
            "mtime_ns": prepared.mtime_ns,
            "sha256": prepared.sha256,
            "duration_s": info.duration_s if info else None,
            "width": info.width if info else None,
            "height": info.height if info else None,
            "fps": info.fps if info else None,
            "vcodec": info.vcodec if info else "",
            "acodec": info.acodec if info else "",
            "audio_channels": info.audio_channels if info else None,
            "has_audio": 1 if info and info.has_audio else 0,
            "probe_status": "failed" if prepared.error else "ok",
            "probe_error": prepared.error,
            "fingerprint": prepared.fingerprint,
            "match_method": method,
            "match_confidence": confidence,
            "pattern": pattern,
            "guide": guide,
            "chapter": chapter,
            "created_at": created_at,
            "updated_at": now,
        }
        # Title priority for a fresh row: matched prompt > filename inference.
        # On re-import only a blank title is filled: a user-set title always wins.
        fresh_title = prompt_title or mapped_title
        if fresh_title:
            if prepared.previous_id:
                current_title = self.conn.execute(
                    "SELECT title FROM asset WHERE id = ?", (prepared.previous_id,)
                ).fetchone()
                if current_title is not None and not (current_title["title"] or "").strip():
                    values["title"] = fresh_title
            else:
                values["title"] = fresh_title
        try:
            with db.transaction(self.conn):
                if prepared.previous_id:
                    assignments = ", ".join(f"{key} = ?" for key in values if key != "project_id")
                    payload = [value for key, value in values.items() if key != "project_id"]
                    self.conn.execute(
                        f"UPDATE asset SET {assignments} WHERE id = ?", (*payload, prepared.previous_id)
                    )
                    asset_id = prepared.previous_id
                    self.stats.assets_updated += 1
                else:
                    asset_id = db.new_id()
                    keys = ["id", "review_status", "rights_status", "imported_at", *values.keys()]
                    payload = [asset_id, FALLBACK_STATUS, "unknown", now, *values.values()]
                    self.conn.execute(
                        f"INSERT INTO asset ({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})",
                        payload,
                    )
                    self.stats.assets_new += 1
        except sqlite3.DatabaseError as exc:
            self.stats.errors.append(f"{task.rel_path}: {exc}")
            return
        self._register_shared_media(asset_id, prepared)

        if prepared.changed and prepared.previous_id:
            self._add_conflict(
                "source_changed",
                "info",
                f"Source file changed on disk: {path.name}",
                detail="re-probed and re-hashed; review fields preserved",
                asset_id=asset_id,
                batch_id=task.batch_id,
            )
        if prompt_id:
            entry = prompt_media.setdefault(prompt_id, (task.batch_id, []))
            entry[1].append(path.name)
            self._check_duration(asset_id, prompt_id, info.duration_s if info else None, task)
        else:
            self._add_conflict(
                "unmatched_media",
                "warning",
                f"No prompt record matches {path.name}",
                detail=f"batch {task.batch_id or 'none'}; match manually in the library",
                asset_id=asset_id,
                batch_id=task.batch_id,
            )

    def _register_shared_media(self, asset_id: str, prepared: PreparedFile) -> None:
        """Record the content identity shared across projects.

        The bytes (keyed by sha256) live once in ``media_file``; this project's path
        association lives in ``media_path``. Neither is ever deleted by project deletion.
        Registry failures must never fail an import, hence the narrow guard.
        """
        if not prepared.sha256:
            return
        try:
            with db.transaction(self.conn):
                row = self.conn.execute(
                    "SELECT id FROM media_file WHERE sha256 = ?", (prepared.sha256,)
                ).fetchone()
                if row:
                    media_id = row["id"]
                    self.conn.execute(
                        "UPDATE media_file SET last_verified_at = ?, size_bytes = ? WHERE id = ?",
                        (db.utc_now(), prepared.size_bytes, media_id),
                    )
                else:
                    media_id = db.new_id()
                    info = prepared.info
                    self.conn.execute(
                        "INSERT INTO media_file (id, sha256, size_bytes, duration_s, width, height,"
                        " fingerprint, vcodec, first_seen_at, last_verified_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            media_id, prepared.sha256, prepared.size_bytes,
                            info.duration_s if info else None, info.width if info else None,
                            info.height if info else None, prepared.fingerprint,
                            info.vcodec if info else "", db.utc_now(), db.utc_now(),
                        ),
                    )
                self.conn.execute(
                    "INSERT INTO media_path (path, project_id, media_id, last_seen_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(path, project_id) DO UPDATE SET media_id = excluded.media_id,"
                    " last_seen_at = excluded.last_seen_at",
                    (str(prepared.task.path), self.options.project_id, media_id, db.utc_now()),
                )
                self.conn.execute("UPDATE asset SET media_id = ? WHERE id = ?", (media_id, asset_id))
        except sqlite3.DatabaseError:  # noqa: BLE001 - registry is advisory, import already succeeded
            pass

    def _refresh_derived_fields(self, asset_id: str, prompt_id: str, task: MediaTask) -> None:
        """Keep pattern/guide/chapter in step with the prompt record on re-imports."""
        record = self.conn.execute(
            "SELECT prompt_text, pattern, guide, chapter FROM prompt_record WHERE id = ?", (prompt_id,)
        ).fetchone()
        if record is None:
            return
        pattern = record["pattern"] or ""
        if not pattern:
            _title, _code, family = agnes.derive_title_and_code(record["prompt_text"] or "")
            pattern = family
        current = self.conn.execute("SELECT pattern, guide, chapter FROM asset WHERE id = ?", (asset_id,)).fetchone()
        if current is None:
            return
        if (
            current["pattern"] == pattern
            and current["guide"] == (record["guide"] or "")
            and current["chapter"] == (record["chapter"] or "")
        ):
            return
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE asset SET pattern = ?, guide = ?, chapter = ?, updated_at = ? WHERE id = ?",
                (pattern, record["guide"] or "", record["chapter"] or "", db.utc_now(), asset_id),
            )
        self.stats.assets_updated += 1

    @staticmethod
    def _pattern_from_filename(name: str) -> str:
        stem = Path(name).stem
        token = stem.split(" - ")[-1].strip() if " - " in stem else ""
        return token[:60]

    def _check_duration(self, asset_id: str, prompt_id: str, duration_s: float | None, task: MediaTask) -> None:
        if not duration_s:
            return
        row = self.conn.execute("SELECT prompt_text FROM prompt_record WHERE id = ?", (prompt_id,)).fetchone()
        if not row:
            return
        match = re.search(r"(?:exactly\s+)?(\d{1,3})\s*(?:seconds|second|secs|s)\b", row["prompt_text"] or "", re.I)
        if not match:
            return
        expected = float(match.group(1))
        if expected < 3 or expected > 120:
            return
        if abs(duration_s - expected) > max(1.5, expected * 0.12):
            self._add_conflict(
                "duration_mismatch",
                "info",
                f"{task.path.name} is {duration_s:.2f}s but the prompt asks for {expected:.0f}s",
                detail="probed duration is authoritative; prompt text may describe an older run",
                asset_id=asset_id,
                batch_id=task.batch_id,
            )

    def _link_if_missing(
        self,
        asset_id: str,
        task: MediaTask,
        indexes: dict[str, dict[str, object]],
        prompt_media: dict[str, tuple[str | None, list[str]]],
        pending: list[tuple[MediaTask, list[str], str]],
    ) -> None:
        """Unchanged file: repair a missing association without re-probing or re-hashing."""
        row = self.conn.execute(
            "SELECT prompt_record_id, batch_id, match_method FROM asset WHERE id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            return
        if row["prompt_record_id"]:
            entry = prompt_media.setdefault(str(row["prompt_record_id"]), (row["batch_id"], []))
            entry[1].append(task.path.name)
            # Re-evaluate the cheap checks so a re-import does not silently drop findings.
            stored = self.conn.execute("SELECT duration_s FROM asset WHERE id = ?", (asset_id,)).fetchone()
            if stored is not None:
                self._check_duration(asset_id, str(row["prompt_record_id"]), stored["duration_s"], task)
            self._refresh_derived_fields(asset_id, str(row["prompt_record_id"]), task)
            return
        if task.batch_id is None or task.batch_id not in indexes:
            return
        hints = agnes.media_hints(task.path.name)
        stem_key = agnes.normalize_key(task.path.stem)
        prompt_id, method, confidence = self._match(hints, indexes[task.batch_id], stem_key)
        ambiguous = getattr(self, "_pending_ambiguous", None)
        if ambiguous:
            pending.append((task, ambiguous[0], ambiguous[1]))
            self._pending_ambiguous = None
        if prompt_id is None:
            prompt_id, method, confidence = self._match_global(hints, stem_key)
        if not prompt_id:
            self._add_conflict(
                "unmatched_media",
                "warning",
                f"No prompt record matches {task.path.name}",
                detail=f"batch {task.batch_id or 'none'}; match manually in the library",
                asset_id=asset_id,
                batch_id=task.batch_id,
            )
            return
        pattern = ""
        guide = ""
        chapter = ""
        record = self.conn.execute(
            "SELECT prompt_text, pattern, guide, chapter FROM prompt_record WHERE id = ?", (prompt_id,)
        ).fetchone()
        if record:
            pattern = record["pattern"] or ""
            guide = record["guide"] or ""
            chapter = record["chapter"] or ""
            if not pattern:
                _title, _code, family = agnes.derive_title_and_code(record["prompt_text"] or "")
                pattern = family
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE asset SET prompt_record_id = ?, match_method = ?, match_confidence = ?, pattern = ?,"
                " guide = ?, chapter = ?, updated_at = ? WHERE id = ?",
                (prompt_id, method, confidence, pattern, guide, chapter, db.utc_now(), asset_id),
            )
        entry = prompt_media.setdefault(prompt_id, (task.batch_id, []))
        entry[1].append(task.path.name)
        self.stats.assets_updated += 1

    # ------------------------------------------------------------------ conflicts
    def _add_conflict(
        self,
        kind: str,
        severity: str,
        summary: str,
        *,
        detail: str = "",
        asset_id: str | None = None,
        prompt_record_id: str | None = None,
        batch_id: str | None = None,
    ) -> None:
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO conflict (id, kind, severity, summary, detail, asset_id, prompt_record_id, batch_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    db.new_id(),
                    kind,
                    severity,
                    summary[:300],
                    detail[:4000],
                    asset_id,
                    prompt_record_id,
                    batch_id,
                    db.utc_now(),
                ),
            )
        self.stats.conflicts += 1

    def _clear_auto_conflicts(self, root_id: str) -> None:
        placeholders = ",".join("?" for _ in AUTO_CONFLICT_KINDS)
        with db.transaction(self.conn):
            self.conn.execute(
                f"DELETE FROM conflict WHERE resolved_at IS NULL AND kind IN ({placeholders}) AND ("
                "  batch_id IN (SELECT id FROM source_batch WHERE root_id = ?)"
                "  OR asset_id IN (SELECT id FROM asset WHERE project_id = ?)"
                "  OR (batch_id IS NULL AND asset_id IS NULL AND prompt_record_id IS NULL)"
                ")",
                (*AUTO_CONFLICT_KINDS, root_id, self.options.project_id),
            )

    def _detect_duplicates(self, root_id: str) -> None:
        rows = self.conn.execute(
            "SELECT sha256, COUNT(*) AS count, GROUP_CONCAT(filename, ' | ') AS names"
            " FROM asset WHERE sha256 <> '' AND project_id = ?"
            " GROUP BY sha256 HAVING count > 1",
            (self.options.project_id,),
        ).fetchall()
        for row in rows:
            self._add_conflict(
                "duplicate_bytes",
                "info",
                f"{row['count']} identical files (sha256 {row['sha256'][:12]}…)",
                detail=str(row["names"])[:4000],
            )
        if self.options.fingerprint:
            fingerprints = self.conn.execute(
                "SELECT id, filename, fingerprint FROM asset WHERE fingerprint <> '' AND project_id = ?",
                (self.options.project_id,),
            ).fetchall()
            seen: list[tuple[str, str, str]] = []
            for row in fingerprints:
                for other_id, other_name, other_hash in seen:
                    if media.hamming(row["fingerprint"], other_hash) <= 6:
                        self._add_conflict(
                            "near_duplicate",
                            "info",
                            f"Visually similar: {row['filename']} and {other_name}",
                            detail=f"dhash {row['fingerprint']} vs {other_hash}",
                            asset_id=row["id"],
                        )
                        break
                seen.append((row["id"], row["filename"], row["fingerprint"]))

    def _detect_duplicate_names(self, root_id: str) -> None:
        """Same filename, different bytes: two different videos pretending to be one.

        Identical bytes are already reported as ``duplicate_bytes`` (a harmless reference); this
        finding is the opposite and deserves attention, because a filename is evidence the
        identity resolver trusts.
        """
        from . import locations

        root = self.conn.execute("SELECT path FROM source_root WHERE id = ?", (root_id,)).fetchone()
        prefix = str(Path(str(root["path"]))) if root else ""
        groups = locations.duplicate_names(self.conn, self.options.project_id)
        if prefix:
            groups = [
                group
                for group in groups
                if any(Path(path).is_relative_to(prefix) for path in group["paths"] if path)
            ]
        self.stats.duplicate_names = len(groups)
        for group in groups:
            self._add_conflict(
                "duplicate_filename",
                "warning",
                f"{group['files']} different videos share the filename {group['filename']}",
                detail=" | ".join(group["paths"])[:4000],
            )

    def _detect_missing_media(self, root_id: str) -> None:
        rows = self.conn.execute(
            "SELECT b.id AS batch_id, b.label, COUNT(*) AS missing,"
            "       GROUP_CONCAT(p.prompt_number) AS numbers"
            " FROM prompt_record p"
            " JOIN source_batch b ON b.id = p.batch_id"
            " WHERE b.root_id = ? AND p.status IN ('completed', '') AND p.url <> ''"
            "   AND NOT EXISTS (SELECT 1 FROM asset a WHERE a.prompt_record_id = p.id)"
            " GROUP BY b.id",
            (root_id,),
        ).fetchall()
        for row in rows:
            numbers = [n for n in str(row["numbers"] or "").split(",") if n]
            self._add_conflict(
                "missing_media",
                "warning",
                f"{row['missing']} completed prompt(s) have no local file in {row['label']}",
                detail="prompts: " + ", ".join(numbers[:40]),
                batch_id=row["batch_id"],
            )


def iter_roots(conn: sqlite3.Connection, project_id: str | None = None) -> Iterator[sqlite3.Row]:
    if project_id:
        yield from conn.execute("SELECT * FROM source_root WHERE project_id = ? ORDER BY added_at", (project_id,))
    else:
        yield from conn.execute("SELECT * FROM source_root ORDER BY added_at")
