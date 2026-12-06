# Chapter coverage and editorial approval

The Coverage page answers one question: **which videos exist for each handbook chapter, which one
is selected, and which are approved?** It sits between the library/R2 inventory and the manifest
export, and it is the only place where a chapter assignment becomes real.

Open it from the sidebar (**Coverage**, between R2 and Settings) or use the CLI.

## The matrix

Left: one row per **pattern × handbook × chapter**.

| Column | Meaning |
| --- | --- |
| Pattern | The project's pattern/event, e.g. *Negative Nelly* |
| Handbook | Satirical / Brutal or Recovery |
| Ch | Chapter number parsed from the stored chapter title |
| Candidates | Live (non-rejected) candidates for that chapter |
| Status | `No candidate`, `Candidate found`, `Multiple candidates`, `Selected — not approved`, `Approved` |
| Selected | Version or filename of the chosen object |

Chapter titles are free text (`Ch.4: The Fuse`, `Ch.8 [numbering conflict …]`), so the number is
read from an explicit `Ch.` anchor and falls back to the first integer. Titles never become
identifiers.

Right: every candidate for the selected chapter, with its source (R2 or local), version, duration,
size, and match confidence. Selecting one shows the exact object key, why it was proposed, and
whether it was rejected.

## Candidate provenance

A candidate can be:

* a **remote object** listed from the bucket (recorded in `r2_object`), whether or not a local clip
  exists — remote-only objects are valid, publishable candidates;
* a **local clip** from the project catalogue that is not uploaded yet. It can be selected and
  approved offline; the manifest then lists the chapter as `skipped: no-r2-key` until the object
  exists. Nothing invents a key;
* a clip whose classification columns (`pattern` / `guide` / `chapter`) are empty but whose
  **filename** encodes all three (`…-angry-one-b04-v01.mp4`). Such candidates are labelled
  `method=filename`, confidence `0.6`, and never selected or approved automatically;
* **both**, when reconciliation matched a key to a local clip.

The same file imported twice from two batch folders appears **once**: candidates are collapsed by
content hash, so a duplicate copy is not presented as a competing version.

Reasons are explicit: *"This object key is already recorded on a local clip"*, *"The filename
encodes this pattern, handbook and chapter, but the clip has no classification metadata yet"*, or
*"Remote only: … no local clip matches"*.

## Unresolved clips

The matrix only shows clips whose pattern, handbook and chapter all resolve against the website's
registry. Everything else is one button away, never dropped: **Unresolved clips…** opens a read-only
list of file, raw pattern, handbook, chapter, identity status, proposed pattern(s) and the reason.
The button carries the count.

Statuses in that view: `Unknown pattern` (folder abbreviation — proposals only), `No brutal/recovery
code in the filename` (the `bs01`/`rs01` early clips), `Chapter not in the manuscript` (the catalogue
number does not exist in the served edition), `Several handbooks claim this pattern`, and `Cannot be
placed` (nothing readable). See [identity.md](identity.md) for how an alias is confirmed and why the
resolver never guesses.

## Decisions

| Action | Effect |
| --- | --- |
| **Use this video** | Stores the exact key as `selected`. Grants no approval. |
| **Approve** | Editorial approval of the selected key. This is what the manifest exports. |
| **Playback verified** | Records that a human actually watched it. Independent of approval. |
| **Reject candidate** | Hides the candidate for this project, by object key or — for a local-only clip — by asset. If it was selected/approved, the chapter is cleared. Survives later R2 syncs, including the moment the clip's key is linked. |
| **Restore** | Removes the rejection. |
| **No video for this chapter** | Deletes the selection. Object and files are untouched. |

Changing the selected key resets the approval and the playback flag, because the earlier approval
was about a different file. Every action appends to `chapter_event`, shown under *Decision history*.

## Chapter totals

Observed chapters are only a lower bound: a chapter with no clip leaves no trace in the catalogue.
Use **Chapter totals…** to declare the real chapter count per handbook. With the default (`0`), the
matrix shows, for each pattern and handbook, up to the highest chapter that pattern actually has —
never the project-wide maximum, which would invent hundreds of empty chapters and report every one
of them as missing a video. Declared totals are stored per project in `project_setting`
(`coverage.chapters.<handbook>`) and apply to every pattern.

## Honest counters

The dashboard distinguishes:

* local clips vs R2 objects vs matched remote objects;
* remote-only objects (recognised, not missing);
* competing chapters (more than one live candidate);
* approved assignments and how many are ready to export;
* `approved_without_key`: chapters approved from a clip that has no R2 object yet;
* chapters without any candidate;
* failed/inaccessible media.

`approved assignments` counts chapter decisions only. A clip with `review_status = approved` is not a
chapter assignment, and a chapter with a single automatic candidate is not approved.

## Project isolation

`r2_object` is keyed by `(project_id, key)` since schema 10, and `chapter_assignment` /
`chapter_candidate_state` / `chapter_event` are project rows. Two projects may hold the same key in
different buckets; neither sees the other's inventory, rejections or approvals. Deleting a project
removes its rows only; media files and other projects' rows are untouched.

## Export

The **Export manifest…** button writes the full `bodysignal.video-manifest` v1 for approved
assignments and remembers it as the delta baseline. A chapter approved from a local-only clip is
listed in the manifest's `skipped` array with reason `no-r2-key` — it is a real decision, so it is
reported rather than dropped, but it is never exported as if the object existed. The R2 page's *Export changes…* and
*Validate…* buttons remain available. See [manifest.md](manifest.md) for the file contract.

## CLI

```bash
python -m videostudio.cli coverage summary --json
python -m videostudio.cli coverage chapters --pattern "Negative Nelly" --handbook brutal
python -m videostudio.cli coverage chapters --needs-attention
python -m videostudio.cli coverage assign --pattern "Negative Nelly" --handbook brutal --chapter 1 \
    --key video/handbooks/negative-nelly/negative-nelly-b01-v01.mp4
python -m videostudio.cli coverage approve --pattern "Negative Nelly" --handbook brutal --chapter 1
python -m videostudio.cli coverage verify  --pattern "Negative Nelly" --handbook brutal --chapter 1
python -m videostudio.cli coverage unassign --pattern "Negative Nelly" --handbook brutal --chapter 1
python -m videostudio.cli coverage history
```

## Schema (10)

```sql
chapter_assignment(project_id, pattern_slug, handbook, chapter, r2_key, asset_id, version,
                   status, playback_verified, notes, updated_at, approved_at,
                   PRIMARY KEY (project_id, pattern_slug, handbook, chapter))
chapter_candidate_state(project_id, r2_key, disposition, reason, updated_at,
                        PRIMARY KEY (project_id, r2_key))
chapter_event(id, project_id, pattern_slug, handbook, chapter, r2_key, action, detail, created_at)
```

`r2_object` gained `project_id` in its primary key. Migration 10 attributes existing rows to the sole
project when there is exactly one, otherwise by matching the stored bucket to a project R2
destination; anything left ambiguous keeps an empty project id rather than being guessed.
