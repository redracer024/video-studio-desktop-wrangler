"""Command-line interface.

The CLI is the reference front-end: anything the desktop UI can do with the library is also
available here, which keeps the engine honest and scriptable.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import agnes, coverage, db, edl, identity, importer, inventory, library
from . import manifest as manifest_lib, media, recovery, recovery_plan, render, sync_forecast
from . import r2 as r2_config
from .paths import default_db_path, default_render_dir, require_toolchain, toolchain
from .publish import oauth as publish_oauth
from .publish import queue as publish_queue
from .publish import secrets as publish_secrets
from .publish import settings as publish_settings
from .publish import store as publish_store
from .publish import youtube as publish_youtube
from .publish import zernio as publish_zernio
from .publish import zernio_store as zernio_history
from .publish.types import (
    CATEGORIES,
    DEFAULT_CATEGORY,
    PublishError,
    UploadMetadata,
    dedupe_tags,
)


def _connect(args: argparse.Namespace) -> sqlite3.Connection:
    path = Path(args.db).expanduser() if args.db else default_db_path()
    return db.open_database(path)


def _project(conn: sqlite3.Connection, name_or_slug: str | None) -> sqlite3.Row | None:
    if name_or_slug:
        row = conn.execute(
            "SELECT * FROM project WHERE slug = ? OR name = ? OR id = ?", (name_or_slug, name_or_slug, name_or_slug)
        ).fetchone()
        if row:
            return row
        return None
    rows = library.projects(conn)
    if len(rows) == 1:
        return rows[0]
    return None


def _resolve_asset(conn: sqlite3.Connection, token: str) -> sqlite3.Row:
    row = library.get_asset(conn, token)
    if row is not None:
        return row
    rows = conn.execute(
        "SELECT id FROM asset WHERE id LIKE ? OR filename LIKE ? ORDER BY filename LIMIT 2",
        (f"{token}%", f"%{token}%"),
    ).fetchall()
    if not rows:
        raise SystemExit(f"no asset matches {token!r}")
    if len(rows) > 1:
        raise SystemExit(f"{token!r} is ambiguous; use a longer id prefix")
    got = library.get_asset(conn, rows[0]["id"])
    assert got is not None
    return got


def _fmt_duration(value: object) -> str:
    if not value:
        return "?"
    seconds = float(value)
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def _print_table(headers: list[str], rows: list[list[str]], widths: list[int] | None = None) -> None:
    widths = widths or [min(60, max(len(h), *(len(str(r[i])) for r in rows)) if rows else len(h)) for i, h in enumerate(headers)]
    line = "  ".join(h[:w].ljust(w) for h, w in zip(headers, widths))
    print(line)
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(str(cell)[:w].ljust(w) for cell, w in zip(row, widths)))


# ---------------------------------------------------------------------- commands
def cmd_init(args: argparse.Namespace) -> int:
    conn = _connect(args)
    project = db.get_or_create_project(conn, args.project)
    print(f"project {project['name']} ({project['slug']}) id={project['id']}")
    print(f"database {Path(args.db).expanduser() if args.db else default_db_path()}")
    counts = db.table_counts(conn)
    if counts["asset"]:
        print(f"existing library: {counts['asset']} assets")
    return 0


def cmd_add_root(args: argparse.Namespace) -> int:
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        raise SystemExit("specify --project (or create exactly one project first)")
    path = Path(args.path).expanduser()
    if not path.is_dir():
        raise SystemExit(f"not a directory: {path}")
    root = db.add_root(conn, project["id"], path, args.label or "")
    print(f"root {root['id']} -> {root['path']}")
    return 0


def cmd_roots(args: argparse.Namespace) -> int:
    conn = _connect(args)
    rows = list(importer.iter_roots(conn, None))
    if not rows:
        print("no source folders yet")
        return 0
    for row in rows:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM source_batch WHERE root_id = ?", (row["id"],)
        ).fetchone()["c"]
        assets = conn.execute(
            "SELECT COUNT(*) AS c FROM asset a JOIN source_batch b ON b.id = a.batch_id WHERE b.root_id = ?",
            (row["id"],),
        ).fetchone()["c"]
        print(f"{row['id'][:8]}  batches={count:<4} assets={assets:<5} last_scan={row['last_scan_at'] or '-'}  {row['path']}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        raise SystemExit("specify --project")
    roots = (
        [conn.execute("SELECT * FROM source_root WHERE id LIKE ?", (f"{args.root}%",)).fetchone()]
        if args.root
        else list(importer.iter_roots(conn, project["id"]))
    )
    roots = [r for r in roots if r]
    if not roots:
        raise SystemExit("no source roots to import; run add-root first")

    def progress(phase: str, done: int, total: int, detail: str) -> None:
        if args.quiet:
            return
        suffix = f"{done}/{total}" if total else ""
        print(f"\r[{phase}] {suffix} {detail[:70]:<70}", end="", flush=True)

    options = importer.ImportOptions(
        project_id=project["id"],
        hash_media=not args.no_hash,
        fingerprint=args.fingerprint,
        workers=args.workers,
        limit=args.limit,
        toolchain=toolchain(),
    )
    total = importer.ImportStats()
    for root in roots:
        print(f"\nimporting {root['path']}")
        stats = importer.Importer(conn, options).run(root["id"], progress=progress)
        print()
        print(f"  {stats.summary()} in {stats.duration_s:.1f}s")
        for error in stats.errors[:5]:
            print(f"  ! {error}")
        total.assets_new += stats.assets_new
        total.assets_updated += stats.assets_updated
        total.assets_skipped += stats.assets_skipped
        total.conflicts += stats.conflicts
        total.probe_failures += stats.probe_failures
    print(
        f"\ntotal: {total.assets_new} new, {total.assets_updated} updated, "
        f"{total.assets_skipped} unchanged, {total.conflicts} conflicts, {total.probe_failures} unreadable"
    )
    return 0


def _filter_from_args(conn: sqlite3.Connection, args: argparse.Namespace) -> library.AssetFilter:
    project = _project(conn, getattr(args, "project", None))
    return library.AssetFilter(
        project_id=project["id"] if project else None,
        batch_id=getattr(args, "batch", None),
        collection_id=getattr(args, "collection", None),
        review_status=getattr(args, "status", None),
        search=getattr(args, "search", None),
        pattern=getattr(args, "pattern", None),
        unmatched_only=getattr(args, "unmatched", False),
        favorite=getattr(args, "favorites", None),
        min_duration=getattr(args, "min_duration", None),
        max_duration=getattr(args, "max_duration", None),
        aspect=getattr(args, "aspect", None),
        sort=getattr(args, "sort", "newest"),
        limit=getattr(args, "limit", 40),
        seed=getattr(args, "seed", None),
    )


def cmd_ls(args: argparse.Namespace) -> int:
    conn = _connect(args)
    filt = _filter_from_args(conn, args)
    rows = library.query(conn, filt)
    total = library.count(conn, library.AssetFilter(**{**filt.__dict__, "limit": None}))
    if not rows:
        print("no matching clips")
        return 0
    table = []
    for row in rows:
        table.append(
            [
                row["id"][:8],
                _fmt_duration(row["duration_s"]),
                f"{row['width']}x{row['height']}" if row["width"] else "?",
                row["review_status"],
                library.title_fallback(row)[:44],
                (row["batch_label"] or "-")[:22],
            ]
        )
    _print_table(["id", "dur", "size", "status", "title", "batch"], table, [8, 7, 11, 12, 44, 22])
    print(f"\n{len(rows)} of {total} clips")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    conn = _connect(args)
    row = _resolve_asset(conn, args.asset)
    print(f"id         {row['id']}")
    print(f"file       {row['path']}")
    print(f"duration   {_fmt_duration(row['duration_s'])}  {row['width']}x{row['height']} @ {row['fps']}  {row['vcodec']}/{row['acodec'] or 'silent'}")
    print(f"size       {row['size_bytes']:,} bytes   sha256 {row['sha256'][:16]}…")
    print(f"batch      {row['batch_label'] or '-'}   collection {row['collection_name'] or '-'}")
    print(f"prompt     #{row['prompt_number'] or '?'}  id {row['bracketed_id'] or '-'}  task {row['task_id'] or '-'}")
    print(f"match      {row['match_method']} ({row['match_confidence']})")
    print(f"review     {row['review_status']}   rights {row['rights_status']}   publishable {bool(row['publishable'])}")
    print(f"pattern    {row['pattern'] or '-'}")
    print(f"title      {row['title'] or '-'}")
    print(f"teaser     {row['teaser'] or '-'}")
    if row["description"]:
        print("description")
        for line in str(row["description"]).splitlines():
            print(f"  {line}")
    if row["prompt_text"]:
        text = str(row["prompt_text"])
        print(f"prompt text ({len(text)} chars)")
        for line in _wrap(text, 100):
            print(f"  {line}")
    if row["source_url"]:
        print(f"source url {row['source_url']}")
    tags = library.tags_for(conn, row["id"])
    if tags:
        print(f"tags       {', '.join(tags)}")
    return 0


def _wrap(text: str, width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current: list[str] = []
    length = 0
    for word in words:
        if length + len(word) + 1 > width and current:
            lines.append(" ".join(current))
            current, length = [word], len(word)
        else:
            current.append(word)
            length += len(word) + 1
    if current:
        lines.append(" ".join(current))
    return lines


def cmd_review(args: argparse.Namespace) -> int:
    conn = _connect(args)
    updates: dict[str, object] = {}
    if args.status:
        if args.status not in library.REVIEW_STATUSES:
            raise SystemExit(f"status must be one of {', '.join(library.REVIEW_STATUSES)}")
        updates["review_status"] = args.status
    if args.rights:
        if args.rights not in library.RIGHTS_STATUSES:
            raise SystemExit(f"rights must be one of {', '.join(library.RIGHTS_STATUSES)}")
        updates["rights_status"] = args.rights
    for field in ("title", "teaser", "description", "notes", "pattern"):
        value = getattr(args, field)
        if value is not None:
            updates[field] = value
    if args.favorite is not None:
        updates["favorite"] = 1 if args.favorite else 0
    if args.publishable is not None:
        updates["publishable"] = 1 if args.publishable else 0
    for token in args.assets:
        row = _resolve_asset(conn, token)
        if updates:
            library.update_asset(conn, row["id"], **updates)
        if args.tag is not None:
            library.set_tags(conn, row["id"], args.tag)
        print(f"updated {row['filename']}")
    return 0


def cmd_conflicts(args: argparse.Namespace) -> int:
    conn = _connect(args)
    if args.resolve:
        for token in args.resolve:
            rows = conn.execute("SELECT id FROM conflict WHERE id LIKE ?", (f"{token}%",)).fetchall()
            if not rows:
                print(f"no conflict {token}")
                continue
            for row in rows:
                library.resolve_conflict(conn, row["id"], args.resolution)
            print(f"resolved {len(rows)} conflict(s)")
        return 0
    rows = library.conflicts(conn, include_resolved=args.all, kind=args.kind)
    if not rows:
        print("no open conflicts")
        return 0
    for row in rows:
        subject = row["asset_filename"] or row["batch_label"] or "-"
        print(f"{row['id'][:8]}  {row['severity']:<7} {row['kind']:<22} {row['summary']}")
        if args.verbose and row["detail"]:
            print(f"          {row['detail'][:300]}")
        if args.verbose:
            print(f"          subject: {subject}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    conn = _connect(args)
    project = _project(conn, args.project)
    project_id = project["id"] if project else None
    print(f"database   {conn.execute('PRAGMA database_list').fetchone()['file']}")
    print(f"counts     {json.dumps(db.table_counts(conn))}")
    print(f"status     {json.dumps(library.status_counts(conn, project_id))}")
    patterns = library.patterns(conn, project_id)
    if patterns:
        print("patterns   " + ", ".join(f"{name}({count})" for name, count in patterns[:12]))
    duration = conn.execute("SELECT SUM(duration_s) AS d FROM asset").fetchone()["d"]
    print(f"runtime    {_fmt_duration(duration)}")
    return 0


def cmd_metadata(args: argparse.Namespace) -> int:
    conn = _connect(args)
    project = _project(conn, args.project)
    project_id = project["id"] if project else None
    report = recovery.audit(conn, project_id)
    print(report.summary())
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))

    wrote = recovery.write_report(report, Path(args.out).expanduser() if args.out else None)
    print(f"report     {wrote}")

    if args.apply:
        result = recovery.recover(conn, project_id, apply=True)
        print(f"recovery   {result.summary()}")
    elif args.recoverable:
        result = recovery.recover(conn, project_id, apply=False)
        print(f"recovery   dry run: {result.summary()}")
        for change in result.changes[:20]:
            print(f"  - {change['filename']} via {change['method']}")

    if args.register_roots and project_id:
        roots = [s.directory for s in report.root_suggestions if not s.registered]
        if not roots:
            print("roots      nothing new to register")
        else:
            scanned = recovery.import_roots(conn, project_id, roots, workers=args.workers)
            print(f"roots      registered and rescanned {len(scanned)} folder(s)")
            after = recovery.audit(conn, project_id)
            print(f"after      {' '.join(after.summary().splitlines())}")
    return 0


def _plan_from_args(conn: sqlite3.Connection, args: argparse.Namespace) -> edl.EditPlan:
    if args.plan:
        plan = edl.load_plan(conn, args.plan) if conn.execute(
            "SELECT 1 FROM edit_plan WHERE id LIKE ?", (f"{args.plan}%",)
        ).fetchone() else None
        if plan is None:
            plan = edl.EditPlan.from_json(Path(args.plan).read_text(encoding="utf-8"))
    else:
        if not args.assets:
            raise SystemExit("give asset ids, or --plan <file|id>")
        rows = [_resolve_asset(conn, token) for token in args.assets]
        plan = edl.plan_from_assets(rows, name=args.name or "Assembly")
    if args.name:
        plan.name = args.name
    if args.preset:
        plan.preset = args.preset
    if args.fit:
        plan.fit = args.fit
    if args.outro:
        plan.outro.path = str(Path(args.outro).expanduser().resolve())
        plan.outro.mode = args.outro_mode if args.outro_mode else "append"
    elif args.outro_mode:
        plan.outro.mode = args.outro_mode
    if args.outro_duration is not None:
        plan.outro.duration_s = args.outro_duration
    if args.logo:
        plan.logo.path = str(Path(args.logo).expanduser().resolve())
    if args.no_normalize:
        plan.normalize_audio = False
    return plan


def cmd_assemble(args: argparse.Namespace) -> int:
    conn = _connect(args)
    plan = _plan_from_args(conn, args)
    problems = plan.validate()
    if problems:
        print("plan is not renderable yet:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    total = plan.total_duration()
    print(f"{len(plan.segments)} clip(s), expected {total:.2f}s, preset {plan.preset}, fit {plan.fit}")
    for index, segment in enumerate(plan.segments, start=1):
        print(f"  {index:>2}. {Path(segment.path).name}  {segment.in_s:.2f}–{segment.out_s if segment.out_s is not None else 'end'}")
    if plan.outro.mode != "none":
        print(f"  outro: {plan.outro.mode} {plan.outro.path or plan.outro.duration_s}")
    if args.save:
        project = _project(conn, args.project)
        if project is None:
            raise SystemExit("--save needs --project")
        plan_id = edl.save_plan(conn, project["id"], plan)
        print(f"saved edit plan {plan_id}")
    if args.json_out:
        Path(args.json_out).write_text(plan.to_json(), encoding="utf-8")
        print(f"wrote {args.json_out}")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    conn = _connect(args)
    plan = _plan_from_args(conn, args)
    tools = require_toolchain()
    out_dir = Path(args.out).expanduser() if args.out else default_render_dir()
    project = _project(conn, args.project)

    def progress(fraction: float, message: str) -> None:
        if not args.quiet:
            print(f"\r[{fraction * 100:5.1f}%] {message[:80]:<80}", end="", flush=True)

    result = render.render_plan(
        plan,
        output_dir=out_dir,
        progress=progress,
        conn=conn,
        project_id=project["id"] if project else None,
        options=render.RenderOptions(validate=not args.no_validate, preset=args.preset),
    )
    if not args.quiet:
        print()
    if result.status != "ok":
        print(f"render failed: {result.error}")
        if result.log_path:
            print(f"log: {result.log_path}")
        return 1
    print(f"wrote {result.path}")
    print(
        f"duration {result.duration_s:.2f}s (expected {result.expected_duration_s:.2f}s), "
        f"{result.validation.get('size_bytes', 0):,} bytes"
    )
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"path": str(result.path), **result.validation}, indent=2), encoding="utf-8")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    conn = _connect(args)
    filt = _filter_from_args(conn, args)
    filt.limit = None
    fmt = "csv" if args.out.lower().endswith(".csv") else "json"
    destination = library.write_metadata(conn, filt, Path(args.out).expanduser(), fmt)
    print(f"wrote {destination}")
    return 0


def cmd_manifest(args: argparse.Namespace) -> int:
    """Export or validate the versioned chapter-video manifest for the web app."""
    action = getattr(args, "manifest_command", "export")
    if action == "validate":
        try:
            payload = manifest_lib.load_manifest(args.path)
        except manifest_lib.ManifestError as exc:
            print(f"invalid: {exc}", file=sys.stderr)
            return 1
        print(
            f"ok · {payload['project'].get('name', payload['project']['id'])} · "
            f"{len(payload.get('assignments', []))} assignment(s) · "
            f"{len(payload.get('removals', []))} removal(s) · {payload['checksum']}"
        )
        return 0

    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    settings, prefix = r2_config.settings_for_project(conn, project["id"])
    try:
        build = manifest_lib.build_manifest(
            conn,
            project["id"],
            bucket=args.bucket or settings.bucket,
            prefix=args.prefix or prefix,
            public_base=settings.public_base,
            delta=args.delta,
        )
        target = manifest_lib.write_manifest(args.out, build.payload)
    except manifest_lib.ManifestError as exc:
        print(f"manifest export failed: {exc}", file=sys.stderr)
        return 1
    if args.remember:
        manifest_lib.remember(conn, project["id"], build.payload)
    summary = build.payload["summary"]
    print(
        f"wrote {target} · {summary['assignments']} exported of {summary['total_approved']} approved"
        f" · {summary['skipped']} skipped"
        + (" · baseline remembered" if args.remember else "")
    )
    for entry in build.skipped[:10]:
        print(f"  skipped {entry['asset_id']}: {entry['reason']}")
    return 0


def cmd_coverage(args: argparse.Namespace) -> int:
    """Chapter coverage: what exists, what is selected, what is approved."""
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    project_id = str(project["id"])
    action = getattr(args, "coverage_command", "summary") or "summary"

    if action == "summary":
        summary = coverage.coverage_summary(conn, project_id)
        if args.json:
            print(json.dumps(summary, indent=2))
            return 0
        print(f"{project['name']} · {summary['patterns']} patterns")
        print(
            f"  local clips {summary['local_clips']} · remote objects {summary['remote_objects']}"
            f" ({summary['matched_remote']} matched, {summary['unmatched_remote']} remote-only)"
        )
        print(
            f"  approved assignments {summary['approved_assignments']}"
            f" · ready to export {summary['ready_for_manifest']}"
            f" · chapters without a video {summary['chapters_without_video']}"
            f" · competing chapters {summary['competing_chapters']}"
        )
        for handbook, counts in summary["chapters"].items():
            print(
                f"  {coverage.HANDBOOK_LABELS.get(handbook, handbook)}:"
                f" {counts['approved']} / {counts['total']} chapters approved"
                f" ({counts['with_candidate']} have a candidate)"
            )
        return 0

    if action == "chapters":
        rows = coverage.chapter_rows(
            conn, project_id,
            pattern=args.pattern or "",
            handbook=args.handbook or "",
            needs_attention=args.needs_attention,
        )
        if args.chapter:
            rows = [row for row in rows if row.chapter == args.chapter]
        if args.json:
            print(json.dumps([
                {
                    "pattern": row.pattern_name,
                    "pattern_slug": row.pattern_slug,
                    "handbook": row.handbook,
                    "chapter": row.chapter,
                    "status": row.status,
                    "key": row.selected_key,
                    "version": row.version,
                    "candidates": [candidate.as_dict() for candidate in row.candidates],
                }
                for row in rows
            ], indent=2, ensure_ascii=False))
            return 0
        _print_table(
            ["Pattern", "Handbook", "Ch", "Cand", "Status", "Selected"],
            [
                [
                    row.pattern_name, row.handbook, str(row.chapter),
                    str(sum(1 for c in row.candidates if not c.rejected)),
                    row.status_label, row.selected_key or "-",
                ]
                for row in rows
            ],
        )
        return 0

    if action == "history":
        events = coverage.history(conn, project_id, limit=args.limit)
        if args.json:
            print(json.dumps(events, indent=2, ensure_ascii=False))
            return 0
        for event in events:
            print(
                f"{event['created_at']}  {event['action']:<22} "
                f"{event['pattern_slug']}/{event['handbook']} ch.{event['chapter']} "
                f"{str(event['r2_key'] or '').split('/')[-1]}"
            )
        return 0

    if not (args.pattern and args.handbook and args.chapter):
        print("--pattern, --handbook and --chapter are required for this action", file=sys.stderr)
        return 1
    identity = {
        "pattern": args.pattern, "handbook": args.handbook, "chapter": int(args.chapter)
    }
    try:
        if action == "assign":
            row = coverage.choose(
                conn, project_id, r2_key=args.key or "", asset_id=args.asset or "", **identity
            )
            print(f"selected {row['r2_key']} (status: {row['status']})")
        elif action == "approve":
            row = coverage.approve(conn, project_id, **identity)
            print(f"approved {row['pattern_slug']}/{row['handbook']} ch.{row['chapter']}: {row['r2_key']}")
        elif action == "unapprove":
            row = coverage.unapprove(conn, project_id, **identity)
            print("not approved" if row is None else f"selection kept, approval revoked: {row['r2_key']}")
        elif action == "verify":
            coverage.set_verified(conn, project_id, verified=not args.clear, **identity)
            print("playback verified" if not args.clear else "playback verification cleared")
        elif action == "unassign":
            removed = coverage.unassign(conn, project_id, **identity)
            print("chapter cleared" if removed else "that chapter had no selection")
    except coverage.CoverageError as exc:
        print(f"coverage: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_inventory(args: argparse.Namespace) -> int:
    """Rows versus files versus distinct content, without touching anything."""
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    report = inventory.build(conn, project["id"])
    print(report.summary())
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    wrote = inventory.write_report(report, Path(args.out).expanduser() if args.out else None)
    print(f"report     {wrote}")
    return 0


def cmd_identity(args: argparse.Namespace) -> int:
    """Canonical identity: the registry snapshot, resolution report and verified aliases."""
    conn = _connect(args)
    action = getattr(args, "identity_command", "report") or "report"

    if action == "registry":
        if args.source:
            # Stored in app_setting so the desktop does not need the website checkout at runtime.
            registry = identity.load_registry(args.source)
            identity.store_registry(conn, registry)
        registry = identity.stored_registry(conn)
        if registry is None:
            print("no registry snapshot stored; run `identity registry --from <handbook dir>`", file=sys.stderr)
            return 1
        print(
            f"{len(registry.handbooks)} handbooks · {len(registry.patterns)} patterns · "
            f"{len(registry.superseded)} superseded edition(s) · source {registry.source or 'unknown'}"
        )
        if args.json:
            print(json.dumps(registry.to_dict(), indent=2, ensure_ascii=False))
        return 0

    if action == "confirm":
        registry = identity.stored_registry(conn)
        if registry is None:
            print("store the registry first: `identity registry --from <handbook dir>`", file=sys.stderr)
            return 1
        try:
            entry = identity.confirm_alias(conn, registry, args.code, args.pattern, args.evidence)
        except ValueError as exc:
            print(f"identity: {exc}", file=sys.stderr)
            return 1
        print(f"confirmed {args.code} → {entry['pattern_id']} ({entry['evidence']})")
        return 0

    if action == "revoke":
        print("revoked" if identity.revoke_alias(conn, args.code) else "no such alias")
        return 0

    if action == "list":
        stored = identity.aliases(conn)
        if not stored:
            print("no confirmed aliases")
        for code, entry in sorted(stored.items()):
            print(f"{code:<18} → {entry['pattern_id']:<24} {entry['evidence']}")
        return 0

    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    registry = identity.load_registry(args.source) if args.source else None

    if action == "review":
        items = identity.review_items(conn, project["id"], registry)
        summary = identity.review_summary(conn, project["id"], registry)
        print(
            f"unresolved {summary['unresolved_before']} before decisions -> "
            f"{summary['unresolved_after']} now · {len(items)} groups · "
            f"{summary['decided']} clips decided · {summary['unrelated']} unrelated"
        )
        for item in items:
            flag = " [needs manual review]" if item.get("needs_manual_review") else ""
            proposal = ", ".join(
                sorted({option["pattern_id"] for option in item["suggestions"]})
            ) or "no supported suggestion"
            print(
                f"  {item['kind']:<9} {item['title'][:64]:<64} "
                f"{item['clips_count']:>3} clip(s)  {proposal}{flag}"
            )
        if args.json:
            print(json.dumps(items, indent=2, ensure_ascii=False, default=str))
        return 0

    if action == "decide":
        kind = args.subject_kind
        try:
            if kind == "code" and args.action in ("confirm", "select"):
                if registry is None:
                    print("store the registry first: `identity registry --from <handbook dir>`", file=sys.stderr)
                    return 1
                identity.confirm_alias(conn, registry, args.subject, args.pattern, args.evidence or "identity review (CLI)")
            row = identity.record_decision(
                conn,
                project["id"],
                subject_kind=kind,
                subject_id=args.subject,
                action=args.action,
                pattern_id=args.pattern or "",
                handbook=args.handbook or "",
                chapter=args.chapter,
                evidence=args.evidence or "",
                note=args.note or "",
            )
        except ValueError as exc:
            print(f"identity: {exc}", file=sys.stderr)
            return 1
        print(
            f"recorded {row['action']} for {row['subject_kind']}:{row['subject_id']}"
            + (f" -> {row['pattern_id']}" if row["pattern_id"] else "")
            + (f" {row['handbook']}" if row["handbook"] else "")
            + (f" ch.{row['chapter']}" if row["chapter"] else "")
            + "  (identity only: no chapter approval)"
        )
        return 0

    report = identity.review_report(conn, project["id"], registry)
    print(identity.render_summary(report))
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.unresolved:
        for clip in identity.classify_clips(conn, project["id"], registry):
            if clip.status != "resolved":
                print(f"  {clip.status_label:<32} {clip.filename}  {clip.reason[:120]}")
    wrote = identity.write_report(report, Path(args.out).expanduser() if args.out else None)
    print(f"report     {wrote}")
    return 0


def cmd_recovery_plan(args: argparse.Namespace) -> int:
    """Where temporarily unavailable media might come from — a plan, never a repair."""
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    plan = recovery_plan.build(conn, project["id"])
    print(plan.summary())
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False))
    wrote = recovery_plan.write_report(plan, Path(args.out).expanduser() if args.out else None)
    print(f"report     {wrote}")
    return 0


def cmd_sync_forecast(args: argparse.Namespace) -> int:
    """What the first R2 sync can decide, and the checks that are measurable today."""
    conn = _connect(args)
    project = _project(conn, args.project)
    if project is None:
        print("no project found; pass --project", file=sys.stderr)
        return 1
    forecast = sync_forecast.forecast(conn, project["id"])
    if args.json:
        print(json.dumps(forecast, indent=2, ensure_ascii=False))
    else:
        for rule, counts in forecast["models"].items():
            print(
                f"{rule:<15} {counts['objects']} model object(s): "
                f"{counts['clean_identity_matches']} clean, {counts['ambiguous_matches']} ambiguous, "
                f"{counts['remote_only_unlinked']} unlinked, {counts['exact_key_matches']} exact key"
            )
        print(forecast["overlap"]["note"])
    checks = sync_forecast.acceptance(conn, project["id"], expected_rows=args.expect_rows)
    failed = [check for check in checks if not check["passed"]]
    for check in checks:
        print(f"{'PASS' if check['passed'] else 'FAIL'}  {check['id']:<26} {check['detail']}")
    return 0 if not failed else 1


def cmd_parse(args: argparse.Namespace) -> int:
    """Debug helper: show what the parsers see in a batch folder."""
    target = Path(args.path).expanduser()
    if target.is_file():
        if target.name.startswith("batch_state"):
            entries, warnings = agnes.parse_batch_state(agnes.read_text(target))
        elif target.name == "prompts.txt":
            entries, warnings = agnes.parse_prompts_txt(agnes.read_text(target))
        else:
            entries, warnings = agnes.parse_completed_videos(agnes.read_text(target))
        manifests = [target.name]
    else:
        manifest = agnes.parse_batch_directory(target)
        entries, warnings, manifests = manifest.entries, manifest.warnings, manifest.manifests
    print(f"manifests: {', '.join(manifests) or 'none'}")
    print(f"entries: {len(entries)}   warnings: {len(warnings)}")
    for entry in entries[: args.limit]:
        print(
            f"  #{entry.prompt_number} {entry.bracketed_id or '-':<24} {entry.task_id or '-':<34} "
            f"{entry.status or '-':<11} {entry.title[:50]}"
        )
    for warning in warnings[:5]:
        print(f"  ! {warning}")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from .ui.app import main as ui_main

    ui_main(["--db", args.db] if args.db else [])
    return 0


# ---------------------------------------------------------------------- publish
def _publish_account(conn, token: str | None):
    rows = publish_store.account_rows(conn, "youtube")
    if not rows:
        raise SystemExit("no YouTube account connected; run `video-studio publish connect --client-json PATH`")
    if token:
        matches = [row for row in rows if row["id"].startswith(token) or row["channel_id"].startswith(token)]
        if not matches:
            raise SystemExit(f"no publishing account matches {token!r}")
        if len(matches) > 1:
            raise SystemExit(f"{token!r} is ambiguous")
        return matches[0]
    connected = [row for row in rows if row["status"] == "connected"]
    return (connected or rows)[0]


def cmd_publish(args: argparse.Namespace) -> int:
    conn = _connect(args)
    action = args.publish_command
    provider = publish_youtube.YouTubeProvider(conn)

    if action == "connect":
        import webbrowser

        channel = provider.connect(
            Path(args.client_json).expanduser(),
            open_browser=webbrowser.open if not args.no_browser else (lambda url: False),
        )
        print(f"connected {channel.title or channel.channel_id} ({channel.channel_id})")
        print("scopes: " + ", ".join(publish_youtube.YOUTUBE_SCOPES))
        return 0

    if action == "accounts":
        rows = publish_store.account_rows(conn, "youtube")
        if not rows:
            print("no publishing accounts; run `publish connect`")
            return 0
        for row in rows:
            print(
                f"{row['id'][:8]}  {row['channel_id']:<26} {row['status']:<10} "
                f"{(row['channel_title'] or '-')[:28]:<28} {row['last_error'][:40]}"
            )
        print(f"\ncredential store: {publish_secrets.store().describe()}")
        print(f"pending jobs: {len(publish_store.queued_jobs(conn))}")
        return 0

    if action == "test":
        account = _publish_account(conn, args.account)
        channel = provider.test_connection(account["id"])
        print(f"ok: {channel.label} ({channel.status})")
        return 0

    if action == "disconnect":
        account = _publish_account(conn, args.account)
        provider.disconnect(account["id"])
        print(f"disconnected {account['channel_title'] or account['channel_id']}; history kept")
        return 0

    if action == "add":
        account = _publish_account(conn, args.channel)
        settings = publish_settings.load()
        try:
            thumbnail = str(publish_store.validate_thumbnail(args.thumbnail)) if args.thumbnail else ""
        except PublishError as exc:
            raise SystemExit(str(exc)) from exc
        metadata = UploadMetadata(
            title=args.title or "",
            description=args.description or "",
            tags=dedupe_tags(args.tags or []),
            category_id=args.category or settings.default_category or DEFAULT_CATEGORY,
            visibility=args.visibility or settings.default_visibility or "private",
            made_for_kids=bool(args.kids),
            synthetic_disclosure=not args.no_disclosure,
            publish_at=args.schedule or "",
            thumbnail_path=thumbnail,
        )
        if metadata.visibility == "public" and not args.confirm_public:
            raise SystemExit(
                "refusing to upload publicly without --confirm-public; public videos are visible to everyone"
            )
        created = []
        for token in args.assets:
            row = _resolve_asset(conn, token)
            title = metadata.title or library.title_fallback(row)[:100]
            if args.kind == "render":
                render_rows = [
                    candidate
                    for candidate in publish_store.render_targets(conn, row["project_id"], limit=200)
                    if not args.render or candidate["id"].startswith(args.render)
                ]
                if not render_rows:
                    raise SystemExit(f"no finished render matches {args.render or 'any'}")
                chosen = render_rows[0]
                target = publish_store.validate_target(
                    chosen["path"], kind="render", asset_id=row["id"], render_id=chosen["id"]
                )
            else:
                target = publish_store.validate_target(row["path"], kind="original", asset_id=row["id"])
            job_metadata = UploadMetadata.from_dict({**metadata.to_dict(), "title": title})
            problems = job_metadata.validate()
            if problems:
                raise SystemExit(" ".join(problems))
            job = publish_store.create_job(
                conn, provider="youtube", account=account, target=target, metadata=job_metadata, asset_id=row["id"]
            )
            created.append(job)
            print(f"queued {job['id'][:8]}  {job_metadata.visibility:<8} {Path(target.path).name}  {title[:50]}")
        print(f"\n{len(created)} job(s) pending for {account['channel_title'] or account['channel_id']}")
        return 0

    if action == "run":
        settings = publish_settings.load()
        queue = publish_queue.PublishQueue(
            conn,
            provider_factory=lambda connection: publish_youtube.YouTubeProvider(connection),
            options=publish_queue.QueueOptions(
                chunk_size=int(args.chunk_size * 1024 * 1024) if args.chunk_size else settings.chunk_size,
                daily_quota_units=settings.daily_quota_units,
                daily_upload_limit=settings.daily_upload_limit,
                poll_processing=settings.poll_processing,
                enforce_quota=not args.ignore_quota,
            ),
            on_log=lambda message: print(f"  {message}"),
        )
        processed = queue.run_once(limit=args.limit)
        if not processed:
            print("nothing queued")
        rows = publish_store.jobs(conn, limit=max(1, len(processed)) if processed else 1)
        failed = [row for row in rows if row["status"] in ("failed", "unverified", "blocked_quota", "needs_auth")]
        for row in rows:
            if row["id"] in processed:
                print(f"{row['id'][:8]}  {row['status']:<13} {row['remote_url'] or row['error_message'][:60]}")
        return 1 if failed else 0

    if action == "history":
        if args.asset:
            row = _resolve_asset(conn, args.asset)
            rows = publish_store.history_for_asset(conn, row["id"], limit=args.limit)
        else:
            rows = publish_store.jobs(conn, limit=args.limit)
        if not rows:
            print("no publishing history yet")
            return 0
        for row in rows:
            print(
                f"{row['created_at'][:16]}  {row['status']:<13} {row['visibility']:<9} "
                f"{(row['channel_title'] or row['channel_id'] or '-')[:18]:<18} "
                f"{(row['title'] or Path(row['source_path']).name)[:40]:<40} {row['remote_url'] or row['error_message'][:30]}"
            )
        return 0

    if action == "status":
        settings = publish_settings.load()
        summary = publish_store.QueueSummary.from_rows(publish_store.jobs(conn, limit=500))
        print(f"accounts   {len(publish_store.account_rows(conn, 'youtube'))}")
        print(f"queue      {summary.describe()}")
        used = publish_store.quota_units_used(conn)
        uploads = publish_store.uploads_started(conn)
        print(
            f"uploads     {uploads:,} of {settings.daily_upload_limit:,} uploads used in the last 24h"
            f" (Video Uploads bucket)"
        )
        print(f"quota       {used:,} of {settings.daily_quota_units:,} units used in the last 24h")
        print(f"chunk       {settings.chunk_size // (1024 * 1024)} MiB")
        print(f"client      {publish_youtube.google_client_available() and 'google-api-python-client' or 'REST fallback'}")
        print(f"credentials {publish_secrets.store().describe()}")
        for row in publish_store.account_rows(conn, "youtube"):
            print(f"  {row['channel_title'] or '?'} ({row['channel_id']}) {row['status']}")
        return 0

    raise SystemExit(f"unknown publish action {action!r}")


def cmd_zernio(args: argparse.Namespace) -> int:
    """Zernio: one API in front of the platforms the app does not integrate itself."""
    action = args.zernio_command

    if action == "key":
        if args.clear:
            publish_zernio.clear_api_key()
            print("zernio key removed")
            return 0
        if args.stdin:
            key = sys.stdin.read().strip()
            try:
                publish_zernio.save_api_key(key)
            except PublishError as exc:
                raise SystemExit(str(exc)) from exc
            print(f"zernio key stored in {publish_secrets.store().describe()}")
            return 0
        stored = publish_zernio.api_key()
        if not stored:
            print("no zernio key; pipe one in with `video-studio zernio key --stdin`")
            return 0
        print(f"key {publish_zernio.masked(stored)} from {publish_zernio.key_source()}")
        return 0

    conn = _connect(args)

    if action == "status":
        stored = publish_zernio.api_key()
        print(f"key       {publish_zernio.masked(stored) if stored else 'not set'}")
        print(f"source    {publish_zernio.key_source() or '-'}")
        print(f"base      {publish_zernio.BASE_URL}")
        print(f"credential store {publish_secrets.store().describe()}")
        rows = zernio_history.recent_posts(conn, limit=5)
        print(f"local posts {len(zernio_history.recent_posts(conn, limit=500))}")
        for row in rows:
            print(f"  {row['created_at'][:16]}  {row['status']:<10} {zernio_history.platforms_label(row) or '-'}  {row['remote_id']}")
        return 0

    if action == "accounts":
        client = publish_zernio.ZernioClient()
        try:
            accounts = client.accounts()
        except PublishError as exc:
            raise SystemExit(str(exc)) from exc
        if not accounts:
            print("zernio reports no connected accounts; connect them at zernio.com")
            return 0
        for account in accounts:
            print(
                f"{account.id}  {account.platform:<12} {(account.username or account.display_name)[:32]:<32} "
                f"{account.profile_name or account.profile_id}"
            )
        return 0

    if action == "history":
        rows = zernio_history.recent_posts(conn, limit=args.limit)
        if not rows:
            print("no zernio posts yet")
            return 0
        for row in rows:
            print(
                f"{row['created_at'][:16]}  {row['status']:<10} {(zernio_history.platforms_label(row) or '-')[:24]:<24} "
                f"{(row['title'] or Path(row['media_path']).name)[:32]:<32} {row['remote_id'] or row['error'][:40]}"
            )
        return 0

    if action == "post":
        file_token = args.file or args.asset
        if not file_token:
            raise SystemExit("give --file PATH or --asset ID")
        if args.kind == "render":
            row = _resolve_asset(conn, file_token)
            renders = [
                candidate
                for candidate in publish_store.render_targets(conn, row["project_id"], limit=200)
                if not args.render or candidate["id"].startswith(args.render)
            ]
            if not renders:
                raise SystemExit(f"no finished render matches {args.render or 'any'}")
            source = Path(renders[0]["path"])
            asset_id = row["id"]
        elif args.asset:
            row = _resolve_asset(conn, args.asset)
            source = Path(row["path"])
            asset_id = row["id"]
        else:
            source = Path(args.file).expanduser()
            asset_id = ""
        if not source.is_file():
            raise SystemExit(f"not a file: {source}")

        client = publish_zernio.ZernioClient()
        try:
            available = client.accounts()
        except PublishError as exc:
            raise SystemExit(str(exc)) from exc
        if not available:
            raise SystemExit("zernio has no connected accounts; connect one at zernio.com first")
        chosen = [
            account
            for account in available
            if (not args.account and not args.platform)
            or any(account.id.startswith(token) for token in args.account)
            or account.platform in {name.lower() for name in args.platform}
        ]
        if not chosen:
            raise SystemExit("no connected account matched --account/--platform")
        if args.now and not args.confirm_publish:
            raise SystemExit("refusing to publish immediately without --confirm-publish")
        if args.now and args.schedule:
            raise SystemExit("--now and --schedule are mutually exclusive")

        mode = "publish" if args.now else "schedule" if args.schedule else "draft"
        if mode == "publish":
            print(f"publishing to {', '.join(account.label for account in chosen)}")
        else:
            print(f"mode: {mode} → {', '.join(account.label for account in chosen)}")

        local = zernio_history.create_post(
            conn,
            title=args.title,
            content=args.caption,
            media_path=str(source),
            accounts=chosen,
            status="draft" if mode == "draft" else "scheduled" if mode == "schedule" else "publishing",
            scheduled_for=args.schedule or "",
            asset_id=asset_id,
        )

        def progress(sent: int, total: int) -> None:
            if total:
                print(f"  upload {sent * 100 // total:3d}%  {sent:,}/{total:,} bytes", end="\r")

        try:
            uploaded = client.upload_media(source, on_progress=progress)
            print()
            post = client.create_post(
                content=args.caption,
                title=args.title,
                accounts=chosen,
                media_url=uploaded.public_url,
                media_type=uploaded.media_type,
                scheduled_for=args.schedule,
                publish_now=mode == "publish",
                is_draft=mode == "draft",
                idempotency_key=publish_zernio.new_idempotency_key(),
            )
        except PublishError as exc:
            zernio_history.mark_failed(conn, local["id"], str(exc))
            raise SystemExit(str(exc)) from exc
        zernio_history.mark_uploaded(
            conn,
            local["id"],
            media_url=uploaded.public_url,
            remote_id=post.id,
            status=post.status or mode,
            scheduled_for=args.schedule or "",
        )
        print(f"zernio post {post.id}  status={post.status or mode}  media={uploaded.public_url}")
        return 0

    raise SystemExit(f"unknown zernio action {action!r}")


def cmd_publish_scopes(args: argparse.Namespace) -> int:
    for scope in publish_youtube.YOUTUBE_SCOPES:
        print(scope)
    print("\ncategories:")
    for value, label in CATEGORIES.items():
        print(f"  {value:>2}  {label}")
    return 0


# ---------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="video-studio", description="Local-first video catalogue, editor and exporter")
    parser.add_argument("--db", default=None, help="catalog database path (default: XDG data dir)")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create the database and a project")
    init.add_argument("--project", default="Video Studio")
    init.set_defaults(func=cmd_init)

    add_root = sub.add_parser("add-root", help="register a folder to import")
    add_root.add_argument("path")
    add_root.add_argument("--project", default=None)
    add_root.add_argument("--label", default="")
    add_root.set_defaults(func=cmd_add_root)

    roots = sub.add_parser("roots", help="list registered folders")
    roots.set_defaults(func=cmd_roots)

    imp = sub.add_parser("import", help="scan folders and update the catalog")
    imp.add_argument("--project", default=None)
    imp.add_argument("--root", default=None, help="root id prefix (default: all)")
    imp.add_argument("--no-hash", action="store_true", help="skip sha256 (faster, no duplicate detection)")
    imp.add_argument("--fingerprint", action="store_true", help="also compute perceptual hashes")
    imp.add_argument("--limit", type=int, default=None)
    imp.add_argument("--workers", type=int, default=3)
    imp.add_argument("--quiet", action="store_true")
    imp.set_defaults(func=cmd_import)

    ls = sub.add_parser("ls", help="list clips")
    ls.add_argument("--project", default=None)
    ls.add_argument("--batch", default=None)
    ls.add_argument("--collection", default=None)
    ls.add_argument("--status", nargs="+", default=None)
    ls.add_argument("--search", default=None)
    ls.add_argument("--pattern", default=None)
    ls.add_argument("--unmatched", action="store_true")
    ls.add_argument("--favorites", action="store_true", default=None)
    ls.add_argument("--min-duration", type=float, dest="min_duration")
    ls.add_argument("--max-duration", type=float, dest="max_duration")
    ls.add_argument("--aspect", choices=("vertical", "horizontal", "square"))
    ls.add_argument("--sort", default="newest", choices=tuple(library.SORTS) + ("random_seeded",))
    ls.add_argument("--seed", type=int, default=None)
    ls.add_argument("--limit", type=int, default=40)
    ls.set_defaults(func=cmd_ls)

    show = sub.add_parser("show", help="show one clip in detail")
    show.add_argument("asset")
    show.set_defaults(func=cmd_show)

    review = sub.add_parser("review", help="update review fields")
    review.add_argument("assets", nargs="+")
    review.add_argument("--status", default=None)
    review.add_argument("--rights", default=None)
    review.add_argument("--title", default=None)
    review.add_argument("--teaser", default=None)
    review.add_argument("--description", default=None)
    review.add_argument("--notes", default=None)
    review.add_argument("--pattern", default=None)
    review.add_argument("--tag", nargs="+", default=None)
    review.add_argument("--favorite", type=lambda v: v.lower() in ("1", "yes", "true"), default=None)
    review.add_argument("--publishable", type=lambda v: v.lower() in ("1", "yes", "true"), default=None)
    review.set_defaults(func=cmd_review)

    conflicts = sub.add_parser("conflicts", help="list or resolve import conflicts")
    conflicts.add_argument("--all", action="store_true")
    conflicts.add_argument("--kind", default=None)
    conflicts.add_argument("--resolve", nargs="+", default=None)
    conflicts.add_argument("--resolution", default="dismissed")
    conflicts.add_argument("--verbose", action="store_true")
    conflicts.set_defaults(func=cmd_conflicts)

    meta = sub.add_parser("metadata", help="audit and recover prompt/metadata associations")
    meta.add_argument("--project", default=None)
    meta.add_argument("--json", action="store_true", help="print the full report")
    meta.add_argument("--out", default=None, help="where to write the JSON report")
    meta.add_argument("--recoverable", action="store_true", help="dry-run the safe relinking")
    meta.add_argument("--apply", action="store_true", help="apply the safe relinking")
    meta.add_argument(
        "--register-roots",
        action="store_true",
        help="register folders holding Agnes exports and rescan them for full prompt text",
    )
    meta.add_argument("--workers", type=int, default=2)
    meta.set_defaults(func=cmd_metadata)

    stats = sub.add_parser("stats", help="library totals")
    stats.add_argument("--project", default=None)
    stats.set_defaults(func=cmd_stats)

    assemble = sub.add_parser("assemble", help="describe/validate an assembly")
    assemble.add_argument("assets", nargs="*")
    assemble.add_argument("--plan", default=None)
    assemble.add_argument("--name", default=None)
    assemble.add_argument("--project", default=None)
    assemble.add_argument("--preset", choices=tuple(edl.PRESETS), default=None)
    assemble.add_argument("--fit", choices=edl.FIT_MODES, default=None)
    assemble.add_argument("--outro", default=None)
    assemble.add_argument("--outro-mode", choices=edl.OUTRO_MODES, default=None)
    assemble.add_argument("--outro-duration", type=float, default=None)
    assemble.add_argument("--logo", default=None)
    assemble.add_argument("--no-normalize", action="store_true")
    assemble.add_argument("--save", action="store_true")
    assemble.add_argument("--json-out", default=None)
    assemble.set_defaults(func=cmd_assemble)

    rend = sub.add_parser("render", help="render an assembly to MP4")
    rend.add_argument("assets", nargs="*")
    rend.add_argument("--plan", default=None)
    rend.add_argument("--name", default=None)
    rend.add_argument("--project", default=None)
    rend.add_argument("--preset", choices=tuple(edl.PRESETS), default=None)
    rend.add_argument("--fit", choices=edl.FIT_MODES, default=None)
    rend.add_argument("--outro", default=None)
    rend.add_argument("--outro-mode", choices=edl.OUTRO_MODES, default=None)
    rend.add_argument("--outro-duration", type=float, default=None)
    rend.add_argument("--logo", default=None)
    rend.add_argument("--no-normalize", action="store_true")
    rend.add_argument("--out", default=None)
    rend.add_argument("--no-validate", action="store_true")
    rend.add_argument("--json-out", default=None)
    rend.add_argument("--quiet", action="store_true")
    rend.set_defaults(func=cmd_render)

    export = sub.add_parser("export-metadata", help="write CSV/JSON metadata for matching clips")
    export.add_argument("--out", required=True)
    export.add_argument("--project", default=None)
    export.add_argument("--batch", default=None)
    export.add_argument("--collection", default=None)
    export.add_argument("--status", nargs="+", default=None)
    export.add_argument("--search", default=None)
    export.add_argument("--pattern", default=None)
    export.add_argument("--unmatched", action="store_true")
    export.add_argument("--sort", default="newest")
    export.set_defaults(func=cmd_export)

    publish = sub.add_parser("publish", help="publish clips and renders to YouTube")
    publish_sub = publish.add_subparsers(dest="publish_command", required=True)

    p_connect = publish_sub.add_parser("connect", help="connect a YouTube account with OAuth")
    p_connect.add_argument("--client-json", required=True, help="downloaded Desktop-app client JSON")
    p_connect.add_argument("--no-browser", action="store_true", help="print the URL instead of opening a browser")
    p_connect.set_defaults(func=cmd_publish)

    publish_sub.add_parser("accounts", help="list connected channels").set_defaults(func=cmd_publish)

    p_test = publish_sub.add_parser("test", help="verify stored credentials against YouTube")
    p_test.add_argument("--account", default=None)
    p_test.set_defaults(func=cmd_publish)

    p_disconnect = publish_sub.add_parser("disconnect", help="revoke and forget an account")
    p_disconnect.add_argument("--account", default=None)
    p_disconnect.set_defaults(func=cmd_publish)

    p_add = publish_sub.add_parser("add", help="queue clips for upload")
    p_add.add_argument("assets", nargs="+")
    p_add.add_argument("--title", default=None)
    p_add.add_argument("--description", default=None)
    p_add.add_argument("--tags", nargs="*", default=None)
    p_add.add_argument("--category", default=None, choices=tuple(CATEGORIES))
    p_add.add_argument("--visibility", default=None, choices=("private", "unlisted", "public"))
    p_add.add_argument("--confirm-public", action="store_true", help="required for --visibility public")
    p_add.add_argument("--schedule", default=None, help="ISO-8601 timestamp with timezone")
    p_add.add_argument("--kids", action="store_true", help="declare made for kids")
    p_add.add_argument("--no-disclosure", action="store_true", help="omit the synthetic-media disclosure")
    p_add.add_argument("--thumbnail", default=None, help="JPEG/PNG cover image (max 2 MB) applied after upload")
    p_add.add_argument("--kind", choices=("original", "render"), default="original")
    p_add.add_argument("--render", default=None, help="render id prefix (default: newest finished render)")
    p_add.add_argument("--channel", default=None, help="account/channel id prefix")
    p_add.set_defaults(func=cmd_publish)

    p_run = publish_sub.add_parser("run", help="upload everything queued, sequentially")
    p_run.add_argument("--limit", type=int, default=None)
    p_run.add_argument("--chunk-size", type=float, default=None, help="chunk size in MiB")
    p_run.add_argument("--ignore-quota", action="store_true", help="bypass the local daily quota guard")
    p_run.set_defaults(func=cmd_publish)

    p_history = publish_sub.add_parser("history", help="publication history")
    p_history.add_argument("--asset", default=None)
    p_history.add_argument("--limit", type=int, default=30)
    p_history.set_defaults(func=cmd_publish)

    publish_sub.add_parser("status", help="accounts, queue and quota summary").set_defaults(func=cmd_publish)
    publish_sub.add_parser("scopes", help="show requested scopes and categories").set_defaults(
        func=cmd_publish_scopes
    )

    zernio = sub.add_parser("zernio", help="send clips to other platforms through Zernio")
    zernio_sub = zernio.add_subparsers(dest="zernio_command", required=True)

    z_key = zernio_sub.add_parser("key", help="store, show or clear the Zernio API key")
    z_key.add_argument("--stdin", action="store_true", help="read the key from standard input")
    z_key.add_argument("--clear", action="store_true", help="delete the stored key")
    z_key.set_defaults(func=cmd_zernio)

    zernio_sub.add_parser("status", help="key source and recent Zernio posts").set_defaults(func=cmd_zernio)
    zernio_sub.add_parser("accounts", help="list accounts connected inside Zernio").set_defaults(func=cmd_zernio)

    z_history = zernio_sub.add_parser("history", help="local Zernio post history")
    z_history.add_argument("--limit", type=int, default=20)
    z_history.set_defaults(func=cmd_zernio)

    z_post = zernio_sub.add_parser("post", help="upload one file and create a Zernio post")
    z_post.add_argument("--file", default="")
    z_post.add_argument("--asset", default="")
    z_post.add_argument("--kind", choices=("original", "render"), default="original")
    z_post.add_argument("--render", default="", help="render id prefix (default: newest finished render)")
    z_post.add_argument("--account", action="append", default=[], help="Zernio account id prefix (repeatable)")
    z_post.add_argument("--platform", action="append", default=[], help="e.g. tiktok (repeatable)")
    z_post.add_argument("--title", default="")
    z_post.add_argument("--caption", default="")
    z_post.add_argument("--schedule", default="", help="ISO-8601 timestamp; omit to keep a draft")
    z_post.add_argument("--now", action="store_true", help="publish immediately")
    z_post.add_argument("--confirm-publish", action="store_true", help="required together with --now")
    z_post.set_defaults(func=cmd_zernio)

    manifest_parser = sub.add_parser(
        "manifest", help="export/validate the versioned chapter-video manifest for the web app"
    )
    manifest_sub = manifest_parser.add_subparsers(dest="manifest_command", required=True)
    m_export = manifest_sub.add_parser("export", help="write a JSON manifest of approved assignments")
    m_export.add_argument("--project", default=None)
    m_export.add_argument("--out", required=True)
    m_export.add_argument(
        "--delta", action="store_true",
        help="export only additions/changes since the last remembered manifest, plus removals",
    )
    m_export.add_argument(
        "--remember", action="store_true",
        help="store this manifest as the baseline for the next --delta export",
    )
    m_export.add_argument("--bucket", default="")
    m_export.add_argument("--prefix", default="")
    m_export.set_defaults(func=cmd_manifest)
    m_validate = manifest_sub.add_parser("validate", help="check a manifest file before importing it")
    m_validate.add_argument("path")
    m_validate.set_defaults(func=cmd_manifest)

    cov = sub.add_parser(
        "coverage", help="chapter coverage: candidates, selection and editorial approval"
    )
    cov_sub = cov.add_subparsers(dest="coverage_command", required=True)
    cov_summary = cov_sub.add_parser("summary", help="dashboard totals")
    cov_summary.add_argument("--project", default=None)
    cov_summary.add_argument("--json", action="store_true")
    cov_summary.set_defaults(func=cmd_coverage)
    cov_chapters = cov_sub.add_parser("chapters", help="the pattern × handbook × chapter matrix")
    cov_chapters.add_argument("--project", default=None)
    cov_chapters.add_argument("--pattern", default="")
    cov_chapters.add_argument("--handbook", default="", choices=["", *coverage.HANDBOOKS])
    cov_chapters.add_argument("--chapter", type=int, default=None)
    cov_chapters.add_argument("--needs-attention", action="store_true")
    cov_chapters.add_argument("--json", action="store_true")
    cov_chapters.set_defaults(func=cmd_coverage)
    for name, help_text in (
        ("assign", "select an exact R2 object for a chapter (no approval)"),
        ("approve", "editorially approve the selected video"),
        ("unapprove", "revoke approval but keep the selection"),
        ("verify", "record that a human watched the selected video"),
        ("unassign", "forget the chapter's selection (files are untouched)"),
    ):
        item = cov_sub.add_parser(name, help=help_text)
        item.add_argument("--project", default=None)
        item.add_argument("--pattern", required=True)
        item.add_argument("--handbook", required=True, choices=list(coverage.HANDBOOKS))
        item.add_argument("--chapter", required=True, type=int)
        if name == "assign":
            item.add_argument("--key", default="")
            item.add_argument("--asset", default="")
        if name == "verify":
            item.add_argument("--clear", action="store_true", help="remove the verification")
        item.set_defaults(func=cmd_coverage)
    cov_history = cov_sub.add_parser("history", help="recent editorial decisions")
    cov_history.add_argument("--project", default=None)
    cov_history.add_argument("--limit", type=int, default=40)
    cov_history.add_argument("--json", action="store_true")
    cov_history.set_defaults(func=cmd_coverage)

    inv = sub.add_parser("inventory", help="rows vs files vs distinct content, with a written report")
    inv.add_argument("--project")
    inv.add_argument("--out", help="where to write the JSON report")
    inv.add_argument("--json", action="store_true", help="print the whole report")
    inv.set_defaults(func=cmd_inventory)

    ident = sub.add_parser("identity", help="canonical pattern/handbook/chapter identity")
    ident_sub = ident.add_subparsers(dest="identity_command", required=True)
    ident_reg = ident_sub.add_parser("registry", help="import or show the website's handbook registry")
    ident_reg.add_argument("--from", dest="source", help="handbook directory or registry JSON")
    ident_reg.add_argument("--json", action="store_true")
    ident_reg.set_defaults(func=cmd_identity)
    ident_report = ident_sub.add_parser("report", help="list unresolved identities with evidence")
    ident_report.add_argument("--project")
    ident_report.add_argument("--source", help="handbook directory or registry JSON (overrides the stored one)")
    ident_report.add_argument("--out")
    ident_report.add_argument("--json", action="store_true")
    ident_report.add_argument("--unresolved", action="store_true", help="list every unplaced clip")
    ident_report.set_defaults(func=cmd_identity)
    ident_confirm = ident_sub.add_parser("confirm", help="record a human-verified alias")
    ident_confirm.add_argument("--code", required=True)
    ident_confirm.add_argument("--pattern", required=True)
    ident_confirm.add_argument("--evidence", required=True)
    ident_confirm.set_defaults(func=cmd_identity)
    ident_revoke = ident_sub.add_parser("revoke", help="forget a confirmed alias")
    ident_revoke.add_argument("--code", required=True)
    ident_revoke.set_defaults(func=cmd_identity)
    ident_review = ident_sub.add_parser("review", help="the human review queue, grouped")
    ident_review.add_argument("--project")
    ident_review.add_argument("--source", help="handbook directory or registry JSON (overrides the stored one)")
    ident_review.add_argument("--json", action="store_true")
    ident_review.set_defaults(func=cmd_identity)
    ident_decide = ident_sub.add_parser(
        "decide", help="record a human identity decision for one clip or filename code"
    )
    ident_decide.add_argument("--project")
    ident_decide.add_argument("--subject-kind", dest="subject_kind", choices=("asset", "code"), required=True)
    ident_decide.add_argument("--subject", required=True, help="asset id, or the raw pattern code")
    ident_decide.add_argument(
        "--action",
        choices=("confirm", "select", "reject", "leave", "unrelated"),
        required=True,
    )
    ident_decide.add_argument("--pattern")
    ident_decide.add_argument("--handbook")
    ident_decide.add_argument("--chapter", type=int)
    ident_decide.add_argument("--evidence")
    ident_decide.add_argument("--note")
    ident_decide.set_defaults(func=cmd_identity)
    ident_sub.add_parser("list", help="confirmed aliases").set_defaults(func=cmd_identity)

    rec_plan = sub.add_parser("recovery-plan", help="plan for temporarily unavailable media")
    rec_plan.add_argument("--project")
    rec_plan.add_argument("--out")
    rec_plan.add_argument("--json", action="store_true")
    rec_plan.set_defaults(func=cmd_recovery_plan)

    forecast = sub.add_parser("sync-forecast", help="first-sync model and acceptance checks")
    forecast.add_argument("--project")
    forecast.add_argument("--json", action="store_true")
    forecast.add_argument("--expect-rows", type=int, dest="expect_rows", help="baseline row count")
    forecast.set_defaults(func=cmd_sync_forecast)

    parse = sub.add_parser("parse", help="debug: show parsed exports of a batch folder or file")
    parse.add_argument("path")
    parse.add_argument("--limit", type=int, default=15)
    parse.set_defaults(func=cmd_parse)

    ui = sub.add_parser("ui", help="launch the desktop interface")
    ui.set_defaults(func=cmd_ui)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("import", "render", "assemble"):
        tc = toolchain()
        if not tc.available:
            print("warning: ffmpeg/ffprobe not found; media operations will fail", file=sys.stderr)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
