# Manifest interoperability (studio → website)

The studio exports [`bodysignal.video-manifest`](manifest.md) v1. The website imports it through a
**Stage B adapter**, `src/lib/media/studioManifestAdapter.ts` (website repository), which turns the
studio's JSON into the website's `NormalizedManifest`; the existing engine
(`videoManifestImport.ts`) then validates, plans and applies it.

The website no longer refuses a raw studio export. It refuses files it cannot verify.

## What the adapter does

1. **Envelope** — `kind` must be `bodysignal.video-manifest`, `version` must be `1`, `mode` must be
   `full` or `delta`. Any other JSON is refused with `not-a-studio-manifest`.
2. **Checksum** — requires `checksum: "sha256:<64 hex>"` and the studio's `checksum_payload`. It
   hashes **that exact string** (`sha256`) and compares; then parses it and checks it describes the
   rest of the manifest. It never re-serialises a Python payload: float formatting differs between
   languages. Missing → `checksum-missing`; wrong algorithm → `checksum-unverifiable`; digest or
   payload mismatch → `checksum-mismatch`.
3. **Mapping** (nothing is inferred):

| Studio field | Website field | Rule |
| --- | --- | --- |
| `pattern_id` | `patternId` | passed through; resolved against the manuscripts, never trusted |
| `handbook_type` `brutal`/`recovery` | `handbookType` `brutal-guide`/`recovery-guide` | fixed translation |
| (none) | `handbookId` | the studio's handbook type; the engine resolves the guide from (pattern, type) |
| `chapter_id` | `chapter` | copied; the manuscript decides whether it exists |
| `r2_key` | `key` | **verbatim**, including spaces; validated by the engine |
| `version` | `version` | copied or `null` |
| `approval.status == "approved"` | `approved` | copied, never inferred |
| `skipped[]` | `skipped[]` | carried through as *skipped*, never promoted to an assignment |
| `removals[]` | `removals[]` | explicit removals only; absence never removes |

4. **Identity is not invented.** An unknown pattern, unknown chapter, invalid key or duplicate
   assignment is reported by the engine and blocks the apply. The adapter also drops a record with
   no `r2_key` (it should have been a `skipped` entry) and says so in its warnings.

## What the engine guarantees (unchanged, now fed by real exports)

* a dry run is the default; `--apply` is a second, explicit step;
* absence means "unchanged", never "delete";
* a human pin is reported as a conflict unless named in `--overwrite-manual`;
* re-applying the same manifest writes nothing and records a repeat in the history;
* approved chapters without an R2 key are listed as `skipped: no-r2-key` (pending upload), not
  dropped and not exported as publishable assignments.

## Running it

Studio side:

```bash
python -m videostudio.cli manifest export --project bodysignal --out /tmp/studio-manifest.json
```

Website side:

```bash
npx tsx scripts/video-manifest-import.ts --manifest /tmp/studio-manifest.json            # dry run
npx tsx scripts/video-manifest-import.ts --manifest /tmp/studio-manifest.json --apply
npx tsx scripts/video-manifest-import.ts --manifest … --apply --json                      # machine-readable plan
npx tsx scripts/video-manifest-import.ts --manifest … --overrides /tmp/ov.json --history /tmp/h.json
```

`--overrides` / `--history` exist so a test (or a rehearsal) can run the real importer without
touching `content-import/media/`.

## Evidence

* **Website unit suite** — `npx tsx tests/studio-manifest-adapter.ts`: mapping, spaces in keys,
  every checksum failure, tampering, a payload that hashes but describes something else, studio
  skips, real-registry planning, unknown pattern/chapter blocking, and idempotent re-apply.
* **Website engine suite** — `npx tsx tests/video-manifest-import.ts` (133 real handbooks) still
  passes unchanged.
* **Cross-application contract test** — [`tests/test_manifest_interop.py`](../tests/test_manifest_interop.py)
  builds a manifest with the studio's own exporter from a catalogue whose identities are the
  website's, then runs the website's CLI:
  * the plan is applicable, the checksum verifies, 2 new assignments;
  * the keyless chapter is carried as `skipped: no-r2-key`;
  * `--apply` writes the two overrides; a second run finds 0 new / 2 unchanged and leaves the file
    byte-identical; the history records the repeat;
  * a human pin is a conflict unless explicitly authorised (then it is an update, not a new record);
  * chapter 99 and pattern `sarcastic-one` block the import as `unknown-chapter` / `unknown-pattern`.

The test is skipped when the website checkout (with `node_modules`) is not present; the path can be
overridden with `VIDEO_STUDIO_WEBSITE`.

## Known limits

* The harder part of the hand-off is **identity**, not field names. On the real catalogue 141 clips
  are still unknown-pattern, 13 have chapters the manuscripts do not (see [identity.md](identity.md)).
  Those records are refused by the website — by design — until an alias is confirmed or an editorial
  decision is made.
* Nothing here proves the *bucket* is right. The manifest carries keys; whether those keys exist in
  R2 is decided by an authenticated listing (`docs/readiness-audit.md` §4).
