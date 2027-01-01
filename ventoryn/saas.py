"""Axionory SaaS shell — accounts, Stripe billing, credits, sites.

This is what turns the internal Axionory dashboard into a product a
website owner can buy: a stranger signs in with Google, subscribes for
$20/month, adds their website, and Axionory works to bring that site
new paying customers.

Design rules (from the brief, do not weaken):
- Sign-in is Google OAuth only. No passwords anywhere in this module.
- Stripe keys, Google client id/secret, and the price id all come from
  the environment. Nothing secret is ever written to code, tests, or logs.
- The price is $20/month (Spencer's decision). The Stripe price id
  itself is still env (STRIPE_PRICE_ID) — the $20 price is created in
  Stripe's dashboard, and its id is pasted into env.
- Credits are the only currency agent work spends. One documented
  cost table (CREDIT_COSTS); the monthly allowance is env-configurable
  (SAAS_MONTHLY_CREDITS, default 100 — a starting number Spencer can
  change). A job with insufficient credits is refused with the balance
  shown; balances never go negative.
- Every number on the customer dashboard comes from a real source
  (Plausible, the customer Stripe webhook, or the job log). Where a
  connection is missing the value reads "unavailable" — never invented,
  never zero-filled.
- NOTHING auto-publishes or posts. No agent refunds or charges.
  Approvals stay human.
- Stdlib only for HTTP (urllib) — no new dependencies. The HTTP layer
  is injectable (urlopen=...) so tests run hermetic with fakes.
- Storage is the shared SQLite state file (the same file businesses,
  the ledger and the audit log live in when ECOSYSTEM_STATE_DB is set).
  No new database. SaasStore(":memory:") is the hermetic default used
  by create_app() when no store is passed, so importing the dashboard
  never creates a file and tests never touch disk.
- TOKENS are stored ENCRYPTED at rest (ventoryn/token_crypto.py,
  VENTORYN_TOKEN_KEY), never plaintext, never sent to the browser.
  Disconnect revokes at the provider where the provider allows it.
- TWO-FACTOR is FORCED for every account from the first sign-in:
  a session whose account has not finished TOTP setup is limited to
  the setup page. The same TOTP module (ventoryn/totp.py) serves the
  admin login and the customer sign-in — one implementation.
- ATTRIBUTION: a sale is Axionory's only where the Axionory
  signature (ventoryn/signature.py — UTM + signed vtn_ tag) reaches the
  payment. Otherwise it is unattributed revenue, never guessed.
- REVENUE PRIVACY: the per-site "show my revenue" toggle is
  respected everywhere, including admin totals (off = no dollar
  figure anywhere; the sale still counts as a verified customer).
  Revenue figures never go into logs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from core.countries import normalize_country
from ventoryn.keyed_lock import KeyedLock
from ventoryn.plans import (
    OPERATOR_GRANT_MAX_CREDITS,
    OPERATOR_GRANT_MAX_WALLET_CENTS,
    OPERATOR_GRANT_MIN_CREDITS,
    OPERATOR_GRANT_MIN_WALLET_CENTS,
    OPERATOR_GRANT_MONTHLY_CAP_CENTS,
    OPERATOR_GRANT_MONTHLY_CAP_CREDITS,
    PLAN_NAMES,
    PLANS,
    STARTER_WALLET_CREDIT_CENTS,
)
from ventoryn.signature import (make_tag, parse_tag, sign_agent_link,
                                tag_from_reference, tag_from_url)
from ventoryn.token_crypto import decrypt_token, encrypt_token, is_encrypted
from ventoryn.totp import (
    hash_backup_code,
    new_backup_codes,
    new_secret,
    verify_backup_code,
    verify_code,
)

# ---------------------------------------------------------------------------
# Configuration (environment only)
# ---------------------------------------------------------------------------

PLAN_NAME = "Axionory Growth"
PLAN_PRICE_USD = 20  # $20/month — Spencer's decision (2026-11-08).
PLAN_PRICE_LABEL = "$20/month"

#: Starting monthly credit allowance for the $20 plan. Configurable via
#: SAAS_MONTHLY_CREDITS; this default is a starting number for Spencer
#: to change, not a researched price point.
MONTHLY_CREDIT_ALLOWANCE_DEFAULT = 1000

#: What one run of each kind of agent work costs, in credits. This is
#: the starting table Spencer can change. Only "analyze" is runnable
#: through the shell today (see ventoryn/saas_routes.py); the rest are
#: priced here so the plan page and the cost table stay honest about
#: what each job will cost when it lands.
CREDIT_COSTS: dict[str, int] = {
    "analyze": 5,              # site + GEO audit of one URL
    "x_campaign": 10,          # an X campaign drafted for approval
    "geo_audit": 5,            # GEO answer-readiness audit
    "community_listening": 5,  # one listening run (Reddit, past week)
    "social_report": 5,        # social analytics report from an export
    "seo_article": 10,         # one SEO blog article draft
    "video_render": 15,        # one rendered video (script -> MP4 + SRT)
    "audience_profile": 5,     # business profile with evidence (up to 8 pages)
    "audience_discovery": 10,  # demand search across the permitted sources
}

logger = logging.getLogger(__name__)


def job_cost_label(job: dict, is_operator: bool) -> str:
    """What a job cost, honestly. The owner is never charged (jobs record
    0 credits for him), which used to make his agent work look free: show
    the job's real price with "not charged" instead of "0 credits"."""
    charged = int(job.get("credits_charged") or 0)
    if charged:
        return f"{charged} credits"
    price = CREDIT_COSTS.get(job.get("job_type", ""), 0)
    if is_operator and price:
        return f"{price} credits — not charged (owner)"
    return "0 credits"


#: Job types the shell can run: all of CREDIT_COSTS (each one wired in
#: ventoryn/site_jobs.py). A job whose server prerequisite is missing
#: (an AI key, ffmpeg) is still listed; running it explains what is
#: missing and charges nothing.
RUNNABLE_JOB_TYPES = frozenset(CREDIT_COSTS)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPES = "openid email profile"

STRIPE_API_BASE = "https://api.stripe.com/v1"
STRIPE_CHECKOUT_SESSIONS_URL = f"{STRIPE_API_BASE}/checkout/sessions"

SESSION_COOKIE = "ventoryn_session"
SESSION_TTL_DAYS = 30
OAUTH_STATE_TTL_MINUTES = 10
WEBHOOK_TIMESTAMP_TOLERANCE_S = 300


class SaasError(Exception):
    """A plain-language shell failure. Never carries a secret."""


class InsufficientCredits(SaasError):
    """A job was refused because the balance cannot cover its cost."""

    def __init__(self, cost: int, balance: int) -> None:
        super().__init__(
            f"That job costs {cost} credits and the balance is {balance}.")
        self.cost = cost
        self.balance = balance


class InsufficientWalletFunds(SaasError):
    """A wallet reservation was refused: available (balance minus
    already-reserved) cannot cover the requested hold."""

    def __init__(self, cents: int, available_cents: int) -> None:
        super().__init__(
            f"That action needs ${cents / 100:.2f} and the wallet has "
            f"${available_cents / 100:.2f} available.")
        self.cents = cents
        self.available_cents = available_cents


class PlanLimitExceeded(SaasError):
    """An action was refused because the account's plan does not
    allow one more of it (workspace, agent, campaign, seat...).
    Raised by the store itself, so no route can bypass the cap by
    calling the store directly."""


@dataclass
class SaasConfig:
    """Everything the shell reads from the environment. Empty values
    mean "not configured yet" — pages say so plainly instead of
    failing or faking it."""

    google_client_id: str = ""
    google_client_secret: str = ""
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""
    monthly_credits: int = MONTHLY_CREDIT_ALLOWANCE_DEFAULT
    base_url: str = "http://localhost:8000"
    # Other domains the app is still served on (e.g. the old one during
    # a move): sign-in returns to the domain the visitor started on.
    extra_base_urls: tuple = ()
    cookie_secure: bool = False
    #: The operator's Google email (Spencer). The operator signs in
    #: with Google like anyone else; this email is what gates the
    #: operator tools and ownership of the existing ecosystem
    #: businesses. Read from the environment (SAAS_OPERATOR_EMAIL) —
    #: never a hardcoded secret, just an email address. Empty means
    #: "no operator configured". Note: this email does NOT open
    #: /admin by itself — the admin needs its own password (below).
    operator_email: str = ""
    #: The admin password (Spencer's). /admin requires this password
    #: and nothing else — a signed-in Google session alone never
    #: opens it. Read from the environment (VENTORYN_ADMIN_PASSWORD).
    #: Empty means "no admin password configured" and login always
    #: fails (fail closed). The value is never logged or rendered.
    admin_password: str = ""
    #: Whether the operator has registered the Reddit / X OAuth apps
    #: in the developer consoles (VENTORYN_REDDIT_APP_REGISTERED /
    #: VENTORYN_X_APP_REGISTERED = "1"). Until an app is registered,
    #: that connection honestly reports "not connected — app
    #: registration needed" and no posting is possible on it.
    reddit_app_registered: bool = False
    x_app_registered: bool = False
    #: X OAuth 2.0 app credentials (VENTORYN_X_CLIENT_ID /
    #: VENTORYN_X_CLIENT_SECRET). Empty means the Connect-X flow is
    #: unavailable regardless of x_app_registered — both the flag and
    #: real credentials are required, belt-and-suspenders.
    x_client_id: str = ""
    x_client_secret: str = ""
    #: Reported (not independently verified against an official
    #: source — see docs/implementation/X_API_VERIFICATION.md), used
    #: only to size a conservative spend cap per site per calendar
    #: month. VENTORYN_X_MONTHLY_BUDGET_USD overrides.
    x_monthly_budget_usd: float = 5.0
    #: Meta (Facebook/Instagram) OAuth app credentials
    #: (VENTORYN_FACEBOOK_APP_ID / VENTORYN_FACEBOOK_APP_SECRET).
    #: One Meta app covers Facebook + Instagram. Empty means "not
    #: configured": the Facebook/Instagram adapters refuse honestly
    #: instead of failing or faking a connection.
    facebook_app_id: str = ""
    facebook_app_secret: str = ""
    #: Axionory's Shopify app credentials (VENTORYN_SHOPIFY_CLIENT_ID /
    #: VENTORYN_SHOPIFY_CLIENT_SECRET) for merchant-client store
    #: installs. One app covers every merchant store that installs
    #: it. Empty means "not configured": the Shopify connect flow
    #: refuses honestly instead of failing or faking a connection.
    #: WooCommerce needs no operator app — each merchant generates
    #: their own Read key in wp-admin.
    shopify_client_id: str = ""
    shopify_client_secret: str = ""
    #: Resend API key (VENTORYN_RESEND_API_KEY) for email newsletters.
    #: The operator's key from his Resend account — which key is his
    #: choice. Empty means "not configured": newsletter sending
    #: refuses honestly instead of failing or faking a send.
    resend_api_key: str = ""
    #: CASL identification for newsletter sending. The operator's
    #: legal sender name + postal mailing address
    #: (VENTORYN_NEWSLETTER_SENDER_NAME /
    #: VENTORYN_NEWSLETTER_POSTAL_ADDRESS) are printed in every
    #: newsletter footer. Empty postal address = sending is HARD
    #: GATED (fail closed) until the operator sets it — CASL
    #: requires a mailing address in every commercial message.
    newsletter_sender_name: str = "Axionory"
    newsletter_postal_address: str = ""
    #: Secret signing per-recipient unsubscribe links. Reuses
    #: VENTORYN_TOKEN_KEY. Empty = sending hard-gated: an
    #: unsubscribe link that cannot be verified must never ship.
    newsletter_unsubscribe_secret: str = ""
    #: Social publishing is DISABLED BY DEFAULT. The operator turns it
    #: on (VENTORYN_SOCIAL_PUBLISHING_ENABLED=1) only when the
    #: provider apps are registered, reviewed, and ready. The
    #: Facebook/Instagram approve-and-post paths read this at publish
    #: time, not import time.
    social_publishing_enabled: bool = False
    #: Meta Business Verification (VENTORYN_META_BUSINESS_VERIFIED=1).
    #: The operator sets this only once Meta's business verification
    #: (step 3) has actually cleared. Default False — fail closed:
    #: until it is set, Facebook/Instagram are `blocked` in the
    #: publishing queue, never `ready`. (Registry, 2026-11-19: step 3
    #: is pending on Spencer's legal details + document + 2FA +
    #: @axionory.com email; App Review + Full-access qualification
    #: follow.)
    meta_business_verified: bool = False
    #: X API prepaid credits (VENTORYN_X_CREDITS_AVAILABLE=1). The
    #: operator sets this only after topping up credits in
    #: console.x.com. Default False — fail closed: until it is set,
    #: X is `blocked` in the publishing queue (posts fail HTTP 402
    #: Payment Required on a zero balance). This flag is the
    #: operator's confirmation, NOT a live balance read — a channel
    #: is still never shown as working until a real post lands.
    x_credits_available: bool = False
    #: Social spend caps in USD (env-overridable). See
    #: ventoryn/social_costs.py for what they bound.
    social_daily_cap_usd: float = 10.00
    social_account_monthly_cap_usd: float = 50.00
    social_site_monthly_cap_usd: float = 25.00
    #: IndexNow key (VENTORYN_INDEXNOW_KEY) for submitting Axionory's
    #: own public pages to search engines that support the protocol
    #: (Bing, and by extension Brave Search). Empty means the key
    #: verification route and submission are both unavailable.
    indexnow_key: str = ""
    #: Axionory tiers (STRIPE_PRICE_ID_STARTER/GROWTH/PRO). Separate
    #: from stripe_price_id (the legacy $20/month flat-credit plan,
    #: unaffected). An empty value means that tier cannot be
    #: subscribed to yet — fails the same way stripe_configured does
    #: today, never silently falls back to the legacy price.
    stripe_price_id_starter: str = ""
    stripe_price_id_growth: str = ""
    stripe_price_id_pro: str = ""
    #: Wallet top-up bounds in cents (VENTORYN_WALLET_TOPUP_MIN_CENTS /
    #: _MAX_CENTS). The spec's four presets ($10/$25/$50/$100) all
    #: fall inside these; a custom amount is accepted anywhere in
    #: range, rejected outside it.
    wallet_topup_min_cents: int = 500
    wallet_topup_max_cents: int = 50000
    #: Where owner-uploaded MP4s are stored (VENTORYN_VIDEO_UPLOAD_DIR).
    #: Empty = reports/uploads/videos/ under the repo (gitignored,
    #: never served statically — owner-only route reads them back).
    video_upload_dir: str = ""

    @classmethod
    def from_env(cls, env: dict | None = None) -> "SaasConfig":
        env = os.environ if env is None else env
        try:
            monthly = int(env.get("SAAS_MONTHLY_CREDITS",
                                  MONTHLY_CREDIT_ALLOWANCE_DEFAULT))
        except ValueError:
            monthly = MONTHLY_CREDIT_ALLOWANCE_DEFAULT
        return cls(
            google_client_id=env.get("GOOGLE_CLIENT_ID", ""),
            google_client_secret=env.get("GOOGLE_CLIENT_SECRET", ""),
            stripe_secret_key=env.get("STRIPE_SECRET_KEY", ""),
            stripe_webhook_secret=env.get("STRIPE_WEBHOOK_SECRET", ""),
            stripe_price_id=env.get("STRIPE_PRICE_ID", ""),
            monthly_credits=monthly,
            base_url=env.get("SAAS_BASE_URL", "http://localhost:8000"
                             ).rstrip("/"),
            extra_base_urls=tuple(u.strip().rstrip("/") for u in
                                  env.get("SAAS_EXTRA_BASE_URLS", "").split(",")
                                  if u.strip().startswith("https://")),
            # Secure cookies whenever the site is served over HTTPS;
            # SAAS_COOKIE_SECURE=1/0 overrides.
            cookie_secure=(env.get("SAAS_COOKIE_SECURE") == "1" or (
                env.get("SAAS_COOKIE_SECURE") != "0" and
                env.get("SAAS_BASE_URL", "").lower().startswith("https://"))),
            operator_email=env.get("SAAS_OPERATOR_EMAIL", ""
                                   ).strip().lower(),
            admin_password=env.get("VENTORYN_ADMIN_PASSWORD", ""),
            reddit_app_registered=env.get(
                "VENTORYN_REDDIT_APP_REGISTERED", "") == "1",
            x_app_registered=env.get("VENTORYN_X_APP_REGISTERED", "") == "1",
            x_client_id=env.get("VENTORYN_X_CLIENT_ID", ""),
            x_client_secret=env.get("VENTORYN_X_CLIENT_SECRET", ""),
            x_monthly_budget_usd=_safe_float(
                env.get("VENTORYN_X_MONTHLY_BUDGET_USD"), 5.0),
            facebook_app_id=env.get("VENTORYN_FACEBOOK_APP_ID", ""),
            facebook_app_secret=env.get("VENTORYN_FACEBOOK_APP_SECRET", ""),
            shopify_client_id=env.get("VENTORYN_SHOPIFY_CLIENT_ID", ""),
            shopify_client_secret=env.get("VENTORYN_SHOPIFY_CLIENT_SECRET", ""),
            resend_api_key=env.get("VENTORYN_RESEND_API_KEY", ""),
            newsletter_sender_name=env.get(
                "VENTORYN_NEWSLETTER_SENDER_NAME", "Axionory").strip()
                or "Axionory",
            newsletter_postal_address=env.get(
                "VENTORYN_NEWSLETTER_POSTAL_ADDRESS", "").strip(),
            newsletter_unsubscribe_secret=env.get(
                "VENTORYN_TOKEN_KEY", ""),
            social_publishing_enabled=env.get(
                "VENTORYN_SOCIAL_PUBLISHING_ENABLED", "") == "1",
            meta_business_verified=env.get(
                "VENTORYN_META_BUSINESS_VERIFIED", "") == "1",
            x_credits_available=env.get(
                "VENTORYN_X_CREDITS_AVAILABLE", "") == "1",
            social_daily_cap_usd=_safe_float(
                env.get("VENTORYN_SOCIAL_DAILY_CAP_USD"), 10.00),
            social_account_monthly_cap_usd=_safe_float(
                env.get("VENTORYN_SOCIAL_ACCOUNT_MONTHLY_CAP_USD"), 50.00),
            social_site_monthly_cap_usd=_safe_float(
                env.get("VENTORYN_SOCIAL_SITE_MONTHLY_CAP_USD"), 25.00),
            indexnow_key=env.get("VENTORYN_INDEXNOW_KEY", ""),
            stripe_price_id_starter=env.get("STRIPE_PRICE_ID_STARTER", ""),
            stripe_price_id_growth=env.get("STRIPE_PRICE_ID_GROWTH", ""),
            stripe_price_id_pro=env.get("STRIPE_PRICE_ID_PRO", ""),
            wallet_topup_min_cents=_safe_int(
                env.get("VENTORYN_WALLET_TOPUP_MIN_CENTS"), 500),
            wallet_topup_max_cents=_safe_int(
                env.get("VENTORYN_WALLET_TOPUP_MAX_CENTS"), 50000),
            video_upload_dir=env.get("VENTORYN_VIDEO_UPLOAD_DIR", "").strip(),
        )

    def app_registered(self, kind: str) -> bool:
        """True when the operator has registered the OAuth app for a
        posting provider. Plausible and Stripe need no app
        registration (API key / webhook secret), so they are always
        "registered"."""
        if kind == "reddit":
            return self.reddit_app_registered
        if kind == "x":
            return self.x_app_registered
        if kind in ("facebook", "instagram"):
            # One Meta app covers Facebook + Instagram; "registered"
            # here means the app id + secret are configured. Business
            # Verification + App Review are the further Meta gates —
            # see docs/implementation/META_APPROVAL_STEPS.md.
            return self.facebook_configured
        if kind == "shopify":
            # One Shopify app covers every merchant store that
            # installs it; "registered" means the client id + secret
            # are configured. The merchant's install is the further
            # step — no App Store review for a custom app.
            return self.shopify_configured
        return True

    @property
    def admin_configured(self) -> bool:
        """True only when an admin password is set. Unset means the
        admin login always fails — fail closed, never open."""
        return bool(self.admin_password)

    def is_operator(self, email: str | None) -> bool:
        """True when this Google email is the operator's. Case- and
        whitespace-insensitive; False when no operator is configured."""
        return bool(self.operator_email and email and
                    email.strip().lower() == self.operator_email)

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def stripe_configured(self) -> bool:
        return bool(self.stripe_secret_key and self.stripe_price_id)

    def tier_price_id(self, plan: str) -> str:
        """The Stripe price ID for an Axionory tier ('starter' /
        'growth' / 'pro'), or '' when unknown or not yet configured."""
        return {
            "starter": self.stripe_price_id_starter,
            "growth": self.stripe_price_id_growth,
            "pro": self.stripe_price_id_pro,
        }.get(plan, "")

    def base_url_for_host(self, host: str | None) -> str:
        """The configured base URL whose host matches the request's —
        never a URL built from the request itself; anything unknown
        falls back to the main base URL."""
        host = (host or "").strip().lower()
        for url in (self.base_url, *self.extra_base_urls):
            if urllib.parse.urlparse(url).netloc.lower() == host:
                return url
        return self.base_url

    def google_redirect_uri_for(self, host: str | None) -> str:
        return f"{self.base_url_for_host(host)}/account/auth/google/callback"

    @property
    def google_redirect_uri(self) -> str:
        return f"{self.base_url}/account/auth/google/callback"

    @property
    def x_redirect_uri(self) -> str:
        return f"{self.base_url}/account/auth/x/callback"

    @property
    def x_oauth_configured(self) -> bool:
        return bool(self.x_client_id and self.x_client_secret)

    @property
    def facebook_configured(self) -> bool:
        """True only when the Meta (Facebook/Instagram) app
        credentials are set. Empty means "not configured"."""
        return bool(self.facebook_app_id and self.facebook_app_secret)

    @property
    def shopify_configured(self) -> bool:
        """True only when Axionory's Shopify app credentials are set.
        Empty means "not configured"."""
        return bool(self.shopify_client_id and self.shopify_client_secret)

    @property
    def resend_configured(self) -> bool:
        """True only when the operator's Resend API key is set. Empty
        means "not configured" — newsletter sending refuses honestly
        instead of failing or faking a send."""
        return bool(self.resend_api_key and self.resend_api_key.strip())

    @property
    def newsletter_casl_configured(self) -> bool:
        """True only when CASL identification + unsubscribe signing
        are configured: postal mailing address, sender name, and
        the unsubscribe-link secret. False = newsletter sending is
        hard-gated (drafting still works)."""
        return bool(self.newsletter_postal_address.strip()
                    and self.newsletter_sender_name.strip()
                    and self.newsletter_unsubscribe_secret.strip())


def default_saas_db_path() -> Path | None:
    """The shared state file when ECOSYSTEM_STATE_DB is set, else None
    (the caller falls back to an in-memory store — same rule as the
    businesses, ledger and audit log, so a dashboard without a
    configured state file never writes one into the tree)."""
    shared = os.environ.get("ECOSYSTEM_STATE_DB")
    return Path(shared) if shared else None


# ---------------------------------------------------------------------------
# Site URL validation — same rule as analyze (http/https only), plus the
# localhost / private-address rejection the shell needs for customer
# sites. A bare domain works: https:// is added when no scheme is
# present. A URL that fails here is never fetched and never stored.
# ---------------------------------------------------------------------------

def _normalize_scheme(raw: str) -> str:
    """A bare domain works: prepend https:// when no scheme is
    present, after trimming whitespace."""
    url = raw.strip()
    if "://" not in url:
        url = "https://" + url
    return url


def validate_site_url(value: str) -> str:
    """Normalize a customer website URL or raise ValueError with a
    plain-language reason. Rejects empty input, non-URLs, non-http(s)
    schemes, and localhost / private / link-local hosts."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Enter a website URL, e.g. example.com")
    raw = _normalize_scheme(raw)
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "That is not a website URL — try a domain like example.com")
    host = (parsed.hostname or "").lower()
    if host in ("localhost", ""):
        raise ValueError("Local addresses are not websites — use a public URL")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is None:
        # A domain name: letters, digits, hyphens and dots, with at
        # least one dot — so "not a url" is rejected instead of
        # being stored as a site.
        if ("." not in host
                or not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?",
                                    host)
                or ".." in host):
            raise ValueError(
                "That is not a website URL — try a domain like example.com")
    if ip is not None and (ip.is_private or ip.is_loopback
                           or ip.is_link_local or ip.is_reserved
                           or ip.is_multicast):
        raise ValueError("That address is not a public website")
    if host.endswith((".localhost", ".local", ".internal", ".lan")):
        raise ValueError("That address is not a public website")
    path = parsed.path or ""
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/") or \
        f"{parsed.scheme}://{parsed.netloc}"


def slug_for_url(url: str) -> str:
    """Filesystem-safe slug for a site URL (matches the analyze report
    naming: reports/analyze_<host>_<date>.md)."""
    host = urlparse(url).netloc.lower()
    return "".join(c if c.isalnum() else "-" for c in host).strip("-") or "site"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _new_id() -> str:
    return secrets.token_hex(12)


def _safe_float(raw: str | None, default: float) -> float:
    try:
        return float(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _safe_int(raw: str | None, default: int) -> int:
    try:
        return int(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

# ---------------------------------------------------------------------------
# Store — SQLite tables in the shared state file (same pattern as
# core/state_store.py: one connection, a lock, WAL, CREATE TABLE IF NOT
# EXISTS). Secrets are stored only where the feature needs them
# (a site's Plausible API key / Stripe webhook secret, needed to call
# those services on the customer's behalf) and are never returned by
# any read method, never logged, and never rendered into a page.
# ---------------------------------------------------------------------------

_SAAS_SCHEMA = """
CREATE TABLE IF NOT EXISTS saas_accounts (
    id TEXT PRIMARY KEY,
    google_sub TEXT UNIQUE NOT NULL,
    email TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    stripe_customer_id TEXT,
    stripe_subscription_id TEXT,
    subscription_status TEXT NOT NULL DEFAULT 'none',
    current_period_end TEXT,
    credits_balance INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS saas_sessions (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_oauth_states (
    state TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_sites (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    url TEXT NOT NULL,
    host TEXT NOT NULL,
    country TEXT NOT NULL DEFAULT 'ca',
    language TEXT NOT NULL DEFAULT 'en',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_connections (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'not_connected',
    note TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    UNIQUE(site_id, kind)
);
CREATE TABLE IF NOT EXISTS saas_jobs (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    job_type TEXT NOT NULL,
    credits_charged INTEGER NOT NULL,
    status TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_credit_ledger (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_conversions (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'usd',
    source TEXT NOT NULL,
    stripe_event_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_stripe_events (
    event_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_stripe_refunds (
    refund_id TEXT PRIMARY KEY,
    payment_intent_id TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_admin_sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_activity (
    account_id TEXT PRIMARY KEY,
    last_seen_at TEXT NOT NULL,
    last_action TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS saas_activity_events (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_signatures (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    action_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    job_id TEXT NOT NULL DEFAULT '',
    target_url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_admin_attempts (
    key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS saas_admin_totp (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    secret_encrypted TEXT NOT NULL DEFAULT '',
    salt TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0,
    backup_hashes TEXT NOT NULL DEFAULT '[]',
    pending_secret TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS saas_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS saas_connection_oauth_states (
    state TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    code_verifier TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_alert_reads (
    account_id TEXT NOT NULL,
    alert_key TEXT NOT NULL,
    read_at TEXT NOT NULL,
    PRIMARY KEY (account_id, alert_key)
);
CREATE TABLE IF NOT EXISTS saas_campaigns (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'x',
    days INTEGER NOT NULL,
    posts_per_day REAL NOT NULL,
    with_link INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'proposed',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS saas_social_drafts (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    link_url TEXT NOT NULL DEFAULT '',
    signature_tag TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    tweet_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS saas_competitors (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_competitor_findings (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    competitor_id TEXT NOT NULL DEFAULT '',
    competitor TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_publishing_queue (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    draft_id TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    enqueued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_x_post_log (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    draft_id TEXT NOT NULL,
    cost_usd_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_newsletters (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    body_text TEXT NOT NULL DEFAULT '',
    sections_json TEXT NOT NULL DEFAULT '[]',
    from_email TEXT NOT NULL DEFAULT '',
    recipients_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    resend_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT NOT NULL DEFAULT '',
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS saas_newsletter_sends (
    id TEXT PRIMARY KEY,
    newsletter_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    status TEXT NOT NULL,
    resend_id TEXT NOT NULL DEFAULT '',
    recipient_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_newsletter_subscribers (
    site_id TEXT NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'consented',
    consent_source TEXT NOT NULL DEFAULT '',
    consent_at TEXT,
    unsubscribed_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (site_id, email)
);
CREATE TABLE IF NOT EXISTS saas_newsletter_consent_log (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    email TEXT NOT NULL,
    event TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    recorded_by TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_newsletter_recipient_sends (
    newsletter_id TEXT NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    resend_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (newsletter_id, email)
);
CREATE TABLE IF NOT EXISTS saas_meta_deletions (
    code TEXT PRIMARY KEY,
    removed INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_tiktok_posts (
    id TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    publish_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    privacy TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    fail_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_video_reviews (
    job_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    status TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_uploaded_videos (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    original_name TEXT NOT NULL DEFAULT '',
    stored_name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    content_type TEXT NOT NULL DEFAULT 'video/mp4',
    sha256 TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'upload',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_video_ad_jobs (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    script_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    provider_status TEXT NOT NULL DEFAULT 'awaiting_provider',
    provider_job_id TEXT NOT NULL DEFAULT '',
    video_url TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_media_spend (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    job_ref TEXT NOT NULL DEFAULT '',
    units REAL NOT NULL,
    unit TEXT NOT NULL,
    amount_usd REAL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_social_spend (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    draft_id TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_workspaces (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_wallet_ledger (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    delta_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_wallet_reservations (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    cents INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'held',
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    settled_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS saas_wallet_topups (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    payment_intent_id TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    refunded_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_operator_grants (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    unit TEXT NOT NULL,
    amount INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    last_granted_month TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'operator',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_usage_events (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',
    site_id TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    campaign_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    provider_cost_cents INTEGER NOT NULL DEFAULT 0,
    customer_charge_cents INTEGER,
    pricing_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS founding_waitlist (
    email TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'landing'
);
"""

#: Columns added to tables that already exist on a deployed state
#: file. __init__ adds each one that is missing (CREATE TABLE IF NOT
#: EXISTS cannot add a column to an existing table). Never remove an
#: entry from this list.
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # Per-website video settings: the ElevenLabs voice and the HeyGen
    # presenter for that website's videos ("" = server default,
    # "none" = no presenter for this website).
    ("saas_sites", "video_voice_id", "TEXT NOT NULL DEFAULT ''"),
    ("saas_sites", "video_avatar_id", "TEXT NOT NULL DEFAULT ''"),
    # Campaigns: drafts belong to a campaign, get a posting date when
    # the owner approves it, and keep a note when a post is held.
    ("saas_social_drafts", "campaign_id", "TEXT NOT NULL DEFAULT ''"),
    ("saas_social_drafts", "scheduled_for", "TEXT NOT NULL DEFAULT ''"),
    ("saas_social_drafts", "note", "TEXT NOT NULL DEFAULT ''"),
    # Autopilot: the agents work on every website by default (1);
    # the owner can turn it off per website (0).
    ("saas_sites", "autopilot", "INTEGER NOT NULL DEFAULT 1"),
    ("saas_accounts", "totp_secret", "TEXT NOT NULL DEFAULT ''"),
    ("saas_accounts", "totp_salt", "TEXT NOT NULL DEFAULT ''"),
    ("saas_accounts", "totp_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "totp_backup_hashes", "TEXT NOT NULL DEFAULT '[]'"),
    ("saas_accounts", "totp_pending_secret", "TEXT NOT NULL DEFAULT ''"),
    ("saas_accounts", "posting_paused", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "ad_measurement_opt_out", "INTEGER NOT NULL DEFAULT 0"),
    # Revenue privacy is THREE SEPARATE settings (consolidated brief
    # §7 + the attribution reference): revenue_show = dollar amounts;
    # count_show = the paying-customer count; details_show = the
    # per-sale detail rows (which campaign, when, attribution state).
    # Revenue is private by default (OFF); the count and the details
    # are shown by default (ON). Either way the sale is still
    # recorded and still counts as a verified customer internally.
    ("saas_sites", "revenue_show", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_sites", "count_show", "INTEGER NOT NULL DEFAULT 1"),
    ("saas_sites", "details_show", "INTEGER NOT NULL DEFAULT 1"),
    ("saas_sessions", "totp_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_admin_sessions", "totp_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_conversions", "attribution", "TEXT NOT NULL DEFAULT 'unattributed'"),
    ("saas_conversions", "signature_tag", "TEXT NOT NULL DEFAULT ''"),
    ("saas_conversions", "action_id", "TEXT NOT NULL DEFAULT ''"),
    ("saas_conversions", "stripe_customer_id", "TEXT NOT NULL DEFAULT ''"),
    ("saas_conversions", "customer_email", "TEXT NOT NULL DEFAULT ''"),
    # Test/live separation + refund/dispute reconciliation (the
    # pilot's customer-acquisition count must never be inflated by
    # Stripe test-mode noise, and must drop a sale that is later
    # refunded or lost in a dispute). Existing rows default to
    # livemode=1 (counted) — they predate any live Stripe proof, so
    # there is no real data to reclassify; manual (owner-recorded)
    # sales are never Stripe events and always stay livemode=1.
    ("saas_conversions", "livemode", "INTEGER NOT NULL DEFAULT 1"),
    ("saas_conversions", "payment_intent_id", "TEXT NOT NULL DEFAULT ''"),
    ("saas_conversions", "refunded_at", "TEXT NOT NULL DEFAULT ''"),
    ("saas_conversions", "refunded_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_wallet_topups", "refunded_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_conversions", "disputed_at", "TEXT NOT NULL DEFAULT ''"),
    # Axionory tiers (Starter/Growth/Pro): '' means the legacy
    # $20/month flat-credit plan, untouched and unaffected by any of
    # this. A non-empty plan buys access only — its AI usage is
    # 100% wallet-funded, never included credits (see plans.py).
    ("saas_accounts", "plan", "TEXT NOT NULL DEFAULT ''"),
    ("saas_accounts", "wallet_balance_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "wallet_reserved_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "starter_credit_granted", "INTEGER NOT NULL DEFAULT 0"),
    # Workspaces are new: existing single-account-per-site accounts
    # get exactly one workspace, created lazily (ensure_workspace),
    # not backfilled in bulk.
    ("saas_sites", "workspace_id", "TEXT NOT NULL DEFAULT ''"),
    # Auto-topup: explicit opt-in only (auto_topup_enabled starts 0).
    # The monthly cap is enforced against auto_topup_spent_this_month
    # by needs_auto_topup's caller, reset when the tracked month
    # rolls over (auto_topup_month, 'YYYY-MM'). NOTE: these columns
    # configure WHEN a top-up should happen; actually charging a
    # saved payment method off-session is not implemented yet (needs
    # the Phase 6 payment-method-on-file work) — see plans.py.
    ("saas_accounts", "auto_topup_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "auto_topup_threshold_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "auto_topup_amount_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "auto_topup_monthly_cap_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "auto_topup_spent_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("saas_accounts", "auto_topup_month", "TEXT NOT NULL DEFAULT ''"),
    # Axionory Phase 5 (pricing engine): a wallet-funded job's
    # reservation id, so expire_stale_jobs can resolve a reservation
    # orphaned by a mid-job server restart. '' for every legacy
    # (credits-charged) job — it never reserves a wallet hold.
    ("saas_jobs", "wallet_reservation_id", "TEXT NOT NULL DEFAULT ''"),
    # Owner-uploaded MP4s (ventoryn/video_uploads.py): a social draft
    # may carry one uploaded video; '' = a plain text/link draft.
    ("saas_social_drafts", "uploaded_video_id", "TEXT NOT NULL DEFAULT ''"),
)

#: Admin login rate limit: this many wrong guesses lock the login
#: for this long. The lockout key is the client address (or "unknown"
#: when the app cannot see one).
ADMIN_LOGIN_MAX_FAILURES = 5
ADMIN_LOGIN_LOCKOUT_MINUTES = 15

#: The admin session cookie (password login for /admin — separate
#: from the Google sign-in session). 24 hours, sliding: every valid
#: check extends it.
ADMIN_SESSION_COOKIE = "ventoryn_admin"
ADMIN_SESSION_TTL_HOURS = 24

#: "Live now" window on /admin: an account counts as live when it
#: was last seen within this many minutes. Stated on the page.
LIVE_WINDOW_MINUTES = 5

#: Connection kinds every site gets at onboarding. The note is what the
#: customer sees before they connect anything — it must never claim a
#: connection that does not exist.
DEFAULT_CONNECTIONS = (
    ("reddit", "not_connected",
     "Not connected — a Reddit app registration is needed before "
     "Axionory can post or reply as you."),
    ("x", "not_connected",
     "Not connected — an X app registration is needed before "
     "Axionory can post or reply as you."),
    ("facebook", "not_connected",
     "Not connected — a Meta app registration is needed before "
     "Axionory can post to your Page."),
    ("instagram", "not_connected",
     "Not connected — a Meta app registration is needed before "
     "Axionory can post to your Business account."),
    ("plausible", "not_connected",
     "Not connected — add your Plausible site domain and API key to "
     "see real visitors here."),
    ("stripe_sales", "not_connected",
     "Not connected — point your Stripe webhook at the URL below to "
     "see real paying customers here."),
    ("tiktok", "not_connected",
     "Not connected — connect the TikTok account this website's "
     "approved videos are posted to."),
    ("shopify", "not_connected",
     "Not connected — a Shopify app registration is needed before "
     "Axionory can read your store's orders and revenue."),
    ("woocommerce", "not_connected",
     "Not connected — connect your WooCommerce store so Axionory "
     "can read its orders and revenue."),
)

#: Secret fields inside a connection's detail JSON. Never returned by
#: get_connections(), never logged, never rendered.
_SECRET_DETAIL_KEYS = frozenset({"api_key", "webhook_secret",
                                 "access_token", "refresh_token",
                                 "consumer_key", "consumer_secret"})

#: Minimum OAuth / API scopes requested for each connection. The
#: Connect screen shows these in plain words (see
#: CONNECTION_CONSENT) and the tests assert the strings.
CONNECTION_SCOPES: dict[str, str] = {
    # Reddit OAuth: post + reply, read the identity the post goes
    # out under. Never DMs, never account settings.
    "reddit": "submit read identity",
    # X OAuth 2.0: post + read + upload media for a video post the
    # owner approved (media.write). Never DMs (X has no DM scope in
    # the free tier and Axionory never asks for it). A connection made
    # before media.write was added must be reconnected once before a
    # video can post; text posts keep working on the old grant.
    "x": "tweet.read tweet.write users.read media.write offline.access",
    # Facebook: list Pages, read engagement, publish to a Page.
    # No comment/reply permission — the pilot posts only.
    "facebook": "pages_show_list pages_read_engagement pages_manage_posts",
    # Instagram: read the Business account, publish to it. No DM or
    # messaging scope — Axionory never asks for it.
    "instagram": ("instagram_basic instagram_content_publish pages_show_list "
                  "pages_read_engagement business_management"),
    # Plausible API key: read-only stats for the site.
    "plausible": "stats:read",
    # Stripe sales: the customer's own webhook — read payments only.
    # Axionory never charges or refunds through it.
    "stripe_sales": "read payments",
    # TikTok Login Kit + Content Posting API: who you are, post a
    # video you approved, or send it to your TikTok inbox as a draft.
    "tiktok": "user.info.basic video.publish video.upload",
    # Shopify: read-only order/revenue data. No write scope is ever
    # requested — no order creation, refunds, product edits, charges.
    "shopify": "read_orders read_products read_customers",
    # WooCommerce: a Read key reads orders, products, customers.
    # A Write key is never asked for.
    "woocommerce": "Read (orders, products, customers)",
}

#: Plain-words consent text shown on each Connect screen: exactly
#: what Axionory can do as the customer, and what it cannot do.
CONNECTION_CONSENT: dict[str, str] = {
    "reddit": ("Axionory can post and reply on Reddit as you, and read "
               "your Reddit identity so replies go out under your name. "
               "It cannot send direct messages, change your account "
               "settings, or do anything else on Reddit. Nothing is "
               "published without your approval first."),
    "x": ("Axionory can post and reply on X as you, and upload a "
          "video you approved so it can attach to that post. It cannot send "
          "direct messages, change your account settings, or do "
          "anything else on X. Nothing is published without your "
          "approval first. X's API is paid and rate-limited, so "
          "posting on X is slower and may cost extra."),
    "facebook": ("Axionory can publish posts to your Facebook Page "
                 "as you. It cannot send direct messages, change your "
                 "Page settings, or do anything else on Facebook. "
                 "Nothing is published without your approval first. "
                 "Posting to a customer's Page needs Meta's Business "
                 "Verification + App Review first — until that clears, "
                 "connecting works only for the operator's own Pages."),
    "instagram": ("Axionory can publish posts to your Instagram "
                  "Business account as you. It cannot send direct "
                  "messages or do anything else on Instagram. Nothing "
                  "is published without your approval first. Caption "
                  "links are plain text, not clickable — the link in "
                  "a post is not tappable. Posting needs Meta's "
                  "Business Verification + App Review first."),
    "plausible": ("Axionory can read visitor counts for your site from "
                  "Plausible. It cannot change your Plausible account "
                  "or see any other site on it."),
    "stripe_sales": ("Axionory can read payments on your Stripe account "
                     "so it can count paying customers. It cannot charge "
                     "a card, refund a payment, or change anything in "
                     "your Stripe account."),
    "tiktok": ("Axionory can read your TikTok name and post videos you "
               "approved to your TikTok account, or send them to your "
               "TikTok inbox as drafts. It cannot read your messages, "
               "comment, follow, or change your account. Every post is "
               "set up and confirmed by you on the posting screen."),
    "shopify": ("Axionory can read orders, products, and customers "
                "from your Shopify store so it can show what your "
                "advertising earned and what each customer cost. It "
                "cannot create or change an order, refund a payment, "
                "edit a product, or charge anything. Read-only, always."),
    "woocommerce": ("Axionory can read orders, products, and "
                    "customers from your WooCommerce store so it can "
                    "show what your advertising earned and what each "
                    "customer cost. It cannot create or change an "
                    "order, refund a payment, edit a product, or "
                    "charge anything. Read-only, always."),
}

#: Kinds whose connection needs the operator to register an OAuth
#: app in the provider's developer console first (Spencer's step).
#: Until then the connection honestly says so and cannot be used.
APP_REGISTRATION_KINDS = frozenset({"reddit", "x", "facebook", "instagram",
                                    "shopify"})

#: What happens to the provider token on Disconnect, per kind.
#: reddit/x are revoked by an HTTP call to the provider (see
#: revoke_provider_token); plausible keys and Stripe webhook secrets
#: have no provider revoke API, so the token is deleted here and the
#: customer is told to remove it in the provider's dashboard.
CONNECTION_REVOKE_NOTE: dict[str, str] = {
    "reddit": "The Reddit token is revoked at Reddit when you disconnect.",
    "tiktok": "The TikTok token is revoked at TikTok when you disconnect.",
    "x": "The X token is revoked at X when you disconnect.",
    "facebook": ("Meta has no API to revoke a Page token — remove "
                 "Axionory in your Facebook Settings > Business "
                 "integrations after disconnecting."),
    "instagram": ("Meta has no API to revoke an Instagram token — "
                  "remove Axionory in your Facebook Settings > Business "
                  "integrations after disconnecting."),
    "plausible": ("Plausible has no API to delete a key — remove this "
                  "key in your Plausible dashboard after disconnecting."),
    "stripe_sales": ("Remove the webhook endpoint in your Stripe "
                     "dashboard after disconnecting."),
    "shopify": ("The Shopify token is revoked at Shopify when you "
                "disconnect. If that did not confirm, remove the app "
                "in your Shopify admin under Settings > Apps and sales "
                "channels."),
    "woocommerce": ("WooCommerce has no API to delete a key — remove "
                    "this key in your WordPress admin under WooCommerce "
                    "→ Settings → Advanced → REST API after "
                    "disconnecting."),
}


class SaasStore:
    """All SaaS state. db_path is a file path, or ":memory:" for the
    hermetic default (tests and plain create_app()).

    `token_key` is the encryption key for stored OAuth/API tokens
    (VENTORYN_TOKEN_KEY). When it is None the environment is read.
    When no key is configured at all, a FILE store refuses to store
    a token (fail closed — a token is never written in plaintext);
    an in-memory store uses an ephemeral key, which is safe because
    nothing in it survives the process."""

    def __init__(self, db_path: str | Path = ":memory:",
                 token_key: str | None = None) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        env_key = os.environ.get("VENTORYN_TOKEN_KEY", "")
        self._token_key = token_key if token_key is not None else (
            env_key or None)
        if self._token_key is None and self.db_path == ":memory:":
            self._token_key = secrets.token_hex(32)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False,
                                     timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SAAS_SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Add columns that newer code needs to tables that already
        exist on a deployed state file."""
        for table, column, ddl in _MIGRATIONS:
            have = {r[1] for r in self._conn.execute(
                f"PRAGMA table_info({table})")}
            if column not in have:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _encrypt_secret(self, value: str) -> str:
        """Encrypt one token value. Raises SaasError (fail closed)
        when no encryption key is configured for a file store."""
        if self._token_key is None:
            raise SaasError(
                "Token encryption is not configured — the operator must "
                "set VENTORYN_TOKEN_KEY before a token can be stored. "
                "Nothing was saved.")
        return encrypt_token(value, key=self._token_key)

    def _decrypt_secret(self, stored: str) -> str:
        if not stored:
            return ""
        if is_encrypted(stored):
            if self._token_key is None:
                raise SaasError(
                    "Token encryption is not configured — the stored "
                    "token cannot be read.")
            return decrypt_token(stored, key=self._token_key)
        # A legacy plaintext value (written before encryption landed):
        # readable, but never written again.
        return stored

    def _encrypt_detail(self, detail: dict) -> dict:
        """Encrypt the secret fields of a connection detail dict."""
        out = dict(detail)
        for key in _SECRET_DETAIL_KEYS:
            if out.get(key):
                out[key] = self._encrypt_secret(str(out[key]))
        return out

    def _decrypt_detail(self, detail: dict) -> dict:
        out = dict(detail)
        for key in _SECRET_DETAIL_KEYS:
            if out.get(key):
                out[key] = self._decrypt_secret(str(out[key]))
        return out

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- accounts ------------------------------------------------------------
    def create_account(self, google_sub: str, email: str,
                       name: str = "") -> dict:
        now = _iso(_now())
        account_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_accounts (id, google_sub, email, name,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (account_id, google_sub, email, name, now))
        return self.get_account(account_id)

    def get_account(self, account_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_accounts WHERE id = ?",
                (account_id,)).fetchone()
        return _row_dict(row) if row else None

    def get_account_by_sub(self, google_sub: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_accounts WHERE google_sub = ?",
                (google_sub,)).fetchone()
        return _row_dict(row) if row else None

    def get_account_by_email(self, email: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_accounts WHERE lower(email) = ?",
                ((email or "").strip().lower(),)).fetchone()
        return _row_dict(row) if row else None

    def get_account_by_stripe_customer(self, customer_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_accounts WHERE stripe_customer_id = ?",
                (customer_id,)).fetchone()
        return _row_dict(row) if row else None

    def get_account_by_subscription(self, subscription_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_accounts WHERE stripe_subscription_id = ?",
                (subscription_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_accounts(self) -> list[dict]:
        """Every account on the platform, oldest first. Operator-only
        data — the /admin pages are the only caller; a customer's own
        pages never list other accounts."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_accounts ORDER BY created_at"
                ).fetchall()
        return [_row_dict(r) for r in rows]

    def set_stripe_customer(self, account_id: str, customer_id: str,
                            subscription_id: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET stripe_customer_id = ?,"
                " stripe_subscription_id = COALESCE(?, stripe_subscription_id)"
                " WHERE id = ?",
                (customer_id, subscription_id, account_id))

    def set_subscription(self, account_id: str, status: str,
                         subscription_id: str | None = None,
                         current_period_end: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET subscription_status = ?,"
                " stripe_subscription_id = COALESCE(?, stripe_subscription_id),"
                " current_period_end = COALESCE(?, current_period_end)"
                " WHERE id = ?",
                (status, subscription_id, current_period_end, account_id))

    def set_ad_measurement_opt_out(self, account_id: str, opt_out: bool) -> None:
        """Opt out of sending this account's sign-up/payment events to
        Meta (ventoryn/meta_capi.py)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET ad_measurement_opt_out = ? WHERE id = ?",
                (1 if opt_out else 0, account_id))

    def set_plan(self, account_id: str, plan: str) -> None:
        """Set an account's Axionory tier ('starter'/'growth'/'pro').
        Never called for the legacy plan — that account simply keeps
        plan == ''."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET plan = ? WHERE id = ?",
                (plan, account_id))

    # -- founding customer waitlist (free registration) ----------------
    def add_waitlist_entry(self, email: str,
                           source: str = "landing") -> dict:
        """Record one free-waitlist email (lowercased, unique). A repeat
        submission is a no-op — the existing entry comes back unchanged
        (the route tells the visitor they are already registered).
        Nothing is charged and no email is sent; this is registration
        only, separate from the $20/month subscription."""
        email = email.strip().lower()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO founding_waitlist"
                " (email, created_at, source) VALUES (?, ?, ?)",
                (email, now, source))
        return self.waitlist_entry(email)

    def waitlist_entry(self, email: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM founding_waitlist WHERE email = ?",
                (email.strip().lower(),)).fetchone()
        return _row_dict(row) if row else None

    def list_waitlist_entries(self) -> list[dict]:
        """Every waitlist email, oldest first. Operator-only data — no
        customer page lists it."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM founding_waitlist ORDER BY created_at"
                ).fetchall()
        return [_row_dict(r) for r in rows]

    # -- sessions ------------------------------------------------------------
    def create_session(self, account_id: str) -> str:
        token = secrets.token_urlsafe(32)
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_sessions (token_hash, account_id,"
                " created_at, expires_at) VALUES (?, ?, ?, ?)",
                (_hash_token(token), account_id, _iso(now),
                 _iso(now + timedelta(days=SESSION_TTL_DAYS))))
        return token

    def get_account_by_session(self, token: str) -> dict | None:
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT a.* FROM saas_accounts a JOIN saas_sessions s"
                " ON s.account_id = a.id WHERE s.token_hash = ?"
                " AND s.expires_at > ?",
                (_hash_token(token), _iso(_now()))).fetchone()
        return _row_dict(row) if row else None

    def delete_session(self, token: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM saas_sessions WHERE token_hash = ?",
                               (_hash_token(token),))

    def get_session(self, token: str) -> dict | None:
        """The session row for a token (account id, 2FA-verified
        flag, expiry) — the zero-trust check: every request validates
        the session server-side, expiry enforced, a deleted session
        is rejected on the next request."""
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_sessions WHERE token_hash = ?",
                (_hash_token(token),)).fetchone()
        return _row_dict(row) if row else None

    def mark_session_totp_verified(self, token: str) -> None:
        """Mark a session as having passed 2FA (code or backup code).
        A session that has not passed is limited to the 2FA setup /
        verify page — it opens no product page."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sessions SET totp_verified = 1"
                " WHERE token_hash = ?", (_hash_token(token),))

    # -- two-factor: customer accounts -------------------------------------
    # One TOTP implementation (ventoryn/totp.py) shared with the admin
    # login. The secret is stored ENCRYPTED; backup codes are stored
    # only as salted hashes. Setup is a two-step flow: the secret is
    # generated into totp_pending_secret, and only moves to
    # totp_secret (enabled) once the customer proves it by entering
    # a correct code.
    def begin_totp_setup(self, account_id: str) -> dict:
        """Start (or restart) TOTP setup: a fresh secret + fresh
        backup codes. Returns the PLAINTEXT secret and codes — the
        caller shows them ONCE on the setup page and never stores
        them in plaintext."""
        secret = new_secret()
        salt = secrets.token_hex(8)
        codes = new_backup_codes()
        hashes = [hash_backup_code(c, salt) for c in codes]
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET totp_pending_secret = ?,"
                " totp_salt = ?, totp_backup_hashes = ? WHERE id = ?",
                (self._encrypt_secret(secret), salt, json.dumps(hashes),
                 account_id))
        return {"secret": secret, "backup_codes": codes}

    def totp_state(self, account_id: str) -> dict:
        """{"enabled": bool, "has_pending": bool} — whether the
        account has finished 2FA setup, and whether a setup is in
        progress."""
        account = self.get_account(account_id)
        if not account:
            return {"enabled": False, "has_pending": False}
        return {"enabled": bool(account.get("totp_enabled")),
                "has_pending": bool(account.get("totp_pending_secret"))}

    def get_totp_pending_secret(self, account_id: str) -> str:
        """The PLAINTEXT pending secret for a setup in progress (so
        the setup page can re-show its QR code if the customer
        navigates away mid-setup). Empty when no setup is pending."""
        account = self.get_account(account_id)
        if not account or not account.get("totp_pending_secret"):
            return ""
        try:
            return self._decrypt_secret(account["totp_pending_secret"])
        except SaasError:
            return ""

    def confirm_totp_setup(self, account_id: str, code: str) -> bool:
        """Complete setup: the code must match the pending secret.
        On success the secret becomes active, 2FA is enabled, and
        the pending secret is cleared. Returns False (setup stays
        pending) on a wrong code."""
        account = self.get_account(account_id)
        if not account or not account.get("totp_pending_secret"):
            return False
        try:
            secret = self._decrypt_secret(account["totp_pending_secret"])
        except SaasError:
            return False
        if not verify_code(secret, code):
            return False
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET totp_secret = ?,"
                " totp_pending_secret = '', totp_enabled = 1 WHERE id = ?",
                (account["totp_pending_secret"], account_id))
        return True

    def verify_totp_code(self, account_id: str, code: str) -> bool:
        """True for a valid current TOTP code for the account's
        ACTIVE secret. Backup codes are NOT accepted here — use
        consume_backup_code for those."""
        account = self.get_account(account_id)
        if not account or not account.get("totp_enabled"):
            return False
        if not account.get("totp_secret"):
            return False
        try:
            secret = self._decrypt_secret(account["totp_secret"])
        except SaasError:
            return False
        return verify_code(secret, code)

    def consume_backup_code(self, account_id: str, code: str) -> bool:
        """True (and the code is burned — it can never work again)
        when `code` is one of the account's unused backup codes."""
        account = self.get_account(account_id)
        if not account or not account.get("totp_backup_hashes"):
            return False
        try:
            stored = json.loads(account["totp_backup_hashes"])
        except (ValueError, TypeError):
            return False
        hit = verify_backup_code(code, account.get("totp_salt") or "", stored)
        if hit is None:
            return False
        stored = [h for h in stored if h != hit]
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET totp_backup_hashes = ? WHERE id = ?",
                (json.dumps(stored), account_id))
        return True

    def regenerate_backup_codes(self, account_id: str) -> list[str]:
        """Generate a FRESH set of backup codes (replacing any
        existing ones) and return the plaintext codes — the caller
        shows them ONCE (on the setup-success page) and never stores
        them in plaintext. Used right after a successful setup, so
        the codes the customer saves are the ones that work."""
        codes = new_backup_codes()
        salt = secrets.token_hex(8)
        hashes = [hash_backup_code(c, salt) for c in codes]
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET totp_salt = ?, "
                "totp_backup_hashes = ? WHERE id = ?",
                (salt, json.dumps(hashes), account_id))
        return codes

    def reset_totp(self, account_id: str) -> None:
        """Operator reset: wipes the secret, the backup codes and the
        enabled flag. The account must set up 2FA again at its next
        sign-in. The caller records this as an audited admin action."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET totp_secret = '',"
                " totp_pending_secret = '', totp_enabled = 0,"
                " totp_backup_hashes = '[]' WHERE id = ?",
                (account_id,))

    def set_posting_paused(self, account_id: str, paused: bool) -> None:
        """The per-account "pause all posting" switch. Paused means
        no agent may post or reply as this account on any site."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET posting_paused = ? WHERE id = ?",
                (1 if paused else 0, account_id))

    def get_global_pause(self) -> bool:
        """The operator-global tick pause: True means the
        orchestrator tick loop is stopped for every account. The
        flag lives in the state DB (saas_meta), so it survives a
        dashboard restart — it is not an in-memory toggle. Defaults
        to False (running). This is NOT the per-account posting
        pause (set_posting_paused): that one only stops an
        account's posts and replies; this one stops the agents
        working at all."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM saas_meta WHERE key = 'tick_paused'"
                ).fetchone()
        return bool(row and row[0] == "1")

    def set_global_pause(self, paused: bool) -> None:
        """Set the operator-global tick pause (see
        get_global_pause)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO saas_meta (key, value)"
                " VALUES ('tick_paused', ?)",
                ("1" if paused else "0",))

    def delete_site(self, site_id: str) -> dict:
        """Remove one website and everything that belongs to it: every
        row in every table with a site_id column (connections, jobs,
        campaigns and posts, sales, analytics, snapshot, spend logs…),
        the reviews of its videos, then the site. Returns rows removed
        per table. Revoking provider tokens is the caller's job, first."""
        with self._lock, self._conn:
            return self._delete_site_rows(site_id)

    def _delete_site_rows(self, site_id: str) -> dict:
        """delete_site's work, for a caller already holding the lock in
        a transaction (delete_site, delete_account)."""
        removed: dict = {}
        tables = [r[0] for r in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")]
        if "saas_video_reviews" in tables:
            n = self._conn.execute(
                "DELETE FROM saas_video_reviews WHERE job_id IN"
                " (SELECT id FROM saas_jobs WHERE site_id = ?)", (site_id,)).rowcount
            if n:
                removed["saas_video_reviews"] = n
        for t in tables:
            if t == "saas_sites":
                continue
            cols = [c[1] for c in self._conn.execute(f"PRAGMA table_info({t})")]
            if "site_id" in cols:
                n = self._conn.execute(f"DELETE FROM {t} WHERE site_id = ?",
                                       (site_id,)).rowcount
                if n:
                    removed[t] = n
        removed["saas_sites"] = self._conn.execute(
            "DELETE FROM saas_sites WHERE id = ?", (site_id,)).rowcount
        return removed

    def delete_account(self, account_id: str) -> None:
        """Delete an account and everything it owns: every website with
        every row that belongs to it (the same sweep as delete_site:
        connections — tokens included, the caller revokes at the
        provider FIRST — sales, signatures, analytics, snapshots, brand
        DNA, campaigns, drafts, audience profiles…), then jobs, credit
        ledger, sessions, activity, alert reads and workspaces. The
        account row itself is deleted last. Wallet and payment ledgers
        are not touched here (financial records)."""
        with self._lock, self._conn:
            site_ids = [r[0] for r in self._conn.execute(
                "SELECT id FROM saas_sites WHERE account_id = ?",
                (account_id,)).fetchall()]
            for site_id in site_ids:
                self._delete_site_rows(site_id)
            self._conn.execute(
                "DELETE FROM saas_alert_reads WHERE account_id = ?", (account_id,))
            self._conn.execute(
                "DELETE FROM saas_workspaces WHERE account_id = ?", (account_id,))
            self._conn.execute(
                "DELETE FROM saas_jobs WHERE account_id = ?", (account_id,))
            self._conn.execute(
                "DELETE FROM saas_credit_ledger WHERE account_id = ?",
                (account_id,))
            self._conn.execute(
                "DELETE FROM saas_sessions WHERE account_id = ?",
                (account_id,))
            self._conn.execute(
                "DELETE FROM saas_activity WHERE account_id = ?",
                (account_id,))
            self._conn.execute(
                "DELETE FROM saas_activity_events WHERE account_id = ?",
                (account_id,))
            self._conn.execute(
                "DELETE FROM saas_accounts WHERE id = ?", (account_id,))

    # -- OAuth states (CSRF protection on the Google callback) ---------------
    def create_oauth_state(self) -> str:
        state = secrets.token_urlsafe(24)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_oauth_states (state, created_at)"
                " VALUES (?, ?)", (state, _iso(_now())))
        return state

    def consume_oauth_state(self, state: str) -> bool:
        """True only for a state this shell issued within the last
        10 minutes. Consumed states are deleted — no replays."""
        if not state:
            return False
        cutoff = _iso(_now() - timedelta(minutes=OAUTH_STATE_TTL_MINUTES))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT state FROM saas_oauth_states WHERE state = ?"
                " AND created_at > ?", (state, cutoff)).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "DELETE FROM saas_oauth_states WHERE state = ?", (state,))
        return True

    # -- per-connection OAuth state (PKCE) ------------------------------------
    # Separate from saas_oauth_states (account sign-in): a connection OAuth
    # flow (X) is per-site and carries a PKCE code_verifier that must
    # survive the provider round-trip — the account sign-in flow needs
    # neither.
    def create_connection_oauth_state(self, site_id: str, kind: str,
                                      code_verifier: str) -> str:
        state = secrets.token_urlsafe(24)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_connection_oauth_states (state, site_id,"
                " kind, code_verifier, created_at) VALUES (?, ?, ?, ?, ?)",
                (state, site_id, kind, code_verifier, _iso(_now())))
        return state

    def consume_connection_oauth_state(self, state: str) -> dict | None:
        """The pending (site_id, kind, code_verifier) for `state`, only
        when issued within the last 10 minutes — else None. Consumed
        states are deleted — no replays."""
        if not state:
            return None
        cutoff = _iso(_now() - timedelta(minutes=OAUTH_STATE_TTL_MINUTES))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT site_id, kind, code_verifier FROM"
                " saas_connection_oauth_states"
                " WHERE state = ? AND created_at > ?",
                (state, cutoff)).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "DELETE FROM saas_connection_oauth_states WHERE state = ?",
                (state,))
        return {"site_id": row[0], "kind": row[1], "code_verifier": row[2]}

    # -- credits -------------------------------------------------------------
    def credit_balance(self, account_id: str) -> int:
        account = self.get_account(account_id)
        return int(account["credits_balance"]) if account else 0

    def grant_credits(self, account_id: str, amount: int, reason: str) -> int:
        """Add credits (monthly allowance, top-up). Returns the new balance."""
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET credits_balance = credits_balance + ?"
                " WHERE id = ?", (amount, account_id))
            self._conn.execute(
                "INSERT INTO saas_credit_ledger (id, account_id, delta, reason,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id(), account_id, amount, reason, now))
        return self.credit_balance(account_id)

    def charge_credits(self, account_id: str, job_type: str,
                       site_id: str, *, is_operator: bool = False) -> dict:
        """Charge one job's credits and record the job, atomically.
        Raises InsufficientCredits (balance shown, nothing charged)
        or SaasError for an unknown job type. Balances never go negative.
        The operator never pays: with ``is_operator`` the job is still
        recorded, but nothing is checked, deducted, or ledgered, and
        the job carries credits_charged 0."""
        cost = CREDIT_COSTS.get(job_type)
        if cost is None:
            raise SaasError(f"Unknown job type: {job_type}")
        now = _iso(_now())
        job_id = _new_id()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT credits_balance FROM saas_accounts WHERE id = ?",
                    (account_id,)).fetchone()
                balance = int(row[0]) if row else 0
                if is_operator:
                    charged = 0
                else:
                    if balance < cost:
                        raise InsufficientCredits(cost, balance)
                    self._conn.execute(
                        "UPDATE saas_accounts SET credits_balance ="
                        " credits_balance - ? WHERE id = ?",
                        (cost, account_id))
                    self._conn.execute(
                        "INSERT INTO saas_credit_ledger (id, account_id, delta,"
                        " reason, created_at) VALUES (?, ?, ?, ?, ?)",
                        (_new_id(), account_id, -cost,
                         f"{job_type} job", now))
                    charged = cost
                self._conn.execute(
                    "INSERT INTO saas_jobs (id, account_id, site_id, job_type,"
                    " credits_charged, status, created_at)"
                    " VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                    (job_id, account_id, site_id, job_type, charged, now))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_job(job_id)

    def create_wallet_job(self, account_id: str, job_type: str, site_id: str,
                          reservation_id: str) -> dict:
        """Axionory Phase 5: the wallet-funded counterpart to
        charge_credits — records the job with credits_charged 0 (a
        wallet job never touches saas_credit_ledger) and remembers the
        reservation opened for it, so it can be settled or released
        once the job's real usage is known (and, if the server
        restarts mid-job, by expire_stale_jobs). Caller reserves the
        funds first via reserve_wallet_funds; nothing here checks or
        holds a balance."""
        job_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_jobs (id, account_id, site_id, job_type,"
                " credits_charged, status, created_at, wallet_reservation_id)"
                " VALUES (?, ?, ?, ?, 0, 'queued', ?, ?)",
                (job_id, account_id, site_id, job_type, now, reservation_id))
        return self.get_job(job_id)

    # -- wallet (Axionory tiers: 100% wallet-funded usage) --------------------

    def wallet_balance_cents(self, account_id: str) -> int:
        account = self.get_account(account_id)
        return int(account["wallet_balance_cents"]) if account else 0

    def grant_wallet_credit(self, account_id: str, cents: int, reason: str) -> int:
        """Add money to the wallet (a top-up, the one-time starter
        credit, a refund adjustment). Returns the new balance in
        cents. Never used for the legacy plan's credit allowance —
        that stays on saas_credit_ledger, untouched."""
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET wallet_balance_cents ="
                " wallet_balance_cents + ? WHERE id = ?",
                (cents, account_id))
            self._conn.execute(
                "INSERT INTO saas_wallet_ledger (id, account_id, delta_cents,"
                " reason, created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id(), account_id, cents, reason, now))
        return self.wallet_balance_cents(account_id)

    def grant_starter_wallet_credit_once(self, account_id: str, cents: int) -> bool:
        """Grant the one-time new-tier starter credit exactly once per
        account, atomically (a races-safe check-and-set on the
        starter_credit_granted flag). Returns True if granted this
        call, False if it was already granted before."""
        now = _iso(_now())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT starter_credit_granted FROM saas_accounts"
                    " WHERE id = ?", (account_id,)).fetchone()
                if row is None or int(row[0]):
                    self._conn.commit()
                    return False
                self._conn.execute(
                    "UPDATE saas_accounts SET starter_credit_granted = 1,"
                    " wallet_balance_cents = wallet_balance_cents + ?"
                    " WHERE id = ?", (cents, account_id))
                self._conn.execute(
                    "INSERT INTO saas_wallet_ledger (id, account_id,"
                    " delta_cents, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                    (_new_id(), account_id, cents,
                     "One-time starter wallet credit — new plan subscription",
                     now))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return True

    # -- operator credit grants ----------------------------------------
    # The operator assigns spendable balance to an account (admin
    # only — see /admin/accounts). A grant is made in the currency
    # the account spends: legacy credits for a no-plan account,
    # wallet cents for a tier account. The spend branch itself is
    # untouched: grants only add balance, never change how a job
    # charges.

    def _grant_reason(self, unit: str, amount: int,
                      month: str | None = None,
                      monthly: bool = False) -> str:
        """Ledger reason for a grant application. Monthly reasons
        carry the month (the platform cap sums on the 'Operator
        monthly grant' prefix); one-time grants and adjustments do
        not, so they never count toward the monthly cap."""
        if unit == "wallet_cents":
            shown = f"${abs(amount) / 100:.2f}"
        else:
            shown = f"{abs(amount)} credits"
        if amount < 0:
            return f"Operator adjustment — -{shown}"
        if monthly:
            return f"Operator monthly grant — {shown} ({month})"
        return f"Operator grant — {shown}"

    def _apply_grant_locked(self, account_id: str, unit: str,
                            amount: int, reason: str, now: str) -> None:
        """Balance update + ledger row for one grant application.
        Caller holds the lock and an open transaction (the balance
        UPDATE and the ledger INSERT land together, like the other
        grant_* methods). Never called with amount == 0."""
        if unit == "wallet_cents":
            self._conn.execute(
                "UPDATE saas_accounts SET wallet_balance_cents ="
                " wallet_balance_cents + ? WHERE id = ?",
                (amount, account_id))
            self._conn.execute(
                "INSERT INTO saas_wallet_ledger (id, account_id,"
                " delta_cents, reason, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (_new_id(), account_id, amount, reason, now))
        else:
            self._conn.execute(
                "UPDATE saas_accounts SET credits_balance ="
                " credits_balance + ? WHERE id = ?",
                (amount, account_id))
            self._conn.execute(
                "INSERT INTO saas_credit_ledger (id, account_id, delta,"
                " reason, created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id(), account_id, amount, reason, now))

    def _monthly_granted_locked(self, unit: str, month: str) -> int:
        """Cents (wallet) or credits (legacy) already granted by
        monthly grants in ``month`` ('YYYY-MM'). Caller holds the
        lock. One-time grants and adjustments do not count — only
        the recurring monthly applications do."""
        if unit == "wallet_cents":
            row = self._conn.execute(
                "SELECT COALESCE(SUM(delta_cents), 0) FROM"
                " saas_wallet_ledger WHERE reason LIKE"
                " 'Operator monthly grant%' AND"
                " substr(created_at, 1, 7) = ?",
                (month,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM saas_credit_ledger"
                " WHERE reason LIKE 'Operator monthly grant%' AND"
                " substr(created_at, 1, 7) = ?",
                (month,)).fetchone()
        return int(row[0]) if row else 0

    def create_operator_grant(self, account_id: str, amount: int,
                              kind: str, note: str = "",
                              unit: str | None = None,
                              now: datetime | None = None) -> dict:
        """Create an operator grant and apply its first amount
        immediately (a monthly grant's first month lands at
        creation, then monthly via apply_due_monthly_grant).
        ``amount`` is credits for the 'credits' unit, cents for
        'wallet_cents'; the unit defaults to the currency the
        account spends. A one-time grant with a negative amount is
        a downward adjustment, clamped so the balance never goes
        below zero. Raises SaasError for an unknown account, a bad
        kind or unit, an out-of-bounds amount, or a second active
        monthly grant on the same account. The operator's own
        account is refused by the admin route (he is unlimited),
        not here — the store does not know the operator email."""
        now = now or _now()
        month = now.strftime("%Y-%m")
        stamp = _iso(now)
        if kind not in ("monthly", "one_time"):
            raise SaasError(f"Unknown grant kind: {kind}")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM saas_accounts WHERE id = ?",
                    (account_id,)).fetchone()
                if row is None:
                    self._conn.rollback()
                    raise SaasError(f"Unknown account: {account_id}")
                if unit is None:
                    unit = ("wallet_cents" if row["plan"]
                            else "credits")
                if unit not in ("credits", "wallet_cents"):
                    self._conn.rollback()
                    raise SaasError(f"Unknown grant unit: {unit}")
                if unit == "wallet_cents":
                    lo = OPERATOR_GRANT_MIN_WALLET_CENTS
                    hi = OPERATOR_GRANT_MAX_WALLET_CENTS
                    balance = int(row["wallet_balance_cents"])
                else:
                    lo = OPERATOR_GRANT_MIN_CREDITS
                    hi = OPERATOR_GRANT_MAX_CREDITS
                    balance = int(row["credits_balance"])
                if kind == "monthly":
                    if not (lo <= amount <= hi):
                        self._conn.rollback()
                        raise SaasError(
                            "Monthly grant amount out of bounds")
                    dup = self._conn.execute(
                        "SELECT id FROM saas_operator_grants"
                        " WHERE account_id = ? AND kind = 'monthly'"
                        " AND status IN ('active', 'paused')",
                        (account_id,)).fetchone()
                    if dup is not None:
                        self._conn.rollback()
                        raise SaasError(
                            "Account already has a monthly grant"
                            " (pause/revoke it first)")
                elif amount == 0:
                    self._conn.rollback()
                    raise SaasError("Grant amount must not be zero")
                elif amount > 0 and not (lo <= amount <= hi):
                    self._conn.rollback()
                    raise SaasError("Grant amount out of bounds")
                elif amount < 0:
                    # Downward adjustment: clamp to the balance so it
                    # never goes below zero.
                    amount = max(amount, -balance)
                    if amount == 0:
                        self._conn.rollback()
                        raise SaasError(
                            "Nothing to deduct — balance is zero")
                grant_id = _new_id()
                self._conn.execute(
                    "INSERT INTO saas_operator_grants (id, account_id,"
                    " unit, amount, kind, status, last_granted_month,"
                    " note, created_by, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, 'active', ?, ?, 'operator',"
                    " ?, ?)",
                    (grant_id, account_id, unit, amount, kind,
                     month if kind == "monthly" else "", note, stamp, stamp))
                # The first amount lands immediately — for a monthly
                # grant this is its first month (stamped above); a
                # one-time grant is fully applied here. An explicit
                # operator action is never blocked by the monthly cap;
                # the cap gates the lazy recurrence only.
                reason = self._grant_reason(
                    unit, amount, month, monthly=(kind == "monthly"))
                self._apply_grant_locked(account_id, unit, amount,
                                         reason, stamp)
                self._conn.commit()
            except SaasError:
                raise
            except Exception:
                self._conn.rollback()
                raise
        self.record_activity_event(
            account_id, "operator_grant",
            f"Operator grant — {reason}")
        return self.get_operator_grant(grant_id)

    def apply_due_monthly_grant(self, account_id: str,
                                now: datetime | None = None) -> int:
        """Grant this month's amount for an active monthly grant, if
        one is due — at most once per calendar month, atomically
        (check-and-stamp inside one transaction, like the starter
        credit). Returns the amount granted (credits or cents, per
        the grant's unit) or 0 when nothing was due, the account
        has no active monthly grant, or the platform monthly cap
        was reached. No backlog: an account away for months gets
        one month on its return, never the missed months."""
        now = now or _now()
        month = now.strftime("%Y-%m")
        stamp = _iso(now)
        granted = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                account = self._conn.execute(
                    "SELECT * FROM saas_accounts WHERE id = ?",
                    (account_id,)).fetchone()
                if account is None:
                    self._conn.commit()
                    return 0
                grant = self._conn.execute(
                    "SELECT * FROM saas_operator_grants"
                    " WHERE account_id = ? AND kind = 'monthly'"
                    " AND status = 'active' ORDER BY created_at LIMIT 1",
                    (account_id,)).fetchone()
                if grant is None:
                    self._conn.commit()
                    return 0
                if grant["last_granted_month"] == month:
                    self._conn.commit()
                    return 0
                unit = grant["unit"]
                amount = int(grant["amount"])
                cap = (OPERATOR_GRANT_MONTHLY_CAP_CENTS
                       if unit == "wallet_cents"
                       else OPERATOR_GRANT_MONTHLY_CAP_CREDITS)
                if (self._monthly_granted_locked(unit, month)
                        + amount > cap):
                    # Cap reached: skip this month (the operator
                    # sees the totals on /admin/grants) and do NOT
                    # stamp the month, so the grant is retried on
                    # the account's next activity while under cap.
                    self._conn.commit()
                    return 0
                reason = self._grant_reason(unit, amount, month,
                                            monthly=True)
                self._apply_grant_locked(account_id, unit, amount,
                                         reason, stamp)
                self._conn.execute(
                    "UPDATE saas_operator_grants SET"
                    " last_granted_month = ?, updated_at = ?"
                    " WHERE id = ?", (month, stamp, grant["id"]))
                self._conn.commit()
                granted = amount
            except Exception:
                self._conn.rollback()
                raise
        if granted:
            self.record_activity_event(
                account_id, "operator_grant",
                f"Operator grant — {self._grant_reason(grant['unit'], granted, month, monthly=True)}")
        return granted

    def list_operator_grants(self,
                             account_id: str | None = None) -> list[dict]:
        """All operator grants, newest first, with the account's
        email attached. Optionally filtered to one account."""
        with self._lock:
            if account_id is None:
                rows = self._conn.execute(
                    "SELECT g.*, a.email FROM saas_operator_grants g"
                    " LEFT JOIN saas_accounts a ON a.id = g.account_id"
                    " ORDER BY g.created_at DESC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT g.*, a.email FROM saas_operator_grants g"
                    " LEFT JOIN saas_accounts a ON a.id = g.account_id"
                    " WHERE g.account_id = ?"
                    " ORDER BY g.created_at DESC",
                    (account_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def get_operator_grant(self, grant_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT g.*, a.email FROM saas_operator_grants g"
                " LEFT JOIN saas_accounts a ON a.id = g.account_id"
                " WHERE g.id = ?", (grant_id,)).fetchone()
        return _row_dict(row) if row else None

    def set_operator_grant_status(self, grant_id: str,
                                  status: str) -> dict | None:
        """Pause, resume, or revoke a grant. 'revoked' is terminal
        — a revoked grant can never come back. Returns the updated
        grant, or None when the id is unknown. Raises SaasError for
        an unknown status or a revoked grant."""
        if status not in ("active", "paused", "revoked"):
            raise SaasError(f"Unknown grant status: {status}")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM saas_operator_grants WHERE id = ?",
                    (grant_id,)).fetchone()
                if row is None:
                    self._conn.commit()
                    return None
                if row["status"] == "revoked":
                    self._conn.rollback()
                    raise SaasError("Grant is revoked")
                if row["status"] != status:
                    self._conn.execute(
                        "UPDATE saas_operator_grants SET status = ?,"
                        " updated_at = ? WHERE id = ?",
                        (status, _iso(_now()), grant_id))
                self._conn.commit()
            except SaasError:
                raise
            except Exception:
                self._conn.rollback()
                raise
        return self.get_operator_grant(grant_id)

    def operator_grants_applied_this_month(
            self, unit: str, month: str | None = None) -> int:
        """Cents (wallet) or credits (legacy) granted by monthly
        grants in ``month`` ('YYYY-MM', defaulting to this month)
        — the platform-cap numerator, also shown on /admin/grants."""
        month = month or _now().strftime("%Y-%m")
        with self._lock:
            return self._monthly_granted_locked(unit, month)

    def operator_grant_history(self, account_id: str, unit: str,
                               limit: int = 5) -> list[dict]:
        """Recent operator-grant ledger entries for an account,
        newest first — what the /admin/grants page shows per grant.
        Normalized to {'delta', 'reason', 'created_at'} either way."""
        with self._lock:
            if unit == "wallet_cents":
                rows = self._conn.execute(
                    "SELECT delta_cents AS delta, reason, created_at"
                    " FROM saas_wallet_ledger WHERE account_id = ?"
                    " AND reason LIKE 'Operator%'"
                    " ORDER BY created_at DESC LIMIT ?",
                    (account_id, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT delta, reason, created_at"
                    " FROM saas_credit_ledger WHERE account_id = ?"
                    " AND reason LIKE 'Operator%'"
                    " ORDER BY created_at DESC LIMIT ?",
                    (account_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def wallet_reserved_cents(self, account_id: str) -> int:
        account = self.get_account(account_id)
        return int(account["wallet_reserved_cents"]) if account else 0

    def wallet_available_cents(self, account_id: str) -> int:
        """Spendable now: balance minus what's already held by other
        in-flight reservations."""
        account = self.get_account(account_id)
        if account is None:
            return 0
        return (int(account["wallet_balance_cents"])
                - int(account["wallet_reserved_cents"]))

    def reserve_wallet_funds(self, account_id: str, cents: int,
                             reason: str) -> dict:
        """Atomically hold ``cents`` against the wallet before an
        expensive action runs. Raises InsufficientWalletFunds (nothing
        held) when available funds don't cover it. Returns the
        reservation row; settle or release it afterward — never leave
        it held."""
        now = _iso(_now())
        reservation_id = _new_id()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT wallet_balance_cents, wallet_reserved_cents"
                    " FROM saas_accounts WHERE id = ?", (account_id,)
                    ).fetchone()
                balance = int(row[0]) if row else 0
                reserved = int(row[1]) if row else 0
                available = balance - reserved
                if cents > available:
                    self._conn.rollback()
                    raise InsufficientWalletFunds(cents, available)
                self._conn.execute(
                    "UPDATE saas_accounts SET wallet_reserved_cents ="
                    " wallet_reserved_cents + ? WHERE id = ?",
                    (cents, account_id))
                self._conn.execute(
                    "INSERT INTO saas_wallet_reservations (id, account_id,"
                    " cents, status, reason, created_at)"
                    " VALUES (?, ?, ?, 'held', ?, ?)",
                    (reservation_id, account_id, cents, reason, now))
                self._conn.commit()
            except InsufficientWalletFunds:
                raise
            except Exception:
                self._conn.rollback()
                raise
        return self.get_wallet_reservation(reservation_id)

    def get_wallet_reservation(self, reservation_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_wallet_reservations WHERE id = ?",
                (reservation_id,)).fetchone()
        return _row_dict(row) if row else None

    def settle_wallet_reservation(self, reservation_id: str,
                                  actual_cents: int, reason: str) -> dict | None:
        """The action ran: debit ``actual_cents`` (may be less than
        the hold — the rest is released back to available) and close
        the reservation. Idempotent — settling an already-settled or
        released reservation is a no-op, so a retried settle call
        (e.g. a retried job) never double-charges."""
        now = _iso(_now())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM saas_wallet_reservations WHERE id = ?",
                    (reservation_id,)).fetchone()
                if row is None or row["status"] != "held":
                    self._conn.commit()
                    return _row_dict(row) if row else None
                held_cents = int(row["cents"])
                self._conn.execute(
                    "UPDATE saas_accounts SET wallet_reserved_cents ="
                    " wallet_reserved_cents - ?,"
                    " wallet_balance_cents = wallet_balance_cents - ?"
                    " WHERE id = ?",
                    (held_cents, actual_cents, row["account_id"]))
                if actual_cents:
                    self._conn.execute(
                        "INSERT INTO saas_wallet_ledger (id, account_id,"
                        " delta_cents, reason, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (_new_id(), row["account_id"], -actual_cents,
                         reason, now))
                self._conn.execute(
                    "UPDATE saas_wallet_reservations SET status = 'settled',"
                    " settled_at = ? WHERE id = ?", (now, reservation_id))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_wallet_reservation(reservation_id)

    def release_wallet_reservation(self, reservation_id: str) -> dict | None:
        """The action never ran (refused, cancelled, failed before
        starting): release the full hold, charge nothing. Idempotent,
        same as settle."""
        now = _iso(_now())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM saas_wallet_reservations WHERE id = ?",
                    (reservation_id,)).fetchone()
                if row is None or row["status"] != "held":
                    self._conn.commit()
                    return _row_dict(row) if row else None
                self._conn.execute(
                    "UPDATE saas_accounts SET wallet_reserved_cents ="
                    " wallet_reserved_cents - ? WHERE id = ?",
                    (int(row["cents"]), row["account_id"]))
                self._conn.execute(
                    "UPDATE saas_wallet_reservations SET status = 'released',"
                    " settled_at = ? WHERE id = ?", (now, reservation_id))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_wallet_reservation(reservation_id)

    def set_auto_topup(self, account_id: str, *, enabled: bool,
                       threshold_cents: int, amount_cents: int,
                       monthly_cap_cents: int) -> None:
        """Explicit customer opt-in for auto-topup — never enabled by
        default. This configures WHEN a top-up should trigger
        (needs_auto_topup) and the monthly spending cap
        (record_auto_topup_spend); it does not itself charge anything
        — actually billing a saved payment method off-session is a
        Phase 6 follow-up (needs a saved payment method on file)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_accounts SET auto_topup_enabled = ?,"
                " auto_topup_threshold_cents = ?, auto_topup_amount_cents = ?,"
                " auto_topup_monthly_cap_cents = ? WHERE id = ?",
                (1 if enabled else 0, threshold_cents, amount_cents,
                 monthly_cap_cents, account_id))

    def needs_auto_topup(self, account_id: str) -> bool:
        """True when auto-topup is enabled and available wallet funds
        have dropped to or below the configured threshold."""
        account = self.get_account(account_id)
        if account is None or not int(account["auto_topup_enabled"]):
            return False
        return (self.wallet_available_cents(account_id)
                <= int(account["auto_topup_threshold_cents"]))

    def record_auto_topup_spend(self, account_id: str, cents: int,
                                now: datetime | None = None) -> bool:
        """True when ``cents`` fits this calendar month's auto-topup
        cap (and records it); False when it would exceed the cap (the
        caller must not top up). Rolls the tracked month over to 0
        spent automatically."""
        now = now or _now()
        month = now.strftime("%Y-%m")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT auto_topup_month, auto_topup_spent_cents,"
                    " auto_topup_monthly_cap_cents FROM saas_accounts"
                    " WHERE id = ?", (account_id,)).fetchone()
                if row is None:
                    self._conn.commit()
                    return False
                spent = 0 if row[0] != month else int(row[1])
                cap = int(row[2])
                if spent + cents > cap:
                    self._conn.execute(
                        "UPDATE saas_accounts SET auto_topup_month = ?,"
                        " auto_topup_spent_cents = ? WHERE id = ?",
                        (month, spent, account_id))
                    self._conn.commit()
                    return False
                self._conn.execute(
                    "UPDATE saas_accounts SET auto_topup_month = ?,"
                    " auto_topup_spent_cents = ? WHERE id = ?",
                    (month, spent + cents, account_id))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return True

    def wallet_transactions(self, account_id: str, limit: int = 100) -> list[dict]:
        """Ledger rows newest first — the transaction history /
        statement data (actual debits and credits; reservations that
        were released without settling never appear here, since
        nothing was charged)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_wallet_ledger WHERE account_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (account_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def wallet_statement_csv(self, account_id: str, limit: int = 1000) -> str:
        """A downloadable statement: date, amount, reason — oldest
        first (a statement reads top-to-bottom chronologically)."""
        import csv
        import io

        rows = list(reversed(self.wallet_transactions(account_id, limit)))
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["date", "amount_usd", "reason"])
        for r in rows:
            writer.writerow([r["created_at"], f"{r['delta_cents'] / 100:.2f}",
                             r["reason"]])
        return out.getvalue()

    # -- usage metering (Axionory Phase 4) ------------------------------------

    def usage_events_for_job(self, job_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_usage_events WHERE job_id = ?",
                (job_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def record_usage_event(self, *, account_id: str, workspace_id: str = "",
                           site_id: str = "", job_id: str = "",
                           campaign_id: str = "", provider: str = "",
                           model: str = "", input_tokens: int = 0,
                           output_tokens: int = 0, provider_cost_cents: int = 0,
                           pricing_version: str = "") -> dict:
        """One billable LLM call. ``customer_charge_cents`` starts
        unset (None) — Phase 4 only records what happened; Phase 5's
        pricing engine fills in the actual customer charge."""
        event_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_usage_events (id, account_id, workspace_id,"
                " site_id, job_id, campaign_id, provider, model, input_tokens,"
                " output_tokens, provider_cost_cents, pricing_version,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, account_id, workspace_id, site_id, job_id,
                 campaign_id, provider, model, input_tokens, output_tokens,
                 provider_cost_cents, pricing_version, now))
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_usage_events WHERE id = ?",
                (event_id,)).fetchone()
        return _row_dict(row)

    def price_usage_event(self, event_id: str, customer_charge_cents: int,
                          pricing_version: str) -> None:
        """Axionory Phase 5: stamp the priced charge onto a usage event
        recorded by Phase 4. Overwrites unconditionally — callers (see
        ventoryn/pricing.py) are expected to check customer_charge_cents
        is still None before pricing an event, so this itself does not
        guard against re-pricing an already-priced one."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_usage_events SET customer_charge_cents = ?,"
                " pricing_version = ? WHERE id = ?",
                (customer_charge_cents, pricing_version, event_id))

    def record_wallet_topup(self, account_id: str, payment_intent_id: str,
                            amount_cents: int) -> dict:
        """Record a confirmed wallet top-up payment, so a later
        refund/dispute on it can be found and reversed."""
        topup_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_wallet_topups (id, account_id,"
                " payment_intent_id, amount_cents, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (topup_id, account_id, payment_intent_id, amount_cents, now))
        return {"id": topup_id, "account_id": account_id,
                "payment_intent_id": payment_intent_id,
                "amount_cents": amount_cents, "created_at": now,
                "refunded_at": ""}

    def get_wallet_topup_by_payment_intent(self, payment_intent_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_wallet_topups WHERE payment_intent_id = ?",
                (payment_intent_id,)).fetchone()
        return _row_dict(row) if row else None

    def record_stripe_refund(self, refund_id: str, payment_intent_id: str,
                             amount_cents: int, status: str) -> int:
        """Record one Stripe Refund object, keyed by refund id, and
        return the cumulative SUCCEEDED refunded cents for its
        payment intent. charge.refunded and refund.created/updated
        both fire for the same refund — keying by refund id makes
        that double delivery count once. A succeeded status is
        sticky: an out-of-order pending/failed notice for a refund
        already seen succeeded never un-counts it."""
        if not refund_id:
            return self.cumulative_refunded_cents(payment_intent_id)
        now = _iso(_now())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status FROM saas_stripe_refunds WHERE refund_id = ?",
                (refund_id,)).fetchone()
            if row is not None and row["status"] == "succeeded":
                status = "succeeded"
            self._conn.execute(
                "INSERT INTO saas_stripe_refunds (refund_id,"
                " payment_intent_id, amount_cents, status, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(refund_id) DO UPDATE SET"
                " payment_intent_id = excluded.payment_intent_id,"
                " amount_cents = excluded.amount_cents,"
                " status = excluded.status,"
                " updated_at = excluded.updated_at",
                (refund_id, payment_intent_id, int(amount_cents or 0),
                 status or "", now))
        return self.cumulative_refunded_cents(payment_intent_id)

    def cumulative_refunded_cents(self, payment_intent_id: str) -> int:
        if not payment_intent_id:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(amount_cents), 0)"
                " FROM saas_stripe_refunds"
                " WHERE payment_intent_id = ? AND status = 'succeeded'",
                (payment_intent_id,)).fetchone()
        return int(row[0])

    def apply_wallet_topup_refund(self, topup_id: str,
                                  cumulative_cents: int | None) -> bool:
        """Debit the wallet for the refunded portion of a top-up.
        ``cumulative_cents`` is the total refunded so far for the
        charge (None = the whole top-up, e.g. a lost dispute or a
        legacy charge.refunded with no amounts). Only the delta
        beyond what was already debited moves, so partial refunds
        debit partially — never the full top-up — and a second
        delivery of the same refund debits nothing. refunded_at is
        stamped only once the cumulative refund covers the top-up."""
        now = _iso(_now())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM saas_wallet_topups WHERE id = ?",
                    (topup_id,)).fetchone()
                if row is None:
                    self._conn.commit()
                    return False
                amount = int(row["amount_cents"])
                already = int(row["refunded_cents"] or 0)
                target = amount if cumulative_cents is None else min(
                    max(int(cumulative_cents), 0), amount)
                delta = target - already
                if delta <= 0:
                    self._conn.commit()
                    return False
                self._conn.execute(
                    "UPDATE saas_wallet_topups SET refunded_cents = ?,"
                    " refunded_at = ? WHERE id = ?",
                    (target, now if target >= amount else row["refunded_at"],
                     topup_id))
                self._conn.execute(
                    "UPDATE saas_accounts SET wallet_balance_cents ="
                    " wallet_balance_cents - ? WHERE id = ?",
                    (delta, row["account_id"]))
                self._conn.execute(
                    "INSERT INTO saas_wallet_ledger (id, account_id,"
                    " delta_cents, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                    (_new_id(), row["account_id"], -delta,
                     "Wallet top-up refunded/disputed", now))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return True

    def reverse_wallet_topup(self, topup_id: str) -> bool:
        """A lost dispute (or full refund) on a top-up: debit back
        whatever portion has not already been reversed. Idempotent."""
        return self.apply_wallet_topup_refund(topup_id, None)

    # -- workspaces (Axionory tiers) ------------------------------------------

    def list_workspaces(self, account_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_workspaces WHERE account_id = ?"
                " ORDER BY created_at", (account_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def ensure_default_workspace(self, account_id: str) -> dict:
        """Every account has at least one workspace. Existing
        accounts (which predate workspaces entirely) get exactly one,
        created lazily on first use rather than backfilled in bulk."""
        existing = self.list_workspaces(account_id)
        if existing:
            return existing[0]
        return self.create_workspace(account_id, "Default")

    def create_workspace(self, account_id: str, name: str) -> dict:
        """Create a workspace, enforcing the plan's workspace cap
        (ventoryn/entitlements.py). No workspace-creation route
        exists yet, so the store is the enforcement point — a future
        route cannot bypass the cap by calling here directly.
        ``ensure_default_workspace`` is unaffected: it only creates
        when the account has no workspace at all, and every plan
        allows at least one. The operator bypass rides on the
        operator's plan being "" (legacy, never limited) — the store
        has no config to check the operator email against."""
        from ventoryn.entitlements import can_create_workspace

        account = self.get_account(account_id)
        if account is not None:
            ok, message = can_create_workspace(self, account)
            if not ok:
                raise PlanLimitExceeded(message)
        workspace_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_workspaces (id, account_id, name,"
                " created_at) VALUES (?, ?, ?, ?)",
                (workspace_id, account_id, name, now))
        return {"id": workspace_id, "account_id": account_id, "name": name,
                "created_at": now}

    def list_team_members(self, account_id: str) -> list[dict]:
        """Teammates on this account. No team table exists yet (the
        invite flow is not built), so this is always empty — the seat
        check in ventoryn/entitlements.py passes until invites land."""
        return []

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_dict(row) if row else None

    def set_job_result(self, job_id: str, status: str, result: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_jobs SET status = ?, result = ? WHERE id = ?",
                (status, result, job_id))

    def jobs_since(self, account_id: str, since_iso: str) -> list[dict]:
        """Every job of the account created at or after ``since_iso``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_jobs WHERE account_id = ? AND created_at >= ?"
                " ORDER BY created_at DESC", (account_id, since_iso)).fetchall()
        return [_row_dict(r) for r in rows]

    def list_jobs(self, account_id: str, site_id: str | None = None,
                  limit: int = 20) -> list[dict]:
        with self._lock:
            if site_id:
                rows = self._conn.execute(
                    "SELECT * FROM saas_jobs WHERE account_id = ?"
                    " AND site_id = ? ORDER BY created_at DESC LIMIT ?",
                    (account_id, site_id, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM saas_jobs WHERE account_id = ?"
                    " ORDER BY created_at DESC LIMIT ?",
                    (account_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def list_credit_entries(self, account_id: str, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_credit_ledger WHERE account_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (account_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    # -- sites + connections ---------------------------------------------------
    def create_site(self, account_id: str, url: str, country: str = "ca",
                    language: str = "en") -> dict:
        clean = validate_site_url(url)
        # Any real ISO 3166-1 code is accepted; anything else raises.
        clean_country = normalize_country(country)
        # The full validated tag is stored (en-ca, zh-hans …), not
        # truncated to two characters — the site's language choice
        # must survive so generation can use it.
        from ventoryn.languages import validate_language

        clean_language = validate_language(language) or "en"
        # Called before the lock below (ensure_default_workspace takes
        # its own lock; self._lock is not reentrant).
        workspace = self.ensure_default_workspace(account_id)
        site_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_sites (id, account_id, url, host, country,"
                " language, workspace_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (site_id, account_id, clean, urlparse(clean).netloc,
                 clean_country,
                 clean_language, workspace["id"], now))
            for kind, status, note in DEFAULT_CONNECTIONS:
                self._conn.execute(
                    "INSERT INTO saas_connections (id, site_id, kind, status,"
                    " note, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (_new_id(), site_id, kind, status, note, now))
        return self.get_site(site_id)

    def ensure_connections(self, site_id: str) -> None:
        """Backfill connection rows for kinds added after this site
        was created (e.g. facebook / instagram, added in Phase 2).
        New sites get every kind at creation; older sites gain the
        missing ones here, still not_connected, on first view — so
        the Connections list never silently omits a network."""
        existing = {c["kind"] for c in self.get_connections(site_id)}
        missing = [(k, s, n) for k, s, n in DEFAULT_CONNECTIONS
                   if k not in existing]
        if not missing:
            return
        now = _iso(_now())
        with self._lock, self._conn:
            for kind, status, note in missing:
                self._conn.execute(
                    "INSERT INTO saas_connections (id, site_id, kind, status,"
                    " note, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (_new_id(), site_id, kind, status, note, now))

    def set_revenue_show(self, site_id: str, show: bool) -> None:
        """The customer's revenue-AMOUNT display choice ("Show my
        revenue on Axionory"). OFF hides every dollar figure for the
        site — report, funnel and admin totals — while the
        paying-customer count still increments as verified sales land.
        The count display is a separate setting (set_count_show)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sites SET revenue_show = ? WHERE id = ?",
                (1 if show else 0, site_id))

    def set_count_show(self, site_id: str, show: bool) -> None:
        """The customer's paying-customer COUNT display choice
        ("Show my customer count on Axionory"). OFF hides the count
        from the report, the funnel and the admin totals — the sales
        are still recorded and still count as verified customers
        internally. Separate from the revenue-amount setting."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sites SET count_show = ? WHERE id = ?",
                (1 if show else 0, site_id))

    def set_details_show(self, site_id: str, show: bool) -> None:
        """The customer's conversion-DETAILS display choice ("Show
        conversion details on Axionory"). OFF hides the per-sale
        rows (which campaign, when, attribution state) from the site
        page and the report. Separate from the revenue-amount and
        count settings."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sites SET details_show = ? WHERE id = ?",
                (1 if show else 0, site_id))

    def get_site(self, site_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_sites WHERE id = ?", (site_id,)).fetchone()
        return _row_dict(row) if row else None

    def all_sites(self) -> list[dict]:
        """Every website on Axionory, oldest first (autopilot)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_sites ORDER BY created_at").fetchall()
        return [_row_dict(r) for r in rows]

    def set_site_video(self, site_id: str, voice_id: str, avatar_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sites SET video_voice_id = ?, video_avatar_id = ? WHERE id = ?",
                (voice_id[:64], avatar_id[:64], site_id))

    def set_site_language(self, site_id: str, language: str) -> str:
        """Change a site's content language. The tag is validated
        (empty means English) and the full canonical tag is stored;
        returns the stored tag. Affects the next generation run only —
        nothing already drafted or posted is touched."""
        from ventoryn.languages import validate_language

        clean = validate_language(language) or "en"
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_sites SET language = ? WHERE id = ?",
                (clean, site_id))
        return clean

    def set_site_autopilot(self, site_id: str, on: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE saas_sites SET autopilot = ? WHERE id = ?",
                               (1 if on else 0, site_id))

    def stale_jobs(self, older_than_iso: str) -> list[dict]:
        """Jobs still queued/running that started before the cutoff —
        orphaned by a server restart mid-run."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_jobs WHERE status IN ('queued', 'running')"
                " AND created_at < ?", (older_than_iso,)).fetchall()
        return [_row_dict(r) for r in rows]

    def last_job(self, site_id: str, job_type: str) -> dict | None:
        """The most recent job of this type on this site, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_jobs WHERE site_id = ? AND job_type = ?"
                " ORDER BY created_at DESC LIMIT 1", (site_id, job_type)).fetchone()
        return _row_dict(row) if row else None

    def list_sites(self, account_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_sites WHERE account_id = ?"
                " ORDER BY created_at",
                (account_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def get_connections(self, site_id: str) -> list[dict]:
        """Connection records with secrets stripped — safe to render."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_connections WHERE site_id = ?"
                " ORDER BY kind",
                (site_id,)).fetchall()
        out = []
        for r in rows:
            d = _row_dict(r)
            detail = json.loads(d.get("detail") or "{}")
            d["detail"] = {k: v for k, v in detail.items()
                           if k not in _SECRET_DETAIL_KEYS}
            out.append(d)
        return out

    def get_connection(self, site_id: str, kind: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_connections WHERE site_id = ? AND kind = ?",
                (site_id, kind)).fetchone()
        if not row:
            return None
        d = _row_dict(row)
        d["_detail_raw"] = self._decrypt_detail(
            json.loads(d.get("detail") or "{}"))
        return d

    def update_connection(self, site_id: str, kind: str, status: str,
                          note: str, detail: dict | None = None) -> None:
        """Store a connection's status. Secret detail values (api_key,
        webhook_secret) are ENCRYPTED before they reach the database
        — never plaintext. Raises SaasError when encryption is not
        configured for a file store (fail closed)."""
        now = _iso(_now())
        with self._lock, self._conn:
            if detail is None:
                self._conn.execute(
                    "UPDATE saas_connections SET status = ?, note = ?,"
                    " updated_at = ? WHERE site_id = ? AND kind = ?",
                    (status, note, now, site_id, kind))
            else:
                self._conn.execute(
                    "UPDATE saas_connections SET status = ?, note = ?,"
                    " detail = ?, updated_at = ? WHERE site_id = ? AND kind = ?",
                    (status, note, json.dumps(self._encrypt_detail(detail)),
                     now, site_id, kind))

    def disconnect_connection(self, site_id: str, kind: str) -> None:
        """Disconnect a connection: status back to not_connected and
        the stored detail (tokens included) deleted. The caller
        revokes the token at the provider FIRST
        (revoke_provider_token)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_connections SET status = 'not_connected',"
                " detail = '{}', note = ?, updated_at = ?"
                " WHERE site_id = ? AND kind = ?",
                ("Not connected.", _iso(_now()), site_id, kind))

    # -- conversions (paying customers) --------------------------------------
    def record_conversion(self, site_id: str, amount_cents: int,
                          currency: str, source: str,
                          stripe_event_id: str | None = None,
                          attribution: str = "unattributed",
                          signature_tag: str = "",
                          action_id: str = "",
                          stripe_customer_id: str = "",
                          customer_email: str = "",
                          livemode: bool = True,
                          payment_intent_id: str = "") -> dict | None:
        """Record one paying customer. Returns None when the same Stripe
        event was already recorded (webhooks redeliver).
        `attribution` is "ventoryn" only when the Axionory signature
        reached the payment (see handle_customer_sale_webhook);
        otherwise "unattributed" — never guessed. `livemode=False`
        (a Stripe TEST MODE event) is still recorded — never silently
        dropped — but is excluded from every real count and revenue
        total (see list_conversions / paying_customer_count).
        `stripe_customer_id` / `customer_email` are the identity a
        real Stripe event carries; the owner-typed manual fallback
        passes none of them, so it can never count as a verified
        customer (see verified_customer_count)."""
        if stripe_event_id:
            with self._lock:
                seen = self._conn.execute(
                    "SELECT 1 FROM saas_conversions WHERE stripe_event_id = ?",
                    (stripe_event_id,)).fetchone()
            if seen:
                return None
        conv_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_conversions (id, site_id, amount_cents,"
                " currency, source, stripe_event_id, attribution,"
                " signature_tag, action_id, stripe_customer_id,"
                " customer_email, livemode, payment_intent_id,"
                " created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (conv_id, site_id, amount_cents, currency, source,
                 stripe_event_id, attribution, signature_tag, action_id,
                 stripe_customer_id, customer_email,
                 int(bool(livemode)), payment_intent_id, _iso(_now())))
        return {"id": conv_id, "site_id": site_id,
                "amount_cents": amount_cents, "currency": currency,
                "source": source, "attribution": attribution,
                "signature_tag": signature_tag, "action_id": action_id}

    def record_refund(self, site_id: str, payment_intent_id: str,
                      refunded_at: str,
                      cumulative_cents: int | None = None) -> bool:
        """Track refunded cents against the sale for this payment
        intent. The sale is excluded from the paying-customer count
        and revenue totals (refunded_at stamped, row kept) only once
        the cumulative refund covers the full sale amount — a
        partial refund must not erase a mostly-paid sale.
        ``cumulative_cents=None`` means full (legacy charge.refunded
        with no amounts). Idempotent: refunded_cents only ever rises
        to the highest cumulative seen, so charge.refunded +
        refund.* double delivery counts once."""
        if not payment_intent_id:
            return False
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, amount_cents, refunded_cents, refunded_at"
                " FROM saas_conversions"
                " WHERE site_id = ? AND payment_intent_id = ?",
                (site_id, payment_intent_id)).fetchall()
            changed = False
            for row in rows:
                amount = int(row["amount_cents"])
                target = amount if cumulative_cents is None else min(
                    max(int(cumulative_cents), 0), amount)
                already = int(row["refunded_cents"] or 0)
                new_cents = max(already, target)
                stamp = row["refunded_at"] or (
                    refunded_at if new_cents >= amount else "")
                if new_cents != already or stamp != row["refunded_at"]:
                    self._conn.execute(
                        "UPDATE saas_conversions SET refunded_cents = ?,"
                        " refunded_at = ? WHERE id = ?",
                        (new_cents, stamp, row["id"]))
                    changed = True
        return changed

    def record_dispute(self, site_id: str, payment_intent_id: str,
                       disputed_at: str) -> bool:
        """Exclude the sale while a dispute is open. `clear_dispute`
        restores it if the dispute is later won."""
        if not payment_intent_id:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE saas_conversions SET disputed_at = ?"
                " WHERE site_id = ? AND payment_intent_id = ?"
                " AND disputed_at = ''",
                (disputed_at, site_id, payment_intent_id))
        return cur.rowcount > 0

    def clear_dispute(self, site_id: str, payment_intent_id: str) -> bool:
        """A disputed sale is counted again — the dispute was won or
        withdrawn — unless it was also refunded separately."""
        if not payment_intent_id:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE saas_conversions SET disputed_at = ''"
                " WHERE site_id = ? AND payment_intent_id = ?"
                " AND disputed_at != ''",
                (site_id, payment_intent_id))
        return cur.rowcount > 0

    def list_conversions(self, site_id: str, limit: int = 20) -> list[dict]:
        """Conversions for one site, most recent first. Stripe TEST
        MODE events are excluded here — they never appear anywhere a
        customer or the owner sees real figures. Refunded/disputed
        rows ARE included (so the owner's own record stays complete);
        callers that total or count toward the paying-customer figure
        must skip rows where refunded_at or disputed_at is set (see
        paying_customer_count, conversion_status_counts, and friends)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_conversions WHERE site_id = ?"
                " AND livemode != 0"
                " ORDER BY created_at DESC LIMIT ?",
                (site_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def paying_customer_count(self, site_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM saas_conversions WHERE site_id = ?"
                " AND livemode != 0 AND refunded_at = '' AND disputed_at = ''",
                (site_id,)).fetchone()
        return int(row[0])

    def verified_customer_count(self, site_id: str) -> int:
        """Distinct VERIFIED paying customers for a site: one per
        Stripe customer id (or email when no id was carried), counted
        only from real-mode Stripe events (livemode = 1) with an
        identity present, and never from the owner-typed manual
        fallback (source "manual" — the owner's word, not a Stripe
        payment). The same Stripe customer paying twice counts once.
        This is the number the Founding Customer goal counts down from."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(DISTINCT COALESCE("
                " NULLIF(stripe_customer_id, ''),"
                " NULLIF(customer_email, '')))"
                " FROM saas_conversions WHERE site_id = ?"
                " AND source != 'manual' AND livemode = 1"
                " AND (stripe_customer_id != '' OR customer_email != '')",
                (site_id,)).fetchone()
        return int(row[0])

    def site_credits_used(self, site_id: str) -> int:
        """Credits the website's finished agent jobs used. A job the
        owner ran is not charged, so it counts at its list price — the
        work still cost something. Failed jobs were refunded: excluded."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT job_type, credits_charged FROM saas_jobs"
                " WHERE site_id = ? AND status = 'done'", (site_id,)).fetchall()
        return sum(int(r[1] or 0) or CREDIT_COSTS.get(r[0], 0) for r in rows)

    def site_revenue_total(self, site_id: str) -> dict | None:
        """The site's verified revenue {"total_cents", "currency"},
        ignoring the display setting — for the owner's own on-demand
        reveal only (the eye button). None without a Stripe sales
        connection: no Stripe, no revenue figure."""
        connection = self.get_connection(site_id, "stripe_sales")
        if not (connection and connection.get("status") == "connected"):
            return None
        countable = [c for c in self.list_conversions(site_id)
                     if not c.get("refunded_at") and not c.get("disputed_at")]
        total = sum(int(c["amount_cents"]) for c in countable)
        currency = (countable[0]["currency"] if countable else "usd")
        return {"total_cents": total, "currency": currency}

    def revenue_for_site(self, site_id: str) -> dict | None:
        """Revenue + count + detail rows for one site's report/funnel
        — or None when the site does not exist. The three display
        settings are respected separately: revenue_show OFF hides
        every dollar figure (the total and the per-sale amounts —
        amounts are stripped from the rows themselves, so they cannot
        leak through a template); count_show OFF hides the
        paying-customer count; details_show OFF hides the per-sale
        rows entirely. A hidden value is returned as None / [] —
        never a figure the customer chose to hide. The sales are
        still recorded either way."""
        site = self.get_site(site_id)
        if not site:
            return None
        count = self.paying_customer_count(site_id)
        connection = self.get_connection(site_id, "stripe_sales")
        show_count = bool(site.get("count_show", 1))
        show_revenue = bool(site.get("revenue_show"))
        show_details = bool(site.get("details_show", 1))
        stripe_connected = bool(
            connection and connection.get("status") == "connected")
        conversions: list[dict] = []
        revenue = None
        if show_details:
            conversions = self.list_conversions(site_id)
            if not show_revenue:
                # Amounts are revenue figures: strip them here so a
                # template cannot render them by accident.
                conversions = [dict(c, amount_cents=None)
                               for c in conversions]
        if show_revenue and stripe_connected:
            revenue = self.site_revenue_total(site_id)
        return {"paying_customers": count if show_count else None,
                "revenue": revenue,
                "conversions": conversions}

    def conversion_status_counts(self, site_ids: list[str]) -> dict:
        """Verified / pending / unattributed paying customers across
        the given sites — the Conversion Status breakdown.
        Verified = the Axionory signature reached the payment
        (attribution "ventoryn"). Pending = owner-recorded sales
        (source "manual") that no Stripe event has verified yet.
        Unattributed = a real Stripe payment with no signature.
        Never guessed: the three buckets are exactly the recorded
        states."""
        counts = {"verified": 0, "pending": 0, "unattributed": 0,
                  "total": 0}
        for site_id in site_ids:
            for c in self.list_conversions(site_id, limit=1000):
                if c.get("refunded_at") or c.get("disputed_at"):
                    continue
                counts["total"] += 1
                if c.get("attribution") == "ventoryn":
                    counts["verified"] += 1
                elif c.get("source") == "manual":
                    counts["pending"] += 1
                else:
                    counts["unattributed"] += 1
        return counts

    def verified_trend(self, site_ids: list[str],
                       days: int = 30) -> list[dict]:
        """Cumulative verified paying customers by day, oldest first:
        [{"date": "2026-11-01", "verified": 3}, ...] over the last
        `days` days. Real conversion dates only — a day with no
        verified sale carries the previous total, and an empty
        account returns []. Dates are UTC throughout: conversions
        are timestamped in UTC (see `_now`), so "today" is the UTC
        date, or a sale made after 19:00 EST would land in
        tomorrow's bucket and the last point would read 0."""
        today = _now().date()
        start = today - timedelta(days=days)
        by_day: dict[str, int] = {}
        for site_id in site_ids:
            for c in self.list_conversions(site_id, limit=1000):
                if c.get("attribution") != "ventoryn":
                    continue
                if c.get("refunded_at") or c.get("disputed_at"):
                    continue
                try:
                    day = datetime.fromisoformat(
                        c["created_at"]).date()
                except (ValueError, TypeError):
                    continue
                if day >= start:
                    by_day[day.isoformat()] = by_day.get(
                        day.isoformat(), 0) + 1
        if not by_day:
            return []
        points: list[dict] = []
        running = 0
        day = start
        while day <= today:
            running += by_day.get(day.isoformat(), 0)
            points.append({"date": day.isoformat(), "verified": running})
            day += timedelta(days=1)
        return points

    def verified_in_last_days(self, site_ids: list[str],
                              days: int = 7) -> int:
        """Verified paying customers in the last `days` days (the
        "+N verified customers (7 days)" pill)."""
        cutoff = _now() - timedelta(days=days)
        n = 0
        for site_id in site_ids:
            for c in self.list_conversions(site_id, limit=1000):
                if c.get("attribution") != "ventoryn":
                    continue
                if c.get("refunded_at") or c.get("disputed_at"):
                    continue
                try:
                    when = datetime.fromisoformat(c["created_at"])
                except (ValueError, TypeError):
                    continue
                if when >= cutoff:
                    n += 1
        return n

    def admin_revenue_totals(self) -> dict:
        """Platform totals for /admin. Dollar figures include ONLY
        sites whose revenue toggle is ON (and whose Stripe sales is
        connected); the paying-customer count includes ONLY sites
        whose count toggle is ON. A site with either toggle OFF
        contributes nothing to that figure — no dollar figure and no
        count from it appears anywhere on Axionory."""
        total_cents = 0
        currency = "usd"
        paying = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.id, s.revenue_show, s.count_show, c.status"
                " FROM saas_sites s"
                " LEFT JOIN saas_connections c ON c.site_id = s.id"
                " AND c.kind = 'stripe_sales'").fetchall()
        for row in rows:
            site_id = row[0]
            if row[2]:
                paying += self.paying_customer_count(site_id)
            if row[1] and row[3] == "connected":
                conversions = [c for c in self.list_conversions(site_id)
                              if not c.get("refunded_at")
                              and not c.get("disputed_at")]
                total_cents += sum(int(c["amount_cents"]) for c in conversions)
                if conversions:
                    currency = conversions[0]["currency"]
        return {"total_cents": total_cents, "currency": currency,
                "paying_customers": paying}

    # -- Axionory signature records ----------------------------------------
    def record_signature(self, site_id: str, tag: str, action_id: str,
                         agent: str, job_id: str, target_url: str) -> dict:
        """Record a signed link when it is created: what it points
        to, which agent, which job, when. The tag is what a payment
        later carries to prove attribution."""
        sig_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_signatures (id, site_id, tag, action_id,"
                " agent, job_id, target_url, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sig_id, site_id, tag, action_id, agent, job_id,
                 target_url, _iso(_now())))
        return {"id": sig_id, "site_id": site_id, "tag": tag,
                "action_id": action_id, "agent": agent, "job_id": job_id,
                "target_url": target_url}

    def get_signature_by_tag(self, site_id: str, tag: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_signatures WHERE site_id = ? AND tag = ?",
                (site_id, tag)).fetchone()
        return _row_dict(row) if row else None

    def list_signatures(self, site_id: str, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_signatures WHERE site_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (site_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    # -- social drafts (approval-first posting) ------------------------------
    # A draft is never posted by creating it — only an explicit, separate
    # approve action (post_to_x) calls the provider. Compose != approve.
    def create_social_draft(self, site_id: str, kind: str, text: str,
                            link_url: str = "", campaign_id: str = "",
                            uploaded_video_id: str = "") -> dict:
        draft_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_social_drafts (id, site_id, kind, text,"
                " link_url, campaign_id, uploaded_video_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (draft_id, site_id, kind, text, link_url, campaign_id,
                 uploaded_video_id, _iso(_now())))
        return self.get_social_draft(draft_id)

    # -- competitor tracking (Holo gap 3) ---------------------------------
    # A site tracks ITS rivals (tenant isolation is the site_id column,
    # same as social drafts and campaigns). Findings are stored only
    # from a real provider report (see ventoryn.competitor_trends) —
    # never invented. The empty state is honest everywhere:
    # competitor_summary() says "no competitor data yet".

    def add_competitor(self, site_id: str, name: str, url: str = "",
                       notes: str = "") -> dict:
        """Track one rival for a site. Raises SaasError on an empty name
        or a bad URL (validate_site_url); duplicate names for a site are
        allowed — rivals can share a name, they cannot share a row."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise SaasError("Give the competitor a name.")
        try:
            clean_url = validate_site_url(url) if (url or "").strip() else ""
        except ValueError as exc:
            raise SaasError(str(exc)) from exc
        competitor_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_competitors (id, site_id, name, url,"
                " notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (competitor_id, site_id, clean_name[:200], clean_url,
                 (notes or "")[:500], _iso(_now())))
        return self.get_competitor(competitor_id)

    def get_competitor(self, competitor_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_competitors WHERE id = ?",
                (competitor_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_competitors(self, site_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_competitors WHERE site_id = ?"
                " ORDER BY created_at",
                (site_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def remove_competitor(self, site_id: str, competitor_id: str) -> bool:
        """Stop tracking a rival; its findings go with it. Returns False
        when no such rival exists for this site (a rival of another
        site is never touched). Findings are matched by the rival's id
        and by its name — provider findings carry the rival's name, not
        the store id, so both must be cleared."""
        rival = self.get_competitor(competitor_id)
        if rival is None or rival.get("site_id") != site_id:
            return False
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM saas_competitors WHERE id = ? AND site_id = ?",
                (competitor_id, site_id))
            self._conn.execute(
                "DELETE FROM saas_competitor_findings"
                " WHERE site_id = ? AND (competitor_id = ? OR competitor = ?)",
                (site_id, competitor_id, rival.get("name") or ""))
        return True

    def record_competitor_findings(self, site_id: str,
                                   findings: list[dict]) -> int:
        """Store provider findings for a site. Deduped on
        (site_id, url, title) so a re-fetch never duplicates a finding;
        a finding with no title is skipped (a title is what the plan
        shows). Returns how many new rows were stored."""
        stored = 0
        with self._lock, self._conn:
            for f in findings or []:
                title = str(f.get("title") or "").strip()
                if not title:
                    continue
                url = str(f.get("url") or "")
                exists = self._conn.execute(
                    "SELECT 1 FROM saas_competitor_findings"
                    " WHERE site_id = ? AND url = ? AND title = ? LIMIT 1",
                    (site_id, url, title)).fetchone()
                if exists:
                    continue
                self._conn.execute(
                    "INSERT INTO saas_competitor_findings (id, site_id,"
                    " competitor_id, competitor, kind, title, text, url,"
                    " source, observed_at, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (_new_id(), site_id, str(f.get("competitor_id") or ""),
                     str(f.get("competitor") or "")[:200],
                     str(f.get("kind") or ""), title[:500],
                     str(f.get("text") or "")[:2000], url,
                     str(f.get("source") or ""),
                     str(f.get("observed_at") or _iso(_now())),
                     _iso(_now())))
                stored += 1
        return stored

    def list_competitor_findings(self, site_id: str,
                                 limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_competitor_findings WHERE site_id = ?"
                " ORDER BY observed_at DESC, created_at DESC LIMIT ?",
                (site_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def competitor_summary(self, site_id: str) -> dict:
        """The honest state for a site: tracked rivals + stored
        findings, or the empty state. Every surface renders this same
        message — never a fabricated rival, post, or trend."""
        competitors = self.list_competitors(site_id)
        findings = self.list_competitor_findings(site_id)
        if not findings:
            message = "no competitor data yet"
            status = "no_data"
        else:
            message = (f"{len(findings)} finding(s) from "
                       f"{len(competitors)} tracked rival(s)")
            status = "has_data"
        return {"competitors": competitors, "findings": findings,
                "status": status, "message": message}

    # -- alerts read state ---------------------------------------------------
    def mark_alert_read(self, account_id: str, key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO saas_alert_reads (account_id, alert_key, read_at)"
                " VALUES (?, ?, ?)", (account_id, str(key)[:200], _iso(_now())))

    def read_alert_keys(self, account_id: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT alert_key FROM saas_alert_reads WHERE account_id = ?",
                (account_id,)).fetchall()
        return {r[0] for r in rows}

    # -- campaigns ----------------------------------------------------------
    def create_campaign(self, site_id: str, account_id: str, *, days: int,
                        posts_per_day: float, with_link: bool,
                        source: str = "manual", platform: str = "x") -> dict:
        campaign_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_campaigns (id, site_id, account_id, platform,"
                " days, posts_per_day, with_link, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (campaign_id, site_id, account_id, platform, int(days),
                 float(posts_per_day), 1 if with_link else 0, source, _iso(_now())))
        return self.get_campaign(campaign_id)

    def get_campaign(self, campaign_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM saas_campaigns WHERE id = ?",
                                     (campaign_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_campaigns(self, account_id: str, status: str | None = None,
                       limit: int = 30) -> list[dict]:
        q = "SELECT * FROM saas_campaigns WHERE account_id = ?"
        args: list = [account_id]
        if status:
            q += " AND status = ?"
            args.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [_row_dict(r) for r in rows]

    def open_campaign_for_site(self, site_id: str) -> dict | None:
        """A proposal still waiting for the owner, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_campaigns WHERE site_id = ? AND status = 'proposed'"
                " ORDER BY created_at DESC LIMIT 1", (site_id,)).fetchone()
        return _row_dict(row) if row else None

    def campaign_drafts(self, campaign_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_social_drafts WHERE campaign_id = ?"
                " ORDER BY created_at, rowid", (campaign_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def set_campaign_status(self, campaign_id: str, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_campaigns SET status = ?, decided_at = ? WHERE id = ?",
                (status, _iso(_now()), campaign_id))

    def schedule_draft(self, draft_id: str, when_iso: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_social_drafts SET status = 'scheduled', scheduled_for = ?"
                " WHERE id = ? AND status = 'pending'", (when_iso, draft_id))

    def remove_campaign_draft(self, draft_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_social_drafts SET status = 'rejected', decided_at = ?"
                " WHERE id = ? AND status IN ('pending', 'scheduled', 'held')",
                (_iso(_now()), draft_id))

    def requeue_draft(self, draft_id: str, when_iso: str, note: str) -> None:
        """Keep an approved draft queued for a later retry, with the
        reason it could not go out (X balance zero, posting paused).
        Unlike hold_draft this is not terminal: the draft stays
        'scheduled' and the posting run tries again at when_iso."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_social_drafts SET status = 'scheduled',"
                " scheduled_for = ?, note = ? WHERE id = ?"
                " AND status IN ('scheduled', 'held')",
                (when_iso, note[:300], draft_id))

    def hold_draft(self, draft_id: str, note: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_social_drafts SET status = 'held', note = ? WHERE id = ?",
                (note[:300], draft_id))

    def due_scheduled_drafts(self, now_iso: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_social_drafts WHERE status = 'scheduled'"
                " AND scheduled_for <> '' AND scheduled_for <= ?"
                " ORDER BY scheduled_for", (now_iso,)).fetchall()
        return [_row_dict(r) for r in rows]

    def get_social_draft(self, draft_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_social_drafts WHERE id = ?",
                (draft_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_social_drafts(self, site_id: str, limit: int = 20) -> list[dict]:
        """Single posts only. A campaign's posts are managed with their
        campaign (campaign_drafts) — approved as a whole and posted on
        their dates — so they never appear here with an Approve & post
        button of their own."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_social_drafts WHERE site_id = ?"
                " AND campaign_id = '' ORDER BY created_at DESC LIMIT ?",
                (site_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def decide_social_draft(self, draft_id: str, status: str,
                            signature_tag: str = "", tweet_id: str = ""
                            ) -> bool:
        """Record the outcome of an approve/reject/post decision.
        Only a still-pending draft is updated — a draft already
        decided cannot be decided again."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE saas_social_drafts SET status = ?, signature_tag = ?,"
                " tweet_id = ?, decided_at = ?"
                " WHERE id = ? AND status IN ('pending', 'scheduled', 'held')",
                (status, signature_tag, tweet_id, _iso(_now()), draft_id))
        return cur.rowcount > 0

    # -- uploaded videos (owner MP4s, approval-first posting) -------------
    # Metadata only; the file itself lives in the upload folder under
    # its generated stored_name (ventoryn/video_uploads.py). A video
    # row never publishes anything — its draft does, after approval.
    def create_uploaded_video(self, account_id: str, site_id: str, *,
                              original_name: str, stored_name: str,
                              size_bytes: int, content_type: str,
                              sha256: str, source: str = "upload") -> dict:
        video_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_uploaded_videos (id, account_id, site_id,"
                " original_name, stored_name, size_bytes, content_type,"
                " sha256, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (video_id, account_id, site_id, original_name[:200],
                 stored_name, int(size_bytes), content_type, sha256,
                 source, _iso(_now())))
        return self.get_uploaded_video(video_id)

    def get_uploaded_video(self, video_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_uploaded_videos WHERE id = ?",
                (video_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_uploaded_videos(self, account_id: str,
                             limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_uploaded_videos WHERE account_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (account_id, limit)).fetchall()
        return [_row_dict(r) for r in rows]

    def uploaded_video_by_sha256(self, account_id: str, site_id: str,
                                 sha256: str) -> dict | None:
        """The same file already imported/uploaded for this site, if
        any — the import script uses it to stay idempotent."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_uploaded_videos WHERE account_id = ?"
                " AND site_id = ? AND sha256 = ?"
                " ORDER BY created_at LIMIT 1",
                (account_id, site_id, sha256)).fetchone()
        return _row_dict(row) if row else None

    def draft_for_uploaded_video(self, video_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_social_drafts"
                " WHERE uploaded_video_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (video_id,)).fetchone()
        return _row_dict(row) if row else None

    # -- newsletters (draft-first, approval-gated sending) ------------------
    # A newsletter is never sent by creating it — only an explicit,
    # separate approve action (newsletters.approve_newsletter)
    # followed by newsletters.send_newsletter calls the provider.
    # Compose != approve != send.
    def create_newsletter(self, site_id: str, account_id: str, *,
                          subject: str, body_text: str,
                          sections: list | None = None,
                          from_email: str = "",
                          recipients: list | None = None) -> dict:
        newsletter_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_newsletters (id, site_id, account_id,"
                " subject, body_text, sections_json, from_email,"
                " recipients_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (newsletter_id, site_id, account_id, subject, body_text,
                 json.dumps(sections or []), from_email,
                 json.dumps(recipients or []), _iso(_now())))
        return self.get_newsletter(newsletter_id)

    @staticmethod
    def _newsletter_row(row) -> dict | None:
        """A newsletter row with its JSON columns decoded to lists."""
        if row is None:
            return None
        d = _row_dict(row)
        for key in ("sections", "recipients"):
            raw = d.pop(f"{key}_json", "[]")
            try:
                d[key] = json.loads(raw) if raw else []
            except ValueError:
                d[key] = []
            if not isinstance(d[key], list):
                d[key] = []
        return d

    def get_newsletter(self, newsletter_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_newsletters WHERE id = ?",
                (newsletter_id,)).fetchone()
        return self._newsletter_row(row)

    def list_newsletters(self, site_id: str, limit: int = 20) -> list[dict]:
        """Only this site's newsletters — per-site storage, so one
        tenant never sees another's drafts or send records."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_newsletters WHERE site_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (site_id, limit)).fetchall()
        return [self._newsletter_row(r) for r in rows]

    def decide_newsletter(self, newsletter_id: str, status: str,
                          decided_by: str = "") -> bool:
        """Record an approve/reject/send-failure decision. Only a
        still-draft newsletter can be approved or rejected, only an
        approved one can be marked send-failed, and only a failed one
        can be re-approved for a retry — a newsletter already decided
        (sent, rejected) cannot be decided again."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE saas_newsletters SET status = ?, decided_at = ?,"
                " decided_by = ?"
                " WHERE id = ? AND ((status = 'draft' AND ? IN"
                " ('approved', 'rejected')) OR (status = 'approved'"
                " AND ? = 'send_failed') OR (status = 'send_failed'"
                " AND ? = 'approved'))",
                (status, _iso(_now()), decided_by, newsletter_id,
                 status, status, status))
        return cur.rowcount > 0

    def mark_newsletter_sent(self, newsletter_id: str,
                             resend_id: str) -> bool:
        """Draft-approved → sent, with the provider id. Only an
        approved newsletter can be marked sent."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE saas_newsletters SET status = 'sent',"
                " resend_id = ?, sent_at = ?"
                " WHERE id = ? AND status = 'approved'",
                (resend_id, _iso(_now()), newsletter_id))
        return cur.rowcount > 0

    def record_newsletter_send(self, newsletter_id: str, site_id: str,
                               status: str, resend_id: str = "",
                               recipient_count: int = 0,
                               error: str = "") -> dict:
        """One row per send attempt — failures are recorded too, so a
        refused send is visible, never silent."""
        send_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_newsletter_sends (id, newsletter_id,"
                " site_id, status, resend_id, recipient_count, error,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (send_id, newsletter_id, site_id, status, resend_id,
                 int(recipient_count), error[:500], _iso(_now())))
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_newsletter_sends WHERE id = ?",
                (send_id,)).fetchone()
        return _row_dict(row) if row else {}

    def list_newsletter_sends(self, newsletter_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_newsletter_sends WHERE newsletter_id = ?"
                " ORDER BY created_at, rowid", (newsletter_id,)).fetchall()
        return [_row_dict(r) for r in rows]
    # -- newsletter CASL consent / suppression ---------------------------
    # CASL puts the burden of proving consent on the sender, so every
    # consent and every unsubscribe is an append-only log row, and the
    # current state lives in saas_newsletter_subscribers. An
    # unsubscribe (suppression) always wins: a later tenant
    # attestation never resurrects a suppressed address.
    @staticmethod
    def _norm_email(email: str) -> str:
        return str(email or "").strip().lower()

    def _log_consent_event(self, site_id, email, event, source,
                           recorded_by, detail):
        self._conn.execute(
            "INSERT INTO saas_newsletter_consent_log (id, site_id,"
            " email, event, source, recorded_by, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_new_id(), site_id, email, event, source, recorded_by,
             detail[:500], _iso(_now())))

    def record_newsletter_consent(self, site_id: str, email: str, *,
                                  source: str, recorded_by: str = "",
                                  detail: str = "") -> bool:
        """Record consent for one recipient. Returns False (and logs
        the blocked attempt) when the address has unsubscribed —
        suppression is never overridden by an attestation."""
        email = self._norm_email(email)
        if not email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status FROM saas_newsletter_subscribers"
                " WHERE site_id = ? AND email = ?",
                (site_id, email)).fetchone()
            if row is not None and row[0] == "unsubscribed":
                self._log_consent_event(
                    site_id, email, "consent_blocked_suppressed",
                    source, recorded_by, detail)
                return False
            now = _iso(_now())
            self._conn.execute(
                "INSERT INTO saas_newsletter_subscribers (site_id,"
                " email, status, consent_source, consent_at,"
                " unsubscribed_at, updated_at)"
                " VALUES (?, ?, 'consented', ?, ?, NULL, ?)"
                " ON CONFLICT(site_id, email) DO UPDATE SET"
                " status = 'consented', consent_source = excluded."
                "consent_source, consent_at = excluded.consent_at,"
                " updated_at = excluded.updated_at",
                (site_id, email, source, now, now))
            self._log_consent_event(site_id, email, "consent", source,
                                    recorded_by, detail)
        return True

    def unsubscribe_newsletter_recipient(self, site_id: str,
                                         email: str, *,
                                         source: str = "unsubscribe_link"
                                         ) -> bool:
        """Suppress one address for this site, effective immediately.
        Works even with no prior consent row (the suppression itself
        is the record)."""
        email = self._norm_email(email)
        if not email:
            return False
        with self._lock, self._conn:
            now = _iso(_now())
            self._conn.execute(
                "INSERT INTO saas_newsletter_subscribers (site_id,"
                " email, status, consent_source, consent_at,"
                " unsubscribed_at, updated_at)"
                " VALUES (?, ?, 'unsubscribed', '', NULL, ?, ?)"
                " ON CONFLICT(site_id, email) DO UPDATE SET"
                " status = 'unsubscribed',"
                " unsubscribed_at = excluded.unsubscribed_at,"
                " updated_at = excluded.updated_at",
                (site_id, email, now, now))
            self._log_consent_event(site_id, email, "unsubscribe",
                                    source, "", "")
        return True

    def newsletter_subscriber(self, site_id: str,
                              email: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_newsletter_subscribers"
                " WHERE site_id = ? AND email = ?",
                (site_id, self._norm_email(email))).fetchone()
        return _row_dict(row) if row else None

    def newsletter_consent_log(self, site_id: str,
                               email: str | None = None) -> list[dict]:
        with self._lock:
            if email:
                rows = self._conn.execute(
                    "SELECT * FROM saas_newsletter_consent_log"
                    " WHERE site_id = ? AND email = ?"
                    " ORDER BY created_at, rowid",
                    (site_id, self._norm_email(email))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM saas_newsletter_consent_log"
                    " WHERE site_id = ? ORDER BY created_at, rowid",
                    (site_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def record_newsletter_recipient_send(self, newsletter_id: str,
                                         email: str, resend_id: str
                                         ) -> None:
        """Per-recipient send record so a retry after a partial
        failure never re-sends to someone who already got it."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO"
                " saas_newsletter_recipient_sends (newsletter_id,"
                " email, status, resend_id, created_at)"
                " VALUES (?, ?, 'sent', ?, ?)",
                (newsletter_id, self._norm_email(email), resend_id,
                 _iso(_now())))

    def newsletter_recipients_sent(self, newsletter_id: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT email FROM saas_newsletter_recipient_sends"
                " WHERE newsletter_id = ? AND status = 'sent'",
                (newsletter_id,)).fetchall()
        return {r[0] for r in rows}

    # -- publishing queue (Gap 6) -----------------------------------------
    def enqueue_publishing_item(self, site_id: str, draft_id: str,
                                channel: str, reason: str) -> dict | None:
        """Hold one approved-but-not-yet-posted draft in the publishing
        queue. One row per draft (UNIQUE draft_id) — a second enqueue
        returns the existing row. Returns the row, or None when the
        draft does not exist or does not belong to this site."""
        draft = self.get_social_draft(draft_id)
        if draft is None or draft["site_id"] != site_id:
            return None
        item_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO saas_publishing_queue"
                " (id, site_id, draft_id, channel, reason, enqueued_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (item_id, site_id, draft_id, channel, reason[:500],
                 _iso(_now())))
            row = self._conn.execute(
                "SELECT * FROM saas_publishing_queue WHERE draft_id = ?",
                (draft_id,)).fetchone()
        return _row_dict(row) if row else None

    def list_publishing_items(self, site_id: str) -> list[dict]:
        """Queued items for a site whose draft is still waiting
        (pending/scheduled). Rows whose draft was posted, rejected,
        or deleted are pruned here — the queue never shows a draft
        that already has an outcome."""
        self.prune_publishing_items(site_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_publishing_queue WHERE site_id = ?"
                " ORDER BY enqueued_at, rowid", (site_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def get_publishing_item(self, item_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_publishing_queue WHERE id = ?",
                (item_id,)).fetchone()
        return _row_dict(row) if row else None

    def remove_publishing_item(self, item_id: str) -> bool:
        """Cancel a queued item. The draft itself is untouched — it
        stays pending and can still be approved through its own route."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM saas_publishing_queue WHERE id = ?",
                (item_id,))
        return cur.rowcount > 0

    def prune_publishing_items(self, site_id: str) -> int:
        """Drop queued rows whose draft is no longer waiting (posted,
        rejected, held, or gone). Returns how many rows were dropped."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM saas_publishing_queue WHERE site_id = ?"
                " AND draft_id NOT IN (SELECT id FROM saas_social_drafts"
                " WHERE status IN ('pending', 'scheduled'))",
                (site_id,))
        return cur.rowcount

    def has_successful_post(self, site_id: str, channel: str) -> bool:
        """True only when a real post from Axionory is on record for
        this site and channel: a social draft decided 'posted', or a
        TikTok post that reached PUBLISH_COMPLETE. Never inferred
        from a connection — a connected channel that never posted
        reads False."""
        with self._lock:
            if channel == "tiktok":
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM saas_tiktok_posts WHERE site_id = ?"
                    " AND status = 'PUBLISH_COMPLETE'",
                    (site_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM saas_social_drafts"
                    " WHERE site_id = ? AND kind = ? AND status = 'posted'",
                    (site_id, channel)).fetchone()
        return bool(row and row[0])

    def record_x_post_cost(self, site_id: str, draft_id: str,
                           cost_usd_cents: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_x_post_log (id, site_id, draft_id,"
                " cost_usd_cents, created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id(), site_id, draft_id, cost_usd_cents, _iso(_now())))

    def x_spend_this_month_usd(self, site_id: str) -> float:
        """Sum of recorded X post cost for this site in the current UTC
        calendar month — real recorded spend only, never an estimate
        of future spend. The basis for the monthly budget cap."""
        month_start = _now().replace(day=1, hour=0, minute=0, second=0,
                                     microsecond=0)
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd_cents), 0) FROM saas_x_post_log"
                " WHERE site_id = ? AND created_at >= ?",
                (site_id, _iso(month_start))).fetchone()
        return int(row[0]) / 100

    # -- Meta data deletion requests ------------------------------------
    def site_ids_with_connection(self, kind: str) -> list[str]:
        """Sites with a stored (non-empty) connection of this kind."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT site_id FROM saas_connections WHERE kind = ?"
                " AND detail IS NOT NULL AND detail NOT IN ('', '{}')", (kind,)).fetchall()
        return [r[0] for r in rows]

    def record_meta_deletion(self, removed: int) -> str:
        code = secrets.token_hex(8)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_meta_deletions (code, removed, created_at) VALUES (?, ?, ?)",
                (code, removed, _iso(_now())))
        return code

    def get_meta_deletion(self, code: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM saas_meta_deletions WHERE code = ?",
                                     (code,)).fetchone()
        return _row_dict(row) if row else None

    # -- TikTok posts of approved videos --------------------------------
    def add_tiktok_post(self, site_id: str, job_id: str, publish_id: str, mode: str,
                        privacy: str, title: str) -> dict:
        row = {"id": secrets.token_hex(12), "site_id": site_id, "job_id": job_id,
               "publish_id": publish_id, "mode": mode, "privacy": privacy,
               "title": title, "status": "PROCESSING_UPLOAD", "fail_reason": "",
               "created_at": _iso(_now()), "updated_at": _iso(_now())}
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_tiktok_posts (id, site_id, job_id, publish_id, mode,"
                " privacy, title, status, fail_reason, created_at, updated_at)"
                " VALUES (:id, :site_id, :job_id, :publish_id, :mode, :privacy, :title,"
                " :status, :fail_reason, :created_at, :updated_at)", row)
        return row

    def get_tiktok_post(self, post_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM saas_tiktok_posts WHERE id = ?",
                                     (post_id,)).fetchone()
        return _row_dict(row) if row else None

    def tiktok_posts_for_job(self, job_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saas_tiktok_posts WHERE job_id = ? ORDER BY created_at DESC",
                (job_id,)).fetchall()
        return [_row_dict(r) for r in rows]

    def tiktok_posts_today(self, site_id: str) -> int:
        cutoff = _iso(_now() - timedelta(days=1))
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM saas_tiktok_posts WHERE site_id = ? AND created_at > ?",
                (site_id, cutoff)).fetchone()[0]

    def set_tiktok_post_status(self, post_id: str, status: str, fail_reason: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_tiktok_posts SET status = ?, fail_reason = ?, updated_at = ?"
                " WHERE id = ?", (status, fail_reason, _iso(_now()), post_id))

    def video_review_status(self, job_id: str) -> str:
        """pending (no decision yet), approved or rejected."""
        with self._lock:
            row = self._conn.execute("SELECT status FROM saas_video_reviews WHERE job_id = ?",
                                     (job_id,)).fetchone()
        return row[0] if row else "pending"

    def set_video_review(self, job_id: str, account_id: str, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_video_reviews (job_id, account_id, status, decided_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET status = excluded.status,"
                " decided_at = excluded.decided_at", (job_id, account_id, status, _iso(_now())))

    # -- video ad jobs (Gap 5: script/storyboard + render-job slot) -----------
    # A video ad is a draft until a human approves it (see
    # ventoryn/video_ads.py publish_video_ad, which reads the same
    # saas_video_reviews record the Approvals page uses). The render
    # provider is never stored here — only its name and the job id it
    # returned. No key, no secret, ever lands in this table.

    def create_video_ad_job(self, account_id: str, site_id: str,
                            script: dict) -> dict:
        """A video-ad render job, queued. ``provider_status`` starts at
        ``awaiting_provider``: with no provider configured the job
        honestly waits — nothing is rendered, no URL is invented."""
        job_id = _new_id()
        now = _iso(_now())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_video_ad_jobs (id, account_id, site_id,"
                " script_json, status, provider, provider_status,"
                " provider_job_id, video_url, error, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'queued', '', 'awaiting_provider',"
                " '', '', '', ?, ?)",
                (job_id, account_id, site_id, json.dumps(script), now, now))
        return self.get_video_ad_job(job_id)

    def get_video_ad_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_video_ad_jobs WHERE id = ?",
                (job_id,)).fetchone()
        if not row:
            return None
        job = _row_dict(row)
        job["script"] = json.loads(job.pop("script_json") or "{}")
        return job

    def list_video_ad_jobs(self, account_id: str,
                           site_id: str | None = None) -> list[dict]:
        with self._lock:
            if site_id:
                rows = self._conn.execute(
                    "SELECT * FROM saas_video_ad_jobs WHERE account_id = ?"
                    " AND site_id = ? ORDER BY created_at DESC",
                    (account_id, site_id)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM saas_video_ad_jobs WHERE account_id = ?"
                    " ORDER BY created_at DESC", (account_id,)).fetchall()
        out = []
        for r in rows:
            job = _row_dict(r)
            job["script"] = json.loads(job.pop("script_json") or "{}")
            out.append(job)
        return out

    def update_video_ad_job(self, job_id: str, **fields) -> dict | None:
        """Set render fields (status, provider, provider_status,
        provider_job_id, video_url, error). Only the lifecycle in
        ventoryn/video_ads.py moves ``status``; this is the storage
        behind it, not a second state machine."""
        allowed = {"status", "provider", "provider_status",
                   "provider_job_id", "video_url", "error"}
        changes = {k: v for k, v in fields.items() if k in allowed}
        if not changes:
            return self.get_video_ad_job(job_id)
        changes["updated_at"] = _iso(_now())
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE saas_video_ad_jobs SET {sets} WHERE id = ?",
                (*changes.values(), job_id))
        return self.get_video_ad_job(job_id)

    def record_media_usage(self, account_id: str, site_id: str, provider: str,
                           units: float, unit: str, amount_usd: float | None,
                           job_ref: str = "") -> None:
        """Usage of a paid media API (ElevenLabs characters, HeyGen video
        seconds) for one website. ``amount_usd`` is None when the owner
        has not set his plan's rate — the usage is still recorded. Kept
        apart from social posting spend so it never counts toward the
        posting caps."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_media_spend (id, account_id, site_id, provider, job_ref,"
                " units, unit, amount_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_new_id(), account_id, site_id, provider, job_ref, float(units), unit,
                 None if amount_usd is None else float(amount_usd), _iso(_now())))

    def media_spend_usd(self, site_id: str) -> float:
        """Dollar spend on media APIs for a website (priced usage only)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM saas_media_spend"
                " WHERE site_id = ? AND amount_usd IS NOT NULL", (site_id,)).fetchone()
        return float(row[0])

    def record_social_spend(self, account_id: str, site_id: str,
                            provider: str, draft_id: str,
                            amount_usd: float) -> dict:
        """Record provider spend for one CONFIRMED published post.
        Only the publish path calls this, and only after the provider
        confirmed the post — a failed or ambiguous publish records
        nothing."""
        spend_id = _new_id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_social_spend (id, account_id, site_id,"
                " provider, draft_id, amount_usd, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (spend_id, account_id, site_id, provider, draft_id,
                 float(amount_usd), _iso(_now())))
        return {"id": spend_id, "account_id": account_id,
                "site_id": site_id, "provider": provider,
                "draft_id": draft_id, "amount_usd": float(amount_usd)}

    def social_spend_in_period(self, since_iso: str,
                               account_id: str | None = None,
                               site_id: str | None = None) -> float:
        """Total recorded social spend since `since_iso` (ISO UTC),
        optionally scoped to one account or one site. Unscoped it is
        the platform-wide total — the global daily cap.

        The total covers BOTH spend tables: saas_social_spend (the
        Facebook/Instagram publish path) AND saas_x_post_log (X posts,
        recorded in whole cents by post_to_x) — otherwise the caps
        would be blind to real X spend. The X log carries no
        account_id, so the per-account scope joins it to saas_sites.
        """
        social_q = ("SELECT COALESCE(SUM(amount_usd), 0)"
                    " FROM saas_social_spend WHERE created_at >= ?")
        x_q = ("SELECT COALESCE(SUM(cost_usd_cents), 0) / 100.0"
               " FROM saas_x_post_log WHERE created_at >= ?")
        params: list = [since_iso]
        x_params: list = [since_iso]
        if account_id is not None:
            social_q += " AND account_id = ?"
            params.append(account_id)
            x_q += (" AND site_id IN (SELECT id FROM saas_sites"
                    " WHERE account_id = ?)")
            x_params.append(account_id)
        if site_id is not None:
            social_q += " AND site_id = ?"
            params.append(site_id)
            x_q += " AND site_id = ?"
            x_params.append(site_id)
        with self._lock:
            social = self._conn.execute(social_q, params).fetchone()
            x_spent = self._conn.execute(x_q, x_params).fetchone()
        return float(social[0]) + float(x_spent[0])

    # -- Stripe webhook idempotency ------------------------------------------
    def record_stripe_event(self, event_id: str) -> bool:
        """True the first time an event id is seen, False on redelivery."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT 1 FROM saas_stripe_events WHERE event_id = ?",
                (event_id,)).fetchone()
            if row:
                return False
            self._conn.execute(
                "INSERT INTO saas_stripe_events (event_id, processed_at)"
                " VALUES (?, ?)", (event_id, _iso(_now())))
        return True

    def stripe_sales_secrets(self) -> list[tuple[str, str]]:
        """(site_id, webhook_secret) for every site that connected its
        own Stripe webhook. Secrets are DECRYPTED here for the
        signature check only — never logged or rendered."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT site_id, detail FROM saas_connections"
                " WHERE kind = 'stripe_sales' AND status = 'connected'"
            ).fetchall()
        out = []
        for site_id, detail in rows:
            raw = (json.loads(detail or "{}").get("webhook_secret") or "")
            secret = self._decrypt_secret(raw) if raw else ""
            if secret:
                out.append((site_id, secret))
        return out

    # -- admin sessions (password login for /admin) -------------------------
    def create_admin_session(self) -> str:
        """Create a 24h admin session. Returns the raw token — only
        its hash is stored, like the Google sessions."""
        token = secrets.token_urlsafe(32)
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_admin_sessions (token_hash, created_at,"
                " expires_at) VALUES (?, ?, ?)",
                (_hash_token(token), _iso(now),
                 _iso(now + timedelta(hours=ADMIN_SESSION_TTL_HOURS))))
        return token

    def check_admin_session(self, token: str) -> bool:
        """True for a live admin session. Sliding: a valid check
        extends the expiry by another 24 hours."""
        if not token:
            return False
        now = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT token_hash FROM saas_admin_sessions"
                " WHERE token_hash = ? AND expires_at > ?",
                (_hash_token(token), _iso(now))).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "UPDATE saas_admin_sessions SET expires_at = ?"
                " WHERE token_hash = ?",
                (_iso(now + timedelta(hours=ADMIN_SESSION_TTL_HOURS)),
                 _hash_token(token)))
            self._conn.commit()
        return True

    def delete_admin_session(self, token: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM saas_admin_sessions WHERE token_hash = ?",
                (_hash_token(token),))

    def get_admin_session(self, token: str) -> dict | None:
        """The admin session row (2FA-verified flag, expiry). The
        admin session is SEPARATE from the Google customer session —
        a signed-in Google session never opens /admin."""
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_admin_sessions WHERE token_hash = ?",
                (_hash_token(token),)).fetchone()
        return _row_dict(row) if row else None

    def mark_admin_session_totp_verified(self, token: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_admin_sessions SET totp_verified = 1"
                " WHERE token_hash = ?", (_hash_token(token),))

    # -- admin login rate limiting -----------------------------------------
    def record_admin_attempt(self, key: str, success: bool) -> None:
        """Record one admin login attempt from `key` (client address).
        A success clears the failure count; a failure adds one."""
        now = _iso(_now())
        with self._lock, self._conn:
            if success:
                self._conn.execute(
                    "DELETE FROM saas_admin_attempts WHERE key = ?", (key,))
                return
            row = self._conn.execute(
                "SELECT failures FROM saas_admin_attempts WHERE key = ?",
                (key,)).fetchone()
            failures = (int(row[0]) + 1) if row else 1
            locked_until = ""
            if failures >= ADMIN_LOGIN_MAX_FAILURES:
                locked_until = _iso(
                    _now() + timedelta(minutes=ADMIN_LOGIN_LOCKOUT_MINUTES))
            self._conn.execute(
                "INSERT INTO saas_admin_attempts (key, failures, locked_until)"
                " VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET"
                " failures = excluded.failures,"
                " locked_until = excluded.locked_until",
                (key, failures, locked_until))

    def admin_login_locked(self, key: str) -> bool:
        """True when `key` is locked out after too many wrong guesses."""
        with self._lock:
            row = self._conn.execute(
                "SELECT locked_until FROM saas_admin_attempts WHERE key = ?",
                (key,)).fetchone()
        if not row or not row[0]:
            return False
        try:
            return _now() < datetime.fromisoformat(row[0])
        except ValueError:
            return False

    # -- admin two-factor (same TOTP module as customer accounts) ---------
    # The admin has no account row, so its 2FA state lives in the
    # single-row saas_admin_totp table. Same flow as customers:
    # begin setup -> confirm with a code -> enabled. Until 2FA is
    # enabled, password-only login still works (so the build itself
    # never locks the operator out); once enabled, the code is
    # required at every login.
    def admin_totp_state(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_admin_totp WHERE id = 1").fetchone()
        if not row:
            return {"enabled": False, "has_pending": False}
        d = _row_dict(row)
        return {"enabled": bool(d.get("enabled")),
                "has_pending": bool(d.get("pending_secret"))}

    def begin_admin_totp_setup(self) -> dict:
        """Start admin 2FA setup. Returns the PLAINTEXT secret and
        backup codes — shown ONCE on the setup page, never stored
        in plaintext."""
        secret = new_secret()
        salt = secrets.token_hex(8)
        codes = new_backup_codes()
        hashes = [hash_backup_code(c, salt) for c in codes]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_admin_totp (id, pending_secret, salt,"
                " backup_hashes, updated_at) VALUES (1, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET pending_secret = excluded.pending_secret,"
                " salt = excluded.salt, backup_hashes = excluded.backup_hashes,"
                " updated_at = excluded.updated_at",
                (self._encrypt_secret(secret), salt, json.dumps(hashes),
                 _iso(_now())))
        return {"secret": secret, "backup_codes": codes}

    def confirm_admin_totp_setup(self, code: str) -> bool:
        """Complete admin 2FA setup with a code from the pending
        secret. Returns False on a wrong code (setup stays pending)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_admin_totp WHERE id = 1").fetchone()
        if not row or not row["pending_secret"]:
            return False
        try:
            secret = self._decrypt_secret(row["pending_secret"])
        except SaasError:
            return False
        if not verify_code(secret, code):
            return False
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_admin_totp SET secret_encrypted = ?,"
                " pending_secret = '', enabled = 1, updated_at = ?"
                " WHERE id = 1",
                (row["pending_secret"], _iso(_now())))
        return True

    def verify_admin_totp_code(self, code: str) -> bool:
        """True for a valid current TOTP code for the admin's ACTIVE
        secret. Backup codes are NOT accepted here."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_admin_totp WHERE id = 1").fetchone()
        if not row or not row["enabled"] or not row["secret_encrypted"]:
            return False
        try:
            secret = self._decrypt_secret(row["secret_encrypted"])
        except SaasError:
            return False
        return verify_code(secret, code)

    def consume_admin_backup_code(self, code: str) -> bool:
        """True (and the code is burned) for an unused admin backup code."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saas_admin_totp WHERE id = 1").fetchone()
        if not row or not row["backup_hashes"]:
            return False
        try:
            stored = json.loads(row["backup_hashes"])
        except (ValueError, TypeError):
            return False
        hit = verify_backup_code(code, row["salt"] or "", stored)
        if hit is None:
            return False
        stored = [h for h in stored if h != hit]
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_admin_totp SET backup_hashes = ? WHERE id = 1",
                (json.dumps(stored),))
        return True

    def get_admin_totp_pending_secret(self) -> str:
        """The PLAINTEXT pending admin secret for a setup in progress
        (so the setup page can re-show its QR code if the operator
        navigates away mid-setup). Empty when no setup is pending."""
        with self._lock:
            row = self._conn.execute(
                "SELECT pending_secret FROM saas_admin_totp WHERE id = 1"
            ).fetchone()
        if not row or not row[0]:
            return ""
        try:
            return self._decrypt_secret(row[0])
        except SaasError:
            return ""

    def regenerate_admin_backup_codes(self) -> list[str]:
        """Generate a FRESH set of admin backup codes (replacing any
        existing ones) and return the plaintext codes — the caller
        shows them ONCE (on the setup-success page) and never stores
        them in plaintext."""
        codes = new_backup_codes()
        salt = secrets.token_hex(8)
        hashes = [hash_backup_code(c, salt) for c in codes]
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_admin_totp SET salt = ?, backup_hashes = ?"
                " WHERE id = 1",
                (salt, json.dumps(hashes)))
        return codes

    def reset_admin_totp(self) -> None:
        """Operator reset of the ADMIN 2FA itself (only reachable
        from inside an admin session): wipes the secret and the
        enabled flag, so the next admin login is password-only until
        2FA is set up again."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE saas_admin_totp SET secret_encrypted = '',"
                " pending_secret = '', enabled = 0, backup_hashes = '[]'"
                " WHERE id = 1")

    # -- activity: who is live now, and what happened recently --------------
    # Honest presence, never invented: last_seen is stamped only when
    # a signed-in account actually makes a request, and the live list
    # is a 5-minute window on it. Events are recorded only where the
    # thing really happened (sign-in, site added, subscribed, job run).
    def touch_activity(self, account_id: str, action: str) -> None:
        """Stamp an account as seen now, doing `action`. Writes are
        throttled to one per minute per account — the Live Ops page
        polls every 5 seconds, and presence does not need per-poll
        precision."""
        now = _iso(_now())
        with self._lock:
            row = self._conn.execute(
                "SELECT last_seen_at FROM saas_activity WHERE account_id = ?",
                (account_id,)).fetchone()
            if row is not None:
                try:
                    last = datetime.fromisoformat(row[0])
                    if (_now() - last) < timedelta(seconds=60):
                        return
                except ValueError:
                    pass
            self._conn.execute(
                "INSERT INTO saas_activity (account_id, last_seen_at,"
                " last_action) VALUES (?, ?, ?)"
                " ON CONFLICT(account_id) DO UPDATE SET"
                " last_seen_at = excluded.last_seen_at,"
                " last_action = excluded.last_action",
                (account_id, now, action))
            self._conn.commit()

    def record_activity_event(self, account_id: str, kind: str,
                              detail: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO saas_activity_events (id, account_id, kind,"
                " detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id(), account_id, kind, detail, _iso(_now())))

    def live_accounts(self, within_minutes: int = LIVE_WINDOW_MINUTES
                      ) -> list[dict]:
        """Accounts seen within the window, newest first — email,
        name, last action, last seen. Nobody is invented: an account
        appears only after a real request stamped it."""
        cutoff = _iso(_now() - timedelta(minutes=within_minutes))
        with self._lock:
            rows = self._conn.execute(
                "SELECT a.email, a.name, s.last_seen_at, s.last_action"
                " FROM saas_activity s JOIN saas_accounts a"
                " ON a.id = s.account_id"
                " WHERE s.last_seen_at >= ? ORDER BY s.last_seen_at DESC",
                (cutoff,)).fetchall()
        return [_row_dict(r) for r in rows]

    def recent_activity_events(self, limit: int = 30) -> list[dict]:
        """Latest activity events, newest first, with the account's
        email attached. Only real events are ever recorded."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.kind, e.detail, e.created_at, a.email"
                " FROM saas_activity_events e JOIN saas_accounts a"
                " ON a.id = e.account_id"
                " ORDER BY e.created_at DESC LIMIT ?",
                (limit,)).fetchall()
        return [_row_dict(r) for r in rows]


def _row_dict(row) -> dict:
    return {key: row[key] for key in row.keys()}

# ---------------------------------------------------------------------------
# Google OAuth (sign-in only) — stdlib urllib, injectable urlopen for tests.
# The token exchange is server-to-server; the access token is used once
# to fetch the userinfo profile from Google, which is what validates it.
# No id_token JWT verification is needed on that path. The client id and
# secret come from the environment and are never logged.
# ---------------------------------------------------------------------------

def google_auth_url(config: SaasConfig, state: str, redirect_uri: str = "") -> str:
    params = urllib.parse.urlencode({
        "client_id": config.google_client_id,
        "redirect_uri": redirect_uri or config.google_redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    })
    return f"{GOOGLE_AUTH_URL}?{params}"


def _http_post_form(url: str, fields: dict, headers: dict | None = None,
                   urlopen=None) -> dict:
    opener = urlopen or urllib.request.urlopen
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers=headers or {}, method="POST")
    try:
        with opener(request) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise SaasError(f"Could not reach the sign-in service ({exc})")


def _http_get_json(url: str, headers: dict | None = None,
                   urlopen=None) -> dict:
    opener = urlopen or urllib.request.urlopen
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with opener(request) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return {}


def exchange_google_code(config: SaasConfig, code: str,
                         urlopen=None, redirect_uri: str = "") -> dict:
    """Exchange an authorization code for tokens. Raises SaasError on
    any failure — the caller shows a plain error page, never the detail."""
    body = _http_post_form(GOOGLE_TOKEN_URL, {
        "code": code,
        "client_id": config.google_client_id,
        "client_secret": config.google_client_secret,
        "redirect_uri": redirect_uri or config.google_redirect_uri,
        "grant_type": "authorization_code",
    }, urlopen=urlopen)
    if body.get("error") or not body.get("access_token"):
        raise SaasError("Google did not accept the sign-in. Try again.")
    return body


def google_userinfo(access_token: str, urlopen=None) -> dict:
    """Fetch the profile for an access token from Google. The sub is
    the stable account id; email is what the customer sees."""
    profile = _http_get_json(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        urlopen=urlopen)
    if not profile.get("sub") or not profile.get("email"):
        raise SaasError("Google did not return a profile. Try again.")
    return {"sub": profile["sub"], "email": profile["email"],
            "name": profile.get("name", "")}


# ---------------------------------------------------------------------------
# X (Twitter) OAuth 2.0 with PKCE — per-site connection (not account
# sign-in). stdlib urllib, injectable urlopen for tests. No live keys
# anywhere in the repo; tests use fakes. Posting is a separate step
# (post_to_x) — connecting an account never posts anything.
# ---------------------------------------------------------------------------

X_AUTH_URL = "https://twitter.com/i/oauth2/authorize"
X_TOKEN_URL = "https://api.twitter.com/2/oauth2/token"
X_USERINFO_URL = "https://api.twitter.com/2/users/me"
X_POST_URL = "https://api.twitter.com/2/tweets"
#: Chunked media upload (INIT/APPEND/FINALIZE/STATUS) for a video
#: post. Needs the media.write scope on the connection's grant.
X_MEDIA_UPLOAD_URL = "https://api.twitter.com/2/media/upload"
#: Reported, not independently verified against an official source —
#: see docs/implementation/X_API_VERIFICATION.md. Used only to size
#: the conservative monthly spend cap (SaasConfig.x_monthly_budget_usd)
#: — never shown to a customer as a confirmed fact.
X_REPORTED_COST_PER_LINKED_POST_USD = 0.20


def pkce_pair() -> tuple[str, str]:
    """A fresh PKCE verifier (RFC 7636: 43-128 unreserved chars) and
    its S256 challenge."""
    verifier = secrets.token_urlsafe(96)[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def x_auth_url(config: SaasConfig, state: str, code_challenge: str) -> str:
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": config.x_client_id,
        "redirect_uri": config.x_redirect_uri,
        "scope": CONNECTION_SCOPES["x"],
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })
    return f"{X_AUTH_URL}?{params}"


def exchange_x_code(config: SaasConfig, code: str, code_verifier: str,
                    urlopen=None) -> dict:
    """Exchange an authorization code + PKCE verifier for X tokens.
    Raises SaasError on any failure — the caller shows a plain error,
    never the detail."""
    auth = base64.b64encode(
        f"{config.x_client_id}:{config.x_client_secret}".encode("utf-8")
    ).decode("ascii")
    body = _http_post_form(X_TOKEN_URL, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": config.x_redirect_uri,
        "code_verifier": code_verifier,
    }, headers={"Authorization": f"Basic {auth}"}, urlopen=urlopen)
    if body.get("error") or not body.get("access_token"):
        raise SaasError("X did not accept the connection. Try again.")
    return body


def refresh_x_token(config: SaasConfig, refresh_token: str,
                    urlopen=None) -> dict:
    """Exchange an X refresh token for new tokens. X rotates the
    refresh token — the caller must persist the new one BEFORE using
    the new access token (the old refresh token is single-use;
    docs/implementation/X_API_VERIFICATION.md §7). Raises SaasError
    on any failure — the caller tells the customer to reconnect;
    nothing is posted on a stale token."""
    auth = base64.b64encode(
        f"{config.x_client_id}:{config.x_client_secret}".encode("utf-8")
    ).decode("ascii")
    body = _http_post_form(X_TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }, headers={"Authorization": f"Basic {auth}"}, urlopen=urlopen)
    if body.get("error") or not body.get("access_token"):
        raise SaasError(
            "X would not renew the connection. Reconnect X to post again.")
    return body


def _x_expiry_iso(expires_in) -> str:
    """ISO expiry for a fresh X token (now + expires_in), or "" when
    X did not say how long the token lives."""
    try:
        seconds = int(expires_in or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return ""
    return (datetime.now(timezone.utc)
            + timedelta(seconds=seconds)).isoformat()


def _x_token_fresh(detail: dict) -> bool:
    """True when the stored X access token is good for at least five
    more minutes. A connection with no expiry stored (connected
    before expires_at was recorded) counts as stale — refresh once,
    then the new expiry is stored."""
    expires_at = detail.get("expires_at") or ""
    if not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry - datetime.now(timezone.utc) > timedelta(seconds=300)


#: Serializes fresh_x_access_token per site — without this, two
#: concurrent refreshes for the same connection both read the same
#: single-use refresh token, and only one actually works (see
#: ventoryn/keyed_lock.py).
_x_refresh_lock = KeyedLock()


def fresh_x_access_token(store: SaasStore, config: SaasConfig, site_id: str,
                         urlopen=None, force: bool = False
                         ) -> tuple[str, bool]:
    """A usable X access token for the site, refreshed (and the rotated
    refresh token saved) when it is about to expire — or when forced.
    Returns (access_token, was_refreshed). Mirrors
    tiktok.fresh_access_token. Raises SaasError when X is not
    connected, when no refresh token is stored, or when the refresh
    fails — the caller tells the customer to reconnect; nothing is
    published on a stale token."""
    with _x_refresh_lock(site_id):
        connection = store.get_connection(site_id, "x") or {}
        raw = dict(connection.get("_detail_raw") or {})
        if connection.get("status") != "connected" or not raw.get("access_token"):
            raise SaasError("X is not connected for this website.")
        if not force and _x_token_fresh(raw):
            return raw["access_token"], False
        if not raw.get("refresh_token"):
            # No refresh token was ever stored. When the expiry is unknown
            # the stored token may still be inside its ~2-hour window, so
            # return it as-is (best effort); a 401 from it tells the
            # customer to reconnect. When the token is known-expired —
            # or this is the retry after a 401 — there is nothing to try.
            if force or raw.get("expires_at"):
                raise SaasError(
                    "X needs reconnecting — no refresh token is stored for this site.")
            return raw["access_token"], False
        new = refresh_x_token(config, raw["refresh_token"], urlopen=urlopen)
        # Persist the ROTATED refresh token BEFORE using the new access
        # token — the old one is single-use.
        raw.update({
            "access_token": new["access_token"],
            "refresh_token": new.get("refresh_token") or raw.get("refresh_token", ""),
            "expires_in": new.get("expires_in"),
            "expires_at": _x_expiry_iso(new.get("expires_in")),
        })
        store.update_connection(site_id, "x", "connected",
                                connection.get("note") or "Connected", raw)
        return raw["access_token"], True


def x_userinfo(access_token: str, urlopen=None) -> dict:
    """{"data": {"id": ..., "username": ..., "name": ...}}, or {} on
    any failure — the caller treats {} as "unknown handle", never a
    hard error (the connection itself already succeeded)."""
    return _http_get_json(
        X_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"}, urlopen=urlopen)


def x_account_summary(access_token: str, urlopen=None) -> dict | None:
    """Read-only audience size for the CONNECTED account: its own
    followers/following/post counts. X's search API (finding other
    accounts or conversations) is a paid tier with no code path here
    — this reports only the connected account's own public metrics,
    never another account's, never invented. None on any failure."""
    params = urllib.parse.urlencode({"user.fields": "public_metrics"})
    data = _http_get_json(
        f"{X_USERINFO_URL}?{params}",
        headers={"Authorization": f"Bearer {access_token}"}, urlopen=urlopen)
    metrics = (data.get("data") or {}).get("public_metrics")
    if not metrics:
        return None
    return {
        "username": (data.get("data") or {}).get("username", ""),
        "followers": metrics.get("followers_count"),
        "following": metrics.get("following_count"),
        "posts": metrics.get("tweet_count"),
    }


class XApiError(SaasError):
    """An X API failure with its HTTP status, so the caller can tell
    a blocked-but-queued state (402 zero balance, 403 missing media
    scope) from a real failure. The detail is X's own error text,
    truncated — never a token."""

    def __init__(self, message: str, status: int = 0, detail: str = ""):
        super().__init__(message)
        self.status = status
        self.detail = detail


def _x_api_error(exc: Exception, what: str) -> XApiError:
    status = int(getattr(exc, "code", 0) or 0)
    detail = ""
    read = getattr(exc, "read", None)
    if status and callable(read):
        try:
            detail = read().decode("utf-8", errors="replace")[:500]
        except Exception:  # noqa: BLE001 - detail is best-effort
            detail = ""
    suffix = f"HTTP {status}" if status else str(exc)
    return XApiError(f"X did not accept {what} ({suffix})",
                     status=status, detail=detail)


def x_blocked_reason(exc: Exception) -> str | None:
    """A plain-language reason when X refused for a state the owner
    can fix and the draft must stay queued (never fake success):
    zero API balance, or a grant without media upload permission.
    None for any other failure."""
    status = int(getattr(exc, "status", 0) or 0)
    haystack = f"{exc} {getattr(exc, 'detail', '')}".lower()
    if status == 402 or any(w in haystack for w in (
            "credits", "balance", "payment required", "insufficient")):
        return ("Blocked: the X API balance is empty, so X refused the "
                "post. Top up X API credits in console.x.com and set "
                "VENTORYN_X_CREDITS_AVAILABLE=1 — this draft stays "
                "queued and posts after that. Nothing was posted.")
    if status == 403 and any(w in haystack for w in (
            "scope", "media", "permission", "not authorized",
            "unauthorized")):
        return ("Blocked: this X connection was made before video "
                "upload permission (media.write) existed. Reconnect X "
                "for this website once to grant it — this draft stays "
                "queued and posts after that. Nothing was posted.")
    return None


def _x_media_call(access_token: str, fields: dict, *,
                  file_field: tuple[str, bytes] | None = None,
                  urlopen=None, method: str = "POST",
                  params: dict | None = None) -> dict:
    """One chunked-upload call (multipart/form-data, stdlib only)."""
    opener = urlopen or urllib.request.urlopen
    url = X_MEDIA_UPLOAD_URL
    if params:
        url += "?" + urllib.parse.urlencode(params)
    if method == "GET":
        request = urllib.request.Request(
            url, method="GET",
            headers={"Authorization": f"Bearer {access_token}"})
    else:
        boundary = "ventoryn-" + secrets.token_hex(16)
        body = b""
        for name, value in fields.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n').encode("utf-8")
        if file_field is not None:
            name, data = file_field
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"; filename="video.mp4"\r\n'
                     "Content-Type: video/mp4\r\n\r\n").encode("utf-8")
            body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode("utf-8")
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Authorization": f"Bearer {access_token}",
                     "Content-Type":
                         f"multipart/form-data; boundary={boundary}"})
    try:
        with opener(request) as response:
            raw = response.read()
    except Exception as exc:
        raise _x_api_error(exc, "the video upload")
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise XApiError("X did not accept the video upload "
                        "(unreadable reply)")


def _x_media_id(payload: dict) -> str:
    data = payload.get("data") or {}
    return str(data.get("id") or payload.get("media_id_string")
               or payload.get("media_id") or "")


def x_upload_video(access_token: str, path, urlopen=None,
                   sleep=None) -> str:
    """Upload one MP4 to X (chunked INIT/APPEND/FINALIZE, then poll
    STATUS while X processes it). Returns the media id to attach to
    the post. Raises XApiError on any failure — a raised error is
    never treated as uploaded by the caller."""
    path = Path(path)
    total = path.stat().st_size
    init = _x_media_call(access_token, {
        "command": "INIT", "total_bytes": str(total),
        "media_type": "video/mp4", "media_category": "tweet_video",
    }, urlopen=urlopen)
    media_id = _x_media_id(init)
    if not media_id:
        raise XApiError("X did not accept the video upload "
                        "(no media id returned)")
    segment = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(4 * 1024 * 1024)
            if not chunk:
                break
            _x_media_call(access_token, {
                "command": "APPEND", "media_id": media_id,
                "segment_index": str(segment),
            }, file_field=("media", chunk), urlopen=urlopen)
            segment += 1
    final = _x_media_call(access_token, {
        "command": "FINALIZE", "media_id": media_id}, urlopen=urlopen)
    # X processes video asynchronously; poll STATUS (bounded) until
    # it is ready or it says the video failed.
    wait = sleep or time.sleep
    for _ in range(60):
        info = ((final.get("data") or {}).get("processing_info")
                or final.get("processing_info") or {})
        state = info.get("state") or ""
        if state in ("", "succeeded"):
            return media_id
        if state == "failed":
            raise XApiError("X could not process this video, so it "
                            "was not posted.")
        wait(min(int(info.get("check_after_secs") or 2), 10))
        final = _x_media_call(access_token, {}, urlopen=urlopen,
                              method="GET",
                              params={"command": "STATUS",
                                      "media_id": media_id})
    raise XApiError("X is still processing this video; it was not "
                    "posted yet. Try again in a few minutes.")


def x_post(access_token: str, text: str, urlopen=None,
           media_id: str = "") -> dict:
    """POST one tweet, optionally with one uploaded video attached.
    Returns {"data": {"id": ..., "text": ...}}. Raises XApiError on
    any failure — a raised error is never treated as "posted" by
    the caller."""
    opener = urlopen or urllib.request.urlopen
    payload: dict = {"text": text}
    if media_id:
        payload["media"] = {"media_ids": [str(media_id)]}
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        X_POST_URL, data=body, method="POST",
        headers={"Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"})
    try:
        with opener(request) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise _x_api_error(exc, "the post")


def post_to_x(store: SaasStore, config: SaasConfig, account: dict,
             site_id: str, draft_id: str, urlopen=None) -> tuple[bool, str]:
    """Approve-and-post one pending draft. The ONLY path that ever
    calls the real X post API — creating a draft never posts it, and
    a draft that is not explicitly approved here is never published.
    Enforces the posting gate (check_posting_allowed) and the monthly
    budget cap before spending anything. Returns (posted, message).

    A draft carrying an uploaded video (uploaded_video_id) uploads
    the MP4 to X first and attaches it. When X cannot take it yet —
    zero API balance (VENTORYN_X_CREDITS_AVAILABLE unset, or a real
    HTTP 402), or a connection granted before media.write existed —
    the message says Blocked and the caller keeps the draft queued;
    nothing is ever reported posted that was not. A held video draft
    may be retried here (its approval already happened); a held
    text draft may not."""
    allowed, reason = check_posting_allowed(store, account, site_id, "x",
                                            config)
    if not allowed:
        return False, reason
    draft = store.get_social_draft(draft_id)
    if draft is None or draft["site_id"] != site_id or draft["kind"] != "x":
        return False, "Draft not found."
    video_id = draft.get("uploaded_video_id") or ""
    if draft["status"] not in ("pending", "scheduled") and not (
            video_id and draft["status"] == "held"):
        return False, f"This draft was already {draft['status']}."
    # Every post costs something on X's pay-per-use API: $0.20 with a
    # link (every Axionory link post), $0.015 without (reported rates,
    # ventoryn/campaign_cost.py). Recorded in whole cents, rounded up.
    from ventoryn.campaign_cost import x_post_cost_cents

    cost_cents = x_post_cost_cents(bool(draft["link_url"]))
    cost = cost_cents / 100
    spent = store.x_spend_this_month_usd(site_id)
    if spent + cost > config.x_monthly_budget_usd:
        return False, (
            f"Posting this would exceed the ${config.x_monthly_budget_usd:.2f}"
            f" monthly X budget for this site (already ${spent:.2f} spent "
            "this month). Nothing was posted.")
    connection = store.get_connection(site_id, "x")
    if not connection or connection.get("status") != "connected":
        return False, "X is not connected for this site."
    video_path = None
    if video_id:
        # Fail closed on a known-zero balance instead of uploading
        # megabytes into a refusal: the operator sets
        # VENTORYN_X_CREDITS_AVAILABLE=1 after topping up.
        if not config.x_credits_available:
            return False, (
                "Blocked: the X API balance is empty (or not confirmed "
                "topped up), so this video cannot post yet. Top up X "
                "API credits in console.x.com and set "
                "VENTORYN_X_CREDITS_AVAILABLE=1 — this draft stays "
                "queued and posts after that. Nothing was posted.")
        from ventoryn import video_uploads

        video = store.get_uploaded_video(video_id)
        if video is None or video["site_id"] != site_id:
            return False, "The uploaded video for this draft was not found."
        video_path = video_uploads.video_file_path(
            video, video_uploads.upload_dir(config))
        if video_path is None:
            return False, ("The uploaded video file is missing on the "
                           "server, so nothing was posted.")
    # X access tokens live ~2 hours: refresh proactively when the
    # stored one is stale, so a post days after connecting still
    # works. `refreshed` records whether this call already renewed
    # the token — a 401 after a fresh token means something else
    # (revoked, scope), so it is not retried.
    try:
        access_token, refreshed = fresh_x_access_token(
            store, config, site_id, urlopen=urlopen)
    except SaasError as exc:
        return False, str(exc)
    text = draft["text"]
    tag = ""
    if draft["link_url"]:
        site = store.get_site(site_id)
        signed, tag = sign_agent_link(
            draft["link_url"], site_id, site["host"], "x", draft_id, store)
        if draft["link_url"] in text:
            text = text.replace(draft["link_url"], signed, 1)
        elif video_id:
            # A video post carries its website link under the caption.
            text = f"{text}\n{signed}"

    def _attempt(token: str) -> dict:
        media_id = ""
        if video_path is not None:
            media_id = x_upload_video(token, video_path, urlopen=urlopen)
        return x_post(token, text, urlopen=urlopen, media_id=media_id)

    try:
        result = _attempt(access_token)
    except SaasError as exc:
        blocked = x_blocked_reason(exc)
        if blocked:
            return False, blocked
        if getattr(exc, "status", 0) == 401 and not refreshed:
            # The token lapsed between the freshness check and the
            # post — refresh once and retry exactly once.
            try:
                access_token, _ = fresh_x_access_token(
                    store, config, site_id, urlopen=urlopen, force=True)
            except SaasError as exc2:
                return False, str(exc2)
            try:
                result = _attempt(access_token)
            except SaasError as exc3:
                return False, x_blocked_reason(exc3) or str(exc3)
        else:
            return False, str(exc)
    tweet_id = (result.get("data") or {}).get("id", "")
    store.decide_social_draft(draft_id, "posted", signature_tag=tag,
                              tweet_id=tweet_id)
    store.record_x_post_cost(site_id, draft_id, cost_cents)
    return True, f"Posted to X (id {tweet_id})."


# ---------------------------------------------------------------------------
# Stripe — stdlib urllib + hmac, injectable urlopen for tests. No live
# keys anywhere in the repo; tests use fakes. The webhook signature
# check fails closed: anything unverifiable is rejected with 400.
# ---------------------------------------------------------------------------

def stripe_auth_header(secret_key: str) -> dict:
    token = base64.b64encode(f"{secret_key}:".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def create_checkout_session(config: SaasConfig, account: dict,
                            urlopen=None, site_url: str | None = None,
                            plan: str = "") -> dict:
    """Create a subscription checkout session for an account. With
    ``plan`` empty (default), this is the legacy $20/month flat-credit
    plan, unchanged. With ``plan`` set to an Axionory tier
    ('starter'/'growth'/'pro'), it uses that tier's price and tags the
    session with metadata[plan] so the webhook knows which tier to
    activate. Returns {"id", "url"}. Raises SaasError when Stripe (or
    the requested tier's price) is not configured, or the call fails.
    When ``site_url`` is given, the success URL carries it, so the
    customer lands back on their dashboard with the site they typed
    already filled in."""
    if plan:
        price_id = config.tier_price_id(plan)
        if not config.stripe_secret_key or not price_id:
            raise SaasError(
                f"The {plan} plan is not set up for payments yet.")
    else:
        if not config.stripe_configured:
            raise SaasError(
                "Payments are not set up yet — the price is $20/month, but "
                "the Stripe connection is still being set up.")
        price_id = config.stripe_price_id
    success_url = f"{config.base_url}/account/dashboard?subscribed=1"
    if site_url:
        success_url += ("&site_url=" +
                        urllib.parse.quote(site_url, safe=""))
    fields = {
        "mode": "subscription",
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "client_reference_id": account["id"],
        "customer_email": account["email"],
        "success_url": success_url,
        "cancel_url": f"{config.base_url}/account/subscribe?cancelled=1",
    }
    if plan:
        fields["metadata[plan]"] = plan
    from ventoryn.analytics import own_site_id
    if own_site_id():
        # ventoryn.app counts its own subscribers as paying customers.
        fields["metadata[ventoryn_site_id]"] = own_site_id()
    body = _http_post_form(
        STRIPE_CHECKOUT_SESSIONS_URL, fields,
        headers=stripe_auth_header(config.stripe_secret_key),
        urlopen=urlopen)
    if body.get("error") or not body.get("url"):
        message = (body.get("error") or {}).get("message") or \
            "Stripe did not create a checkout session."
        raise SaasError(f"Could not start checkout: {message}")
    return {"id": body["id"], "url": body["url"]}


def create_wallet_topup_session(config: SaasConfig, account: dict,
                                amount_cents: int, urlopen=None) -> dict:
    """A one-time (mode=payment) checkout session for a wallet
    top-up of ``amount_cents`` — one of the $10/$25/$50/$100 presets
    or any custom amount in SaasConfig's configured bounds. Raises
    SaasError when Stripe is not configured or the amount is out of
    bounds. The wallet is credited only by the webhook, on confirmed
    payment — never here, never from a success-page redirect."""
    if not config.stripe_secret_key:
        raise SaasError("Payments are not set up yet.")
    if not (config.wallet_topup_min_cents <= amount_cents
            <= config.wallet_topup_max_cents):
        raise SaasError(
            f"Top-up amount must be between "
            f"${config.wallet_topup_min_cents / 100:.2f} and "
            f"${config.wallet_topup_max_cents / 100:.2f}.")
    fields = {
        "mode": "payment",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][product_data][name]":
            "Axionory wallet top-up",
        "line_items[0][price_data][unit_amount]": str(int(amount_cents)),
        "line_items[0][quantity]": "1",
        "client_reference_id": account["id"],
        "customer_email": account["email"],
        "metadata[kind]": "wallet_topup",
        "metadata[account_id]": account["id"],
        "success_url": f"{config.base_url}/account/dashboard?topup=1",
        "cancel_url": f"{config.base_url}/account/dashboard?topup=cancelled",
    }
    body = _http_post_form(
        STRIPE_CHECKOUT_SESSIONS_URL, fields,
        headers=stripe_auth_header(config.stripe_secret_key),
        urlopen=urlopen)
    if body.get("error") or not body.get("url"):
        message = (body.get("error") or {}).get("message") or \
            "Stripe did not create a checkout session."
        raise SaasError(f"Could not start checkout: {message}")
    return {"id": body["id"], "url": body["url"]}


def verify_webhook_signature(payload: bytes, header: str, secret: str,
                             now_s: int | None = None) -> bool:
    """Verify a Stripe webhook signature header (t=...,v1=...).
    True only when a v1 signature matches and the timestamp is fresh.
    Anything malformed or stale is False — fail closed."""
    if not payload or not header or not secret:
        return False
    try:
        parts = dict(item.split("=", 1)
                     for item in header.split(",") if "=" in item)
        timestamp = int(parts.get("t", "0"))
        signatures = [v for k, v in
                      (item.split("=", 1) for item in header.split(",")
                       if "=" in item) if k == "v1"]
    except (ValueError, TypeError):
        return False
    if not signatures or timestamp <= 0:
        return False
    now_s = int(time.time()) if now_s is None else now_s
    if abs(now_s - timestamp) > WEBHOOK_TIMESTAMP_TOLERANCE_S:
        return False
    signed = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed,
                        hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


def _meta_track(store, config, account, name, event_id, amount_cents, currency):
    """Axionory's own payment, to Meta's Conversions API (never raises)."""
    try:
        from ventoryn import meta_capi

        meta_capi.track(store, config, account, name, event_id=event_id,
                        value_cents=amount_cents, currency=currency)
    except Exception:  # noqa: BLE001 - measurement never breaks billing
        pass



_REFUND_EVENT_TYPES = ("refund.created", "refund.updated", "refund.failed")


def _refund_cumulative_cents(store: SaasStore, etype: str,
                             obj: dict) -> int | None:
    """Cumulative succeeded refunded cents for a refund-bearing
    event, recording refund objects by id so charge.refunded and
    refund.* double delivery for the same refund counts once.
    Returns None when the event carries no usable amounts (legacy
    charge.refunded) — callers treat that as a full reversal, the
    pre-existing semantics. A refund object alone carries only its
    own amount, never the charge total, so cumulative comes from
    the recorded refund ledger; charge.refunded additionally
    carries amount_refunded (cumulative) and refunds.data, and the
    higher of the two wins (refunds.data can be truncated)."""
    payment_intent_id = obj.get("payment_intent") or ""
    if etype in _REFUND_EVENT_TYPES:
        return store.record_stripe_refund(
            obj.get("id") or "", payment_intent_id,
            obj.get("amount") if isinstance(obj.get("amount"), int) else 0,
            obj.get("status") or "")
    # charge.refunded: obj is the Charge.
    recorded = None
    refunds = ((obj.get("refunds") or {}).get("data") or [])
    for refund in refunds:
        if not isinstance(refund, dict):
            continue
        recorded = store.record_stripe_refund(
            refund.get("id") or "",
            refund.get("payment_intent") or payment_intent_id,
            refund.get("amount")
            if isinstance(refund.get("amount"), int) else 0,
            refund.get("status") or "")
    amount_refunded = obj.get("amount_refunded")
    if isinstance(amount_refunded, int):
        return max(amount_refunded, recorded or 0)
    return recorded


def _refund_notice_is_inert(etype: str, obj: dict) -> bool:
    """True for refund notices that must not reverse anything yet:
    pending (money not back), failed/canceled (money never went
    back). refund.failed is logged — no amounts, per the revenue
    privacy rule — so a failed refund is visible in server logs
    instead of silently dropped."""
    if etype not in _REFUND_EVENT_TYPES:
        return False
    status = obj.get("status") or ""
    if etype == "refund.failed" or status in ("failed", "canceled"):
        logger.warning("Stripe refund failed: refund=%s status=%s",
                       obj.get("id") or "", status or "failed")
        return True
    return status != "succeeded"


def handle_platform_webhook(store: SaasStore, config: SaasConfig,
                            event: dict) -> str:
    """Apply one Axionory-subscription webhook event. Returns "ok",
    "duplicate" (redelivery — already processed), or "ignored"
    (an event this shell does not act on). Grants the monthly credit
    allowance exactly once per checkout and once per renewal invoice."""
    event_id = event.get("id") or ""
    if not event_id:
        return "ignored"
    if not store.record_stripe_event(event_id):
        return "duplicate"
    etype = event.get("type") or ""
    data = event.get("data") or {}
    obj = data.get("object") or {}

    if etype == "checkout.session.completed":
        metadata = obj.get("metadata") or {}
        if metadata.get("kind") == "wallet_topup":
            account = store.get_account(obj.get("client_reference_id") or "")
            amount = obj.get("amount_total")
            if account is None or not isinstance(amount, int) or amount <= 0:
                return "ignored"
            store.record_wallet_topup(
                account["id"], obj.get("payment_intent") or "", amount)
            store.grant_wallet_credit(
                account["id"], amount, "Wallet top-up")
            store.record_activity_event(
                account["id"], "wallet_topup",
                f"${amount / 100:.2f} added to the wallet")
            _meta_track(store, config, account, "Purchase", event_id,
                        amount, obj.get("currency") or "usd")
            return "ok"
        account = store.get_account(obj.get("client_reference_id") or "")
        if account is None:
            return "ignored"
        store.set_stripe_customer(
            account["id"], obj.get("customer") or "",
            obj.get("subscription"))
        store.set_subscription(account["id"], "active",
                               obj.get("subscription"))
        if isinstance(obj.get("amount_total"), int):
            _meta_track(store, config, account, "Subscribe", event_id,
                        obj["amount_total"], obj.get("currency") or "usd")
        plan = metadata.get("plan") or ""
        if plan in PLAN_NAMES:
            # Axionory tier: access only, zero included credits — all
            # usage is wallet-funded (ventoryn/plans.py). Never grants
            # the legacy monthly credit allowance.
            store.set_plan(account["id"], plan)
            if store.grant_starter_wallet_credit_once(
                    account["id"], STARTER_WALLET_CREDIT_CENTS):
                store.record_activity_event(
                    account["id"], "subscribed",
                    f"{PLANS[plan]['label']} subscription started — "
                    f"${STARTER_WALLET_CREDIT_CENTS / 100:.2f} starter "
                    "wallet credit added")
            else:
                store.record_activity_event(
                    account["id"], "subscribed",
                    f"{PLANS[plan]['label']} subscription started")
            return "ok"
        store.grant_credits(account["id"], config.monthly_credits,
                            "Monthly credit allowance — subscription started")
        store.record_activity_event(
            account["id"], "subscribed",
            f"{PLAN_PRICE_LABEL} subscription started")
        return "ok"

    if etype in ("customer.subscription.created",
                 "customer.subscription.updated",
                 "customer.subscription.deleted"):
        account = store.get_account_by_subscription(obj.get("id") or "")
        if account is None and obj.get("customer"):
            account = store.get_account_by_stripe_customer(obj["customer"])
        if account is None:
            return "ignored"
        period_end = obj.get("current_period_end")
        period_end_iso = _iso(datetime.fromtimestamp(period_end, timezone.utc)
                              ) if isinstance(period_end, (int, float)) else None
        store.set_subscription(account["id"], obj.get("status") or "active",
                               obj.get("id"), period_end_iso)
        return "ok"

    if etype == "invoice.payment_succeeded":
        # Renewals only: the first invoice of a new subscription is
        # already covered by the checkout grant above.
        if obj.get("billing_reason") != "subscription_cycle":
            return "ignored"
        account = None
        if obj.get("subscription"):
            account = store.get_account_by_subscription(obj["subscription"])
        if account is None and obj.get("customer"):
            account = store.get_account_by_stripe_customer(obj["customer"])
        if account is None:
            return "ignored"
        store.grant_credits(account["id"], config.monthly_credits,
                            "Monthly credit allowance — renewal")
        if isinstance(obj.get("amount_paid"), int) and obj["amount_paid"] > 0:
            _meta_track(store, config, account, "Purchase", event_id,
                        obj["amount_paid"], obj.get("currency") or "usd")
        return "ok"

    if etype in ("charge.refunded", "charge.dispute.created",
                 "charge.dispute.closed") + _REFUND_EVENT_TYPES:
        # Platform-level reversal — only acts when the charge matches
        # a recorded wallet top-up; a refund on the legacy plan's
        # subscription invoice has nothing to reverse here. Refunds
        # debit only the cumulative refunded portion (partial stays
        # partial); a dispute reverses whatever remains.
        if etype == "charge.dispute.closed" and obj.get("status") != "lost":
            return "ok"
        if _refund_notice_is_inert(etype, obj):
            if obj.get("payment_intent"):
                _refund_cumulative_cents(store, etype, obj)
            return "ok"
        payment_intent_id = obj.get("payment_intent") or ""
        if not payment_intent_id:
            return "ignored"
        cumulative = None
        if etype == "charge.refunded" or etype in _REFUND_EVENT_TYPES:
            cumulative = _refund_cumulative_cents(store, etype, obj)
        topup = store.get_wallet_topup_by_payment_intent(payment_intent_id)
        if topup is None:
            return "ignored"
        store.apply_wallet_topup_refund(topup["id"], cumulative)
        return "ok"

    return "ignored"


#: Event types that reverse money already recorded for a sale: a
#: refund (once cumulative refunds cover it) or a dispute removes
#: the sale from the
#: paying-customer count and revenue totals without deleting the row.
_REVERSAL_EVENT_TYPES = ("charge.refunded", "charge.dispute.created",
                        "charge.dispute.closed") + _REFUND_EVENT_TYPES


def handle_customer_sale_webhook(store: SaasStore, site_id: str,
                                 event: dict) -> str:
    """Apply one customer-site sale event (the customer's own Stripe
    account, verified against that site's stored webhook secret).
    The sale is attributed only when the event carries
    metadata.ventoryn_site_id matching the site AND the Axionory
    signature tag (metadata.ventoryn_tag, or utm_content) matches a
    link Axionory recorded for this site. A payment without the tag
    is recorded as unattributed revenue — never assigned to a post
    by guesswork. A Stripe TEST MODE event (``livemode`` false) is
    still recorded, but excluded from every real count and revenue
    total (see list_conversions). A refund or a lost dispute excludes
    the sale from those same totals without deleting the row — the
    owner's own record stays complete. Returns "ok", "duplicate", or
    "ignored"."""
    event_id = event.get("id") or ""
    if not event_id:
        return "ignored"
    if not store.record_stripe_event(event_id):
        return "duplicate"
    etype = event.get("type") or ""
    data = event.get("data") or {}
    obj = data.get("object") or {}

    if etype in _REVERSAL_EVENT_TYPES:
        # Charges/disputes do not reliably carry the original Checkout
        # Session's metadata, so tenant scoping here comes from the
        # webhook secret that already verified this event belongs to
        # `site_id` (see the stripe_webhook route), not from
        # metadata.ventoryn_site_id.
        payment_intent_id = obj.get("payment_intent") or ""
        if not payment_intent_id:
            return "ignored"
        now_iso = _iso(_now())
        if _refund_notice_is_inert(etype, obj):
            _refund_cumulative_cents(store, etype, obj)
            return "ok"
        if etype == "charge.refunded" or etype in _REFUND_EVENT_TYPES:
            store.record_refund(
                site_id, payment_intent_id, now_iso,
                _refund_cumulative_cents(store, etype, obj))
        elif etype == "charge.dispute.created":
            store.record_dispute(site_id, payment_intent_id, now_iso)
        else:  # charge.dispute.closed
            if obj.get("status") == "lost":
                store.record_refund(site_id, payment_intent_id, now_iso)
            else:
                store.clear_dispute(site_id, payment_intent_id)
        return "ok"

    metadata = obj.get("metadata") or {}
    # The tag reaches the payment one of three ways: the merchant's
    # own Checkout Session metadata (ventoryn_tag / utm_content), or a
    # Stripe Payment Link opened with ?client_reference_id=<tag> (the
    # tracker adds that on the visitor's click; see analytics.py).
    tag = (metadata.get("ventoryn_tag") or metadata.get("utm_content")
           or tag_from_reference(obj.get("client_reference_id") or ""))
    signed_here = bool(tag) and store.get_signature_by_tag(site_id, tag) is not None
    meta_site = metadata.get("ventoryn_site_id")
    # Which site a sale belongs to: metadata.ventoryn_site_id when the
    # merchant set it; otherwise only a tag Axionory recorded for THIS
    # site proves it (a Payment Link cannot carry per-visit metadata).
    # Anything else is not counted for this site.
    if meta_site != site_id and (meta_site or not signed_here):
        return "ignored"
    amount = None
    payment_intent_id = ""
    if etype == "checkout.session.completed":
        amount = obj.get("amount_total")
        payment_intent_id = obj.get("payment_intent") or ""
    elif etype == "payment_intent.succeeded":
        amount = obj.get("amount_received")
        payment_intent_id = obj.get("id") or ""
    elif etype == "invoice.payment_succeeded":
        amount = obj.get("amount_paid")
        payment_intent_id = obj.get("payment_intent") or ""
    if not isinstance(amount, int) or amount <= 0:
        return "ignored"
    currency = (obj.get("currency") or "usd").lower()
    attribution = "unattributed"
    action_id = ""
    if tag:
        recorded = store.get_signature_by_tag(site_id, tag)
        if recorded is not None:
            attribution = "ventoryn"
            action_id = recorded["action_id"]
    stripe_customer_id = str(obj.get("customer") or "")
    customer_email = str(
        obj.get("customer_email") or
        (obj.get("customer_details") or {}).get("email") or "")
    recorded = store.record_conversion(
        site_id, amount, currency, "stripe", stripe_event_id=event_id,
        attribution=attribution, signature_tag=tag, action_id=action_id,
        stripe_customer_id=stripe_customer_id,
        customer_email=customer_email,
        livemode=bool(event.get("livemode", True)),
        payment_intent_id=payment_intent_id)
    return "ok" if recorded else "duplicate"


def check_posting_allowed(store: SaasStore, account: dict, site_id: str,
                          kind: str, config: "SaasConfig"
                          ) -> tuple[bool, str]:
    """The posting gate: can an agent post/reply on `kind` for this
    account's site? Returns (allowed, plain-language reason).
    Blocked when posting is paused for the account, when the
    connection is not connected, or when the provider needs an app
    registration the operator has not done yet. This is the check
    every posting path must call before it drafts or sends."""
    if account.get("posting_paused"):
        return False, "Posting is paused for this account."
    connection = store.get_connection(site_id, kind)
    if not connection or connection.get("status") != "connected":
        if kind in APP_REGISTRATION_KINDS and not config.app_registered(kind):
            return False, (
                f"Not connected — a {kind.capitalize()} app registration "
                "is needed before Axionory can post or reply as you.")
        return False, "Not connected — connect this account first."
    return True, "Connected — posting is allowed (drafts first, your approval before anything ships)."


def revoke_provider_token(kind: str, detail: dict,
                          client_id: str = "", client_secret: str = "",
                          urlopen=None) -> tuple[bool, str]:
    """Revoke a provider token on Disconnect. Returns (revoked, note).
    Reddit/X are revoked with a real HTTP call to the provider when
    the app credentials are available; when they are not (no app
    registration yet) there is no live token to revoke, so the
    disconnect is still safe. Shopify tokens are revoked with a
    DELETE to the store's api-permissions endpoint. Plausible keys,
    Stripe webhook secrets and WooCommerce keys have no provider
    revoke API — the token is deleted locally and the customer is
    told to remove it in the provider's dashboard (see
    CONNECTION_REVOKE_NOTE)."""
    if kind == "reddit":
        token = (detail or {}).get("access_token") or ""
        if not token or not client_id:
            return True, ("Nothing to revoke at Reddit — no live token "
                          "was stored.")
        return _revoke_http(
            "https://www.reddit.com/api/v1/revoke_token",
            {"token": token, "token_type_hint": "access_token"},
            client_id, client_secret, urlopen)
    if kind == "x":
        token = (detail or {}).get("access_token") or ""
        if not token or not client_id:
            return True, ("Nothing to revoke at X — no live token "
                          "was stored.")
        return _revoke_http(
            "https://api.twitter.com/2/oauth2/revoke",
            {"token": token, "token_type_hint": "access_token"},
            client_id, client_secret, urlopen)
    if kind == "tiktok":
        from ventoryn import tiktok as _tt

        token = (detail or {}).get("access_token") or ""
        if not token or not _tt.configured():
            return True, "Nothing to revoke at TikTok — no live token was stored."
        try:
            _tt.revoke(token, urlopen=urlopen)
        except Exception:  # noqa: BLE001 - reported, the local copy still goes
            return False, ("TikTok did not confirm the revocation — the token "
                           "was deleted here; remove Axionory in TikTok's "
                           "Settings > Security > Apps to be sure.")
        return True, CONNECTION_REVOKE_NOTE["tiktok"]
    if kind == "shopify":
        from ventoryn import commerce_oauth as _co

        shop = (detail or {}).get("shop_domain") or ""
        token = (detail or {}).get("access_token") or ""
        if not token or not shop:
            return True, ("Nothing to revoke at Shopify — no live token "
                          "was stored.")
        try:
            ok = _co.revoke_shopify_token(shop, token, urlopen=urlopen)
        except Exception:  # noqa: BLE001 - reported, local copy still goes
            ok = False
        if ok:
            return True, "The token was revoked at Shopify."
        return False, CONNECTION_REVOKE_NOTE["shopify"]
    if kind == "woocommerce":
        return True, CONNECTION_REVOKE_NOTE["woocommerce"]
    return True, CONNECTION_REVOKE_NOTE.get(kind, "")


def _revoke_http(url: str, fields: dict, client_id: str,
                 client_secret: str, urlopen=None) -> tuple[bool, str]:
    """POST a token revocation (HTTP Basic with the app credentials).
    Returns (revoked, note). A failed call is reported, not hidden —
    the caller still deletes the local copy, and the note says the
    provider revoke did not confirm."""
    opener = urlopen or urllib.request.urlopen
    data = urllib.parse.urlencode(fields).encode("utf-8")
    auth = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        url, data=data, headers={"Authorization": f"Basic {auth}"},
        method="POST")
    try:
        with opener(request) as response:
            ok = 200 <= response.status < 300
    except Exception:
        ok = False
    if ok:
        return True, "The token was revoked at the provider."
    return False, ("The provider did not confirm the revocation — the "
                   "token was deleted here; remove it in the provider's "
                   "dashboard to be sure.")


# ---------------------------------------------------------------------------
# Plausible — real visitor counts for a customer site, or None (which the
# dashboard renders as "unavailable"). Any failure is None, never a
# zero and never an exception.
# ---------------------------------------------------------------------------

def plausible_visitors(api_key: str, site_domain: str,
                       urlopen=None) -> int | None:
    if not api_key or not site_domain:
        return None
    params = urllib.parse.urlencode({
        "site_id": site_domain, "period": "30d", "metrics": "visitors",
    })
    try:
        result = _http_get_json(
            f"https://plausible.io/api/v1/stats/aggregate?{params}",
            headers={"X-Api-Key": api_key}, urlopen=urlopen)
        value = (result.get("results") or {}).get("visitors", {}).get("value")
        return int(value) if isinstance(value, (int, float)) else None
    except Exception:
        return None
