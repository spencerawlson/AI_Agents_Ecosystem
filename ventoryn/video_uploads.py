"""Owner-uploaded MP4 videos: validate, store, attach to a campaign draft.

The flow (Spencer, 2026-12-16: "add a way to upload them"):

1. A signed-in owner uploads an MP4 for one of their websites, with a
   caption. The file is validated (extension, MIME, MP4 magic bytes,
   size cap), written under a generated name in the upload folder
   (never the client's filename, so no path traversal and no
   overwrite), and recorded in ``saas_uploaded_videos``.
2. The upload immediately becomes a one-post X campaign proposal
   (``source='upload'``) whose single draft carries the caption, the
   website link, and ``uploaded_video_id``. It waits in Approvals like
   every other campaign — uploading publishes nothing.
3. After the owner approves (2FA, the existing campaign approve), the
   draft is scheduled for now and the existing posting path
   (``ventoryn.saas.post_to_x``) uploads the video to X and posts it.
   When X cannot take it yet (zero API balance, missing media scope,
   posting paused), the draft stays queued with the reason — see
   ``ventoryn.campaigns.post_due``.

Storage: ``VENTORYN_VIDEO_UPLOAD_DIR`` when set, else
``reports/uploads/videos/`` next to the other report files. The folder
is not served statically; the only way to read a file back is the
owner-only ``GET /videos/{id}/file`` route.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

from ventoryn.saas import SaasError

#: Hard cap for one uploaded MP4. X itself accepts up to 512 MB, but
#: 200 MB keeps a phone upload and the server disk sane; the Road to
#: CISSP ads are 2-15 MB.
MAX_VIDEO_BYTES = 200 * 1024 * 1024
MAX_VIDEO_LABEL = "200 MB"

#: MIME types a browser may honestly report for an MP4. Some browsers
#: send application/octet-stream; the magic-byte check below is the
#: real gate, the MIME check only rejects obvious non-videos.
ALLOWED_CONTENT_TYPES = frozenset({
    "video/mp4", "application/mp4", "application/octet-stream", "",
})

#: X counts a link as 23 characters; the caption plus its link must
#: fit the 280-character post.
X_MAX_CHARS = 280
X_LINK_CHARS = 24

_CHUNK = 1024 * 1024


def upload_dir(config=None, reports_dir: Path | None = None) -> Path:
    """Where uploaded MP4s live. Env/config wins; default is under the
    reports folder (gitignored, never served statically)."""
    configured = ""
    if config is not None:
        configured = (getattr(config, "video_upload_dir", "") or "").strip()
    if not configured:
        configured = os.environ.get("VENTORYN_VIDEO_UPLOAD_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    base = Path(reports_dir) if reports_dir else (
        Path(__file__).resolve().parent.parent / "reports")
    return base / "uploads" / "videos"


def validate_caption(caption: str, *, with_link: bool) -> str:
    """The caption as it will post, or SaasError. URLs in the caption
    are stripped (the website link is added by us, signed)."""
    text = re.sub(r"\s+", " ", str(caption or "")).strip()
    text = re.sub(r"https?://\S+", "", text).strip()
    if not text:
        raise SaasError("Write a caption for the video post.")
    limit = X_MAX_CHARS - (X_LINK_CHARS if with_link else 0)
    if len(text) > limit:
        raise SaasError(
            f"The caption is {len(text)} characters; with its link it "
            f"must fit X's {X_MAX_CHARS} (at most {limit}). Shorten it.")
    return text


def _check_name_and_type(filename: str, content_type: str) -> str:
    """Extension + MIME gate. Returns the safe display name (basename
    only — a client path is never trusted)."""
    name = Path(str(filename or "")).name.strip()
    if not name.lower().endswith(".mp4"):
        raise SaasError("Only MP4 videos can be uploaded (.mp4).")
    ctype = str(content_type or "").split(";")[0].strip().lower()
    if ctype not in ALLOWED_CONTENT_TYPES:
        raise SaasError(
            f"That file reports type {ctype or 'unknown'}, not an MP4 video.")
    return name[:200]


def _looks_like_mp4(head: bytes) -> bool:
    """An MP4 starts with a box: 4-byte size + 'ftyp' + brand. This is
    what stops a renamed non-video from being stored as one."""
    return len(head) >= 12 and head[4:8] == b"ftyp"


def save_upload(store, account: dict, site: dict, *, filename: str,
                content_type: str, stream, caption: str,
                with_link: bool = True, source: str = "upload",
                directory: Path | None = None) -> dict:
    """Validate + store one MP4 and queue it for approval.

    ``stream`` is a binary file-like object read in chunks (the size
    cap is enforced while reading, so an oversized upload is refused
    without ever holding it all in memory). Returns
    ``{"video": ..., "campaign": ..., "draft": ...}``. Raises
    SaasError with a plain-language reason; on any failure nothing is
    stored and no draft is created.
    """
    display_name = _check_name_and_type(filename, content_type)
    text = validate_caption(caption, with_link=with_link)
    folder = Path(directory) if directory else upload_dir()
    folder.mkdir(parents=True, exist_ok=True)

    stored_name = f"{secrets.token_hex(16)}.mp4"
    target = folder / stored_name
    # Generated name, opened with O_EXCL: an upload can never
    # overwrite another file, whatever the client sent.
    size = 0
    digest = hashlib.sha256()
    head = b""
    try:
        with open(target, "xb") as fh:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                if len(head) < 12:
                    head += chunk[:12 - len(head)]
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise SaasError(
                        f"That video is over the {MAX_VIDEO_LABEL} limit. "
                        "Compress it or trim it, then upload again.")
                digest.update(chunk)
                fh.write(chunk)
        if size == 0:
            raise SaasError("That file is empty.")
        if not _looks_like_mp4(head):
            raise SaasError(
                "That file is not really an MP4 video (its header does "
                "not match), so it was not stored.")
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    try:
        video = store.create_uploaded_video(
            account["id"], site["id"], original_name=display_name,
            stored_name=stored_name, size_bytes=size,
            content_type="video/mp4", sha256=digest.hexdigest(),
            source=source)
        campaign = store.create_campaign(
            site["id"], account["id"], days=1, posts_per_day=1,
            with_link=with_link, source="upload", platform="x")
        draft = store.create_social_draft(
            site["id"], "x", text, site["url"] if with_link else "",
            campaign_id=campaign["id"], uploaded_video_id=video["id"])
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return {"video": video, "campaign": campaign, "draft": draft}


def video_file_path(video: dict, directory: Path | None = None) -> Path | None:
    """The stored file for an uploaded-video row, or None. The stored
    name is generated by us, but it is still re-checked to resolve
    inside the upload folder — a tampered row can never serve
    another file."""
    folder = (Path(directory) if directory else upload_dir()).resolve()
    name = Path(str(video.get("stored_name") or "")).name
    if not name or not name.lower().endswith(".mp4"):
        return None
    path = (folder / name).resolve()
    if path.parent != folder or not path.is_file():
        return None
    return path


def draft_status_label(store, video: dict) -> tuple[str, str]:
    """(label, detail) for the Videos list, derived from the draft
    that carries this video — never a stored guess."""
    draft = store.draft_for_uploaded_video(video["id"])
    if draft is None:
        return "Uploaded", "No post draft attached."
    status = draft.get("status") or ""
    note = (draft.get("note") or "").strip()
    if status == "pending":
        return "Waiting for approval", "Approve it in Approvals to post it to X."
    if status == "scheduled":
        if note:
            return "Approved — blocked, still queued", note
        return "Approved — queued to post", "It posts to X on the next posting run."
    if status == "held":
        return "Approved — blocked", note or "It could not be posted yet."
    if status == "posted":
        tweet = draft.get("tweet_id") or ""
        return "Posted to X", f"Post id {tweet}." if tweet else ""
    if status == "rejected":
        return "Rejected", "This draft was rejected; the file is kept."
    return status.capitalize() or "Uploaded", note


def human_size(size_bytes: int) -> str:
    size = float(size_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
