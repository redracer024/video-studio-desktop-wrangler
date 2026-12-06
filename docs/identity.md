# Canonical identity resolution (`identity`)

The website's manuscripts are the authority for what a pattern, handbook and chapter **are**. The
studio's catalogue predates that authority: it holds display names (`The Self-Righteous One`),
folder abbreviations (`mar`, `perf`, `proc`, `avo`, `self`), and 365 clips with no classification
columns at all. [`videostudio/identity.py`](../videostudio/identity.py) maps that evidence onto the
registry and **refuses to map what it cannot prove**.

## 1. The registry snapshot

```bash
# in the website repository (authoritative resolution, editions included)
npx tsx scripts/export-handbook-registry.ts --out /tmp/registry.json

# in the studio
python -m videostudio.cli identity registry --from /tmp/registry.json
python -m videostudio.cli identity registry            # what is stored
```

The snapshot is kept in `app_setting` under `identity.registry`, so the desktop does not need the
website checkout at runtime. It carries `source`, `loaded_at`, one entry per guide id, and the
withheld editions.

`--from` also accepts the manuscript directory. A directory read honours
`content-import/pattern-handbooks/editorial-status.json`: the file the editorial ledger names is the
served edition. Version order is only the fallback. (Measured: the martyr brutal guide has a v1
with 16 chapters and a v2 with 18; both readers now return v2 and list v1 as superseded.)

## 2. Resolution rules

For one clip, evidence is read in this order: stored `pattern`/`guide`/`chapter` columns, then the
filename (`…-<pattern>-{b|r}NN-vNN.mp4`). Names are normalised exactly as the website does
(lower-case, spaces→hyphens, one leading `the-` removed).

| Status | Meaning | In the matrix? |
| --- | --- | --- |
| `resolved` | canonical pattern, one guide for that handbook, chapter exists | yes |
| `unknown-pattern` | the code is not a canonical pattern id | no — unresolved view |
| `unknown-handbook` | the filename's code is not `b`/`r` (e.g. `bs01`) | no — unresolved view |
| `unknown-chapter` | the manuscript does not have that chapter | no — unresolved view |
| `ambiguous-handbook` | several handbooks claim the pattern | no — unresolved view |
| `unidentified` | no pattern/chapter could be read at all | no — unresolved view |

A clip is never moved to a chapter the manuscript does not have, and a code is never mapped to a
pattern because the abbreviation "looks right".

## 3. Verified aliases

Proposals are inert. Confirming one is an explicit, audited act that requires a pattern the registry
knows and written evidence:

```bash
python -m videostudio.cli identity confirm --code mar --pattern martyr \
    --evidence "watched mar-b01…b08 against the martyr brutal guide, chapter order matches"
python -m videostudio.cli identity list
python -m videostudio.cli identity revoke --code mar
```

Only a confirmed alias changes a clip's status. Existing manual approvals are never read or
rewritten by this layer.

## 4. The report (real catalogue, 2026-12-06)

```bash
python -m videostudio.cli identity report --project bodysignal --out identity-review.json --unresolved
```

```
registry 148 handbooks / 74 patterns
1,109 clips: 921 resolved
  141 clips in 6 unknown-pattern identities (121 distinct pattern × handbook × chapter identities)
   13 clips in 8 unknown-chapter identities
   34 clips with no brutal/recovery code
    0 unidentified
```

### Unknown patterns — proposals only

| Code | Clips | Proposal | Status |
| --- | ---: | --- | --- |
| `sarcastic-one` | 40 | none — no manuscript publishes this pattern | unresolved |
| `mar` | 30 | `martyr` | candidate (0.5) |
| `perf` | 20 | `perfectionist`, `performer` | ambiguous |
| `proc` | 20 | none | unresolved |
| `avo` | 17 | `avoidant-anxious-pendulum`, `avoider` | ambiguous |
| `self` | 14 | `self-abandoner`, `self-righteous-one`, `self-saboteur`, `self-silencer` | ambiguous |

Each entry in the JSON report carries the original identity, every proposed canonical pattern with
its guides and chapter lists, the evidence sentence, and the confidence/ambiguity status.

### Unknown chapters — reported, never shifted

| Guide | Catalogue says | Manuscript has |
| --- | --- | --- |
| `brutal-angry-one-human-hand-grenade` | 7 | 1–6 |
| `brutal-defensive-drawbridge` | 7 | 1–6 |
| `brutal-im-not-angry-thermostat` | 7 | 1–6 |
| `brutal-pasagg-smiling-standoff` | 7 | 1–6 |
| `brutal-resentful-museum-of-every-wrong` | 7 | 1–6 |
| `recovery-avoider-door-you-can-choose` | 11 | 1–10 |
| `recovery-defensive-hear-the-point` | 11, 12 | 1–10 |

Resolving these is an editorial decision (re-cut the missing chapter, or correct the number), not a
normalisation rule. The studio will refuse to export them until one is made.

## 5. Where you see it

Coverage → **Unresolved clips…** lists every clip the matrix cannot place: file, raw pattern,
handbook, chapter, status, proposals and the reason. The button count is the unresolved total —
**188** on the real catalogue (77 need a review, 111 have no identity; 5 of the 77 are rows whose
file is currently absent). Nothing in that dialog approves, moves or deletes a clip.

## 6. The review workspace (Coverage → Identity review…)

The dialog extends Coverage rather than duplicating it. It lists one group per unresolved
identity — six raw pattern codes, eight chapter discrepancies, two ambiguous `bs`/`rs` handbook
codes on the real catalogue — and shows, for the selected group:

* original filename and local path, the parsed pattern/handbook/chapter, and the current status;
* the manuscript title, edition, version and every `## Chapter N: …` heading, including
  non-chapter material such as an epilogue;
* the evidence sentence and, for chapter disputes, an explicit **Needs manual review** badge —
  the only known edition has no such chapter and no superseded edition explains it;
* a playable preview with the full transport controls (local file first, then a present copy,
  then the R2 public URL if configured);
* the identity menus (canonical pattern, handbook, real chapter headings), the supported
  suggestion, and one place to record why.

Actions are append-only decisions (`identity_decision`, schema 11):

| Action | What it records | What it never does |
| --- | --- | --- |
| Confirm suggestion | the proposed canonical pattern for a filename code (also a verified alias) | select a chapter video |
| Confirm chosen identity | pattern + handbook + chapter, or a partial step (pattern first) | approve, mark playback verified |
| Reject suggestion | “the proposal is wrong”, clip stays unresolved | hide the evidence |
| Leave unresolved | “not ready”, stays in the queue | change anything about the clip |
| Not handbook footage | excludes the clip from chapter work permanently until superseded | delete the row, file or history |

A newer decision supersedes an older one; every row stays in the history, which the dialog shows.
`coverage.choose`/`approve` refuse a clip whose latest decision is *unrelated*, *leave* or
*reject*: an unresolved identity cannot become an approved chapter by accident. A confirmed
identity appears in the matrix only as an `identity-review` candidate; the reviewer still has to
select it, watch it, and press Approve.

### Before and after, measured

On the real catalogue (isolated copy, registry loaded): **188 unresolved clips before any
decision → 188 now**, 921/1,109 placed by evidence alone, 16 groups (6 pattern, 8 chapter,
2 handbook). Nothing was decided automatically. The screenshots in this repository come from a
separate isolated copy where one demonstration decision was made **only for the image**:
188 → 187 clips, 922 resolved, one chapter assignment still absent and unapproved.

```bash
# the queue, the decisions and the workspace from the terminal
video-studio identity review --project bodysignal
video-studio identity decide --subject-kind code --subject mar --action confirm \
    --pattern martyr --evidence "compared with the martyr manuscript"
video-studio identity decide --subject-kind asset --subject <asset-id> --action unrelated \
    --note "b-roll, not handbook footage"
```

### Screenshots (1320×730 inside a 1366×768 screen)

[Pattern code review](screenshots/review/review-pattern-code-1366x768.png) ·
[Chapter discrepancy](screenshots/review/review-chapter-discrepancy-1366x768.png) ·
[Playback review](screenshots/review/review-playback-controls-1366x768.png) ·
[Confirmation step](screenshots/review/review-confirmation-step-1366x768.png) ·
[After the decision](screenshots/review/review-identity-confirmed-1366x768.png)

Regenerate them from an isolated copy (never the live catalogue):

```bash
.venv/bin/python scripts/capture_identity_review.py \
  --handbooks "/path/to/content-import/pattern-handbooks" --out docs/screenshots/review
```

### Incremental ingestion

`asset_location` (schema 11) records additional paths that hold identical bytes. A later folder
containing the same SHA-256 restores a missing clip's availability — and its playback path —
without creating a second decision or touching the approved chapter assignment. Identical bytes
are linked; identical *names* with different bytes raise a `duplicate_filename` conflict instead
of being merged. A sync that returns nothing is not a deletion, and an upload that has not
happened yet is a keyless local clip, never an error.
