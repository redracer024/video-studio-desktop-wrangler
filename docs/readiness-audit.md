# Real-library readiness and integration audit (2026-12-06)

Scope: the actual BodySignal catalogue in `~/.local/share/video-studio/library.sqlite3`, the real
media on disk, the website's real manifest importer, and the real R2 client code path.

**Verdict: not production-ready.** One exit criterion still cannot be demonstrated on this
machine: a real authenticated R2 listing (no credentials configured). The manifest blocker below is
**resolved** — the website now has a Stage B adapter, and a real studio export passes the real
importer in a controlled integration test (§9). Missing media is **not** counted as a defect: the
library is intentionally incomplete.

> **Second pass (same day).** §9 supersedes several findings: the manifest wire exists and is
> tested, the 889-vs-585 hash question is answered with arithmetic, the 524 missing paths are a
> recovery plan rather than lost videos, the 121/8 unresolved identities have a resolver and a
> review report, and the first-sync arithmetic is stated with populations and denominators.

Nothing in your catalogue, your media or your chapter decisions was modified during the audit. All
write-path testing ran against a byte copy of the database in `/tmp`, made **including the WAL**, so
the copy contains the migrations the live file has applied.

---

## 1. Real catalogue statistics

| Fact | Value |
| --- | --- |
| Project rows | 1 (`bodysignal` / BodySignal) |
| Asset rows | 1,109 |
| Distinct paths | 1,109 (no path duplicates) |
| Distinct content (sha256) | 889 |
| Duplicate content rows | 220 pairs — the same file imported from two batch folders |
| Files present on disk | 585 |
| Files present **and decodable** | 585 / 585 (ffprobe; duration, resolution and audio track match the DB for every one) |
| Rows pointing at deleted folders | 524 (`New Folder 13/` 220, `New Folder 15/` 304) |
| Of those, recoverable from an identical copy | 220 |
| **Lost rows with no surviving copy** | **304**, spanning 134 chapter identities across 6 patterns |
| Rows with empty `pattern`/`guide`/`chapter` | 365 (all playable; 331 resolvable from the filename, 34 use undefined `bs`/`rs` codes) |
| Duplicate/partial metadata | none — every row has duration, width, height, fps, sha256, `probe_status=ok` |
| Total playable runtime | 101 minutes, 10.1–12.3 s per clip |
| Resolutions | 1280×720 (1,006 rows), 720×1280 (103 rows) |
| Review state | 1,106 `imported`, 2 `approved`, 1 `published` |
| Rights state | all 1,109 `unknown` |

### What is actually available, by pattern (playable, de-duplicated)

| Pattern (as the catalogue/filename names it) | Clips | Chapter identities |
| --- | ---: | ---: |
| the chronic interrupter | 51 | 17 |
| sarcastic-one | 40 | 20 |
| passive-aggressive-one | 35 | 17 |
| angry-one | 34 | 17 |
| the persecutor | 34 | 17 |
| the guilt-tripper | 34 | 17 |
| im-not-angry-one | 34 | 17 |
| negative nelly | 34 | 17 |
| the over-explainer | 34 | 17 |
| resentful-one | 34 | 17 |
| hypervigilant-one | 33 | 17 |
| the self-righteous one | 33 | 17 |
| mar | 30 | 30 |
| hypochondriac | 20 | 12 |
| perf | 20 | 20 |
| proc | 20 | 20 |
| avo | 17 | 17 |
| self | 14 | 14 |

- 585 playable clips resolve to **320 pattern × handbook × chapter identities** (224 clips brutal,
  327 recovery); **213 identities have two competing versions** (typically `-v01` and `-v03`).
- `mar`, `perf`, `proc`, `avo`, `self` are folder abbreviations, not pattern names, and
  `sarcastic-one` is not a pattern id the website knows — see §3.
- **Event videos unrelated to the chapter system: none found.** All 585 playable filenames are
  handbook-style (`…-<pattern>-{b|r}NN-vNN.mp4`) or use the undefined `bs`/`rs` codes.

The six patterns whose files are simply gone: **The Mask, The Perfectionist, The Performer, The
Shame Bearer, The Defensive One, The Avoider** (plus 8 further chapter identities of patterns that
still have other surviving takes). Those chapters cannot be covered from local media; they need a
re-import or a download from R2.

---

## 2. Chapter coverage, exercised on the real catalogue (no R2 credentials)

Run against the copy, with zero `r2_object` rows:

- Matrix: **25 patterns × 2 handbooks, 454 chapter rows**, 329 of them showing competing versions.
- `angry-one / brutal / ch.1` lists **two real candidates** (`…-b01-v03.mp4` and `…-b01-v01.mp4`),
  both offered from the filename because those rows carry no classification columns; the detail pane
  states exactly that reason and marks confidence 0.60.
- Rejecting the v03 take left the chapter at *Candidate found*, with v01 as the only live candidate,
  and no approval was created.
- Selecting and **approving** the surviving local clip **without any R2 key** now works
  (`approved: 1, ready_for_manifest: 0, approved_without_key: 1`).
- The same clip was then assigned to a **second chapter**; the two chapters tracked independently.
- A simulated re-sync (synthetic objects derived from real filenames, clearly labelled as synthetic)
  **did not move either decision**, and the rejected take **stayed rejected**.
- Manifest built from real data: `assignments: 0` (nothing carries a key yet), `skipped: 3 × no-r2-key`,
  `validate_manifest → []`.

Defects this exercise exposed, all fixed in this pass (with tests):

| Severity | Defect | Fix |
| --- | --- | --- |
| High | A chapter could only be selected/approved **after** a key existed, so the review workspace was unusable offline and before the first upload | Local clips can be selected and approved; export reports them as `skipped: no-r2-key` |
| High | A **local** (keyless) candidate could not be rejected at all, and a rejection made before upload **silently lapsed** when the sync linked its key | Rejection by asset (`asset:<id>`) survives the key being linked |
| High | 365 playable clips with empty classification columns were **invisible** to the matrix, so 62 % of playable media could not be reviewed at all | Filename-derived candidates, labelled `method=filename`, confidence 0.6, never auto-approved |
| Medium | The matrix enumerated every pattern up to the project-wide chapter maximum, inventing 296 “chapters without a video” | Rows now use each pattern's own highest chapter; declared totals still override |
| Medium | Approving by key produced assignments with `duration_s`/`width`/`height`/`chapter_label` null even when a local clip was matched | Metadata falls back to the matched clip |
| Medium | A clip whose chapter was approved by key was also reported as `skipped: not-approved` | Removed; the chapter is exported once |
| High | Reconciliation never matched a clip named “The Self-Righteous One” to key `self-righteous-one/…` (0 matches on the real data) | Leading-article normalisation; a synthetic probe now matches 19 |
| Medium | Duplicate copies of the same file from two folders were listed as competing versions | Candidates collapse by content hash |
| Low | R2 page needed 56 px of horizontal scrolling at 1366×768 with a 1,110-item asset list | Combo size policy + compact transport controls; overflow now 0 on every page |
| Low | A long candidate explanation pushed the Coverage page 17 px past a 748 px window | Detail is a fixed-height scrollable field; deferred page re-fit |

---

## 3. Manifest interop with the actual website

Checked against `/home/ni/cure yourlife/cure-your-life-`: `src/lib/media/videoManifestImport.ts`,
`scripts/video-manifest-import.ts`, `tests/video-manifest-import.ts`, and the real handbook registry
(`content-import/pattern-handbooks`, **133 handbooks**: 68 brutal, 65 recovery). The website's own
engine was run (unmodified, via `tsx`) against a manifest built from this catalogue's identities.

| Question | Answer |
| --- | --- |
| Required identifiers (website side) | `schema`, `version`, `mode`, `checksum{algorithm,value,payload}`, per assignment `patternId`, `handbookType`, `handbookId`, `chapter`, `key`, `version`, `approved`; removals `patternId`, `handbookType`, `handbookId`, `chapter`, `reason` |
| How patterns are identified | Canonical manuscript pattern ids, normalised by lower-case, spaces→`-`, leading `the-` stripped. The studio's `pattern_id` (e.g. `the-avoider`) resolves through the same normalisation |
| How handbooks are identified | `brutal-guide` \| `recovery-guide`; an unknown `handbookId` falls back to the (pattern, type) pair. The studio writes `brutal` \| `recovery` |
| How keys become playable URLs | Key copied verbatim (spaces legal), validated as `video/handbooks/<folder>/<file>.mp4` (no query, fragment, traversal, backslash), URL-encoded once at delivery time |
| Additions / replacements / removals / conflicts | new / updated / identical; explicit `removals` only; a human pin becomes a reported conflict unless listed in `overwriteManual`; **absence never deletes** |
| Repeated imports | Pure planning + apply to the overrides document; a repeat yields `unchanged` and appends a history row |
| Incompatible versions | Unknown `schema`/`version` blocks the whole import before any record is read; missing/unverifiable/mismatched checksum also blocks |

**Resolution results for this catalogue (454 identities, real registry):**

- **325 records accepted (71.6 %)** — 20 of the 25 desktop “patterns” map to real manuscripts.
- **121 rejected as unknown pattern** — `avo` (17), `mar` (30), `perf` (20), `proc` (20), `self` (14),
  and `sarcastic-one` (20). These are folder abbreviations (or a pattern the site does not publish);
  a mapping table is required before any import.
- **8 rejected as unknown chapter** — the desktop has chapter 7 where the manuscript stops at 6
  (angry-one, im-not-angry-one, passive-aggressive-one, resentful-one, the-defensive-one brutal), and
  chapter 11/12 where recovery has 10/11 (the-avoider, the-defensive-one).
- **Raw studio JSON is refused** by the website (`parseStudioManifest → contract-not-present`). Its
  own comment says the studio's `docs/manifest.md` “is NOT in this repository”. The normalized
  camelCase shape above is not the studio's snake_case shape, and its checksum requires the hashed
  payload string, which the studio does not emit.

So: the receiving engine was real and well tested, and at the time of the first pass the wire
between the two projects did not exist. **It exists now**: `studioManifestAdapter.ts` translates the
studio's export, verifies the checksum against the studio's signed payload, and feeds the same
engine. See §9 and [interop.md](interop.md). The 121 unknown-pattern and 8 unknown-chapter
identities are still refused — that is identity resolution, not wire format.

---

## 4. Credentials and failure handling

New suite: `tests/test_r2_failures.py` (6 tests, all passing), at the real `boto3` seam.

| Case | Behaviour verified |
| --- | --- |
| No credentials | `RuntimeError: R2 credentials are missing…`; no secret or key id in the message; no `r2.*` rows written |
| Denied bucket | Provider error surfaces unchanged; secret never in the message, never in `diagnostics_hint()` (access key id redacted, secret shown only as `set`/`missing`) |
| Manifest export | Access key id and secret appear in **neither** the manifest JSON nor `storage` |
| Listing dies mid-pagination | The `SyncWorker` lists everything **before** writing; a failure on page 2 leaves inventory, transfer log and the approved chapter exactly as they were |
| Empty listing / wrong prefix | Recorded as a 0-object sync; existing inventory and approvals untouched (no delete path exists in reconcile) |
| Truncated re-sync | Verified object keys survive; assignments keep pointing at their key |

Also verified by reading the code: secrets live in the `0600` file store, `r2_object` and
`chapter_assignment` have no delete-on-sync path, and `projects.py` only deletes a project's rows
when the *project* is deleted.

---

## 5. GUI walk at 1366×768 on the real catalogue

Offscreen (`QT_QPA_PLATFORM=offscreen`), real database copy, screenshots in
`docs/screenshots/readiness/`.

- All 8 pages render at 1366×768 with **zero horizontal overflow** (R2 was 56 px before the fix).
- Coverage: 673 rows loaded in 1.1 s; summary reads `37 patterns · 1,109 local clips · 844 R2
  objects`; pattern filter has 38 entries (25 real + select-all + filename-derived variants).
- `Library → Coverage → chapter → candidate → Use this video → Playback verified → Approve →
  Export manifest` completed through the real widgets: export wrote 1 assignment + 22 skipped
  records with a valid checksum; `19/19` Coverage buttons were reachable within a 1366 px viewport.
- Candidate detail shows the exact R2 key, the source (R2/local), the reason the match was proposed
  and the version.
- Note for automation: `mark_verified`/`approve` raise **modal** `QMessageBox` warnings when there is
  nothing to act on; headless scripts must patch them (the audit did).

---

## 6. Remaining defects, prioritised

1. **Resolved — website adapter.** Implemented and covered by unit, engine and cross-application
   contract tests (§9). A raw studio export is now imported; an unverifiable one is refused.
2. **Blocker — live R2.** No credentials are configured (`app_setting` has no `r2.*` rows), so the
   bucket has never been listed from this machine and `r2_object` is empty. Everything about the sync
   is verified against a stub only.
3. **Expected, not a defect — 304 rows with no located copy** (134 chapter identities). The library
   is being assembled folder by folder; these are temporarily unavailable and recoverable by
   re-import (class A: 220 rows already have a copy) or discovery ([recovery-plan.md](recovery-plan.md)).
   No row is deleted or rewritten.
4. **Needs a human decision — pattern identity** for `avo`, `mar`, `perf`, `proc`, `self`,
   `sarcastic-one` (141 clips / 121 identities). The resolver offers proposals with evidence and
   refuses ambiguity; confirming an alias is a command, not an inference ([identity.md](identity.md)).
5. **Needs a human decision — chapter numbering** on 8 identities (desktop ch.7/11/12 vs manuscript
   6/10/11). Reported per guide; never shifted automatically.
6. **Medium — no content-hash verification before upload/overwrite.** The client uses a pre-flight
   HEAD on size; ETag is stored but never assumed to be an MD5. Fine for now, but a replaced object
   with the same size would not be noticed.
7. **Low — 220 duplicate catalogue rows** (same content, two folders). Harmless for review (candidates
   collapse), but the library list still shows both, and “rights status” is `unknown` for all 1,109.
8. **Low — pre-existing collection-name artefacts** (`aangry-one`, `aguilt tripper`, `over explkainer`,
   plus unprefixed twins). Cosmetic; not touched.

---

## 7. First live R2 synchronisation — exact checklist

1. Launch `./run.sh` once. Migration 10 runs (adds `chapter_assignment`, `chapter_candidate_state`,
   `chapter_event`, project-scopes `r2_object`). A pre-migration backup already exists in
   `~/.local/share/video-studio/backups/`.
2. Settings → **Cloudflare R2**: account ID, access key ID, secret access key, bucket
   `bodysignal-media`, prefix `video/handbooks/`, optional public base. **Test connection** must pass
   before anything else.
3. R2 → **Sync remote**. The expected shape is now stated in measurable terms (§10): a model of
   844 object keys, of which **19** link cleanly today, **494** are ambiguous (several local takes
   share one identity) and **331** have no local clip. The old “825 remote-only” figure was
   `844 − 19` and therefore overlapped the 494; it was never a separate population. Ambiguity is
   reported, never guessed.
4. Coverage → filter to one pattern, work chapter by chapter: watch the candidate, **Playback
   verified**, **Use this video**, **Approve**. Reject any take that should never be used.
5. Before exporting, resolve the six unresolvable patterns (§3) and the eight chapter-number
   disagreements, or those records will be rejected by the website.
6. Coverage → **Export manifest…**, then hand the JSON to the website project. Expect `skipped`
   entries with `no-r2-key` for any chapter approved before its upload.
7. Only after the website accepts a real file end to end (and a real listing has been seen) should
   this milestone be called production-ready.

---

## 8. Evidence inventory

- First pass: **`575 passed, 3 skipped, 0 failed`** in 8m21s (578 collected). The new cases were
  `tests/test_r2_failures.py` (6) and four added coverage/reconciliation tests.
- Second pass (this document's §9–§11), on the final tree: **`600 passed, 3 skipped, 0 failed`**
  in 16m02s (603 collected), exit status captured. The 25 new cases are
  `tests/test_identity.py` (13), `tests/test_inventory.py` (8), `tests/test_manifest_interop.py`
  (3, skipped if the website checkout is absent) and one unresolved-view UI test.
- Skips are opt-in only: one sample-transition render, two live YouTube integration tests.
- Second-pass commands, all runnable from a clean copy of the catalogue in `/tmp`:
  `inventory`, `identity registry/report`, `recovery-plan`, `sync-forecast` (desktop) and
  `tests/studio-manifest-adapter.ts`, `tests/video-manifest-import.ts`, `tsc --noEmit` (website).
- The real catalogue, its WAL, and the website's `content-import/media/` were not modified; the
  interop test points the website importer at throwaway `--overrides`/`--history` files.
- Audit artefacts (scratch, not part of the app): `/tmp/vs-audit/` (database copy, probe scripts,
  interop harness, real manifest export).
- Screenshots: `docs/screenshots/readiness/01-library.png` … `10-coverage-approved.png`.
- Contract docs updated: `docs/coverage.md`, `docs/manifest.md`, plus
  `docs/samples/manifest-example.json`.

---

## 9. Manifest interop — implemented and verified (supersedes §3)

The website now holds `src/lib/media/studioManifestAdapter.ts`, and `parseStudioManifest` delegates
to it. It verifies the studio's `checksum` against the exact `checksum_payload` string the studio
signed, proves that string describes the manifest, then translates the fields (pattern id, handbook
type, chapter, key verbatim, version, approval) into the website's normalized shape. Unknown
patterns, handbooks and chapters are still refused — by the engine, on purpose.

Studio export changes: `manifest.py` now writes `checksum_payload` (the canonical string that was
hashed) and excludes it from the digest. That is the only way a JavaScript receiver can verify a
Python-signed payload without re-serialising floats differently.

Evidence (all run on 2026-12-06):

| Check | Command | Result |
| --- | --- | --- |
| Adapter unit suite | `npx tsx tests/studio-manifest-adapter.ts` | all checks passed (mapping, spaces in keys, 4 checksum failures, tampering, real-registry planning, unknown pattern/chapter, idempotent replay) |
| Website engine suite | `npx tsx tests/video-manifest-import.ts` | passes against 133 real handbooks, unchanged |
| Cross-application contract | `.venv/bin/python -m pytest tests/test_manifest_interop.py` | 3 passed: real export → real importer, 2 new / 0 changed on replay, byte-identical overrides, manual-pin conflict, unknown chapter + unknown pattern blocked |
| Website typecheck | `npx tsc --noEmit` | clean |

What is still refused, correctly: the six unknown-pattern codes (121 identities), the eight
unknown-chapter identities, and nothing else. Do not describe those as interop failures.

## 10. First-sync arithmetic, with populations and denominators

`python -m videostudio.cli sync-forecast --project bodysignal --expect-rows 1109`
(`videostudio/sync_forecast.py`; read-only, no sync).

**Population.** One model object per distinct canonical key implied by the catalogue's filenames:
**844**. It is a model, not a listing — there are no credentials, so nothing here observes the
bucket. Parseable local clips: **1,109 rows / 585 playable**. Chapter identities: **236** when only
stored classification counts, **454** when the filename is also read.

| Category | Rule | Strict model (today's reconcile) | Filename-aware model |
| --- | --- | ---: | ---: |
| exact key match | clip already records this key | 0 | 0 |
| clean | exactly one local clip has the identity | **19** | 125 |
| ambiguous | two or more local clips share it | **494** | 719 |
| unlinked | no local clip has it | **331** | 0 |
| total | | **844** | 844 |

The three categories are **disjoint and add up**: `19 + 494 + 331 = 844`. The earlier “~825
remote-only keys” figure was `844 − 19 = 825`: it counted every object that was not positively
matched, *including the 494 ambiguous ones*, so it overlapped them and was never a separate
population. The filename-aware column shows what the 365 unclassified clips would add once the
alias/chapter questions in §6 are settled.

**Acceptance criteria replace “expect roughly N”.** `sync_forecast.acceptance()` returns measurable
checks; the CLI exits non-zero if one fails. On the real catalogue today:

| Check | Result |
| --- | --- |
| `catalog-preserved` — 1,109 rows, path-unique, baseline respected | PASS |
| `playable-visible` — every playable clip in the matrix or the unresolved view | PASS (551 + 34 = 585) |
| `keyless-reported` — every keyless chapter approval exported as `skipped: no-r2-key` | PASS |
| `manifest-valid` — export validates, one assignment per chapter | PASS |
| `no-unattributed-approval` — every assignment has a human choose/approve event | PASS |
| `unresolved-visible` — no clip is silently discarded | PASS |

R2 failure safety, manual-assignment survival and re-sync stability are pinned by
`tests/test_r2_failures.py` and `tests/test_r2.py` rather than by a runtime count.

## 11. Software failures vs expected incomplete ingestion

The library is being assembled. That is not a defect, and the software must not treat it as one.

| Observation | Classification | Action |
| --- | --- | --- |
| 524 rows whose path is absent | **expected** — folders not supplied yet | none; import later; rows and decisions preserved |
| 304 rows with no located copy | **expected** — not uploaded / not imported | [recovery-plan.md](recovery-plan.md); never auto-linked |
| 220 rows duplicating a present file | **expected** — same footage imported twice | deduplicated in the matrix by content hash; both references kept |
| 141 clips with folder-abbreviation patterns | **needs a human decision** | review report + `identity confirm`; no guess |
| 13 clips with chapters the manuscript lacks | **needs a human decision** | per-guide list; no automatic renumbering |
| 34 clips with `bs`/`rs` codes | **needs a human decision** | listed in the unresolved view (adds 34 playable clips to the 551 the matrix places) |
| `r2_object` empty | **not yet uploaded** | separate production gate; blocks the sync, not review |
| Website refuses those identities | **by design** | the importer must not invent a chapter |
| Duplicates/lost-video conflation in the first report | **software defect (reporting)** | fixed: `inventory` separates rows, files and contents |
| 34 playable clips had no view at all | **software defect (visibility)** | fixed: Coverage → *Unresolved clips…* |
| Checksum could not be verified outside Python | **software defect (contract)** | fixed: `checksum_payload`; adapter verifies it |

Still open: (1) no authenticated R2 listing has ever been performed; (2) content-hash verification of
a remote object is planned but unrun; (3) the alias/chapter decisions above. None of these is a
reason to call the pipeline production-ready.
