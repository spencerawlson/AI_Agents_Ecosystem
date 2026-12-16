# Uploaded videos (MP4 -> Approvals -> X)

Owner-uploaded MP4s, added 2026-12-16. The Videos page (`/videos`,
sidebar) takes an MP4 (200 MB cap), a website, and a caption.
Uploading publishes nothing: it creates a one-post X campaign
proposal (`source='upload'`) that waits in Approvals with a video
preview. Approving there (fresh 2FA, like every campaign) schedules
the post for now; the posting run uploads the MP4 to X (chunked
media upload) and posts the caption with the signed website link.

## Storage

Files live under generated names (never the client's filename) in
`VENTORYN_VIDEO_UPLOAD_DIR`, or `reports/uploads/videos/` by default.
That folder is not served statically; `GET /videos/{id}/file` is
owner-only. Metadata is in `saas_uploaded_videos`; the draft points
at it via `saas_social_drafts.uploaded_video_id` (both created by the
normal store schema/migration on startup — no manual migration step).

## Blocked states stay queued

An approved video draft that cannot go out yet is never fake-posted
and never dropped:

- **X API balance empty** — `VENTORYN_X_CREDITS_AVAILABLE` unset, or
  X answers HTTP 402. Top up in console.x.com, set
  `VENTORYN_X_CREDITS_AVAILABLE=1`, restart. The draft retries hourly,
  or immediately via "Post to X now" on the Videos page.
- **X connected before video permission** — media upload needs the
  `media.write` scope, added to the X connection scopes with this
  feature. Reconnect X for the website once to grant it.
- **Posting paused / agents paused / X not connected** — the draft
  waits; the global agent pause stops the posting run entirely.

The Videos list shows each video's state (waiting for approval,
approved/blocked with the reason, posted) derived from its draft.

## Importing existing videos

```bash
python3 scripts/import_uploaded_videos.py \
    --db "$ECOSYSTEM_STATE_DB" \
    --email spencerawlson.spad@gmail.com \
    --site road2cissp.com \
    /path/to/folder-of-mp4s
```

Idempotent (SHA-256 per website), `--dry-run` previews. The eight
Road to CISSP videos from Dec 15-16, 2026 carry built-in X captions;
anything else gets a caption from its filename. Imported videos wait
in Approvals like uploads.
