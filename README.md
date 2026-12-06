# Video Studio

Local-first catalogue, review and assembly tool for generated short-video batches (built for
BodySignal / Agnes output, usable for any project).

Sources are **read-only**. The app never renames, moves or deletes anything inside a folder you
add; it writes a SQLite catalogue and brand-new MP4 renders in its own directories.

```
 batch folders / MP4s / Agnes exports
        │  (read-only scan)
        ▼
 SQLite catalogue ──► clip grid + vertical viewer ──► EDL timeline ──► FFmpeg render ──► MP4
        │                                                                  │
        │                                                    ffprobe validation
        ▼                                                                  ▼
 review + metadata ──────────────────────────────────────────────► publish queue ──► YouTube
                                                                     (resumable, private by default)
```

## Install (Ubuntu)

```bash
./run.sh              # creates .venv, installs the package with the UI + publish extras, launches the app
```

Manual equivalent:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[ui,publish]'   # PySide6 for the UI, Google client + keyring for YouTube
.venv/bin/video-studio-ui                  # or: .venv/bin/video-studio ui
```

Requirements: Python ≥ 3.11, `ffmpeg` + `ffprobe` on `PATH` (or `VIDEO_STUDIO_FFMPEG_BIN` /
`VIDEO_STUDIO_FFPROBE_BIN`). The catalogue, importer, editor and renderer have **no** third-party
runtime dependencies; `[ui]` adds Qt and `[publish]` adds the official Google client and keyring.
Without `[publish]` the app still publishes through a dependency-free REST/resumable-upload
implementation, and keeps credentials in a `0600` file instead of the system keyring.

Data lives in `~/.local/share/video-studio/` (catalogue, renders) and
`~/.cache/video-studio/thumbnails/`. Override with `VIDEO_STUDIO_DATA_DIR` / `VIDEO_STUDIO_DB`.

### Running the tests without stealing your desktop

```bash
.venv/bin/python -m pytest                     # widget tests on Qt's offscreen platform
xvfb-run -a .venv/bin/python -m pytest        # same suite against a throwaway X server
```

`tests/display_isolation.py` pins the Qt platform before any test imports Qt, and the guard
**drops the live `DISPLAY`** instead of falling back to it: without a provably virtual X server
(Xvfb/Xephyr in the process table) every run is forced to `offscreen`. There is deliberately no
environment variable that can point the suite at `:0`.

The same `conftest.py` redirects `VIDEO_STUDIO_DATA_DIR`, `VIDEO_STUDIO_CONFIG_DIR` and
`VIDEO_STUDIO_CACHE_DIR` to a session temp directory, so the catalogue, import history,
publishing settings and credential store of your real install are never opened, migrated or
written by a test run.

Playback tests use clips that contain a 440 Hz tone, so the suite is also **silent**:
`tests/audio_isolation.py` gives every test process (and its children) a throwaway
`asound.conf` whose default PCM is ALSA's `null` device, a dead `PULSE_SERVER` socket, a private
`PIPEWIRE_REMOTE`/`XDG_RUNTIME_DIR`, and `SDL_AUDIODRIVER=dummy`. Qt Multimedia and FFmpeg decode
normally and discard the samples; the application itself keeps its normal audio output, volume and
mute controls. `video-studio-ui --screenshot` likewise defaults to `offscreen` and mutes its
players, so generating documentation images neither opens a window nor plays sound.

## First run

1. **Imports → Add folder…** and pick a folder of batches (or a plain folder of MP4s).
   Import starts immediately; it can be re-run at any time and only processes changed files.
2. **Library** — filter by status / guide / batch / pattern, arrow through the grid.
   `A` approve, `R` reject, `N` needs review, `F` favourite, `Ctrl+E` add to the assembly.
   The right panel edits title, teaser, description, pattern and private notes.
3. **Viewer** — one clip fills the viewport. `↑/↓` or the wheel walks the queue, `←/→` moves
   inside the same pattern, `Space` play/pause, `M` mute (muted by default), `E` edit.
   “Show more” expands the full description without leaving the clip.
4. **Editor** — drag to reorder, trim in/out, pick a transition per cut (or **Transition
   library…**), choose a preset, optional outro (append / logo card / last-seconds overlay) and
   logo, then **Render MP4**. Renders are validated with ffprobe (streams, duration, decodable
   first/last frame) before they are renamed into place; failures leave no half-file behind.
5. **Publish** — tick approved clips, choose the channel and the exact file (original clip or a
   finished render), edit title/description/tags/visibility/category/kids/disclosure/schedule, then
   queue or upload. Private by default; public needs a confirmation dialog. Progress shows
   percentage, bytes, speed, ETA and status. The queue supports bulk selection with individual
   per-video metadata (Edit selected…), pause/resume, cancel, retry and remove.
6. **Settings** — locations, toolchain health, **Connected accounts** (YouTube OAuth client,
   channel list, reconnect / test / disconnect, diagnostics), publishing defaults (chunk size,
   quota guard), brand kit (outro, logo, CTA, disclosure), catalogue backup and CSV/JSON export.

## Screens

[Library](docs/screenshots/library.png) · [Viewer](docs/screenshots/viewer.png) ·
[Editor](docs/screenshots/editor.png) · [Imports](docs/screenshots/imports.png) ·
[Publish](docs/screenshots/publish.png) · [Settings](docs/screenshots/settings.png) — every page is
also saved at 1600×900 and 1920×1080, and the taller shots show more of the editor's timeline.

They are generated from the real catalogue, headless:

```bash
for size in 1366x768 1600x900 1920x1080; do
  for page in library viewer imports publish settings; do
    .venv/bin/video-studio-ui --screenshot "docs/screenshots/$page-$size.png" \
      --screenshot-page "$page" --screenshot-size "$size"
  done
  # The editor stages four clips and three cuts (whip, cube turn, dissolve) from the catalogue,
  # so its timeline shows transitions instead of an empty list.
  .venv/bin/video-studio-ui --screenshot "docs/screenshots/editor-$size.png" \
    --screenshot-page editor --screenshot-size "$size" --screenshot-demo
done
```

`--screenshot` pins Qt to the offscreen platform even when the session exports
`QT_QPA_PLATFORM=xcb`, mutes both players and writes nothing to the catalogue: it fills the file
with the requested window size, not the size a window manager happens to allow.

## CLI

Everything the UI does is reachable from the shell (same engine, same database):

```bash
video-studio init --project BodySignal
video-studio add-root ~/Downloads/BodySignal_Agnes_101_Batch --project BodySignal
video-studio import --project BodySignal --workers 3
video-studio ls --status approved --search "drawbridge" --sort duration
video-studio show 4f2a1c9e
video-studio review 4f2a1c9e --status approved --title "Ch.1 Audit the Room" --tag recovery
video-studio conflicts --verbose
video-studio parse ~/Downloads/BodySignal_Agnes_101_Batch   # what the parsers see
video-studio assemble <asset-id> <asset-id> --outro outro.mp4 --outro-mode append --preset vertical_1080
video-studio render <asset-id> <asset-id> --outro outro.mp4 --out /tmp/renders
video-studio export-metadata --out clips.csv
video-studio metadata --recoverable            # audit prompt links / behaviour fields (dry run)
video-studio metadata --apply --register-roots # link what is provable, rescan folders holding exports

# YouTube
video-studio publish connect --client-json ~/Documents/video-studio-oauth-client.json
video-studio publish accounts
video-studio publish add <asset-id> --title "Ch.1 Audit the Room" --tags shorts bodysignal
video-studio publish add <asset-id> --kind render --render <render-id>
video-studio publish run
video-studio publish history --asset <asset-id>
video-studio publish status
```

Useful flags: `--db PATH`, `--no-hash` (skip SHA-256), `--fingerprint` (perceptual hashes),
`--limit N`, `--quiet`.

## Publishing to YouTube

Step-by-step Google Cloud + in-app setup: **[docs/youtube-setup.md](docs/youtube-setup.md)**.
Screens: [publish](docs/screenshots/publish.png), [settings / connected accounts](docs/screenshots/settings.png).

YouTube is the first (and currently only) provider. The seam is real rather than decorative:
`publish/base.py` defines `PublishingProvider` (authorize, accounts, upload, remote status) and a
registry; `publish/store.py`, `publish/queue.py`, the database schema and the UI are all
provider-agnostic, so a TikTok/Instagram/Facebook provider can be added without touching them.
No fake provider for those services exists.

- **OAuth**: Google's installed-app flow — loopback redirect on `127.0.0.1`, PKCE `S256`, random
  `state`, `access_type=offline`. Scopes are exactly `youtube.upload` + `youtube.readonly`. The
  OAuth client JSON is chosen with a file picker; nothing is hard-coded in Python.
- **Credentials**: system keyring (or `secret-tool`), falling back to a `0600` file. The database
  stores only a `token_key`. Tokens never appear in diagnostics, exports or logs; disconnect
  revokes them with Google.
- **Uploads**: `videos.insert` in resumable mode with a configurable chunk size (1–32 MiB), using
  the official client when installed and the documented `Content-Range` protocol otherwise. The
  session URI and byte offset are persisted, so an interrupted upload resumes in the same session;
  an expired session is restarted, never duplicated. Progress shows percent, bytes, speed and ETA.
- **Errors**: classified as transient / auth / quota / validation / permanent. Only transient
  failures retry, with bounded exponential backoff and jitter. An uncertain response is reconciled
  against the session first and otherwise parked as `unverified` for a human to check — never
  silently re-uploaded. Quota errors are never retried, and a local guard stops a bulk selection
  from exceeding the configured daily budget (1,600 units per upload).
- **Thumbnails**: an optional JPEG/PNG cover is validated locally (type, size ≤ 2 MB) and sent with
  `thumbnails.set` right after the video id exists — through the official client or the
  `uploadType=media` endpoint. A rejected thumbnail (channels must be phone-verified) is recorded
  as a warning and **never** turns the already-published video into a failure; the queue row and
  events show exactly what happened.
- **History**: every job stores clip, render, channel, remote video id, submitted title/
  description/tags/visibility, timings, processing status, URL and the full error history. The
  clip's Library panel shows it with **Open on YouTube** and **Copy YouTube URL** and warns before
  uploading the same clip twice.
- **Files**: uploading reads the exact file the UI names (original, edited, branded or combined
  render), probes it with ffprobe first, and never modifies it.

## Sending to the other platforms (Zernio)

Step-by-step: **[docs/zernio.md](docs/zernio.md)**. Screen: [Zernio dialog](docs/screenshots/zernio.png).

TikTok, Instagram, Facebook, X and the rest go through [Zernio](https://zernio.com), a hosted API
that owns those account connections and the per-platform upload. Publish → **Other platforms…**
opens the dialog; the same work is scriptable:

```bash
video-studio zernio key --stdin                     # store the API key in the OS keyring
video-studio zernio accounts                        # accounts connected inside Zernio
video-studio zernio post --asset <id> --caption "Boundary work" --account <acc-id>
video-studio zernio history
```

- **Draft by default**: the file is uploaded and the post is created as a Zernio draft. Scheduling
  and publishing now are explicit choices, and publishing now asks again (`--confirm-publish` on
  the CLI).
- **Real upload progress**: presigned URL, then a streamed `PUT` in 1 MiB chunks on a worker
  thread, then `POST /v1/posts` with an `Idempotency-Key` so a retry cannot double-post. Connection
  failures, `429` (honouring `Retry-After`) and `5xx` retry with backoff; `401` never does.
- **Duplicate guard**: the same file to the same account is flagged from local history before
  anything leaves the machine, and Zernio's own content-hash `409` is reported clearly.
- **History in SQLite**: `zernio_post` records the file, media URL, accounts, platforms, Zernio
  post id, status, schedule and error. The API key lives in the keyring, never in the database.
- **Not faked**: `available_providers()` still reports only `youtube`. Zernio is a different model
  (hosted accounts, presigned media), so it has its own client, table and dialog instead of a
  pretend provider.

## Transitions

`videostudio/transitions.py` is the only place a transition is defined. One registry entry plus one
filter-graph builder feeds three consumers, so the browser preview, the timeline render and the
review samples cannot drift apart:

| Consumer | Call |
| --- | --- |
| Renderer (`render.py`) | `apply_boundary()` while assembling the timeline |
| Transition browser | `render_preview()` → the same `apply_boundary()` |
| Review samples / tests | `render_preview()` |

Two engines:

- **`xfade`** — FFmpeg's native `xfade` + `acrossfade` pair. Exact, cheap and smooth; used for every
  wipe, slide, push, reveal, iris, dissolve and zoom that `xfade` already expresses. All 58 `xfade`
  transitions of the local FFmpeg build are reachable.
- **`compose`** — a hand-built graph for effects `xfade` cannot express: whip pan with a blur ramp,
  directional/defocus blur, RGB split, glitch, flash, shake, zoom burst, spin, VHS, kaleidoscope,
  and the projected 3D cards. The window is cut from the outgoing tail and the incoming head, so
  durations stay exact.

Catalogue (58 entries before variants): **Standard** 23 (cross-fade, fade to black/white, dissolves,
wipes, slides, pushes, reveals, circle/rectangle reveals, pixel dissolve, radial, diagonal wipes,
zoom, desaturate, squeeze, slice…), **Motion** 7, **Stylised** 5, **3D & depth** 5, plus the
remaining native `xfade` effects under *FFmpeg xfade (all)*. Directional entries carry left / right /
up / down.

**What “3D” means here, precisely.** True perspective is done with FFmpeg's `perspective` filter
(quad-to-quad homography), `rotate` and `scale` on the CPU: card flip, page flip, cube turn, 3D
doors and depth zoom are real projected transforms with per-frame shading, not a cross-fade with a
label. They are not ray-traced geometry — a cube has one dark side rather than a modelled box, and
`perspective` interpolates the frame's corners, so extreme angles stretch pixels the way a paper
card would. Nothing needs a GPU, a shader or an extra dependency; it renders on this machine's
integrated graphics with the same FFmpeg already required. A true 3D renderer (geometry, textures,
depth) would mean adding a second pipeline (EGL/OSMesa + OpenGL, or a Blender job), which is why it
is not here.

Overlap accounting is identical for both engines: a transition of length *d* consumes *d* seconds of
the outgoing clip **and** *d* seconds of the incoming clip, so the timeline shortens by exactly *d*.
Lengths are clamped to half of the shorter neighbour, and the plan rejects unknown effects,
directions on effects that have none, and negative lengths before FFmpeg runs. Audio is joined with
`acrossfade` over the same window, so it stays continuous and in sync.

In the editor:

- the selected cut's transition, direction and length sit under the timeline;
- **Transition library…** opens the browser: categories, search (name, effect or direction),
  favourites, animated preview of any entry, direction buttons, length, saved presets,
  **Randomize** from the current list, **Remove** (back to a hard cut) and **Apply to all cuts**;
- each cut that is not a hard cut draws a band on its timeline row with the effect name and length;
- every change (apply, replace, remove, apply-to-all) is one undo step.

Favourites and presets live in `~/.config/video-studio/transitions.json`. Review clips — structured
sample footage so a flip or a cube turn can actually be judged — are in
[docs/samples/transitions](docs/samples/transitions); regenerate them with
`VIDEO_STUDIO_SAMPLES=1 pytest tests/test_transitions.py -k review_samples`.

## What the importer understands

Read from real batch folders, not guessed:

| File | Shape |
| --- | --- |
| `completed_videos*.txt` | `Prompt N: [id] text` / `Task ID: …` / `URL: …` blocks |
| `batch_state.json` | prompt number → `{prompt, id, status, url, error}` (`completed`, `in_progress`, `failed`, `pending`) |
| `prompts.txt` | one prompt per line, `[ID: …]`-delimited blocks, or a mix of both |

Prompt metadata is extracted rather than stuffed into titles:

- `Pattern: Boundary Less One | Guide: Brutal | Chapter 1: … | Part 1.` (pipe style)
- `Handbook: BodySignal — The Hypervigilant One; Brutal: …; Chapter 1: …` (inline style)

Association priority per PRD F1.2: **task id → bracketed id (local batch, then catalog-wide) →
prompt code → prompt index → manual link**. Image/video files are only ever read; `.part` and
partial downloads are ignored.

### Conflicts (never silent)

`duplicate_bytes` (SHA-256), `near_duplicate` (optional dHash), `duplicate_task_id`,
`duplicate_prompt_media`, `unmatched_media`, `ambiguous_match`, `missing_media`,
`duration_mismatch`, `invalid_media`, `source_changed`. Each finding names its subject and can be
dismissed; auto-findings are recomputed on every import so they never pile up.

### Metadata audit and recovery

`video-studio metadata` reports what the catalogue is missing and then fixes only what is provable
(`videostudio/recovery.py`):

- **Unmatched media** — an asset with no prompt link, grouped by directory, plus any file that is no
  longer on disk (kept in place: it may be on a disconnected drive, and deleting the row would drop
  its edits).
- **Missing behavioural metadata** — assets whose prompt is linked but whose `pattern`, `guide` or
  `chapter` is empty. The stored prompt text is re-parsed; if the parser has learned a new header
  shape since the import, the gap is filled from the text that was already there. No prompt text is
  ever rewritten.
- **Recovery rules, in order of certainty** — exact bracketed id from the filename against
  `prompt_record.bracketed_id`; otherwise a `prompt-NNN__…` number that is unique inside the same
  batch; otherwise nothing. Ambiguity is reported, never guessed.
- **Unregistered export folders** — a directory that still holds `prompts.txt` / `batch_state.json` /
  `completed_videos.txt` but was never added as a source root. `--register-roots` adds it and runs the
  normal importer, which is additive.
- **Never touched** — titles, teasers, descriptions, notes, series, caption, review and rights status,
  favourites, publishable, and anything linked manually. `--apply` writes an `audit_event` and a JSON
  report (`~/.local/share/video-studio/metadata-audit.json`).

On this library it showed 524 clips with 304 in one unregistered folder that still had all three
export files; after `metadata --apply --register-roots` every clip was linked to its prompt (524/524)
and 220 clips gained their missing pattern/guide from prompt text already in the database.

## Verified behaviour

Test suite (`pytest`, 444 tests — 3 skipped without opt-in credentials): parsers against the real export files,
importer association and idempotency, read-only guarantees, conflict detection, FFmpeg renders
(concat, trims, transitions, outro modes, letterbox vs crop, silent clips, corrupt media), library
filters, CLI end-to-end, publishing (OAuth state handling, metadata validation, resumable protocol,
retry/backoff, status machine, quota guard, queue sequencing, credential storage) and headless UI
tests that drive the real widgets (selection, metadata save, assembly and a real render; publishing
flows with a fake provider, including custom thumbnails applied and rejected; the Zernio dialog
saving a draft, scheduling and reporting a failure; `--screenshot` runs in a subprocess with
`QT_QPA_PLATFORM=xcb` in the environment and must still write a PNG at exactly the requested size). Layout is asserted in pixels, not by looking
for a scrollbar: at 1366×768, 1600×900 and 1920×1080 every page must fill the `QStackedWidget`
content area, stay free of horizontal clipping, and bring each page-level control fully into view
by scrolling; the viewer and editor footers must be visible without scrolling at 1366×768. The
YouTube OAuth path has a regression test for the original
`sqlite3.ProgrammingError: SQLite objects created in a thread…` failure (the OAuth worker opens
its own connection through `DatabaseTask`). The YouTube and Zernio tests use a fake
transport — no network, no account, no uploads. Real-account integration tests are opt-in
(`VIDEO_STUDIO_YOUTUBE_IT=1`) and the upload test additionally requires
`VIDEO_STUDIO_YOUTUBE_IT_CONFIRM=upload-private` and always uploads privately.

On this machine's real dataset (`~/Downloads/BodySignal_Agnes_101_Batch`):

| Measurement | Result |
| --- | --- |
| First import | 1,045 clips, 21 batches, 3,755 prompt records, ~110 s (SHA-256 + ffprobe, 3 workers) |
| Re-import, nothing changed | 0 new, 1,045 unchanged, ~18 s |
| Clips under `downloaded_videos/` linked to their prompt | 757 / 757 |
| Clips outside any export folder | 288, flagged `unmatched_media` (never guessed) |
| Chapter / guide / pattern extracted | 723 / 537 / 400+ clips |
| Source folder writes | none (path set and media mtimes unchanged) |

Transitions, checked on real renders rather than on the graph text alone:

| Check | Result |
| --- | --- |
| Every catalogue entry renders | 58/58 clips, correct 160×284 output, 25 fps, audio present, no black final frame |
| Duration of a transition | 2+2 s clips with a 0.5 s effect render 3.5 s; four clips with three 0.4 s effects render 4.8 s |
| First / last frame | the transition window opens on clip A and closes on clip B (luma asserts both ends) |
| Blank frames | no black frame inside the window for fade/wipe/whip/glitch/card flip/cube turn |
| Audio | `silencedetect` finds no gap above 0.3 s across a whip and a cube turn; stream duration matches video |
| Orientation | 9:16 output from a 16:9 source and 16:9 output from a 9:16 source, both letterboxed, never squashed |
| Mixed frame rates | 24 fps + 60 fps sources normalise to the plan's 30 fps with the expected runtime |
| Browser | category filter, search, favourites and presets round-trip through `transitions.json`, randomize stays inside the category |
| Undo | apply-to-all-cuts is a single undo/redo step; removing a transition is undoable |
| Plan round-trip | transitions, directions and lengths survive JSON and the `edit_plan` table |

Publishing, verified offline against a protocol-accurate fake (no account, no network):

| Check | Result |
| --- | --- |
| OAuth | state mismatch aborts before the code exchange; Google error text surfaces; loopback page served and parsed |
| Resumable upload | 700 KB across 3 chunks: every byte delivered, monotonic progress, terminal video resource |
| Resume | a half-finished session continues from the server's offset without opening a second session |
| Session expiry | 404/410 restarts cleanly; a finished session returns the existing video instead of uploading twice |
| Retries | 503/500 back off and recover; quota, auth and validation never retry; retries stop at the bound |
| Cancellation | stops between chunks, keeps the session resumable |
| Queue | FIFO order, per-job status, quota guard blocks the second upload of a 1,600-unit budget |
| Thumbnails | `thumbnails.set` receives the exact JPEG/PNG bytes and mimetype; an oversized or wrong-type image is refused before any request; a 403 rejection leaves the video published with a warning |
| Source safety | uploaded file's size, mtime and bytes unchanged after an upload |
| UI | private default, public needs a dialog, duplicate upload warns, history + Open/Copy wired, thumbnail picker + *From clip* still extraction |

Zernio, verified the same way (fake transport plus a loopback HTTP server):

| Check | Result |
| --- | --- |
| Accounts | `GET /accounts` parses id/platform/handle; the bearer key is sent; entries without an id are dropped |
| Presign + upload | the file arrives byte-for-byte at a local HTTP endpoint with `video/mp4` and a real `Content-Length`; progress rises per 1 MiB chunk and ends at the file size |
| Cancellation | canceling stops between chunks and raises before any post exists |
| Post payload | exact `content`/`title`/`platforms`/`mediaItems`/`scheduledFor`/`isDraft` body, plus `Idempotency-Key` |
| Errors | `401` is never retried and names the revoked key; `429` honours `Retry-After`; `5xx`/connection errors retry to a bound; `409` is reported as a duplicate |
| History | `zernio_post` round-trips status, media URL, remote id and platforms; a failed attempt is kept and is not treated as a duplicate |
| Migration | an existing v3 catalogue gains `zernio_post` in place |
| UI | draft is the default, accounts are listed and selectable, key save/forget, schedule and failure paths, history table, and the Publish page opens the dialog with the selected clip |

## Deliberately not implemented yet

The PRD's later phases are **not** present, and there are no stub adapters pretending otherwise:

- Cloudflare R2 sync and public feed manifests (Phase 3).
- Native TikTok / Instagram / Facebook publishing. Those platforms are reachable through the
  Zernio integration above; only YouTube has a first-party provider, and there are no placeholders
  pretending otherwise.
- Analytics, hosted web feed, multi-user or cloud catalogue (Phases 4–5).

Extension points that already exist: `renders` and `edit_plan` tables store stable IDs and
verified outputs, `brand_kit` holds per-project ending/CTA/disclosure, `audit_event` records
actions, and `library.metadata_export()` produces portable JSON/CSV for a later manifest
builder. Outro/logo paths are the only media the renderer reads besides clip sources.

## Layout

```
videostudio/
  agnes.py     parsers + media filename hints + structured prompt metadata
  db.py        SQLite schema, migrations, transactions
  importer.py  read-only scan, association, probing, conflicts, resumable runs
  media.py     ffprobe, SHA-256, thumbnails, dHash, render validation
  library.py   filters, navigation, review mutations, exports
  recovery.py  metadata audit + provable relinking, unregistered export folders
  inventory.py row / file / content accounting for a growing library
  identity.py  canonical pattern, handbook and chapter identity against the website registry
  recovery_plan.py  class A (copy on disk) and class B (no copy) missing-media plan
  sync_forecast.py  first-sync model and measurable acceptance checks
  edl.py       edit plan model, presets, validation, overlap accounting
  transitions.py  transition catalogue + filter graphs, previews, favourites/presets
  render.py    FFmpeg assembly, boundary composer, outro modes, loudness, progress
  publish/     provider seam + YouTube: oauth, secrets, types, uploader, store, queue, settings
               zernio client + history (hosted multi-platform publishing)
  cli.py       argparse front-end
  ui/          PySide6 app: library, viewer, editor, transition browser, imports, publish,
               settings, Zernio dialog
tests/         unit, integration, real-data, publishing and offscreen UI tests
docs/          YouTube setup guide, Zernio guide, screenshots, and the media-integrity set:
               inventory.md, identity.md, recovery-plan.md, interop.md, manifest.md,
               readiness-audit.md
```

Operational reading order when the library grows: [inventory](docs/inventory.md) (what is here
versus catalogued) → [identity](docs/identity.md) (which chapter a clip belongs to) →
[recovery plan](docs/recovery-plan.md) (where unavailable media may come from) →
[interop](docs/interop.md) (how an approved chapter reaches the website) →
[readiness audit](docs/readiness-audit.md) (what is verified and what is still blocked).

## Source control

The source lives in a private GitHub repository. `main` holds known-working milestones and
`development` carries ongoing GUI work; `.github/workflows/tests.yml` runs the suite headless on
Linux for every push. The catalogue, imported media, renders, R2 keys and OAuth tokens stay on
this machine and are git-ignored — see [source control](docs/source-control.md) for the exact
exclusion list and the branch/commit loop, and `.env.example` for the safe sample configuration.
