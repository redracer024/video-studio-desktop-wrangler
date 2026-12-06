# Missing-media plan (`recovery-plan`)

```bash
python -m videostudio.cli recovery-plan --project bodysignal --out recovery-plan.json
python -m videostudio.cli recovery-plan --project bodysignal --json
```

The library is **intentionally incomplete**: not every folder has been given to the studio and not
every video has been uploaded to R2. A missing path is therefore *temporarily unavailable*. This
plan never deletes, rewrites, relinks or downloads anything; it classifies what is missing and says
what would prove a match.

Implementation: [`videostudio/recovery_plan.py`](../videostudio/recovery_plan.py).

## Class A — a surviving copy is already on disk

A row whose `sha256` is present in another present file. The action is to import the folder that
holds that copy: the importer recognises the content hash, reuses the existing row, and keeps its
assignments, approvals and rejections. Nothing is matched by filename.

Real catalogue: **220 rows**, grouped into 220 copies (one per missing row, one present twin each).

## Class B — no located copy

Real catalogue: **304 rows** (797 MB) with 304 distinct contents. Each record carries the filename,
the folder it used to live in, size, SHA-256, the chapter identity, and the expected object key
(`video/handbooks/<folder>/<file>.mp4`) when the filename encodes one.

These are candidates for:

1. **another local folder** that has not been imported yet — giving the studio the folder is enough;
2. **backups or external drives** — the filename + size + SHA-256 in the report are the search keys;
3. **Cloudflare R2** — only once authenticated access exists.

A filename or size match is **not** proof. The plan's remote comparison is deliberately unrun:

```json
"remote_comparison": {
  "state": "not run",
  "requires": "authenticated R2 credentials",
  "method": [
    "list the bucket under the configured prefix; compare keys to expected_object_key",
    "compare size_bytes first; a size mismatch is a rejection",
    "read metadata and stream a candidate once to compute SHA-256; only a hash match may relink",
    "record the result on the row; never overwrite a local file or an approval"
  ]
}
```

## Policy boundaries

* No automatic download, overwrite, relink or deletion — a class B row stays `unverified`.
* Missing media is **not** a production-readiness failure. Chapters may legitimately have no video.
* Adding a folder later is incremental: the importer fingerprints by SHA-256 and treats existing
  rows as the same video, preserving every decision attached to them.
* R2 is treated as an independently incomplete collection until the operator confirms uploads.

`tests/test_inventory.py` pins the two classes, the surviving-copy pointer, the empty
remote comparison and the fact that the plan writes nothing.
