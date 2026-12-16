#!/usr/bin/env python3
"""Import MP4 files from a directory into an Axionory account.

Each imported video becomes a one-post X campaign proposal waiting in
Approvals — importing publishes nothing. Run it on the server after
deploying, pointing at a folder of MP4s:

    python3 scripts/import_uploaded_videos.py \
        --db "$ECOSYSTEM_STATE_DB" \
        --email spencerawlson.spad@gmail.com \
        --site road2cissp.com \
        ~/road2cissp-videos

The eight Road to CISSP videos built Dec 15-16, 2026 have their X
captions built in (KNOWN_CAPTIONS below); any other MP4 gets a
caption from its filename. Idempotent: a file whose SHA-256 is
already imported for that website is skipped, so re-running is safe.
Use --dry-run to see what would happen without writing anything.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ventoryn import video_uploads  # noqa: E402
from ventoryn.saas import SaasConfig, SaasError, SaasStore  # noqa: E402

#: X captions for the Road to CISSP videos (Dec 15-16, 2026). The
#: website link is appended by the posting path, so it is not in the
#: caption text. Music credit included where the video uses it.
KNOWN_CAPTIONS = {
    "road2cissp-ad-48s-v4.mp4": (
        "Studying for Security+ or CISSP? Learn it hands-on: lessons "
        "plus real labs, start free, no card. $29/month, everything "
        "included. #SecurityPlus #CISSP"),
    "how-it-works-labs-ad.mp4": (
        "Not just videos. Real labs, real terminal. Start free, no "
        "card. $29/month, everything included. #SecurityPlus #CISSP "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep01-cia-triad.mp4": (
        "BitLocker = C. Hash check = I. Backups = A. Map the control "
        "to the CIA leg. #SecurityPlus "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep02-firewalls-default-deny.mp4": (
        "Allow-all isn't a firewall, it's a suggestion. Default deny, "
        "explicit allows only. #SecurityPlus "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep03-phishing-family.mp4": (
        "Phishing is a family: spear, whaling, smishing, vishing, "
        "typosquatting. CEO + wire + spoofed = BEC — verify out of "
        'band. #SecurityPlus Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep04-symmetric-vs-asymmetric.mp4": (
        "One key or two? Symmetric for bulk, asymmetric to exchange "
        "keys and sign. #SecurityPlus "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep05-mfa-factors.mp4": (
        "Two passwords is not MFA. Know, have, are — pick two "
        "categories. #SecurityPlus "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
    "ep06-hashing-encryption-encoding.mp4": (
        "Hashing, encryption, encoding — three different jobs, one "
        "exam favourite. #SecurityPlus "
        'Music: "Carefree" by Kevin MacLeod (CC BY)'),
}


def _caption_for(path: Path) -> str:
    if path.name in KNOWN_CAPTIONS:
        return KNOWN_CAPTIONS[path.name]
    words = path.stem.replace("-", " ").replace("_", " ").strip()
    return (words[:1].upper() + words[1:]) if words else "Watch this."


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="folder containing .mp4 files")
    parser.add_argument(
        "--db", default=os.environ.get("ECOSYSTEM_STATE_DB", ""),
        help="state DB path (default: $ECOSYSTEM_STATE_DB)")
    parser.add_argument("--email", required=True,
                        help="the Axionory account email that owns the videos")
    parser.add_argument("--site", required=True,
                        help="website host the videos belong to, "
                             "e.g. road2cissp.com")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be imported, write nothing")
    args = parser.parse_args(argv)

    if not args.db:
        parser.error("--db is required (or set ECOSYSTEM_STATE_DB)")
    folder = Path(args.directory).expanduser()
    files = sorted(p for p in folder.glob("*.mp4") if p.is_file())
    if not files:
        print(f"No .mp4 files in {folder}")
        return 1

    store = SaasStore(args.db)
    try:
        account = store.get_account_by_email(args.email)
        if account is None:
            print(f"No Axionory account for {args.email}")
            return 1
        site = next((s for s in store.list_sites(account["id"])
                     if (s["host"] or "").lower() == args.site.lower()
                     or args.site.lower() in (s["url"] or "").lower()), None)
        if site is None:
            print(f"{args.email} has no website matching {args.site}; "
                  f"sites: {[s['host'] for s in store.list_sites(account['id'])]}")
            return 1
        config = SaasConfig.from_env()
        directory = video_uploads.upload_dir(config)
        imported = skipped = 0
        for path in files:
            existing = store.uploaded_video_by_sha256(
                account["id"], site["id"], _sha256(path))
            if existing:
                print(f"skip (already imported): {path.name}")
                skipped += 1
                continue
            if args.dry_run:
                print(f"would import: {path.name} "
                      f"({video_uploads.human_size(path.stat().st_size)}) "
                      f"caption: {_caption_for(path)}")
                imported += 1
                continue
            try:
                with open(path, "rb") as fh:
                    result = video_uploads.save_upload(
                        store, account, site, filename=path.name,
                        content_type="video/mp4", stream=fh,
                        caption=_caption_for(path), with_link=True,
                        source="import", directory=directory)
            except SaasError as exc:
                print(f"refused: {path.name} — {exc}")
                continue
            print(f"imported: {path.name} -> Approvals "
                  f"(campaign {result['campaign']['id']})")
            imported += 1
        print(f"{'Would import' if args.dry_run else 'Imported'} "
              f"{imported}, skipped {skipped}. Nothing was posted; "
              "approve each video in Approvals to post it to X.")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
