# Video ↔ chapter manifest (v1)

The Linux studio and the web application do **not** share a database, a filesystem or a network
API. The studio exports a JSON file; the web app validates and merges it. A future authenticated
sync API can serve the same payload unchanged.

Generate it from the app (**R2 → Web-app manifest → Export full/changes**) or with the CLI:

```bash
python -m videostudio.cli manifest export --project bodysignal --out /tmp/manifest.json
python -m videostudio.cli manifest export --project bodysignal --out /tmp/changes.json --delta --remember
python -m videostudio.cli manifest validate /tmp/manifest.json
```

`--delta` compares against the last manifest stored for that project (written only with
`--remember`, which the app does automatically for "Export changes"). A delta contains only
assignments that were added or changed, plus explicit `removals`. **Absence from a delta means
"leave it alone" — it never means "delete it".**

## Top-level shape

```json
{
  "kind": "bodysignal.video-manifest",
  "version": 1,
  "generated_at": "2026-12-03T12:00:00+00:00",
  "mode": "full",
  "generator": { "app": "Video Studio", "producer": "videostudio.manifest" },
  "project": { "id": "…", "slug": "bodysignal", "name": "BodySignal" },
  "storage": {
    "provider": "cloudflare-r2",
    "bucket": "bodysignal-media",
    "prefix": "video/handbooks/",
    "public_base": "https://pub-….r2.dev"
  },
  "chapters": { "handbooks": ["brutal", "recovery"] },
  "assignments": [ … ],
  "removals": [],
  "summary": { "assignments": 12, "total_approved": 12, "skipped": 0, "removed": 0, "changes": {} },
  "skipped": [],
  "previous": null,
  "checksum_payload": "{\"assignments\":…}",
  "checksum": "sha256:…"
}
```

`checksum` is SHA-256 over the canonical JSON of every field except `checksum` and
`checksum_payload` (sorted keys, compact separators), prefixed with `sha256:`. `checksum_payload`
is that exact canonical string. A receiver must hash *the string the studio signed* rather than
re-serialise the JSON: Python and JavaScript format floats differently, so a re-serialisation is a
different byte string and would reject a valid file (or accept one the studio never signed). Verify
by hashing `checksum_payload` and comparing it to `checksum`, then parsing `checksum_payload` and
checking it describes the rest of the manifest.

The web application's adapter (`src/lib/media/studioManifestAdapter.ts` in the website repository)
does exactly that; see [interop.md](interop.md) for the field mapping and the integration test.

`skipped` entries are advisory. `{"asset_id": "…", "reason": "not-approved"}` and
`{"asset_id": "…", "reason": "duplicate-of-<id>"}` describe clips that were not exported;
`no-r2-key` entries also carry `pattern_id`, `handbook_type`, `chapter_id` and `filename`.

## Assignment

```json
{
  "pattern_id": "angry-one",
  "pattern_name": "Angry One",
  "handbook_type": "brutal",
  "chapter_id": 4,
  "chapter_label": "Chapter 4: The Fuse",
  "version": 1,
  "asset_id": "…uuid…",
  "r2_key": "video/handbooks/angry-one/angry-one-b04-v01.mp4",
  "filename": "batch4__prompt-090__angry-one-b04-v01.mp4",
  "duration_s": 41.2,
  "width": 704,
  "height": 720,
  "approval": {
    "status": "approved",
    "review_status": "approved",
    "playback_verified": true,
    "approved_at": "2026-12-03T12:00:00+00:00",
    "source": "chapter-assignment"
  }
}
```

`asset_id` is optional. A chapter approved from a remote-only R2 object (one that was never
imported locally) has no local asset, and the web app only needs `pattern_id`,
`handbook_type`, `chapter_id` and the exact `r2_key`. `approval.playback_verified` and
`approval.source` are informational extras; ignore unknown keys.

When the approved key belongs to a clip that *is* in the local catalogue, `asset_id`,
`chapter_label`, `duration_s`, `width` and `height` are filled from that clip even if the chapter
was approved by key before the clip was linked. That clip is then **not** also reported in
`skipped`: its chapter is exported, so it is not a rejected record.

A complete, synthetic-but-valid example is [samples/manifest-example.json](samples/manifest-example.json)
(one assignment, one handbook, no removals). It validates as-is:

```bash
python -m videostudio.cli manifest validate docs/samples/manifest-example.json
# ok · BodySignal · 1 assignment(s) · 0 removal(s) · sha256:…
```

Rules the exporter already enforces:

* a chapter is exported only when it is **editorially approved** in the Coverage page (an
  asset-level approval is used only for chapters with no explicit decision);
* only assignments with a non-empty `r2_key` are exported;
* `pattern_id` / `handbook_type` / `chapter_id` must all resolve — an unresolvable clip appears in
  `skipped` with a reason, never as a guess;
* one identity (`pattern_id:handbook_type:chapter_id`) is exported once; extras are skipped as
  `duplicate-of-<asset_id>`;
* an approved chapter whose clip is still local-only appears in `skipped` as `no-r2-key` (with
  `pattern_id`, `handbook_type`, `chapter_id` and `filename`) — reported, never exported;
* `r2_key` is copied verbatim and is the object the web app should serve.

## Web-app merge contract

1. Validate with `videostudio.cli manifest validate` or an equivalent implementation of the same
   checks (the file is rejected wholesale on any problem).
2. Key the existing handbook-video mapping by `(pattern_id, handbook_type, chapter_id)`.
3. For each `assignments` entry: add when missing, update only when `r2_key`, `asset_id`,
   `version` or `approval.status` differ. Never rewrite unrelated fields of an existing entry
   (manually curated titles, ordering, notes, …).
4. For each `removals` entry: remove **only** the matching identity, and only when the manifest
   says `mode: "delta"` or the removal is explicit. A full manifest's assignments are a snapshot
   of approved clips; entries missing from it should be flagged for review, not silently deleted.
5. Never delete the R2 object. The manifest is metadata only.

## How a decision is made on the studio side

Assignments come from the Coverage workspace (`videostudio/coverage.py`), not from filename
matching alone. For every pattern × handbook × chapter there are three distinct states:

* **candidate** — an automatic proposal from the local catalogue and/or the R2 inventory;
* **selected** — a human chose that exact object key (`status: "selected"`);
* **approved** — a human accepted it editorially (`status: "approved"`), optionally after marking
  playback verified.

Only `approved` rows are exported. Automatic matches never become approvals, and an approval is
reset whenever the selected key changes. See [coverage.md](coverage.md) for the workflow and the
CLI equivalents.
6. Record `project.id`, `generated_at` and `checksum` so a later sync can refuse an older or
   edited file.

## Versioning

`version` is the schema version of this document (currently `1`). Unknown `kind`/`version` must be
rejected. Additive fields can appear within v1; consumers must ignore fields they do not know.
`manifest.import_plan(payload, existing)` in the studio is the reference implementation of the
merge rules and can be used to preview a merge in tests.
