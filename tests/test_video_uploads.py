"""Owner-uploaded MP4s: upload -> Approvals -> X, with blocked states.

All X HTTP is mocked — no live posts, ever (tests/conftest.py also
refuses real network).
"""

import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient

import ventoryn.saas as saas
from ventoryn import campaigns, video_uploads
from ventoryn.app import create_app
from ventoryn.saas import SaasConfig, SaasError, SaasStore

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048


@pytest.fixture(autouse=True)
def _token_key(monkeypatch):
    # Signed links derive their key from the environment.
    monkeypatch.setenv("VENTORYN_TOKEN_KEY", "test-key-video-uploads")


@pytest.fixture()
def store():
    s = SaasStore(":memory:")
    yield s
    s.close()


@pytest.fixture()
def config(tmp_path):
    return SaasConfig(
        google_client_id="google-client-id",
        google_client_secret="google-secret",
        x_client_id="x-client-id",
        x_client_secret="x-secret",
        x_app_registered=True,
        x_credits_available=True,
        video_upload_dir=str(tmp_path / "uploads"),
        base_url="http://testserver",
    )


@pytest.fixture()
def client(store, config):
    return TestClient(create_app(saas_store=store, saas_config=config))


def _account(store, sub="google-sub-1", email="ada@example.com"):
    return store.get_account_by_sub(sub) or store.create_account(sub, email, "Ada")


def _login(client, store, account=None):
    account = account or _account(store)
    token = store.create_session(account["id"])
    from ventoryn.totp import code_at
    if not store.totp_state(account["id"])["enabled"]:
        setup = store.begin_totp_setup(account["id"])
        store.confirm_totp_setup(account["id"], code_at(setup["secret"]))
    store.mark_session_totp_verified(token)
    client.cookies.set(saas.SESSION_COOKIE, token)
    return account


def _site(store, acct):
    return store.create_site(acct["id"], "https://road2cissp.com")


def _upload(store, acct, site, config, caption="Watch this lesson",
            name="ep01.mp4", data=MP4):
    return video_uploads.save_upload(
        store, acct, site, filename=name, content_type="video/mp4",
        stream=io.BytesIO(data), caption=caption,
        directory=video_uploads.upload_dir(config))


def _connect_x(store, site_id):
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    store.update_connection(
        site_id, "x", "connected", "Connected as @ada_x.",
        {"access_token": "x-tok", "refresh_token": "x-refresh",
         "username": "ada_x", "expires_at": future})


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# -- validation ---------------------------------------------------------------

def test_upload_validation_refuses_non_mp4(store, config):
    acct, site = _account(store), None
    site = _site(store, acct)
    directory = video_uploads.upload_dir(config)
    for name, ctype, data, why in (
            ("clip.mov", "video/quicktime", MP4, "Only MP4"),
            ("clip.mp4", "text/html", MP4, "not an MP4"),
            ("clip.mp4", "video/mp4", b"not a video at all", "not really an MP4"),
            ("clip.mp4", "video/mp4", b"", "empty")):
        with pytest.raises(SaasError, match=why):
            video_uploads.save_upload(
                store, acct, site, filename=name, content_type=ctype,
                stream=io.BytesIO(data), caption="hi", directory=directory)
    assert store.list_uploaded_videos(acct["id"]) == []
    assert not directory.exists() or list(directory.iterdir()) == []


def test_upload_size_cap_and_caption_cap(store, config, monkeypatch):
    acct = _account(store)
    site = _site(store, acct)
    monkeypatch.setattr(video_uploads, "MAX_VIDEO_BYTES", 1024)
    with pytest.raises(SaasError, match="limit"):
        _upload(store, acct, site, config)
    monkeypatch.setattr(video_uploads, "MAX_VIDEO_BYTES", 200 * 1024 * 1024)
    with pytest.raises(SaasError, match="280"):
        _upload(store, acct, site, config, caption="x" * 300)
    assert store.list_uploaded_videos(acct["id"]) == []


def test_upload_stores_generated_name_no_traversal(store, config, tmp_path):
    acct = _account(store)
    site = _site(store, acct)
    result = _upload(store, acct, site, config, name="../../evil.mp4")
    video = result["video"]
    assert video["original_name"] == "evil.mp4"
    assert "/" not in video["stored_name"] and video["stored_name"] != "evil.mp4"
    path = video_uploads.video_file_path(
        video, video_uploads.upload_dir(config))
    assert path is not None and path.read_bytes() == MP4
    assert not (tmp_path / "evil.mp4").exists()
    # A tampered stored_name can never escape the upload folder.
    assert video_uploads.video_file_path(
        {"stored_name": "../secret.mp4"},
        video_uploads.upload_dir(config)) is None


# -- upload -> approvals -------------------------------------------------------

def test_upload_creates_approval_proposal_not_a_post(client, store, config):
    acct = _login(client, store)
    site = _site(store, acct)
    r = client.post("/videos", data={
        "site_id": site["id"], "caption": "CIA triad in 50 seconds",
        "with_link": "1"},
        files={"video": ("ep01.mp4", MP4, "video/mp4")},
        follow_redirects=False)
    assert r.status_code == 303
    videos = store.list_uploaded_videos(acct["id"])
    assert len(videos) == 1
    draft = store.draft_for_uploaded_video(videos[0]["id"])
    assert draft["status"] == "pending"
    assert draft["text"] == "CIA triad in 50 seconds"
    assert draft["link_url"] == site["url"]
    campaign = store.get_campaign(draft["campaign_id"])
    assert campaign["status"] == "proposed" and campaign["source"] == "upload"

    html = client.get("/approvals").text
    assert "Video post" in html and "CIA triad in 50 seconds" in html
    assert f"/videos/{videos[0]['id']}/file" in html
    assert "Approve & post video" in html

    page = client.get("/videos").text
    assert "Upload a video" in page and "Waiting for approval" in page
    assert "ep01.mp4" in page

    # The file plays for the owner only.
    assert client.get(f"/videos/{videos[0]['id']}/file").status_code == 200
    other = _account(store, sub="s2", email="bo@example.com")
    _login(client, store, other)
    assert client.get(f"/videos/{videos[0]['id']}/file").status_code == 404


def test_upload_requires_sign_in(client, store):
    acct = _account(store)
    site = _site(store, acct)
    r = client.post("/videos", data={
        "site_id": site["id"], "caption": "hi", "with_link": "1"},
        files={"video": ("ep01.mp4", MP4, "video/mp4")},
        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert store.list_uploaded_videos(acct["id"]) == []
    assert client.get("/videos", follow_redirects=False).status_code == 303


def test_someone_elses_site_is_refused(client, store):
    _login(client, store)
    other = _account(store, sub="s2", email="bo@example.com")
    site = _site(store, other)
    r = client.post("/videos", data={
        "site_id": site["id"], "caption": "hi", "with_link": "1"},
        files={"video": ("ep01.mp4", MP4, "video/mp4")})
    assert r.status_code == 400
    assert store.list_uploaded_videos(other["id"]) == []


def test_post_now_before_approval_is_refused(client, store, config):
    acct = _login(client, store)
    site = _site(store, acct)
    result = _upload(store, acct, site, config)
    r = client.post(f"/videos/{result['video']['id']}/post-now", data={})
    assert r.status_code == 400
    assert "not approved yet" in r.text
    assert store.get_social_draft(result["draft"]["id"])["status"] == "pending"


# -- approval -> posting, blocked states ---------------------------------------

def _approved(store, acct, site, config):
    result = _upload(store, acct, site, config)
    campaigns.schedule(store, result["campaign"])
    return result


def test_approved_video_blocked_when_x_not_connected_stays_queued(
        store, config):
    acct = _account(store)
    site = _site(store, acct)
    result = _approved(store, acct, site, config)
    campaigns.post_due(store, config)
    draft = store.get_social_draft(result["draft"]["id"])
    assert draft["status"] == "scheduled"  # queued, not held, not posted
    assert "not connected" in draft["note"].lower()
    label, _ = video_uploads.draft_status_label(store, result["video"])
    assert "blocked" in label.lower()


def test_global_pause_stops_posting_run(store, config):
    acct = _account(store)
    site = _site(store, acct)
    result = _approved(store, acct, site, config)
    store.set_global_pause(True)
    assert campaigns.post_due(store, config) == []
    draft = store.get_social_draft(result["draft"]["id"])
    assert draft["status"] == "scheduled" and draft["note"] == ""


def test_zero_x_balance_blocks_without_calling_x(store, config):
    acct = _account(store)
    site = _site(store, acct)
    _connect_x(store, site["id"])
    result = _approved(store, acct, site, config)
    config.x_credits_available = False

    def no_call(request, **kwargs):
        raise AssertionError("X must not be called on a zero balance")

    posted, message = saas.post_to_x(
        store, config, acct, site["id"], result["draft"]["id"],
        urlopen=no_call)
    assert posted is False and message.startswith("Blocked:")
    assert "balance" in message
    assert store.get_social_draft(result["draft"]["id"])["status"] == "scheduled"


def _x_urlopen(calls, *, init_error=None):
    def urlopen(request, **kwargs):
        url = request.full_url
        body = request.data or b""
        calls.append((url, body))
        if url.startswith(saas.X_MEDIA_UPLOAD_URL):
            if init_error is not None and b"INIT" in body:
                raise init_error(url)
            if b"INIT" in body:
                return _FakeResponse({"data": {"id": "media-1"}})
            if b"FINALIZE" in body:
                return _FakeResponse({"data": {"id": "media-1",
                                     "processing_info": {"state": "succeeded"}}})
            return _FakeResponse({"data": {"id": "media-1"}})
        if url.startswith(saas.X_POST_URL):
            return _FakeResponse({"data": {"id": "tweet-9", "text": "posted"}})
        raise AssertionError(f"unexpected X call: {url}")
    return urlopen


def test_approved_video_uploads_to_x_and_posts_with_link(store, config):
    acct = _account(store)
    site = _site(store, acct)
    _connect_x(store, site["id"])
    result = _approved(store, acct, site, config)
    calls = []
    posted, message = saas.post_to_x(
        store, config, acct, site["id"], result["draft"]["id"],
        urlopen=_x_urlopen(calls))
    assert posted is True and "tweet-9" in message
    draft = store.get_social_draft(result["draft"]["id"])
    assert draft["status"] == "posted" and draft["tweet_id"] == "tweet-9"
    media_bodies = [b for u, b in calls if "media/upload" in u]
    assert any(b"INIT" in b and b"tweet_video" in b for b in media_bodies)
    assert any(b"APPEND" in b and MP4[:64] in b for b in media_bodies)
    assert any(b"FINALIZE" in b for b in media_bodies)
    tweet = json.loads([b for u, b in calls if u.startswith(saas.X_POST_URL)][0])
    assert tweet["media"] == {"media_ids": ["media-1"]}
    assert tweet["text"].startswith("Watch this lesson\nhttps://road2cissp.com")


def test_x_402_and_403_scope_are_blocked_not_posted(store, config):
    acct = _account(store)
    site = _site(store, acct)
    _connect_x(store, site["id"])
    for code, detail, needle in (
            (402, b'{"detail":"credits exhausted"}', "balance is empty"),
            (403, b'{"detail":"media.write scope required"}', "Reconnect X")):
        result = _approved(store, acct, site, config)
        calls = []
        posted, message = saas.post_to_x(
            store, config, acct, site["id"], result["draft"]["id"],
            urlopen=_x_urlopen(calls, init_error=lambda url, c=code, d=detail:
                               urllib.error.HTTPError(
                                   url, c, "err", {}, io.BytesIO(d))))
        assert posted is False and message.startswith("Blocked:")
        assert needle in message
        assert store.get_social_draft(
            result["draft"]["id"])["status"] == "scheduled"


def test_blocked_video_retries_after_topup_via_post_due(store, config):
    acct = _account(store)
    site = _site(store, acct)
    _connect_x(store, site["id"])
    result = _approved(store, acct, site, config)
    config.x_credits_available = False
    campaigns.post_due(store, config)
    draft = store.get_social_draft(result["draft"]["id"])
    assert draft["status"] == "scheduled" and "Blocked" in draft["note"]
    # Balance topped up: the next due run posts it (X mocked at the
    # post_to_x seam by patching the module function post_due uses).
    config.x_credits_available = True
    calls = []
    real = saas.post_to_x
    try:
        saas.post_to_x = lambda *a, **k: real(
            *a, urlopen=_x_urlopen(calls), **k)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        campaigns.post_due(store, config, now=later)
    finally:
        saas.post_to_x = real
    assert store.get_social_draft(result["draft"]["id"])["status"] == "posted"


# -- import script --------------------------------------------------------------

def test_import_script_is_idempotent_and_posts_nothing(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    store = SaasStore(str(db))
    acct = _account(store, email="spencerawlson.spad@gmail.com")
    site = _site(store, acct)
    store.close()
    folder = tmp_path / "videos"
    folder.mkdir()
    (folder / "ep01-cia-triad.mp4").write_bytes(MP4)
    (folder / "notes.txt").write_text("not a video")
    monkeypatch.setenv("VENTORYN_VIDEO_UPLOAD_DIR", str(tmp_path / "uploads"))

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import import_uploaded_videos as importer

    argv = ["--db", str(db), "--email", "spencerawlson.spad@gmail.com",
            "--site", "road2cissp.com", str(folder)]
    assert importer.main(argv + ["--dry-run"]) == 0
    assert importer.main(argv) == 0
    assert importer.main(argv) == 0  # second run skips the same file

    store = SaasStore(str(db))
    try:
        videos = store.list_uploaded_videos(acct["id"])
        assert len(videos) == 1 and videos[0]["source"] == "import"
        draft = store.draft_for_uploaded_video(videos[0]["id"])
        assert draft["status"] == "pending"
        assert "CIA leg" in draft["text"]
        assert store.get_campaign(draft["campaign_id"])["status"] == "proposed"
    finally:
        store.close()
