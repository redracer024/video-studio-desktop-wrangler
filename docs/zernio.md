# Sending clips to the other platforms (Zernio)

Video Studio publishes to YouTube itself: its own OAuth client, its own resumable
`videos.insert`, its own token store. Every other platform goes through **Zernio**, a hosted API
in front of TikTok, Instagram, Facebook, YouTube, X, LinkedIn, Threads, Pinterest, Bluesky and
more. You connect the accounts once at [zernio.com](https://zernio.com); the app hands Zernio a
finished file plus a caption and records what happened locally.

![Zernio dialog](screenshots/zernio.png)

## Why it is not a "provider"

`publish/base.py`'s `PublishingProvider` owns a platform connection end to end — tokens,
resumable session, remote status polling. Zernio owns all of that for its platforms, so a
provider implementation would have to fake a token store and an upload session that do not
exist. `available_providers()` therefore still reports exactly `youtube`, and the Zernio path is
its own small client (`publish/zernio.py`), its own history table (`zernio_post`) and its own
dialog. Nothing pretends TikTok is implemented natively.

## 1. Get a key

In the Zernio dashboard: **API keys → create key** (read & write). The key is shown once.

## 2. Store it on this machine

Three equivalent routes; the key never goes into the repository, the settings file or the
catalogue database.

```bash
# read from stdin so it stays out of your shell history
read -rs ZERNIO_KEY && echo "$ZERNIO_KEY" | video-studio zernio key --stdin

video-studio zernio key           # shows "sk_ab…cdef" and where it lives
video-studio zernio key --clear   # forget it
```

* **Desktop UI**: Publish → **Other platforms…** → paste → **Save to keyring**.
* **Environment**: `export ZERNIO_API_KEY=…` for one shell or a CI job; it wins over the store.

The key is written to the same credential store as the YouTube tokens: the OS keyring when it is
available, `secret-tool` next, and a `0600` JSON file in `~/.config/video-studio/` as a last
resort. `.gitignore` already excludes `publish-credentials.json`, `*.credentials.json`, `.env`
and OAuth client JSONs.

## 3. Connect the accounts

Accounts are connected inside Zernio (dashboard → **Accounts**), not in this app. Zernio shows a
"Connect" button per platform and its own OAuth/consent screens. The dialog lists every connected
account with its platform, handle and profile; **Refresh accounts** re-reads them.

## 4. Send a post

Publish page → select a clip (or a finished render) → **Other platforms…**. The dialog pre-fills
the file, title and caption from the selection.

| When | What happens |
| --- | --- |
| **Save as draft** (default) | The file is uploaded and the post is created as a Zernio draft. Nothing is published anywhere. |
| **Schedule for later** | `scheduledFor` is sent with the chosen local time; Zernio publishes it. |
| **Publish now** | Asks for confirmation, then `publishNow: true`. |

The transfer runs in a worker thread with real byte progress (the file is streamed to Zernio's
presigned URL in 1 MiB chunks, so a 400 MB clip shows movement instead of freezing the window).
Cancel by closing the dialog.

Every send is checked against local history first: the same file to the same account prompts
*before* anything is uploaded. Zernio additionally rejects identical content with a `409`.

CLI equivalents:

```bash
video-studio zernio status                  # key source + recent local posts
video-studio zernio accounts                # accounts connected inside Zernio
video-studio zernio post --asset <id> --caption "Boundary work" --account <acc-id> --title "Ch.1"
video-studio zernio post --kind render --asset <id> --platform tiktok --schedule 2026-12-01T09:00:00Z
video-studio zernio post --file clip.mp4 --caption "Now" --platform instagram --now --confirm-publish
video-studio zernio history
```

`--now` requires `--confirm-publish`; without a timing flag the post is a draft.

## How the upload works

1. `POST /v1/media/presign` with `{filename, contentType}` → `uploadUrl`, `publicUrl`, `type`.
2. The file is streamed to `uploadUrl` with a real `PUT`, `Content-Length` and byte progress.
   Zernio's cap is 5 GB per file; an empty or missing file is refused before any request.
3. `POST /v1/posts` with `content`, `title`, `platforms: [{platform, accountId}]`,
   `mediaItems: [{type, url}]` and either `isDraft`, `scheduledFor` or `publishNow`.
4. The response's post id and status are written to `zernio_post` together with the media URL and
   the account/platform list. A failure keeps the row with `status = 'failed'` and the message, so
   an interrupted attempt is visible rather than silently lost.

Retries are bounded (3 attempts) and only for safe cases: connection failures, `429`
(honouring `Retry-After`) and `5xx`. Every create carries an `Idempotency-Key` — Zernio keeps
those for 24 hours — so a retried request cannot double-post. `401` is never retried: it means
the key was revoked, expired or mistyped.

## What is stored where

| Thing | Location |
| --- | --- |
| API key | OS keyring / `secret-tool` / `~/.config/video-studio/publish-credentials.json` (0600) |
| Post history | `zernio_post` table in the catalogue (`status`, `media_path`, `media_url`, `accounts`, `platforms`, `remote_id`, `scheduled_for`, `error`, timestamps) |
| Media | Uploaded to Zernio's storage; the app keeps only the local path and the public URL |

`zernio status` and the dialog's **Recent Zernio posts** table read that history.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `Zernio rejected the API key (Invalid, revoked or expired API key.)` | Revoked/expired/wrong key. Create a new one in the dashboard and save it again. |
| `Zernio reports no connected accounts` | Connect the platform account at zernio.com, then **Refresh accounts**. |
| `Zernio refused the post as a duplicate` | The same content is already posted (content-hash dedup). Change the caption or accept the earlier post. |
| `Zernio rate limit reached` | 60 requests/minute on the free plan, 600 on paid. The client waits and retries automatically; a bulk loop should pace itself. |
| Upload stalls or fails midway | Network drop. Nothing is published until `POST /v1/posts` succeeds; retry the send — the idempotency key prevents a double post. |
| A platform rejected the post after Zernio accepted it | Platform rules (aspect ratio, duration, account permissions) are enforced by Zernio at publish time; the failing platform and reason appear on the Zernio post. |

## Limits of this integration

* One post at a time from the dialog; there is no pause/resume queue for Zernio because Zernio
  performs the platform upload itself. The YouTube queue is unaffected.
* Thumbnails, categories, "made for kids" and synthetic-media disclosure are YouTube-specific
  fields; Zernio takes caption, title, tags, visibility and timing only.
* Analytics, inbox and ads endpoints exist in Zernio but are not surfaced here yet.
* No account is connected by this repository, and no post is created unless you press the button
  (or run the CLI) yourself.

## Tests

`tests/test_zernio.py` exercises the client against a fake transport (accounts, payload shape,
idempotency header, auth/rate-limit/server-error classification, drafts, scheduling) and against a
loopback HTTP server for the real streaming PUT (bytes, content type, progress, cancellation). The
UI is covered offscreen in `tests/test_zernio_ui.py`. Nothing in the suite contacts zernio.com.
