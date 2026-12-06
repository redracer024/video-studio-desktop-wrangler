# Connecting YouTube

Two parts: **A** is your five-minute setup inside Google Cloud, **B** is connecting the app and
publishing your first clip. You do not need to edit any code or Python file.

---

## A. Google Cloud setup (once per Google project)

You need a Google account that owns the YouTube channel you want to publish to.

### 1. Create a project

1. Open <https://console.cloud.google.com/>.
2. Top bar → project picker → **New project**.
3. Name it something recognisable, e.g. `Video Studio`, and press **Create**.
4. Make sure the new project is selected in the project picker before continuing.

### 2. Enable the YouTube Data API v3

1. Left menu → **APIs & Services → Library**.
2. Search for **YouTube Data API v3**.
3. Open it and press **Enable**.

### 3. Configure the OAuth consent screen

1. **APIs & Services → OAuth consent screen**.
2. User type **External** (use **Internal** only inside a Google Workspace organisation).
3. Fill in **App name** (`Video Studio`), **User support email**, **Developer contact email**.
4. **Scopes**: add these two and nothing more —
   - `https://www.googleapis.com/auth/youtube.upload` — upload videos
   - `https://www.googleapis.com/auth/youtube.readonly` — read the channel name and check upload status
5. **Test users**: while the app is in **Testing**, add the Google account you will sign in with.
6. Save.

> **Testing vs Production.** In Testing mode only the test users you listed can authorize, and
> Google expires refresh tokens after about seven days — you will occasionally need
> **Reconnect account**. If you switch the consent screen to **In production**, Google may ask for
> verification of the upload scope for public distribution; for personal use you can usually stay
> unverified and click **Advanced → Go to Video Studio (unsafe)** on the consent page.

### 4. Create the OAuth client

1. **APIs & Services → Credentials → Create credentials → OAuth client ID**.
2. Application type **Desktop app** (not "Web application" — the app rejects web clients).
3. Name it `Video Studio desktop`, press **Create**.
4. Press **Download JSON** and keep the file somewhere private, e.g.
   `~/Documents/video-studio-oauth-client.json`.

That file contains a client secret. Treat it like a password: do not commit it to git and do not
share it. The app only reads it to authorise; it is never copied into the catalogue.

---

## B. Connect and publish

### 1. Connect the channel

1. Start the app with `./run.sh`.
2. **Settings → Connected accounts**.
3. **Choose…** and select the JSON file you downloaded.
4. Press **Connect YouTube account** — your browser opens Google's consent page.
5. Sign in, choose the channel, allow the two permissions.
6. The browser shows **Authorization received**; return to the app.
   The channel name and ID appear in the list, and the status line says *ready to publish*.
7. Press **Test connection** any time to verify the tokens still work.

The diagnostics panel under the buttons shows exactly what the app will use: requested scopes,
where credentials are stored, the client JSON in use, chunk size and today's quota spend. It never
shows tokens.

**Where credentials live.** On Ubuntu the app uses the system keyring (`secret-tool`/libsecret) or
the `keyring` package when installed; otherwise it falls back to
`~/.config/video-studio/publish-credentials.json` with mode `0600`. Either way the catalogue
database stores only a reference, never the token. **Disconnect account** revokes the token with
Google and deletes it locally, while keeping the publication history.

### 2. Publish a clip

1. Approve clips in the **Library** (`A` key, or the Approve button).
2. Open the **Publish** page.
3. Tick one or more approved clips on the left.
4. Choose the **Channel**, and the **File to upload**:
   - *Original clip file* — the imported `mp4`
   - *Render: …* — a finished edit, branded outro or multi-clip assembly from the Editor
5. Edit the **Title**, **Description**, **Tags**, **Visibility**, **Category**, **Made for kids**
   and the synthetic/altered-content disclosure. Everything is prefilled from the clip's metadata.
   Optionally attach a **Thumbnail**: *Choose…* picks a JPEG/PNG up to 2 MB, *From clip* extracts a
   1280 px still from the clip you selected, and *Clear* removes it. Each queued video can carry its
   own cover through **Edit selected…**.
6. The line above the buttons always shows the exact file and channel, e.g.
   `Upload boundary-less-ch1.mp4 → BodySignal Studio · PRIVATE`.
7. **Add to queue**, then **Upload now** (or press *Resume queue*). The queue uploads one video at a
   time and shows percentage, bytes, speed, remaining time and status. A bulk batch shares the
   metadata you typed, but **Edit selected…** gives any queued video its own title, description,
   tags, visibility and category before it uploads.
8. When it finishes, the row shows `published · processing` and the clip's details panel in the
   Library lists the upload with **Open on YouTube** and **Copy YouTube URL**.

### 3. Verify on YouTube

Open <https://studio.youtube.com/> → **Content**. Check the private video's title, description,
tags, visibility and that it plays. Then either publish it there or come back and schedule it.

---

## Command line equivalents

```bash
video-studio publish connect --client-json ~/Documents/video-studio-oauth-client.json
video-studio publish accounts
video-studio publish test
video-studio publish add <asset-id> --title "Chapter 1" --tags shorts bodysignal
video-studio publish add <asset-id> --thumbnail ~/Pictures/cover.jpg   # custom cover, set after upload
video-studio publish add <asset-id> --kind render --render <render-id>   # upload the edited file
video-studio publish run            # uploads queued jobs, private by default
video-studio publish history
video-studio publish status
video-studio publish disconnect
```

Public uploads always need an explicit extra confirmation: in the app a dialog, on the command
line `--confirm-public`.

---

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `This is a Web-application client` | You downloaded the wrong client type. Create a **Desktop app** OAuth client and use that JSON. |
| Consent screen says *Access blocked: app has not completed verification* | Add your account under **Test users**, or switch the consent screen to **In production**. |
| `Authorization expired or was revoked; reconnect the account` | Refresh token expired (Testing apps: ~7 days) or you removed access at <https://myaccount.google.com/permissions>. Press **Reconnect account**. |
| `no YouTube channel` | The Google account has no channel. Create one at youtube.com, then reconnect. |
| Video published, but *thumbnail rejected* | `thumbnails.set` needs a phone-verified channel, a JPEG/PNG under 2 MB, and an image no larger than 2:1. The video itself stays published; fix the image and re-apply it in YouTube Studio. |
| Upload stops at `blocked quota` | YouTube's daily quota is exhausted (1,600 units per upload, 10,000/day by default). Wait or request more quota in Google Cloud. The app never retries quota errors. |
| `unverified` | The connection dropped and YouTube could not confirm whether the video was created. Check **YouTube Studio** before retrying so you do not upload twice; the app reconciled the existing session first. |
| `invalidTitle` / `invalidDescription` | Metadata was rejected. Fix the field shown in the queue row, then **Retry selected** (permanent errors are never retried automatically). |
| Video plays with no sound | The source clip has no audio track. FFprobe flags it in the Editor; YouTube accepts silent video. |
| `Could not open a browser` | Headless session. Use the printed URL manually; the loopback listener is already running. |

## Automated tests

`pytest` runs the full publishing suite offline with a fake YouTube transport — no account, no
network, no uploads. Real-account checks are opt-in:

```bash
VIDEO_STUDIO_YOUTUBE_IT=1 pytest tests/test_publish_youtube_integration.py        # read-only checks
VIDEO_STUDIO_YOUTUBE_IT=1 \
VIDEO_STUDIO_YOUTUBE_IT_CONFIRM=upload-private \
VIDEO_STUDIO_YOUTUBE_IT_FILE=/path/to/clip.mp4 \
pytest tests/test_publish_youtube_integration.py -k upload                        # one PRIVATE upload
```
