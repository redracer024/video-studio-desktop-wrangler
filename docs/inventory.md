# Inventory baseline (`inventory`)

```bash
python -m videostudio.cli inventory --project bodysignal --out inventory.json
python -m videostudio.cli inventory --project bodysignal --json
```

Read-only: the command opens the catalogue, stats every path, and writes a JSON report. It never
writes to `asset`, never touches a file, never talks to R2. Implementation:
[`videostudio/inventory.py`](../videostudio/inventory.py).

## What is counted, and what is deliberately not conflated

| Field | Meaning |
| --- | --- |
| `catalogue_rows` | every `asset` row in the project |
| `distinct_paths`, `duplicate_path_rows` | path uniqueness inside the catalogue (0 duplicates on the real library) |
| `present_rows` / `present_files` | rows whose path exists, with non-zero size |
| `present_bytes` | sum of those files' sizes |
| `distinct_content_catalogued` | distinct non-empty `sha256` across **all** rows |
| `distinct_content_present` | distinct `sha256` among rows whose file exists |
| `duplicate_content_groups` / `duplicate_content_rows` | sha256 values held by more than one row |
| `missing_rows` | rows whose path does not exist |
| `missing_rows_with_surviving_copy` | of those, rows whose sha256 is present on disk |
| `missing_rows_without_copy` | of those, rows with no located copy (bytes included) |
| `missing_chapter_identities` | distinct pattern/handbook/chapter touched by missing media |
| `missing_chapter_identities_without_copy` | the same, restricted to rows with no copy |

A missing row is **temporarily unavailable**, not lost. The row keeps its approvals, rejections,
notes and metadata; nothing in this report deletes or rewrites anything.

## The real catalogue (2026-12-06, measured)

```
1,109 catalogue rows
  585 rows with a file on disk (585 distinct paths, 585 distinct contents, 1.45 GB)
  524 rows whose file is absent
      220 with an identical file on disk (same SHA-256)
      304 with no located copy (797 MB)
  236 chapter identities touched by missing media, 134 of them with no surviving copy
```

### Why 889 distinct SHA-256 values but only 585 present files

The 1,109 rows hold **889 distinct content hashes**. 585 rows point at a file that is on disk and
those 585 files have 585 distinct hashes. The remaining 524 rows are not 524 lost videos:

* **220** of them are the same footage imported from a second folder (`New Folder 13/`); their
  hash is identical to a file that is present. They are duplicate *references* to a video that is
  here.
* **304** have a hash no present file carries. Those are the only contents that are genuinely
  unaccounted for — and even then, "unaccounted for" means "not in a folder that has been imported
  yet", not "lost".

The arithmetic is exact: `585 + 304 = 889`.

No hash history is involved. The catalogue stores one `sha256` per row, written when the row was
imported; nothing rewrites it later. There is no table of prior hashes and none was consulted.

## Reproducing it

The report contains its own `explanation` block, including the `content_present +
missing_content_without_copy == content_catalogued` check, so a later inventory can be compared
without re-deriving the arithmetic by hand. `tests/test_inventory.py` pins the semantics: duplicate
content is counted per group, a missing row with a surviving copy is class A, and every count adds
up.
