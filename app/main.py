import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone, date
from typing import Optional, Any
from urllib.parse import unquote, urlparse

import requests
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, Security, UploadFile
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, and_, case, func, text
from sqlalchemy.exc import OperationalError

from app.boot_data import (
    run_boot_schema_init,
    run_post_schema_startup_mutations,
    run_startup_template_seed,
)
from app.config import (
    ENABLE_API_DOCS,
    LOGIN_PASSWORD,
    LOGIN_USERNAME,
    SESSION_COOKIE,
    SESSION_DAYS,
    SESSION_SECRET,
)
from app.db import Base, SessionLocal, apply_migrations, engine, migration_status
from app.models import ActivityLog, Business, MessageTemplate, User
from app.routers import ops as ops_router
from app.routers import sales as sales_router
from app.schemas.auth import LoginRequest, LoginResponse, LogoutBody, MeResponse, RefreshRequest
from app.services.auth_tokens import (
    issue_token_pair,
    load_active_user_by_email,
    revoke_refresh,
    rotate_refresh,
    verify_access_token,
)
from app.services.geo_timezone import guess_timezone
from app.services.cannot_contact import (
    CANNOT_VIA,
    apply_cannot_contact,
    cannot_contact_payload,
    clear_cannot_contact,
    normalize_via,
)
from app.services.pipeline import backfill_prospect_stages, init_new_prospect
from app.services.seed import seed_sales_os
from app.services.storage import uploads_root
from app.system_status import (
    boot_state,
    classify_db_error,
    current_issue,
    mark_boot_ok,
    render_system_error_html,
    set_boot_issue,
    wants_html,
)

_LOGIN_FAILS: list[tuple[float, str]] = []  # (timestamp, key)

CHANNELS = ("email", "whatsapp", "instagram", "invoice")
DEFAULT_TEMPLATES = {
    "email": {
        "name": "Default email",
        "subject": "Quick idea for {{name}}",
        "body": "Hi {{name}},\n\nI came across your business in {{city}} and thought you might find AppointHive useful for bookings and client outreach.\n\nWould you be open to a quick chat?\n\nThanks!",
    },
    "whatsapp": {
        "name": "Default WhatsApp",
        "subject": "",
        "body": "Hi {{name}}! I saw your {{category}} business in {{city}}. Would you be open to a quick WhatsApp chat about AppointHive for bookings?",
    },
    "instagram": {
        "name": "Default Instagram",
        "subject": "",
        "body": "Hi {{name}} — loved your page. I help {{category}} businesses in {{city}} with AppointHive bookings. Mind if I share a quick idea?",
    },
    "invoice": {
        "name": "Invoice email (with PDF)",
        "subject": "Invoice {{invoice_number}} — {{total_fmt}}",
        "body": (
            "Hi {{name}},\n\n"
            "Please find invoice {{invoice_number}} for {{total_fmt}}.\n\n"
            "{{pay_block}}\n\n"
            "A PDF is attached (download from AppointHive if your mail client cannot attach automatically).\n\n"
            "Thanks,\nAppointHive"
        ),
    },
}

# Short 2-line openers (preferred for IG/WA cold soft-ask). Seeded by (channel, purpose, name).
SOFT_OPENER_TEMPLATES = [
    {
        "channel": "instagram",
        "name": "Soft IG opener",
        "purpose": "soft_opener",
        "subject": "",
        "body": (
            "Hi — noticed {{name}}. Do WhatsApp bookings ever clash when you’re mid-cut?\n"
            "Asking because that’s what we fix for {{category}} shops. OK if I send a 60-sec idea?"
        ),
    },
    {
        "channel": "instagram",
        "name": "Soft IG reply ask",
        "purpose": "soft_opener",
        "subject": "",
        "body": (
            "Perfect — I can show a booking link clients use so you don’t miss calls mid-service.\n"
            "Free 10-min setup call today or tomorrow?"
        ),
    },
    {
        "channel": "instagram",
        "name": "Soft IG bump",
        "purpose": "soft_opener",
        "subject": "",
        "body": "Just bumping — still on WhatsApp + walk-ins, or already sorted?",
    },
    {
        "channel": "whatsapp",
        "name": "Soft WA opener",
        "purpose": "soft_opener",
        "subject": "",
        "body": (
            "Hi {{name}} — quick one. Do WhatsApp bookings ever clash when you’re mid-service?\n"
            "That’s what we fix for {{category}} in {{city}}. OK if I send a 60-sec idea?"
        ),
    },
    {
        "channel": "whatsapp",
        "name": "Soft WA bump",
        "purpose": "soft_opener",
        "subject": "",
        "body": "Just bumping — still juggling WhatsApp + walk-ins, or already sorted?",
    },
    # Ladder follow-ups (seeded; do not overwrite soft openers)
    {
        "channel": "instagram",
        "name": "Day 3 follow-up",
        "purpose": "follow_up_3",
        "subject": "",
        "body": (
            "Hi {{name}} — circling back on the booking idea for {{category}} in {{city}}.\n"
            "Still open to a 60-sec look, or already sorted?"
        ),
    },
    {
        "channel": "instagram",
        "name": "Day 7 follow-up",
        "purpose": "follow_up_7",
        "subject": "",
        "body": (
            "Last nudge from me, {{name}} — happy to share how shops like yours cut WhatsApp booking clashes.\n"
            "Want the short version, or shall I leave it?"
        ),
    },
    {
        "channel": "whatsapp",
        "name": "Day 3 follow-up",
        "purpose": "follow_up_3",
        "subject": "",
        "body": (
            "Hi {{name}} — quick follow-up on AppointHive for {{category}} in {{city}}.\n"
            "Still worth a 60-sec look?"
        ),
    },
    {
        "channel": "whatsapp",
        "name": "Day 7 follow-up",
        "purpose": "follow_up_7",
        "subject": "",
        "body": (
            "Last note from me, {{name}} — booking link idea for {{city}} shops.\n"
            "Want it, or all good as you are?"
        ),
    },
    {
        "channel": "email",
        "name": "Day 3 follow-up",
        "purpose": "follow_up_3",
        "subject": "Quick follow-up for {{name}}",
        "body": (
            "Hi {{name}},\n\n"
            "Just following up on my note about AppointHive for {{category}} in {{city}}.\n\n"
            "Open to a short look this week?\n\n"
            "Thanks!"
        ),
    },
    {
        "channel": "email",
        "name": "Day 7 follow-up",
        "purpose": "follow_up_7",
        "subject": "Last follow-up — {{name}}",
        "body": (
            "Hi {{name}},\n\n"
            "Last follow-up from me on AppointHive bookings for {{city}}.\n\n"
            "Happy to share a 60-sec idea if useful — otherwise I’ll leave it.\n\n"
            "Thanks!"
        ),
    },
]

# Schema/migrations must not crash the process — otherwise Vercel/Lambda cannot
# serve a system error page when the DB provider rejects connections (e.g. Neon quota).
# APP_SKIP_SCHEMA_INIT=true (read-only smoke) skips DDL/migrations; default unchanged.
def _readonly_boot_probe() -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


try:
    run_boot_schema_init(
        create_all_fn=lambda: Base.metadata.create_all(engine),
        apply_migrations_fn=apply_migrations,
        mark_ok_fn=mark_boot_ok,
        readonly_probe_fn=_readonly_boot_probe,
    )
except Exception as _boot_exc:
    set_boot_issue(_boot_exc)

# Catalog/pipeline mutations (skipped when APP_STARTUP_DATA_MUTATIONS=false).
try:
    from app.services.automation import promote_due_follow_ups

    run_post_schema_startup_mutations(
        db_ready=boot_state.db_ready,
        session_factory=SessionLocal,
        seed_sales_os_fn=seed_sales_os,
        backfill_fn=backfill_prospect_stages,
        promote_fn=promote_due_follow_ups,
    )
except Exception:
    # Do not block app boot if seed races; APIs can re-run backfill
    pass

_API_DESCRIPTION = (
    "Web + mobile AppointHive Sales OS API.\n\n"
    "1. Call **POST /api/login** and copy `access_token`.\n"
    "2. Click **Authorize** (top right) → paste the token (Swagger adds `Bearer` for you).\n"
    "3. Try any locked endpoint.\n\n"
    "Web UI may use the `mlf_session` cookie instead of Bearer."
)

# Registers Bearer in OpenAPI so Swagger UI shows the Authorize button.
# auto_error=False: public routes still work; require_login enforces auth.
bearer_scheme = HTTPBearer(
    auto_error=False,
    bearerFormat="JWT",
    scheme_name="BearerAuth",
    description="Paste access_token from POST /api/login (do not include the word Bearer).",
)

app = FastAPI(
    title="AppointHive Sales OS API",
    version="2.1.0",
    description=_API_DESCRIPTION,
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
    swagger_ui_parameters={"persistAuthorization": True},
    dependencies=[Security(bearer_scheme)],
)
BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = BASE_DIR / "app" / "templates"
STATIC_DIR = BASE_DIR / "app" / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _system_error_template() -> str:
    return (TEMPLATE_DIR / "system_error.html").read_text(encoding="utf-8")


def system_error_response(request: Request, issue=None):
    issue = issue or current_issue() or classify_db_error(RuntimeError("Database unavailable"))
    path = request.url.path or ""
    prefer_html = path == "/" or (not path.startswith("/api/") and wants_html(request.headers))
    if prefer_html:
        return HTMLResponse(
            render_system_error_html(_system_error_template(), issue),
            status_code=issue.status,
        )
    return JSONResponse(
        {
            "ok": False,
            "error": issue.as_public_dict(),
        },
        status_code=issue.status,
    )


@app.middleware("http")
async def _static_asset_revalidate(request: Request, call_next):
    """Avoid stale ES-module/CSS caches after solid frontend peels (etag alone is not enough)."""
    response = await call_next(request)
    path = request.url.path or ""
    if path.startswith("/static/js/") or path.startswith("/static/css/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.middleware("http")
async def _invalidate_read_caches_on_mutation(request: Request, call_next):
    """Drop hot-read TTL caches after successful mutating API calls (web + mobile)."""
    response = await call_next(request)
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return response
    if response.status_code >= 400:
        return response
    path = request.url.path or ""
    if (
        path.startswith("/api/sales/")
        or path.startswith("/api/businesses/")
        or path.startswith("/api/cron/follow-up")
        or path.startswith("/api/cron/unpaid")
    ):
        from app.services.read_cache import invalidate_queue_caches

        invalidate_queue_caches()
    return response


@app.middleware("http")
async def _degraded_db_gate(request: Request, call_next):
    """When boot failed to reach Postgres, keep health/static alive and surface a system page."""
    path = request.url.path or ""
    if (
        not boot_state.db_ready
        and not path.startswith("/static/")
        and path not in {"/api/health", "/favicon.ico"}
    ):
        return system_error_response(request, current_issue())
    try:
        return await call_next(request)
    except OperationalError as exc:
        issue = classify_db_error(exc)
        boot_state.db_ready = False
        boot_state.issue = issue
        return system_error_response(request, issue)


@app.exception_handler(OperationalError)
async def _operational_error_handler(request: Request, exc: OperationalError):
    issue = classify_db_error(exc)
    boot_state.db_ready = False
    boot_state.issue = issue
    return system_error_response(request, issue)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=[
            {"name": "auth", "description": "Login, refresh, logout, me"},
            {"name": "discover", "description": "Places search, businesses, enrich, export/import"},
            {"name": "templates", "description": "Outreach message templates"},
            {"name": "pipeline", "description": "Dashboard, pipeline, prospects, contact queue"},
            {"name": "tasks", "description": "Tasks, activities, demos"},
            {"name": "money", "description": "Plans, proposals, invoices, payments"},
            {"name": "compliance", "description": "Compliance packs and suppressions"},
            {"name": "settings", "description": "App settings, ranking, assets, reports"},
            {"name": "be-bridge", "description": "AppointHive Booking Engine bridge"},
            {"name": "ops", "description": "Users, territories, audit, jobs, webhooks"},
            {"name": "system", "description": "Health and migrations"},
            {"name": "sales", "description": "Sales OS routes (legacy tag)"},
        ],
    )
    components = schema.setdefault("components", {})
    schemes = components.setdefault("securitySchemes", {})
    # Single scheme name used by Swagger Authorize dialog
    schemes.clear()
    schemes["BearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": "Paste access_token from POST /api/login only (no 'Bearer ' prefix).",
    }
    schema["security"] = [{"BearerAuth": []}]
    public_paths = {
        "/api/health",
        "/api/login",
        "/api/auth/refresh",
        "/api/v1/public/product-pairing",
        "/api/webhooks/stripe",
        "/api/webhooks/paypal",
        "/api/webhooks/payoneer",
        "/api/webhooks/skrill",
        "/api/webhooks/booking-engine",
        "/api/cron/unpaid-invoices",
        "/api/cron/be-heartbeat",
        "/api/cron/follow-up-reminders",
    }
    for path, methods in (schema.get("paths") or {}).items():
        for op in methods.values():
            if not isinstance(op, dict):
                continue
            if path in public_paths or path.startswith("/api/webhooks/") or path.startswith("/api/cron/"):
                op["security"] = []
            else:
                op["security"] = [{"BearerAuth": []}]
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi


def auth_configured() -> bool:
    return bool(SESSION_SECRET)


def secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(left.encode()).digest(),
        hashlib.sha256(right.encode()).digest(),
    )


def _cookie_email_encode(email: str) -> str:
    # base64url — emails contain '.' which would break cookie.split(".")
    import base64

    raw = email.strip().lower().encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cookie_email_decode(token: str) -> str:
    import base64

    pad = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode((token + pad).encode("ascii")).decode("utf-8").strip().lower()


def sign_session(username: str, expires_at: int) -> str:
    """Cookie value: expires.encodedEmail.signature"""
    email = username.strip().lower()
    enc = _cookie_email_encode(email)
    payload = f"{email}:{expires_at}"
    signature = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{expires_at}.{enc}.{signature}"


def verify_session(cookie: Optional[str]) -> Optional[str]:
    if not cookie or not SESSION_SECRET:
        return None
    try:
        parts = cookie.split(".")
        if len(parts) == 3:
            expires_str, enc, signature = parts
            expires_at = int(expires_str)
            email = _cookie_email_decode(enc)
            expected = sign_session(email, expires_at)
            if expires_at < int(datetime.now(timezone.utc).timestamp()):
                return None
            if not hmac.compare_digest(cookie, expected):
                return None
            return email
        # Legacy cookie: expires.signature bound to LOGIN_USERNAME
        if len(parts) == 2 and LOGIN_PASSWORD:
            expires_str, signature = parts
            expires_at = int(expires_str)
            if expires_at < int(datetime.now(timezone.utc).timestamp()):
                return None
            payload = f"{LOGIN_USERNAME.lower()}:{expires_at}"
            expected_sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected_sig):
                return None
            return LOGIN_USERNAME.lower()
    except (ValueError, AttributeError):
        return None
    return None


def set_session_cookie(response: Response, request: Request, username: str = ""):
    email = (username or LOGIN_USERNAME).strip().lower()
    expires_at = int((datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).timestamp())
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"
    response.set_cookie(
        key=SESSION_COOKIE,
        value=sign_session(email, expires_at),
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=SESSION_DAYS * 24 * 60 * 60,
        path="/",
    )


def clear_session_cookie(response: Response):
    response.delete_cookie(key=SESSION_COOKIE, path="/")


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def _login_rate_limited(key: str) -> bool:
    now = time.time()
    _LOGIN_FAILS[:] = [(t, k) for t, k in _LOGIN_FAILS if now - t < 900]
    return sum(1 for t, k in _LOGIN_FAILS if k == key) >= 10


def _record_login_fail(key: str) -> None:
    _LOGIN_FAILS.append((time.time(), key))


def require_login(request: Request) -> str:
    """Accept Bearer access JWT (mobile) or signed session cookie (web).

    Called both as a FastAPI dependency and directly from sales/ops routers
    via bind_auth — so Bearer must be read from the request, not Depends().
    """
    auth = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if token:
        claims = verify_access_token(token)
        email = str(claims.get("sub") or "").strip().lower()
        with SessionLocal() as db:
            row = db.scalar(select(User).where(User.email == email))
            if row is not None and not row.active:
                raise HTTPException(401, detail={"code": "inactive_user", "message": "User inactive"})
            if row is None and email != LOGIN_USERNAME.lower():
                raise HTTPException(401, detail={"code": "inactive_user", "message": "User not found"})
            # Active user, or bootstrap owner email before row exists
            return email
    username = verify_session(request.cookies.get(SESSION_COOKIE))
    if not username:
        raise HTTPException(401, detail={"code": "invalid_token", "message": "Authentication required"})
    return username


sales_router.bind_auth(require_login)
ops_router.bind_auth(require_login)
app.include_router(sales_router.router)
app.include_router(ops_router.router)

# Demo uploads StaticFiles mount.
# Local/Docker: ./uploads. Vercel: /tmp (read-only deploy FS) — prefer Blob for real demos.
_uploads = uploads_root()
app.mount("/uploads", StaticFiles(directory=str(_uploads)), name="uploads")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_day_start(value: Optional[str] = None) -> datetime:
    if value:
        try:
            d = date.fromisoformat(value[:10])
        except ValueError:
            d = utcnow().date()
    else:
        d = utcnow().date()
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def ensure_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def append_search_label(existing: str, label: str) -> str:
    label = (label or "").strip()
    if not label:
        return existing or ""
    parts = [p.strip() for p in (existing or "").split("|") if p.strip()]
    if label not in parts:
        parts.append(label)
    return " | ".join(parts)[:500]


def merge_socials(existing_json: str, discovered: dict) -> str:
    try:
        current = json.loads(existing_json or "{}")
    except Exception:
        current = {}
    if not isinstance(current, dict):
        current = {}
    for key, value in (discovered or {}).items():
        if value and not current.get(key):
            current[key] = value
    return json.dumps(current)


SOCIAL_DOMAINS = {
    "instagram.com": "instagram", "facebook.com": "facebook", "tiktok.com": "tiktok",
    "linkedin.com": "linkedin", "youtube.com": "youtube", "x.com": "x", "twitter.com": "x"
}
EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
SKIP_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "sentry.io", "wixpress.com", "schema.org",
    "google.com", "gstatic.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "linkedin.com", "cloudflare.com", "w3.org", "github.com",
    "gravatar.com", "sentry-next.wixpress.com",
}
SKIP_EMAIL_LOCALS = {"noreply", "no-reply", "donotreply", "do-not-reply"}


def is_public_web_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host not in ("localhost", "127.0.0.1", "0.0.0.0") and not host.endswith(".local")


def extract_emails(html: str) -> str:
    found, seen = [], set()

    def add(raw: str):
        email = unquote(str(raw)).split("?", 1)[0].strip().strip(".,;:<>\"'").lower()
        if email.startswith("mailto:"):
            email = email[7:]
        if not EMAIL_RE.fullmatch(email):
            return
        local, _, domain = email.partition("@")
        if local in SKIP_EMAIL_LOCALS or any(domain == d or domain.endswith("." + d) for d in SKIP_EMAIL_DOMAINS):
            return
        if email in seen:
            return
        seen.add(email)
        found.append(email)

    for raw in re.findall(r"mailto:([^\"'\s>]+)", html, re.I):
        add(raw)
    for raw in EMAIL_RE.findall(html):
        add(raw)
    return ", ".join(found[:3])


CONTACT_PATH_HINTS = (
    "contact", "contacts", "contact-us", "contactus", "get-in-touch", "getintouch",
    "about", "about-us", "aboutus", "connect", "enquiry", "inquiry", "book", "booking",
)
USER_AGENT = {"User-Agent": "MapsLeadFinder/1.1 (+public business website link discovery)"}


def fetch_html(url: str, timeout: float = 5.0) -> tuple[str, str]:
    """Return (final_url, html) or ("", "")."""
    if not is_public_web_url(url):
        return "", ""
    try:
        r = requests.get(url, timeout=timeout, headers=USER_AGENT, allow_redirects=True)
        if not is_public_web_url(r.url) or "text/html" not in r.headers.get("content-type", "").lower():
            return "", ""
        return r.url, r.text[:1_500_000]
    except Exception:
        return "", ""


def extract_socials(html: str) -> dict:
    links = {}
    for href in re.findall(r'''href\s*=\s*["']([^"']+)["']''', html, re.I):
        h = href.strip()
        if h.startswith("//"):
            h = "https:" + h
        elif h.startswith("/") or not h.lower().startswith("http"):
            continue
        domain = (urlparse(h).hostname or "").lower().removeprefix("www.")
        for d, key in SOCIAL_DOMAINS.items():
            if domain == d or domain.endswith("." + d):
                links.setdefault(key, h)
    return links


def candidate_contact_urls(base_url: str, html: str) -> list[str]:
    """Homepage + likely contact/about pages on the same host."""
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    found = [base_url]
    seen = {base_url.rstrip("/").lower()}

    def same_host(host: str) -> bool:
        base = (parsed.hostname or "").lower().removeprefix("www.")
        other = (host or "").lower().removeprefix("www.")
        return bool(base) and other == base

    def add(url: str):
        clean = url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
        key = clean.lower()
        if key in seen or not is_public_web_url(clean):
            return
        host = (urlparse(clean).hostname or "").lower()
        if not same_host(host):
            return
        seen.add(key)
        found.append(clean)

    for path in ("/contact", "/contact-us", "/contacts", "/about", "/about-us", "/get-in-touch", "/book"):
        add(origin + path)

    for href in re.findall(r'''href\s*=\s*["']([^"']+)["']''', html, re.I):
        h = href.strip()
        if not h or h.startswith("#") or h.lower().startswith("mailto:") or h.lower().startswith("tel:"):
            continue
        if h.startswith("//"):
            h = f"{parsed.scheme}:{h}"
        elif h.startswith("/"):
            h = origin + h
        elif not h.lower().startswith("http"):
            h = origin + "/" + h.lstrip("./")
        path = (urlparse(h).path or "").lower()
        if any(hint in path for hint in CONTACT_PATH_HINTS):
            add(h)
        if len(found) >= 5:
            break
    return found[:5]


def discover_public_contacts(url: str) -> tuple[dict, str]:
    if not url or os.getenv("DISCOVER_SOCIAL_LINKS", "true").lower() != "true":
        return {}, ""
    if not is_public_web_url(url):
        return {}, ""
    final_url, html = fetch_html(url, timeout=5.0)
    if not html:
        return {}, ""
    links = extract_socials(html)
    emails = extract_emails(html)
    email_list = [e.strip() for e in emails.split(",") if e.strip()] if emails else []
    # Crawl a few contact/about pages if homepage is thin
    if len(email_list) < 1 or len(links) < 1:
        for page in candidate_contact_urls(final_url or url, html)[1:]:
            _, page_html = fetch_html(page, timeout=4.0)
            if not page_html:
                continue
            for k, v in extract_socials(page_html).items():
                links.setdefault(k, v)
            more = extract_emails(page_html)
            for e in [x.strip() for x in more.split(",") if x.strip()]:
                if e not in email_list:
                    email_list.append(e)
            if len(email_list) >= 2 and links:
                break
    return links, ", ".join(email_list[:3])


# Google Text Search (New) returns at most ~60 places per query (3×20 pages).
# To go beyond that we tile the city viewport and search each rectangle.
PLACES_QUERY_CAP = 60
PLACES_PAGE_SIZE = 20
SEARCH_HARD_CEILING = 500  # safety stop for "All" city scans


def _places_api_key() -> str:
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key or key.startswith("replace_"):
        raise HTTPException(400, "Set GOOGLE_MAPS_API_KEY in your .env file first.")
    return key


def _viewport_from_latlng(lat: float, lng: float, pad: float = 0.12) -> dict:
    """Build a rectangle around a point (pad ≈ degrees, ~0.12 ≈ 13km)."""
    return {
        "low": {"latitude": lat - pad, "longitude": lng - pad},
        "high": {"latitude": lat + pad, "longitude": lng + pad},
    }


def _normalize_viewport(vp: dict) -> Optional[dict]:
    """Accept Places {low,high} or Geocoding {southwest,northeast} → Places rectangle."""
    if not isinstance(vp, dict):
        return None
    low = vp.get("low") or vp.get("southwest") or {}
    high = vp.get("high") or vp.get("northeast") or {}
    # Places uses latitude/longitude; Geocoding uses lat/lng
    def coord(obj, *keys):
        for k in keys:
            if k in obj and obj[k] is not None:
                return float(obj[k])
        return None
    lat0 = coord(low, "latitude", "lat")
    lng0 = coord(low, "longitude", "lng")
    lat1 = coord(high, "latitude", "lat")
    lng1 = coord(high, "longitude", "lng")
    if None in (lat0, lng0, lat1, lng1):
        return None
    if lat1 < lat0:
        lat0, lat1 = lat1, lat0
    if lng1 < lng0:
        lng0, lng1 = lng1, lng0
    # Slight pad so edge suburbs aren't clipped by tile borders
    pad_lat = max(0.01, (lat1 - lat0) * 0.05)
    pad_lng = max(0.01, (lng1 - lng0) * 0.05)
    return {
        "low": {"latitude": lat0 - pad_lat, "longitude": lng0 - pad_lng},
        "high": {"latitude": lat1 + pad_lat, "longitude": lng1 + pad_lng},
    }


def places_city_viewport(city: str, country: str) -> Optional[dict]:
    """Resolve city bounds via Places Text Search (same API already enabled for lead search)."""
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": _places_api_key(),
        "X-Goog-FieldMask": "places.id,places.displayName,places.location,places.viewport,places.types",
    }
    body = {"textQuery": f"{city}, {country}", "pageSize": 5}
    try:
        response = requests.post(url, headers=headers, json=body, timeout=30)
    except requests.RequestException:
        return None
    if not response.ok:
        return None
    places = response.json().get("places") or []
    if not places:
        return None
    city_l = city.strip().lower()
    # Prefer a named match for the city; else first result with a viewport/location
    ranked = sorted(
        places,
        key=lambda p: (
            0 if city_l and city_l in ((p.get("displayName") or {}).get("text") or "").lower() else 1,
            0 if p.get("viewport") else 1,
        ),
    )
    for p in ranked:
        vp = _normalize_viewport(p.get("viewport") or {})
        if vp:
            return vp
        loc = p.get("location") or {}
        lat, lng = loc.get("latitude"), loc.get("longitude")
        if lat is not None and lng is not None:
            return _viewport_from_latlng(float(lat), float(lng))
    return None


def geocode_api_viewport(city: str, country: str) -> Optional[dict]:
    """Optional Geocoding API fallback (only if that API is enabled on the project)."""
    try:
        r = requests.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"address": f"{city}, {country}", "key": _places_api_key()},
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        return None
    if data.get("status") != "OK" or not data.get("results"):
        return None
    result = data["results"][0]
    geometry = result.get("geometry") or {}
    vp = _normalize_viewport(geometry.get("viewport") or {})
    if vp:
        return vp
    loc = geometry.get("location") or {}
    if "lat" in loc and "lng" in loc:
        return _viewport_from_latlng(float(loc["lat"]), float(loc["lng"]))
    return None


def geocode_city_viewport(city: str, country: str) -> Optional[dict]:
    """Return city rectangle for tiled search. Prefer Places (already enabled); Geocoding optional."""
    return places_city_viewport(city, country) or geocode_api_viewport(city, country)


def city_grid_rectangles(viewport: dict, max_results: int) -> list[dict]:
    """Split city viewport into rectangles so each tile can yield up to ~60 Places results."""
    low, high = viewport["low"], viewport["high"]
    lat0, lat1 = float(low["latitude"]), float(high["latitude"])
    lng0, lng1 = float(low["longitude"]), float(high["longitude"])
    if lat1 < lat0:
        lat0, lat1 = lat1, lat0
    if lng1 < lng0:
        lng0, lng1 = lng1, lng0
    # Aim for enough tiles that PLACES_QUERY_CAP * tiles >= max_results
    target_tiles = max(1, min(25, (max_results + PLACES_QUERY_CAP - 1) // PLACES_QUERY_CAP))
    cols = max(1, int(target_tiles ** 0.5 + 0.999))
    rows = max(1, (target_tiles + cols - 1) // cols)
    # Prefer a bit finer grid for large cities (more coverage, fewer missed denser areas)
    if max_results >= SEARCH_HARD_CEILING:
        cols = max(cols, 4)
        rows = max(rows, 4)
    lat_step = (lat1 - lat0) / rows if rows else (lat1 - lat0)
    lng_step = (lng1 - lng0) / cols if cols else (lng1 - lng0)
    tiles = []
    for r in range(rows):
        for c in range(cols):
            tiles.append({
                "low": {
                    "latitude": lat0 + r * lat_step,
                    "longitude": lng0 + c * lng_step,
                },
                "high": {
                    "latitude": lat0 + (r + 1) * lat_step if r < rows - 1 else lat1,
                    "longitude": lng0 + (c + 1) * lng_step if c < cols - 1 else lng1,
                },
            })
    return tiles


def places_text_search_pages(
    query: str,
    max_results: int,
    location_restriction: Optional[dict] = None,
) -> list[dict]:
    """Paginate Text Search until no nextPageToken or Google's ~60/query cap."""
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": _places_api_key(),
        "X-Goog-FieldMask": (
            "places.id,places.displayName,places.formattedAddress,places.nationalPhoneNumber,"
            "places.internationalPhoneNumber,places.websiteUri,places.googleMapsUri,places.rating,"
            "places.userRatingCount,places.types,places.primaryTypeDisplayName,places.businessStatus,"
            "places.editorialSummary,nextPageToken"
        ),
    }
    limit = max(1, min(int(max_results), PLACES_QUERY_CAP))
    all_places: list[dict] = []
    page_token = None
    pages = 0
    while len(all_places) < limit and pages < 5:
        page_size = min(PLACES_PAGE_SIZE, limit - len(all_places))
        if page_size <= 0:
            break
        body: dict[str, Any] = {
            "textQuery": query,
            "pageSize": page_size,
        }
        if page_token:
            body["pageToken"] = page_token
        if location_restriction:
            body["locationRestriction"] = {"rectangle": location_restriction}
        try:
            response = requests.post(url, headers=headers, json=body, timeout=45)
        except requests.RequestException as e:
            raise HTTPException(502, f"Google Places API request failed: {e}") from e
        # nextPageToken can be briefly invalid — retry once after a short wait
        if not response.ok and page_token and response.status_code in (400, 429):
            time.sleep(2)
            try:
                response = requests.post(url, headers=headers, json=body, timeout=45)
            except requests.RequestException as e:
                raise HTTPException(502, f"Google Places API request failed: {e}") from e
        if not response.ok:
            try:
                detail = response.json().get("error", {}).get("message", response.text)
            except Exception:
                detail = response.text
            # A bad tile shouldn't kill the whole city scan
            if location_restriction:
                break
            raise HTTPException(response.status_code, f"Google Places API: {detail}")
        data = response.json()
        batch = data.get("places") or []
        all_places.extend(batch)
        pages += 1
        page_token = data.get("nextPageToken")
        if not page_token or not batch:
            break
    return all_places[:limit]


def google_search(country: str, city: str, category: str, max_results: int):
    """
    Fetch Places for category+city.
    - max_results <= 60: single query, full pagination (Google's per-query max).
    - max_results > 60 or "all": tile the city and merge unique place_ids.
    """
    query = f"{category} in {city}, {country}"
    want = max(1, min(int(max_results), SEARCH_HARD_CEILING))

    if want <= PLACES_QUERY_CAP:
        places = places_text_search_pages(query, want)
        return query, places, {"tiles": 1, "mode": "single"}

    viewport = geocode_city_viewport(city, country)
    if not viewport:
        # Can't tile without bounds — take Google's full 60 from one query
        places = places_text_search_pages(query, PLACES_QUERY_CAP)
        return query, places, {
            "tiles": 1,
            "mode": "single_fallback",
            "note": "Could not resolve city map bounds — got Google’s 60-result cap only",
        }

    tiles = city_grid_rectangles(viewport, want)
    # Unrestricted city query first (best ranking), then tile the viewport.
    # Tile queries use category-only text — city is already enforced by locationRestriction.
    # (Keeping "in City" in the tile query over-filters and often returns empty tiles.)
    seen: dict[str, dict] = {}
    for p in places_text_search_pages(query, PLACES_QUERY_CAP):
        pid = p.get("id")
        if pid:
            seen[pid] = p

    tiles_used = 1
    tiles_with_hits = 1 if seen else 0
    tile_query = category.strip() or query
    for rect in tiles:
        if len(seen) >= want:
            break
        remaining = want - len(seen)
        if remaining <= 0:
            break
        batch = places_text_search_pages(
            tile_query,
            min(PLACES_QUERY_CAP, remaining),
            location_restriction=rect,
        )
        tiles_used += 1
        before = len(seen)
        for p in batch:
            pid = p.get("id")
            if pid and pid not in seen:
                seen[pid] = p
        if len(seen) > before:
            tiles_with_hits += 1
        if len(seen) >= want:
            break

    places = list(seen.values())[:want]
    return query, places, {
        "tiles": tiles_used,
        "tiles_with_hits": tiles_with_hits,
        "mode": "city_scan",
        "unique": len(places),
    }


def iso_or_empty(dt: Optional[datetime]) -> str:
    dt = ensure_aware(dt)
    return dt.isoformat() if dt else ""


def _score_criteria_dict(b: Business) -> dict:
    try:
        data = json.loads(getattr(b, "score_criteria_json", None) or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def business_dict(b: Business, db=None) -> dict:
    try:
        socials = json.loads(b.social_links_json or "{}")
    except Exception:
        socials = {}
    out = {
        "id": b.id,
        "place_id": b.place_id,
        "name": b.name,
        "country": b.country,
        "city": b.city,
        "category": b.category,
        "search_labels": b.search_labels or "",
        "address": b.address,
        "phone": b.phone,
        "international_phone": b.international_phone,
        "website": b.website,
        "email": b.email,
        "google_maps_url": b.google_maps_url,
        "rating": b.rating,
        "reviews_count": b.reviews_count,
        "social_links": socials,
        "business_status": b.business_status,
        "primary_type": b.primary_type,
        "editorial_summary": b.editorial_summary,
        "contacted": bool(b.contacted),
        "lost": bool(b.lost),
        "email_sent": bool(getattr(b, "email_sent", False)),
        "whatsapp_sent": bool(getattr(b, "whatsapp_sent", False)),
        "instagram_sent": bool(getattr(b, "instagram_sent", False)),
        "ig_warm_follow": bool(getattr(b, "ig_warm_follow", False)),
        "ig_warm_like": bool(getattr(b, "ig_warm_like", False)),
        "ig_warm_comment": bool(getattr(b, "ig_warm_comment", False)),
        "ig_warm_follow_only": bool(
            getattr(b, "contacted", False) or getattr(b, "instagram_sent", False)
        ),
        "ig_warm_complete": (
            bool(getattr(b, "ig_warm_follow", False))
            if (getattr(b, "contacted", False) or getattr(b, "instagram_sent", False))
            else (
                bool(getattr(b, "ig_warm_follow", False))
                and bool(getattr(b, "ig_warm_like", False) or getattr(b, "ig_warm_comment", False))
            )
        ),
        "ig_warm_tick_count": sum(
            1
            for f in ("ig_warm_follow", "ig_warm_like", "ig_warm_comment")
            if getattr(b, f, False)
        ),
        "marked_for_contact": bool(getattr(b, "marked_for_contact", False)),
        "ready_for_contact": bool(getattr(b, "ready_for_contact", False)),
        "outreach_channel": (getattr(b, "outreach_channel", None) or "").strip(),
        "ig_ready_at": iso_or_empty(getattr(b, "ig_ready_at", None)),
        "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
        "follow_up_3_sent": bool(getattr(b, "follow_up_3_sent", False)),
        "follow_up_7_sent": bool(getattr(b, "follow_up_7_sent", False)),
        "archived": bool(getattr(b, "archived", False)),
        **cannot_contact_payload(b),
        "already_connected": bool(getattr(b, "already_connected", False)),
        "already_connected_primary_id": getattr(b, "already_connected_primary_id", None),
        "ig_awaiting_follow_back": bool(getattr(b, "ig_awaiting_follow_back", False)),
        "next_follow_up_at": iso_or_empty(getattr(b, "next_follow_up_at", None)),
        "last_contacted_at": iso_or_empty(getattr(b, "last_contacted_at", None)),
        "outcome": getattr(b, "outcome", "") or "",
        "customer_response": (getattr(b, "customer_response", None) or "").strip(),
        "notes": b.notes or "",
        "created_at": iso_or_empty(b.created_at),
        "updated_at": iso_or_empty(b.updated_at),
        "product_line": getattr(b, "product_line", None) or "STANDALONE",
        "pipeline_stage_id": getattr(b, "pipeline_stage_id", None),
        "deal_value": getattr(b, "deal_value", None),
        "currency": getattr(b, "currency", None) or "USD",
        "next_action": getattr(b, "next_action", None) or "",
        "qualification_score": getattr(b, "qualification_score", None),
        "opt_out": bool(getattr(b, "opt_out", False)),
        "lost_reason": getattr(b, "lost_reason", None) or "",
        "owner_id": getattr(b, "owner_id", None),
        "state": getattr(b, "state", None) or "",
        "postcode": getattr(b, "postcode", None) or "",
        "lead_source": getattr(b, "lead_source", None) or "",
        "score_criteria": _score_criteria_dict(b),
        "mrr": getattr(b, "mrr", None),
        "linked_prospect_id": getattr(b, "linked_prospect_id", None),
        "be_installation_id": getattr(b, "be_installation_id", None) or "",
        "current_booking_software": getattr(b, "current_booking_software", None) or "",
        "timezone": (getattr(b, "timezone", None) or "").strip() or guess_timezone(getattr(b, "country", None), getattr(b, "city", None)),
    }
    if db is not None:
        from app.services.automation import ig_ready_wait_payload

        out["ig_ready_wait"] = ig_ready_wait_payload(db, b)
    return out


def template_dict(t: MessageTemplate) -> dict:
    return {
        "id": t.id,
        "channel": t.channel,
        "name": t.name,
        "subject": t.subject or "",
        "body": t.body or "",
        "isDefault": bool(t.is_default),
        "product_line": getattr(t, "product_line", "") or "",
        "country": getattr(t, "country", "") or "",
        "purpose": getattr(t, "purpose", "") or "",
        "governance_ok": bool(getattr(t, "governance_ok", True)),
        "updated_at": iso_or_empty(t.updated_at),
    }


def activity_dict(a: ActivityLog) -> dict:
    return {
        "id": a.id,
        "business_id": a.business_id,
        "kind": a.kind,
        "channel": a.channel or "",
        "note": a.note or "",
        "created_at": iso_or_empty(a.created_at),
    }


def log_activity(db, business_id: int, kind: str, channel: str = "", note: str = ""):
    db.add(ActivityLog(business_id=business_id, kind=kind, channel=channel or "", note=note or ""))


def seed_default_templates(db, *, commit: bool = True) -> dict:
    """Idempotent seed of default + soft opener + ladder follow-up templates.

    Safe on live: never overwrites existing rows; only inserts missing
    (channel, purpose, name) keys — including follow_up_3 / follow_up_7.
    """
    existing = db.scalars(select(MessageTemplate)).all()
    have_channels = {t.channel for t in existing}
    have_keys = {(t.channel, (t.purpose or ""), (t.name or "")) for t in existing}
    soft_default_channels = {
        t.channel
        for t in existing
        if t.is_default and t.channel in ("whatsapp", "instagram")
    }
    created = 0
    created_keys: list[str] = []
    for channel, data in DEFAULT_TEMPLATES.items():
        if channel in have_channels:
            continue
        # IG/WA cold ask prefers soft openers as the marked default; long-form stays available.
        is_default = channel not in ("whatsapp", "instagram")
        db.add(MessageTemplate(
            channel=channel,
            name=data["name"],
            subject=data["subject"],
            body=data["body"],
            is_default=is_default,
            purpose="",
            governance_ok=True,
        ))
        created += 1
        created_keys.append(f"{channel}:::{data['name']}")
        have_channels.add(channel)
        have_keys.add((channel, "", data["name"]))
    for data in SOFT_OPENER_TEMPLATES:
        channel = data["channel"]
        purpose = data.get("purpose") or "soft_opener"
        name = data["name"]
        key = (channel, purpose, name)
        if key in have_keys:
            continue
        # Never mark ladder follow-ups as channel default — soft_opener / long-form stay default.
        make_default = (
            purpose == "soft_opener"
            and channel in ("whatsapp", "instagram")
            and channel not in soft_default_channels
            and not any(t.channel == channel and t.is_default for t in existing)
        )
        db.add(MessageTemplate(
            channel=channel,
            name=name,
            subject=data.get("subject") or "",
            body=data.get("body") or "",
            is_default=make_default,
            purpose=purpose,
            governance_ok=True,
        ))
        if make_default:
            soft_default_channels.add(channel)
        created += 1
        created_keys.append(f"{channel}:{purpose}:{name}")
        have_keys.add(key)
    if commit and (created or not existing):
        db.commit()
    ladder = [
        k for k in created_keys if ":follow_up_3:" in k or ":follow_up_7:" in k
    ]
    return {
        "created": created,
        "created_keys": created_keys[:40],
        "ladder_templates_created": len(ladder),
        "ladder_keys": ladder,
    }


# After seed_default_templates is defined — live deploy restart inserts missing +3/+7 copy
# (skipped when APP_STARTUP_DATA_MUTATIONS=false).
try:
    run_startup_template_seed(
        db_ready=boot_state.db_ready,
        session_factory=SessionLocal,
        seed_templates_fn=seed_default_templates,
    )
except Exception:
    pass


def parse_follow_up(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return ensure_aware(value)
    text_value = str(value).strip()
    if not text_value:
        return None
    try:
        if len(text_value) == 10:
            d = date.fromisoformat(text_value)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return ensure_aware(datetime.fromisoformat(text_value.replace("Z", "+00:00")))
    except ValueError as e:
        raise HTTPException(422, f"Invalid follow-up date: {e}") from e


def apply_business_updates(b: Business, data: dict, db=None):
    # Instagram soft-ask must go through confirm-sent (warm + daily cap). Do not
    # allow PATCH/bulk to flip instagram_sent on as a bypass.
    if data.get("instagram_sent") is True and not bool(getattr(b, "instagram_sent", False)):
        raise ValueError(
            "Use Confirm sent for Instagram (warm checklist + daily soft-DM cap). "
            "PATCH cannot mark Instagram sent."
        )
    # Ladder dates are system-owned (confirm-sent only) — ignore client dues / kind.
    data.pop("next_follow_up_at", None)
    data.pop("follow_up_kind", None)
    # Already-contacted: only Follow warm tick is maintained (ignore like/comment updates).
    warm_follow_only = bool(getattr(b, "contacted", False) or getattr(b, "instagram_sent", False))
    # ready_for_contact=True must pass channel/IG gates (same as promote-ready) — not a blind flip.
    bool_fields = (
        "contacted", "lost", "email_sent", "whatsapp_sent", "instagram_sent",
        "ig_warm_follow", "ig_warm_like", "ig_warm_comment",
        "marked_for_contact", "archived", "cannot_contact",
    )
    for field in bool_fields:
        if field in data and data[field] is not None:
            if warm_follow_only and field in ("ig_warm_like", "ig_warm_comment"):
                continue
            setattr(b, field, bool(data[field]))
    if "ready_for_contact" in data and data["ready_for_contact"] is not None:
        from app.services.automation import (
            advance_at_least,
            assert_ready_for_contact,
            clear_ig_ready_at,
            stamp_ig_ready_at,
        )

        want_ready = bool(data["ready_for_contact"])
        if want_ready:
            assert_ready_for_contact(b)
            b.marked_for_contact = True
            b.ready_for_contact = True
            stamp_ig_ready_at(b)
            if db is not None:
                advance_at_least(db, b, "ready_to_contact", note="Promoted to Ready via PATCH")
        else:
            b.ready_for_contact = False
            clear_ig_ready_at(b)
    str_fields = {
        "notes": 5000,
        "outcome": 80,
        "email": 320,
        "phone": 100,
        "international_phone": 100,
        "website": 2000,
        "address": 2000,
        "cannot_contact_via": 40,
    }
    for field, maxlen in str_fields.items():
        if field in data and data[field] is not None:
            setattr(b, field, str(data[field])[:maxlen])
    # Persist IG / social_links before outreach_channel so a combined PATCH
    # (Add IG URL + set channel=instagram) does not fail "No Instagram handle".
    if "instagram" in data and data["instagram"] is not None:
        from app.services.automation import normalize_instagram_profile

        try:
            socials = json.loads(b.social_links_json or "{}")
        except Exception:
            socials = {}
        if not isinstance(socials, dict):
            socials = {}
        ig = normalize_instagram_profile(data["instagram"])
        if ig:
            socials["instagram"] = ig
        else:
            socials.pop("instagram", None)
        b.social_links_json = json.dumps(socials)
    if "social_links" in data and isinstance(data["social_links"], dict):
        from app.services.automation import normalize_instagram_profile

        try:
            socials = json.loads(b.social_links_json or "{}")
        except Exception:
            socials = {}
        if not isinstance(socials, dict):
            socials = {}
        for key, value in data["social_links"].items():
            if key == "instagram":
                ig = normalize_instagram_profile(value)
                if ig:
                    socials["instagram"] = ig
                else:
                    socials.pop("instagram", None)
            elif value:
                socials[key] = str(value)
            elif key in socials:
                del socials[key]
        b.social_links_json = json.dumps(socials)
    if "outreach_channel" in data and data["outreach_channel"] is not None:
        from app.services.automation import apply_outreach_channel

        raw = str(data["outreach_channel"] or "").strip()
        if raw:
            apply_outreach_channel(b, raw)
        else:
            from app.services.automation import clear_ig_ready_at

            b.outreach_channel = ""
            b.ready_for_contact = False
            clear_ig_ready_at(b)
    if "cannot_contact" in data and data["cannot_contact"] is False:
        clear_cannot_contact(b, rematch=False)
    elif data.get("cannot_contact") is True:
        via = normalize_via(data.get("cannot_contact_via")) or cannot_contact_payload(b).get("cannot_contact_via") or "both"
        apply_cannot_contact(b, via=via, notes="", db=db)
    if data.get("marked_for_contact") is True:
        from app.services.automation import clear_ig_ready_at

        clear_cannot_contact(b, rematch=False)
        b.marked_for_contact = True
        if "ready_for_contact" not in data:
            b.ready_for_contact = False
            clear_ig_ready_at(b)
    if data.get("marked_for_contact") is False:
        from app.services.automation import clear_ig_ready_at

        b.ready_for_contact = False
        b.outreach_channel = ""
        clear_ig_ready_at(b)
    if data.get("contacted") is True or data.get("email_sent") is True or data.get("whatsapp_sent") is True or data.get("instagram_sent") is True:
        if getattr(b, "cannot_contact", False) or cannot_contact_payload(b).get("cannot_contact"):
            clear_cannot_contact(b, rematch=False)
    if data.get("cannot_contact") is True and db is not None:
        from app.services.automation import cancel_open_follow_ups

        cancel_open_follow_ups(db, b, commit=False)
    if b.lost:
        b.contacted = True
        if data.get("lost") is True and db is not None:
            from app.services.automation import cancel_open_follow_ups

            cancel_open_follow_ups(db, b, commit=False)
    if data.get("contacted") is True or data.get("email_sent") is True or data.get("whatsapp_sent") is True or data.get("instagram_sent") is True:
        if not b.last_contacted_at:
            b.last_contacted_at = utcnow()
    b.updated_at = utcnow()


def businesses_query(
    db,
    q: str = "",
    country: str = "",
    city: str = "",
    category: str = "",
    status: str = "all",
    scope: str = "city",
    contact: str = "any",
    include_archived: bool = False,
    ids: Optional[list[int]] = None,
    day: str = "",
):
    stmt = select(Business)
    if ids:
        stmt = stmt.where(Business.id.in_(ids))
        return stmt
    if not include_archived and status != "archived":
        stmt = stmt.where(or_(Business.archived.is_(False), Business.archived.is_(None)))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(
            Business.name.ilike(like),
            Business.address.ilike(like),
            Business.phone.ilike(like),
            Business.email.ilike(like),
            Business.notes.ilike(like),
            Business.category.ilike(like),
            Business.search_labels.ilike(like),
        ))
    if scope != "global":
        if country:
            stmt = stmt.where(Business.country == country)
        if city:
            stmt = stmt.where(Business.city == city)
    if category:
        stmt = stmt.where(or_(Business.category == category, Business.search_labels.ilike(f"%{category}%")))

    # Prefer client-local calendar day when provided (YYYY-MM-DD) to avoid UTC off-by-one.
    today = parse_day_start(day or None)
    tomorrow = today + timedelta(days=1)

    if status == "contacted":
        stmt = stmt.where(Business.contacted.is_(True), Business.lost.is_(False))
    elif status == "lost":
        stmt = stmt.where(Business.lost.is_(True))
    elif status == "uncontacted":
        stmt = stmt.where(Business.contacted.is_(False), Business.lost.is_(False))
    elif status in ("fresh", "discover"):
        # Discover pool: not marked, contacted, booking, already-connected, or can't-contact.
        # Unmarking from To contact returns the lead here when still fresh.
        stmt = stmt.where(
            or_(Business.marked_for_contact.is_(False), Business.marked_for_contact.is_(None)),
            or_(Business.contacted.is_(False), Business.contacted.is_(None)),
            or_(Business.lost.is_(False), Business.lost.is_(None)),
            or_(
                Business.current_booking_software.is_(None),
                Business.current_booking_software == "",
            ),
            or_(Business.already_connected.is_(False), Business.already_connected.is_(None)),
            or_(Business.cannot_contact.is_(False), Business.cannot_contact.is_(None)),
        )
    elif status == "marked":
        stmt = stmt.where(Business.marked_for_contact.is_(True))
    elif status in ("queue", "marked_uncontacted"):
        stmt = stmt.where(
            Business.marked_for_contact.is_(True),
            Business.contacted.is_(False),
            Business.lost.is_(False),
        )
    elif status == "due":
        stmt = stmt.where(
            Business.next_follow_up_at.is_not(None),
            Business.next_follow_up_at < tomorrow,
            Business.lost.is_(False),
            Business.archived.is_(False),
        )
    elif status == "overdue":
        stmt = stmt.where(
            Business.next_follow_up_at.is_not(None),
            Business.next_follow_up_at < today,
            Business.lost.is_(False),
            Business.archived.is_(False),
        )
    elif status == "archived":
        stmt = stmt.where(Business.archived.is_(True))

    if contact == "email":
        stmt = stmt.where(Business.email != "", Business.email.is_not(None))
    elif contact == "phone":
        stmt = stmt.where(or_(
            and_(Business.phone != "", Business.phone.is_not(None)),
            and_(Business.international_phone != "", Business.international_phone.is_not(None)),
        ))
    elif contact == "instagram":
        stmt = stmt.where(Business.social_links_json.ilike("%instagram%"))
    elif contact == "any_channel":
        stmt = stmt.where(or_(
            and_(Business.email != "", Business.email.is_not(None)),
            and_(Business.phone != "", Business.phone.is_not(None)),
            and_(Business.international_phone != "", Business.international_phone.is_not(None)),
            Business.social_links_json.ilike("%instagram%"),
        ))
    elif contact == "email_unsent":
        stmt = stmt.where(
            Business.email != "", Business.email.is_not(None),
            or_(Business.email_sent.is_(False), Business.email_sent.is_(None)),
        )
    elif contact == "whatsapp_unsent":
        stmt = stmt.where(
            or_(
                and_(Business.phone != "", Business.phone.is_not(None)),
                and_(Business.international_phone != "", Business.international_phone.is_not(None)),
            ),
            or_(Business.whatsapp_sent.is_(False), Business.whatsapp_sent.is_(None)),
        )
    elif contact == "instagram_unsent":
        stmt = stmt.where(
            Business.social_links_json.ilike("%instagram%"),
            or_(Business.instagram_sent.is_(False), Business.instagram_sent.is_(None)),
        )

    return stmt


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if not boot_state.db_ready:
        return system_error_response(request, current_issue())
    with open(TEMPLATE_DIR / "index.html", encoding="utf-8") as f:
        return f.read()


_health_db_ping_at = 0.0
_HEALTH_DB_PING_TTL_S = 60.0


@app.get("/api/health", tags=["system"])
def health():
    import time as _time

    from app.services.maps_booking_verify import maps_verify_enabled

    global _health_db_ping_at
    payload = boot_state.as_public_dict()
    payload["service"] = "appointhive-sales-os"
    # Capabilities for UI (Vercel live: maps_verify false; Scan booking always ok).
    payload["capabilities"] = {
        "scan_booking": True,
        "maps_verify": maps_verify_enabled(),
        "outreach_batch": True,
        "host": "vercel" if os.getenv("VERCEL", "").strip() else (
            "docker" if os.getenv("RUNNING_IN_DOCKER", "").strip() in ("1", "true", "yes") else "local"
        ),
    }
    if not boot_state.db_ready:
        return JSONResponse(payload, status_code=503)
    # Throttle live ping — SELECT 1 is a billed Prisma op; uptime probes must not burn the quota.
    now = _time.monotonic()
    if now - _health_db_ping_at < _HEALTH_DB_PING_TTL_S:
        return payload
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        _health_db_ping_at = now
    except Exception as exc:
        issue = set_boot_issue(exc)
        payload = boot_state.as_public_dict()
        payload["service"] = "appointhive-sales-os"
        payload["error"] = issue.as_public_dict()
        return JSONResponse(payload, status_code=issue.status)
    return payload


@app.post("/api/login", tags=["auth"], response_model=LoginResponse)
def login(payload: LoginRequest, request: Request, response: Response):
    if not SESSION_SECRET:
        raise HTTPException(503, "Login is not configured. Set SESSION_SECRET.")
    username = str(payload.username or "").strip().lower()
    password = str(payload.password or "")
    rate_key = f"{_client_ip(request)}:{username or '-'}"
    if _login_rate_limited(rate_key):
        raise HTTPException(429, detail={"code": "rate_limited", "message": "Too many login attempts"})
    if not username or not password:
        _record_login_fail(rate_key)
        raise HTTPException(401, detail={"code": "invalid_credentials", "message": "Invalid username or password"})

    from app.services.passwords import verify_password

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == username))
        ok = False
        role = "owner"
        if user and user.active and user.password_hash:
            ok = verify_password(password, user.password_hash)
            role = user.role or "sales"
        elif user and user.active and not user.password_hash and LOGIN_PASSWORD:
            # Legacy directory user without personal password: shared LOGIN_PASSWORD only for owner email
            if username == LOGIN_USERNAME.lower() and secure_equal(password, LOGIN_PASSWORD):
                ok = True
                role = user.role or "owner"
        elif not user and username == LOGIN_USERNAME.lower() and LOGIN_PASSWORD and secure_equal(password, LOGIN_PASSWORD):
            ok = True
            role = "owner"
        if not ok:
            _record_login_fail(rate_key)
            raise HTTPException(401, detail={"code": "invalid_credentials", "message": "Invalid username or password"})

        # Ensure a User row exists for token issuance (bootstrap owner)
        if not user:
            user = User(email=username, name="Owner", role="owner", active=True)
            db.add(user)
            db.commit()
            db.refresh(user)
        elif not user.active:
            _record_login_fail(rate_key)
            raise HTTPException(401, detail={"code": "inactive_user", "message": "User inactive"})

        ua = (request.headers.get("user-agent") or "")[:500]
        client_name = (payload.client or "web").strip().lower()[:40] or "web"
        if client_name not in ("web", "mobile", "api"):
            client_name = "web"
        tokens = issue_token_pair(db, user, client=client_name, user_agent=ua)
        set_session_cookie(response, request, username)
        return LoginResponse(
            username=username,
            role=role,
            has_password=bool(user.password_hash),
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type=tokens["token_type"],
            expires_in=tokens["expires_in"],
            user_id=user.id,
            name=user.name or "",
        )


@app.post("/api/auth/refresh", tags=["auth"], response_model=LoginResponse)
def auth_refresh(payload: RefreshRequest, request: Request):
    if not SESSION_SECRET:
        raise HTTPException(503, "Login is not configured. Set SESSION_SECRET.")
    with SessionLocal() as db:
        tokens = rotate_refresh(db, payload.refresh_token, user_agent=(request.headers.get("user-agent") or "")[:500])
        claims = verify_access_token(tokens["access_token"])
        email = str(claims.get("sub") or "")
        user = load_active_user_by_email(db, email)
        return LoginResponse(
            username=email,
            role=(user.role if user else str(claims.get("role") or "sales")),
            has_password=bool(user and user.password_hash),
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type=tokens["token_type"],
            expires_in=tokens["expires_in"],
            user_id=(user.id if user else None),
            name=(user.name if user else ""),
        )


@app.post("/api/auth/logout", tags=["auth"])
def auth_logout(request: Request, response: Response, payload: Optional[LogoutBody] = None):
    clear_session_cookie(response)
    body = payload or LogoutBody()
    refresh = (body.refresh_token or "").strip()
    if refresh:
        with SessionLocal() as db:
            revoke_refresh(db, refresh)
    return {"ok": True}


@app.post("/api/logout", tags=["auth"])
def logout(request: Request, response: Response, payload: Optional[LogoutBody] = None):
    clear_session_cookie(response)
    body = payload or LogoutBody()
    refresh = (body.refresh_token or "").strip()
    if refresh:
        with SessionLocal() as db:
            revoke_refresh(db, refresh)
    return {"ok": True}


@app.get("/api/me", tags=["auth"], response_model=MeResponse)
def me(_user: str = Depends(require_login)):
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.email == _user.lower()))
        return MeResponse(
            username=_user,
            role=(u.role if u else "owner"),
            name=(u.name if u else ""),
            user_id=(u.id if u else None),
        )


@app.get("/api/migrations", tags=["system"])
def migrations(_user: str = Depends(require_login)):
    return migration_status()


LOCATIONS_PATH = Path(__file__).resolve().parent / "data" / "locations.json"
try:
    with open(LOCATIONS_PATH, encoding="utf-8") as f:
        LOCATIONS = json.load(f)
except OSError:
    LOCATIONS = {"countries": {}}


@app.get("/api/locations", tags=["discover"])
def locations(_user: str = Depends(require_login)):
    return LOCATIONS


@app.post("/api/search", tags=["discover"])
def search(payload: dict, _user: str = Depends(require_login)):
    country = str(payload.get("country", "")).strip()
    city = str(payload.get("city", "")).strip()
    category = str(payload.get("category", "")).strip()
    raw_max = payload.get("max_results", 0)
    try:
        # 0 / "all" = scan whole city (tiled) up to SEARCH_HARD_CEILING
        if raw_max in (None, "", "all", "All"):
            max_results = SEARCH_HARD_CEILING
        else:
            max_results = int(raw_max)
            if max_results <= 0:
                max_results = SEARCH_HARD_CEILING
            else:
                max_results = max(1, min(SEARCH_HARD_CEILING, max_results))
    except Exception:
        max_results = SEARCH_HARD_CEILING
    if not country or not city or not category:
        raise HTTPException(422, "Country, city, and business category are required.")
    query, places, search_meta = google_search(country, city, category, max_results)
    inserted, updated = 0, 0
    enrich_ids = []
    with SessionLocal() as db:
        for p in places:
            place_id = p.get("id")
            if not place_id:
                continue
            name = (p.get("displayName") or {}).get("text", "Unnamed business")
            website = p.get("websiteUri", "") or ""
            primary_type = (p.get("primaryTypeDisplayName") or {}).get("text", "")
            if not primary_type:
                types = p.get("types") or []
                primary_type = types[0].replace("_", " ") if types else ""
            editorial = ((p.get("editorialSummary") or {}).get("text") or "")[:2000]
            status = str(p.get("businessStatus") or "").replace("_", " ").strip()
            existing = db.scalar(select(Business).where(Business.place_id == place_id))
            # Website email/social discovery is deferred (POST /api/businesses/enrich)
            # so Places search stays fast and avoids serverless timeouts.
            if existing:
                b = existing
                updated += 1
                b.name = name or b.name
                if country and not b.country:
                    b.country = country
                if city and not b.city:
                    b.city = city
                if not b.category:
                    b.category = category
                b.search_labels = append_search_label(b.search_labels or b.category, category)
                if p.get("formattedAddress"):
                    b.address = p.get("formattedAddress", "")
                if p.get("nationalPhoneNumber"):
                    b.phone = p.get("nationalPhoneNumber", "")
                if p.get("internationalPhoneNumber"):
                    b.international_phone = p.get("internationalPhoneNumber", "")
                if website:
                    b.website = website
                if p.get("googleMapsUri"):
                    b.google_maps_url = p.get("googleMapsUri", "")
                if p.get("rating") is not None:
                    b.rating = p.get("rating")
                if p.get("userRatingCount") is not None:
                    b.reviews_count = p.get("userRatingCount")
                if status:
                    b.business_status = status
                if primary_type:
                    b.primary_type = primary_type
                if editorial:
                    b.editorial_summary = editorial
                if not (getattr(b, "timezone", None) or "").strip():
                    b.timezone = guess_timezone(country, city)
                b.updated_at = utcnow()
            else:
                b = Business(place_id=place_id)
                db.add(b)
                inserted += 1
                b.name = name
                b.country = country
                b.city = city
                if not (getattr(b, "timezone", None) or "").strip():
                    b.timezone = guess_timezone(country, city)
                b.category = category
                b.search_labels = category
                b.address = p.get("formattedAddress", "")
                b.phone = p.get("nationalPhoneNumber", "")
                b.international_phone = p.get("internationalPhoneNumber", "")
                b.website = website
                b.email = ""
                b.google_maps_url = p.get("googleMapsUri", "")
                b.rating = p.get("rating")
                b.reviews_count = p.get("userRatingCount")
                b.social_links_json = "{}"
                b.business_status = status
                b.primary_type = primary_type
                b.editorial_summary = editorial
                init_new_prospect(db, b, lead_source="google_places")
            db.flush()
            if website and (not b.email or b.social_links_json in ("", "{}")):
                enrich_ids.append(b.id)
        db.commit()
        rows = db.scalars(
            select(Business).where(
                Business.city == city,
                Business.country == country,
                or_(Business.category == category, Business.search_labels.ilike(f"%{category}%")),
                or_(Business.archived.is_(False), Business.archived.is_(None)),
            ).order_by(Business.name)
        ).all()
        return {
            "query": query,
            "found": len(places),
            "inserted": inserted,
            "updated": updated,
            "enrich_ids": enrich_ids,
            "search_meta": search_meta,
            "results": [business_dict(b) for b in rows],
        }


@app.get("/api/businesses", tags=["discover"])
def list_businesses(
    q: str = "",
    country: str = "",
    city: str = "",
    category: str = "",
    status: str = "all",
    scope: str = "city",
    contact: str = "any",
    include_archived: bool = False,
    day: str = "",
    _user: str = Depends(require_login),
):
    with SessionLocal() as db:
        stmt = businesses_query(
            db, q=q, country=country, city=city, category=category,
            status=status, scope=scope, contact=contact, include_archived=include_archived,
            day=day,
        )
        if status in ("due", "overdue", "queue", "marked_uncontacted"):
            rows = db.scalars(stmt.order_by(Business.next_follow_up_at.asc(), Business.name)).all()
        else:
            rows = db.scalars(stmt.order_by(Business.name)).all()
        return {"count": len(rows), "results": [business_dict(b) for b in rows]}


@app.get("/api/stats", tags=["discover"])
def stats(
    country: str = "",
    city: str = "",
    category: str = "",
    scope: str = "city",
    day: str = "",
    _user: str = Depends(require_login),
):
    from app.services.read_cache import TTL_STATS_S, get_or_set

    cache_key = f"stats:{country}|{city}|{category}|{scope}|{day}"

    def _load_stats():
        with SessionLocal() as db:
            today = parse_day_start(day or None)
            tomorrow = today + timedelta(days=1)
            base = businesses_query(
                db, country=country, city=city, category=category, scope=scope, status="all", day=day
            ).subquery()

            def _truthy(col):
                return col.is_(True)

            def _falsey(col):
                return or_(col.is_(False), col.is_(None))

            booking_empty = or_(
                base.c.current_booking_software.is_(None),
                base.c.current_booking_software == "",
            )
            not_archived = or_(base.c.archived.is_(False), base.c.archived.is_(None))

            agg = db.execute(
                select(
                    func.count(),
                    func.coalesce(
                        func.sum(
                            case(
                                (and_(_falsey(base.c.contacted), _falsey(base.c.lost)), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (and_(_truthy(base.c.contacted), _falsey(base.c.lost)), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(func.sum(case((_truthy(base.c.lost), 1), else_=0)), 0),
                    func.coalesce(
                        func.sum(
                            case(
                                (and_(_truthy(base.c.marked_for_contact), not_archived), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        _truthy(base.c.marked_for_contact),
                                        _falsey(base.c.contacted),
                                        _falsey(base.c.lost),
                                        not_archived,
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        _falsey(base.c.marked_for_contact),
                                        _falsey(base.c.contacted),
                                        _falsey(base.c.lost),
                                        booking_empty,
                                        not_archived,
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        base.c.next_follow_up_at.is_not(None),
                                        base.c.next_follow_up_at < tomorrow,
                                        _falsey(base.c.lost),
                                        not_archived,
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        base.c.next_follow_up_at.is_not(None),
                                        base.c.next_follow_up_at < today,
                                        _falsey(base.c.lost),
                                        not_archived,
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.max(base.c.updated_at),
                )
            ).one()

            global_queue = (
                db.scalar(
                    select(func.count()).select_from(
                        businesses_query(db, status="queue", scope="global").subquery()
                    )
                )
                or 0
            )
            max_updated = agg[9]
            max_iso = ""
            if max_updated is not None:
                aware = ensure_aware(max_updated) if max_updated else None
                max_iso = aware.isoformat() if aware else ""

            return {
                "total": int(agg[0] or 0),
                "fresh": int(agg[6] or 0),
                "uncontacted": int(agg[1] or 0),
                "contacted": int(agg[2] or 0),
                "lost": int(agg[3] or 0),
                "marked": int(agg[4] or 0),
                "queue": int(agg[5] or 0),
                "due": int(agg[7] or 0),
                "overdue": int(agg[8] or 0),
                "global_queue": int(global_queue),
                "max_updated_at": max_iso,
            }

    return get_or_set(cache_key, TTL_STATS_S, _load_stats)


@app.get("/api/categories", tags=["discover"])
def categories(country: str = "", city: str = "", scope: str = "city", _user: str = Depends(require_login)):
    with SessionLocal() as db:
        stmt = select(Business.category, Business.search_labels)
        if scope != "global":
            if country:
                stmt = stmt.where(Business.country == country)
            if city:
                stmt = stmt.where(Business.city == city)
        stmt = stmt.where(or_(Business.archived.is_(False), Business.archived.is_(None)))
        values = set()
        for category, labels in db.execute(stmt).all():
            if category and str(category).strip():
                values.add(str(category).strip())
            for part in str(labels or "").split("|"):
                label = part.strip()
                if label:
                    values.add(label)
        return {"categories": sorted(values, key=lambda s: s.lower())}


class EnrichRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)
    limit: int = Field(default=60, ge=1, le=60)
    force: bool = False


def enrich_business_row(b: Business, force: bool = False) -> bool:
    """Discover email/social from public website. Returns True if anything changed."""
    website = (b.website or "").strip()
    if not website:
        return False
    try:
        socials = json.loads(b.social_links_json or "{}")
    except Exception:
        socials = {}
    needs_email = force or not (b.email or "").strip()
    needs_social = force or not socials
    if not needs_email and not needs_social:
        return False
    discovered, email = discover_public_contacts(website)
    changed = False
    if needs_email and email and not (b.email or "").strip():
        b.email = email
        changed = True
    elif force and email:
        b.email = email
        changed = True
    before = b.social_links_json or "{}"
    b.social_links_json = merge_socials(b.social_links_json, discovered if discovered else {})
    if force and discovered:
        try:
            current = json.loads(b.social_links_json or "{}")
        except Exception:
            current = {}
        current.update({k: v for k, v in discovered.items() if v})
        b.social_links_json = json.dumps(current)
    if b.social_links_json != before:
        changed = True
    if changed:
        b.updated_at = utcnow()
    return changed


@app.post("/api/businesses/enrich", tags=["discover"])
def enrich_businesses(payload: EnrichRequest, _user: str = Depends(require_login)):
    ids = [int(i) for i in payload.ids if i is not None][: payload.limit]
    if not ids:
        raise HTTPException(422, "Provide ids to enrich.")
    enriched, skipped, failed = 0, 0, 0
    results = []
    with SessionLocal() as db:
        rows = db.scalars(select(Business).where(Business.id.in_(ids))).all()
        by_id = {b.id: b for b in rows}
        for bid in ids:
            b = by_id.get(bid)
            if not b:
                skipped += 1
                continue
            try:
                if enrich_business_row(b, force=payload.force):
                    enriched += 1
                    log_activity(db, b.id, "enriched", note=b.website or "")
                else:
                    skipped += 1
                results.append(business_dict(b))
            except Exception:
                failed += 1
        db.commit()
    return {"enriched": enriched, "skipped": skipped, "failed": failed, "results": results}


@app.post("/api/businesses/{business_id}/enrich", tags=["discover"])
def enrich_one(business_id: int, force: bool = False, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        changed = enrich_business_row(b, force=force)
        if changed:
            log_activity(db, b.id, "enriched", note=b.website or "")
        db.commit()
        db.refresh(b)
        return {"changed": changed, "business": business_dict(b)}


class ScanBookingRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)
    country: str = ""
    city: str = ""
    limit: Optional[int] = Field(default=None, ge=1, le=200)
    chunk: Optional[int] = Field(default=None, ge=1, le=50)


@app.post("/api/businesses/scan-booking", tags=["discover"])
def scan_booking(payload: ScanBookingRequest, _user: str = Depends(require_login)):
    """Scan fresh Discover leads for booking (website + Places reservable).

    Uses existing GOOGLE_MAPS_API_KEY for Places — no separate Maps flag.
    Per-request size capped by Settings ``scan_booking_limit`` / ``scan_booking_chunk``.
    Hit → park Has booking. Miss / no website → mark To contact.
    Mobile + web (cookie or Bearer).
    """
    from app.services.authz import get_user_by_email
    from app.services.booking_detect import (
        detect_booking_for_business,
        is_fresh_discover_business,
        park_has_booking,
        scan_booking_limits,
    )
    from app.services.automation import mark_for_contact

    country = (payload.country or "").strip()
    city = (payload.city or "").strip()

    scanned = has_booking_n = to_contact_n = skipped = failed = 0
    results: list[dict] = []
    caps: dict = {"limit": 60, "chunk": 8}

    with SessionLocal() as db:
        caps = scan_booking_limits(db)
        ceiling = int(caps["limit"])
        req_limit = int(payload.limit) if payload.limit is not None else ceiling
        limit = max(1, min(ceiling, req_limit, 200))
        ids = [int(i) for i in (payload.ids or []) if i is not None][:limit]

        actor = get_user_by_email(db, _user)
        actor_id = actor.id if actor else None

        if ids:
            rows = db.scalars(select(Business).where(Business.id.in_(ids))).all()
            by_id = {b.id: b for b in rows}
            ordered = [by_id[i] for i in ids if i in by_id]
        else:
            stmt = businesses_query(
                db,
                country=country,
                city=city,
                status="fresh",
                scope="city" if (country or city) else "global",
            )
            ordered = list(db.scalars(stmt.limit(limit)).all())

        for b in ordered:
            if not is_fresh_discover_business(b):
                skipped += 1
                continue
            if country and (b.country or "") != country:
                skipped += 1
                continue
            if city and (b.city or "") != city:
                skipped += 1
                continue

            scanned += 1
            try:
                detected = detect_booking_for_business(b)
                if detected.get("has_booking"):
                    label = park_has_booking(b, str(detected.get("software_name") or "Has booking"))
                    src = detected.get("source") or "detect"
                    log_activity(db, b.id, "booking_scan", note=f"booking_scan: {label} ({src})")
                    has_booking_n += 1
                    results.append(business_dict(b))
                else:
                    mark_for_contact(db, b, actor_id=actor_id, marked=True)
                    log_activity(
                        db,
                        b.id,
                        "booking_scan",
                        note="booking_scan: no booking → to contact",
                    )
                    to_contact_n += 1
                    results.append(business_dict(b))
            except Exception:
                failed += 1

        db.commit()

    return {
        "scanned": scanned,
        "has_booking": has_booking_n,
        "to_contact": to_contact_n,
        "skipped": skipped,
        "failed": failed,
        "results": results,
        "limit": limit,
        "caps": caps,
    }


class CannotContactBody(BaseModel):
    via: str = Field(default="both", max_length=40)
    notes: Optional[str] = Field(default=None, max_length=5000)


@app.post("/api/businesses/{business_id}/cannot-contact", tags=["discover"])
def mark_business_cannot_contact(
    business_id: int, payload: CannotContactBody, _user: str = Depends(require_login)
):
    """Park a lead as unreachable on WA / IG / both. Leaves Contacted untouched."""
    raw = str(payload.via or "").strip()
    via = normalize_via(raw) if raw else "both"
    if via not in CANNOT_VIA:
        raise HTTPException(422, "via must be whatsapp, instagram, or both")
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        apply_cannot_contact(b, via=via, notes=str(payload.notes or ""), db=db)
        b.updated_at = utcnow()
        log_activity(db, b.id, "cannot_contact", channel=via, note=str(payload.notes or "")[:500])
        db.commit()
        db.refresh(b)
        return business_dict(b)


@app.post("/api/businesses/{business_id}/clear-cannot-contact", tags=["discover"])
def clear_business_cannot_contact(
    business_id: int, rematch: bool = True, _user: str = Depends(require_login)
):
    """Clear cannot-contact; by default rematch to To contact."""
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        clear_cannot_contact(b, rematch=rematch)
        b.updated_at = utcnow()
        log_activity(db, b.id, "clear_cannot_contact", note="rematch" if rematch else "")
        db.commit()
        db.refresh(b)
        return business_dict(b)


@app.post("/api/businesses/{business_id}/discover-instagram", tags=["discover"])
def discover_instagram(business_id: int, force: bool = False, _user: str = Depends(require_login)):
    """
    Scan the business website (and contact/about pages) for an Instagram profile link.
    Persists into social_links when found. Used by web + mobile Contact queue IG buttons.
    """
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        try:
            socials = json.loads(b.social_links_json or "{}")
        except Exception:
            socials = {}
        if not isinstance(socials, dict):
            socials = {}
        existing = str(socials.get("instagram") or "").strip()
        if existing and not force:
            return {
                "found": True,
                "instagram": existing,
                "persisted": False,
                "business": business_dict(b),
            }
        website = (b.website or "").strip()
        if not website:
            return {
                "found": False,
                "instagram": "",
                "persisted": False,
                "business": business_dict(b),
            }
        discovered, _email = discover_public_contacts(website)
        ig = str((discovered or {}).get("instagram") or "").strip()
        persisted = False
        if ig:
            socials["instagram"] = ig
            b.social_links_json = json.dumps(socials)
            b.updated_at = utcnow()
            log_activity(db, b.id, "instagram_discovered", note=ig[:300])
            persisted = True
            db.commit()
            db.refresh(b)
        return {
            "found": bool(ig),
            "instagram": ig,
            "persisted": persisted,
            "business": business_dict(b),
        }


class UpdateBusiness(BaseModel):
    contacted: Optional[bool] = None
    lost: Optional[bool] = None
    email_sent: Optional[bool] = None
    whatsapp_sent: Optional[bool] = None
    instagram_sent: Optional[bool] = None
    ig_warm_follow: Optional[bool] = None
    ig_warm_like: Optional[bool] = None
    ig_warm_comment: Optional[bool] = None
    marked_for_contact: Optional[bool] = None
    ready_for_contact: Optional[bool] = None
    outreach_channel: Optional[str] = Field(default=None, max_length=40)
    follow_up_kind: Optional[str] = Field(default=None, max_length=40)
    archived: Optional[bool] = None
    cannot_contact: Optional[bool] = None
    cannot_contact_via: Optional[str] = Field(default=None, max_length=40)
    notes: Optional[str] = Field(default=None, max_length=5000)
    outcome: Optional[str] = Field(default=None, max_length=80)
    next_follow_up_at: Optional[str] = None
    email: Optional[str] = Field(default=None, max_length=320)
    phone: Optional[str] = Field(default=None, max_length=100)
    international_phone: Optional[str] = Field(default=None, max_length=100)
    website: Optional[str] = Field(default=None, max_length=2000)
    address: Optional[str] = Field(default=None, max_length=2000)
    instagram: Optional[str] = Field(default=None, max_length=500)


@app.patch("/api/businesses/{business_id}", tags=["discover"])
def update_business(business_id: int, payload: UpdateBusiness, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        from app.services.authz import get_user_by_email
        from app.services.automation import maybe_log_ig_warm_complete, on_marked_for_contact

        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        data = payload.model_dump(exclude_unset=True)
        before_contacted = b.contacted
        before_marked = bool(getattr(b, "marked_for_contact", False))
        before_warm = {
            "ig_warm_follow": bool(getattr(b, "ig_warm_follow", False)),
            "ig_warm_like": bool(getattr(b, "ig_warm_like", False)),
            "ig_warm_comment": bool(getattr(b, "ig_warm_comment", False)),
        }
        try:
            apply_business_updates(b, data, db)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        if data.get("marked_for_contact") is True:
            log_activity(db, b.id, "marked")
            if not before_marked:
                actor = get_user_by_email(db, _user)
                on_marked_for_contact(db, b, actor_id=actor.id if actor else None)
        if data.get("marked_for_contact") is False:
            log_activity(db, b.id, "unmarked")
        if data.get("archived") is True:
            log_activity(db, b.id, "archived")
        if data.get("contacted") is True and not before_contacted:
            log_activity(db, b.id, "contacted")
        if "next_follow_up_at" in data:
            log_activity(db, b.id, "follow_up_set", note=str(data.get("next_follow_up_at") or ""))
        if data.get("outcome"):
            log_activity(db, b.id, "outcome", note=str(data.get("outcome")))
        warm_keys = ("ig_warm_follow", "ig_warm_like", "ig_warm_comment")
        if any(k in data for k in warm_keys):
            actor = get_user_by_email(db, _user)
            maybe_log_ig_warm_complete(
                db, b, actor_id=actor.id if actor else None, before=before_warm
            )
            changed = []
            for k in warm_keys:
                if k not in data:
                    continue
                new_val = bool(data[k])
                # Already-contacted ignores like/comment writes — skip no-op noise.
                if before_warm.get(k) == new_val:
                    continue
                if bool(getattr(b, "contacted", False) or getattr(b, "instagram_sent", False)) and k in (
                    "ig_warm_like",
                    "ig_warm_comment",
                ):
                    continue
                # After apply: if ignored, value unchanged on model
                if bool(getattr(b, k, False)) != before_warm.get(k):
                    changed.append(f"{k.replace('ig_warm_', '')}={'1' if new_val else '0'}")
            if changed:
                log_activity(db, b.id, "ig_warm", channel="instagram", note=",".join(changed))
        db.commit()
        db.refresh(b)
        return business_dict(b, db)


class BulkUpdate(BaseModel):
    ids: list[int] = Field(default_factory=list)
    contacted: Optional[bool] = None
    lost: Optional[bool] = None
    marked_for_contact: Optional[bool] = None
    archived: Optional[bool] = None
    cannot_contact: Optional[bool] = None
    cannot_contact_via: Optional[str] = Field(default=None, max_length=40)
    email_sent: Optional[bool] = None
    whatsapp_sent: Optional[bool] = None
    instagram_sent: Optional[bool] = None
    outcome: Optional[str] = Field(default=None, max_length=80)
    next_follow_up_at: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=5000)


@app.post("/api/businesses/bulk", tags=["discover"])
def bulk_update(payload: BulkUpdate, _user: str = Depends(require_login)):
    ids = [int(i) for i in payload.ids if i is not None]
    if not ids:
        raise HTTPException(422, "Select at least one lead.")
    data = payload.model_dump(exclude_unset=True)
    data.pop("ids", None)
    if not data:
        raise HTTPException(422, "No updates provided.")
    with SessionLocal() as db:
        from app.services.authz import get_user_by_email
        from app.services.automation import on_marked_for_contact

        actor = get_user_by_email(db, _user)
        rows = db.scalars(select(Business).where(Business.id.in_(ids))).all()
        for b in rows:
            before_marked = bool(getattr(b, "marked_for_contact", False))
            try:
                apply_business_updates(b, data, db)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
            if data.get("marked_for_contact") is True and not before_marked:
                on_marked_for_contact(db, b, actor_id=actor.id if actor else None)
            log_activity(db, b.id, "bulk_update", note=json.dumps({k: data[k] for k in data}))
        db.commit()
        return {"updated": len(rows), "results": [business_dict(b) for b in rows]}


class ConfirmSent(BaseModel):
    channel: str
    next_follow_up_at: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=5000)
    outcome: Optional[str] = Field(default=None, max_length=80)
    message: Optional[str] = Field(default=None, max_length=20000)
    # Invoice / pay-link compose may confirm without Ready (mirrors UI allowUnready).
    allow_unready: bool = False


@app.post("/api/businesses/{business_id}/confirm-sent", tags=["discover"])
def confirm_sent(business_id: int, payload: ConfirmSent, _user: str = Depends(require_login)):
    channel = str(payload.channel or "").strip().lower()
    if channel not in CHANNELS:
        raise HTTPException(422, "channel must be email, whatsapp, or instagram")
    field = f"{channel}_sent"
    with SessionLocal() as db:
        from app.services.authz import get_user_by_email
        from app.services.automation import (
            assert_confirm_sent_ready,
            assert_ig_soft_send_allowed,
            on_outreach_confirmed,
        )

        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        already_sent = bool(getattr(b, field, False))
        already_contacted = bool(
            getattr(b, "contacted", False)
            or getattr(b, "email_sent", False)
            or getattr(b, "whatsapp_sent", False)
            or getattr(b, "instagram_sent", False)
        )
        try:
            assert_confirm_sent_ready(b, allow_unready=bool(payload.allow_unready))
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        if channel == "instagram":
            try:
                assert_ig_soft_send_allowed(db, b, skip_cap=already_sent)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        elif not already_contacted and not payload.allow_unready:
            # Email/WA cold: same Ready day-wait as IG (system ladder)
            from app.services.automation import assert_ig_ready_wait_elapsed

            try:
                assert_ig_ready_wait_elapsed(db, b)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        setattr(b, field, True)
        b.contacted = True
        b.last_contacted_at = utcnow()
        if getattr(b, "cannot_contact", False) or cannot_contact_payload(b).get("cannot_contact"):
            clear_cannot_contact(b, rematch=False)
        # Ladder dates are system-owned — ignore client next_follow_up_at on confirm-sent.
        if payload.notes is not None and str(payload.notes).strip():
            note = str(payload.notes).strip()
            existing = (b.notes or "").strip()
            b.notes = (f"{note}\n{existing}" if existing else note)[:5000]
        if payload.outcome is not None:
            b.outcome = str(payload.outcome)[:80]
        b.updated_at = utcnow()
        log_activity(db, b.id, "confirmed_sent", channel=channel, note=payload.outcome or "")
        actor = get_user_by_email(db, _user)
        on_outreach_confirmed(
            db,
            b,
            channel=channel,
            actor_id=actor.id if actor else None,
            follow_up_at=None,
            outcome=str(payload.outcome or ""),
            notes=str(payload.notes or ""),
            message=str(payload.message or ""),
            record_send=not already_sent,
            already_contacted=already_contacted,
        )
        from app.services.automation import maybe_promote_follow_up

        maybe_promote_follow_up(db, b, actor_id=actor.id if actor else None)
        db.commit()
        db.refresh(b)
        return business_dict(b, db)


@app.get("/api/businesses/{business_id}/activity", tags=["discover"])
def business_activity(business_id: int, _user: str = Depends(require_login)):
    """Unified timeline: Discover activity_log + Sales OS activities."""
    from app.models import Activity as SalesActivity

    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        legacy = db.scalars(
            select(ActivityLog).where(ActivityLog.business_id == business_id).order_by(ActivityLog.created_at.desc())
        ).all()
        sales = db.scalars(
            select(SalesActivity).where(SalesActivity.business_id == business_id).order_by(SalesActivity.created_at.desc())
        ).all()
        merged = []
        for a in legacy:
            merged.append(
                {
                    "source": "discover",
                    **activity_dict(a),
                    "sort_at": a.created_at.isoformat() if a.created_at else "",
                }
            )
        for a in sales:
            merged.append(
                {
                    "source": "sales",
                    "id": a.id,
                    "business_id": a.business_id,
                    "action": a.activity_type,
                    "channel": a.channel or "",
                    "note": a.summary or a.outcome or "",
                    "message": a.next_action or "",
                    "outcome": a.outcome or "",
                    "created_at": a.created_at.isoformat() if a.created_at else "",
                    "sort_at": a.created_at.isoformat() if a.created_at else "",
                }
            )
        try:
            from app.services.booking_engine.status import timeline_be_items

            merged.extend(timeline_be_items(db, business_id))
        except Exception:
            pass
        merged.sort(key=lambda x: x.get("sort_at") or "", reverse=True)
        return {"count": len(merged), "results": merged}


@app.delete("/api/businesses/{business_id}", tags=["discover"])
def delete_business(business_id: int, hard: bool = False, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        if hard:
            snapshot = business_dict(b)
            for a in db.scalars(select(ActivityLog).where(ActivityLog.business_id == business_id)).all():
                db.delete(a)
            db.delete(b)
            db.commit()
            return {"deleted": True, "hard": True, "id": business_id, "snapshot": snapshot}
        b.archived = True
        b.updated_at = utcnow()
        log_activity(db, b.id, "archived")
        db.commit()
        db.refresh(b)
        return {"deleted": False, "hard": False, "business": business_dict(b), "undo": "unarchive"}


@app.post("/api/businesses/{business_id}/unarchive", tags=["discover"])
def unarchive_business(business_id: int, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        b = db.get(Business, business_id)
        if not b:
            raise HTTPException(404, "Business not found")
        b.archived = False
        b.updated_at = utcnow()
        log_activity(db, b.id, "unarchived")
        db.commit()
        db.refresh(b)
        return business_dict(b)


@app.post("/api/businesses/bulk-archive", tags=["discover"])
def bulk_archive(payload: BulkUpdate, _user: str = Depends(require_login)):
    payload.archived = True
    return bulk_update(payload, _user)


@app.post("/api/businesses/bulk-unarchive", tags=["discover"])
def bulk_unarchive(payload: BulkUpdate, _user: str = Depends(require_login)):
    payload.archived = False
    return bulk_update(payload, _user)


# ---- Templates (server-side) ----

class TemplatePayload(BaseModel):
    channel: str
    name: str = Field(default="", max_length=200)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=10000)
    is_default: bool = False
    product_line: str = Field(default="", max_length=40)
    country: str = Field(default="", max_length=8)
    purpose: str = Field(default="", max_length=80)
    governance_ok: bool = True


@app.get("/api/templates", tags=["templates"])
def list_templates(_user: str = Depends(require_login)):
    with SessionLocal() as db:
        seed_default_templates(db)
        rows = db.scalars(select(MessageTemplate).order_by(MessageTemplate.channel, MessageTemplate.id)).all()
        store = {ch: [] for ch in CHANNELS}
        for t in rows:
            if t.channel in store:
                store[t.channel].append(template_dict(t))
        return store


@app.post("/api/templates", tags=["templates"])
def create_template(payload: TemplatePayload, _user: str = Depends(require_login)):
    channel = str(payload.channel or "").strip().lower()
    if channel not in CHANNELS:
        raise HTTPException(422, "Invalid channel")
    with SessionLocal() as db:
        seed_default_templates(db)
        if payload.is_default:
            for t in db.scalars(select(MessageTemplate).where(MessageTemplate.channel == channel)).all():
                t.is_default = False
        t = MessageTemplate(
            channel=channel,
            name=(payload.name or f"New {channel} template").strip()[:200],
            subject=(payload.subject or "")[:500] if channel == "email" else "",
            body=payload.body or "",
            is_default=bool(payload.is_default),
            product_line=(payload.product_line or "")[:40],
            country=(payload.country or "")[:8],
            purpose=(payload.purpose or "")[:80],
            governance_ok=bool(payload.governance_ok),
        )
        db.add(t)
        db.commit()
        db.refresh(t)
        return template_dict(t)


@app.patch("/api/templates/{template_id}", tags=["templates"])
def update_template(template_id: int, payload: TemplatePayload, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        t = db.get(MessageTemplate, template_id)
        if not t:
            raise HTTPException(404, "Template not found")
        channel = str(payload.channel or t.channel).strip().lower()
        if channel not in CHANNELS:
            raise HTTPException(422, "Invalid channel")
        if payload.is_default:
            for other in db.scalars(select(MessageTemplate).where(MessageTemplate.channel == channel)).all():
                other.is_default = other.id == t.id
        t.channel = channel
        t.name = (payload.name or t.name).strip()[:200]
        t.subject = (payload.subject or "")[:500] if channel == "email" else ""
        t.body = payload.body if payload.body is not None else t.body
        t.is_default = bool(payload.is_default) or t.is_default
        t.product_line = (payload.product_line or "")[:40]
        t.country = (payload.country or "")[:8]
        t.purpose = (payload.purpose or "")[:80]
        t.governance_ok = bool(payload.governance_ok)
        t.updated_at = utcnow()
        db.commit()
        db.refresh(t)
        return template_dict(t)


@app.post("/api/templates/{template_id}/default", tags=["templates"])
def set_default_template(template_id: int, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        t = db.get(MessageTemplate, template_id)
        if not t:
            raise HTTPException(404, "Template not found")
        for other in db.scalars(select(MessageTemplate).where(MessageTemplate.channel == t.channel)).all():
            other.is_default = other.id == t.id
        db.commit()
        db.refresh(t)
        return template_dict(t)


@app.delete("/api/templates/{template_id}", tags=["templates"])
def delete_template(template_id: int, _user: str = Depends(require_login)):
    with SessionLocal() as db:
        t = db.get(MessageTemplate, template_id)
        if not t:
            raise HTTPException(404, "Template not found")
        channel = t.channel
        count = len(db.scalars(select(MessageTemplate).where(MessageTemplate.channel == channel)).all())
        if count <= 1:
            raise HTTPException(422, "Keep at least one template per channel.")
        was_default = t.is_default
        db.delete(t)
        db.commit()
        if was_default:
            remaining = db.scalars(select(MessageTemplate).where(MessageTemplate.channel == channel)).first()
            if remaining:
                remaining.is_default = True
                db.commit()
        return {"deleted": True, "id": template_id}


# ---- Export / Import ----

CSV_HEADERS = [
    "Name", "Country", "City", "Category", "Address", "Phone", "International phone", "Email",
    "Website", "Google Maps", "Instagram", "Facebook", "TikTok", "LinkedIn", "YouTube", "X",
    "Rating", "Review count", "Business status", "Primary type", "Editorial summary", "Place ID",
    "Updated at", "Contacted", "Lost", "Email sent", "WhatsApp sent", "Instagram sent",
    "Marked", "Archived", "Outcome", "Next follow up", "Last contacted", "Search labels", "Notes",
]


def truthy(value: str) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "on")


@app.get("/api/export.csv", tags=["discover"])
def export_csv(
    q: str = "",
    country: str = "",
    city: str = "",
    category: str = "",
    status: str = "all",
    scope: str = "city",
    contact: str = "any",
    ids: str = "",
    day: str = "",
    _user: str = Depends(require_login),
):
    selected_ids = []
    if ids.strip():
        for part in ids.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                selected_ids.append(int(part))
            except ValueError:
                raise HTTPException(422, "ids must be a comma-separated list of integers")
    with SessionLocal() as db:
        stmt = businesses_query(
            db, q=q, country=country, city=city, category=category,
            status=status, scope=scope, contact=contact, ids=selected_ids or None,
            include_archived=status == "archived", day=day,
        )
        rows = db.scalars(stmt.order_by(Business.name)).all()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(CSV_HEADERS)
    for b in rows:
        try:
            s = json.loads(b.social_links_json or "{}")
        except Exception:
            s = {}
        writer.writerow([
            b.name, b.country, b.city, b.category, b.address, b.phone, b.international_phone, b.email,
            b.website, b.google_maps_url, s.get("instagram", ""), s.get("facebook", ""), s.get("tiktok", ""),
            s.get("linkedin", ""), s.get("youtube", ""), s.get("x", ""), b.rating, b.reviews_count,
            b.business_status, b.primary_type, b.editorial_summary, b.place_id,
            iso_or_empty(b.updated_at), b.contacted, b.lost,
            getattr(b, "email_sent", False), getattr(b, "whatsapp_sent", False), getattr(b, "instagram_sent", False),
            getattr(b, "marked_for_contact", False), getattr(b, "archived", False),
            getattr(b, "outcome", "") or "", iso_or_empty(getattr(b, "next_follow_up_at", None)),
            iso_or_empty(getattr(b, "last_contacted_at", None)), getattr(b, "search_labels", "") or "", b.notes,
        ])
    return StreamingResponse(
        iter(["\ufeff" + output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=maps-business-leads.csv"},
    )


@app.post("/api/import.csv", tags=["discover"])
async def import_csv(file: UploadFile = File(...), _user: str = Depends(require_login)):
    raw = await file.read()
    if not raw:
        raise HTTPException(422, "Empty CSV file")
    try:
        text_data = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text_data = raw.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text_data))
    if not reader.fieldnames:
        raise HTTPException(422, "CSV has no headers")
    inserted, updated, skipped = 0, 0, 0
    duplicate_hints = []
    with SessionLocal() as db:
        for row in reader:
            def col(*names, default=""):
                for name in names:
                    for key in row.keys():
                        if key and key.strip().lower() == name.lower():
                            return (row.get(key) or default).strip()
                return default

            place_id = col("Place ID", "place_id")
            name = col("Name", "name")
            if not place_id and not name:
                skipped += 1
                continue
            if not place_id:
                # Stable synthetic id from name+city+country for imports without Place ID
                seed = f"{name}|{col('City')}|{col('Country')}".lower()
                place_id = "import/" + hashlib.sha1(seed.encode()).hexdigest()[:24]

            existing = db.scalar(select(Business).where(Business.place_id == place_id))
            if existing:
                b = existing
                updated += 1
            else:
                # Soft duplicate detection — never auto-merge uncertain matches
                website = (col("Website") or "").strip().lower().rstrip("/")
                city = col("City")
                country = col("Country")
                soft = None
                if website:
                    soft = db.scalar(
                        select(Business).where(
                            Business.website != "",
                            Business.website.ilike(f"%{website.replace('https://','').replace('http://','')}%"),
                        )
                    )
                if not soft and name and city:
                    soft = db.scalar(
                        select(Business).where(
                            Business.name.ilike(name),
                            Business.city.ilike(city),
                        )
                    )
                hint_idx = None
                if soft:
                    duplicate_hints.append(
                        {
                            "import_name": name,
                            "import_place_id": place_id,
                            "matched_id": soft.id,
                            "matched_name": soft.name,
                            "reason": "website_or_name_city",
                            "action": "created_new_no_merge",
                        }
                    )
                    hint_idx = len(duplicate_hints) - 1
                b = Business(place_id=place_id, name=name or "Imported business")
                db.add(b)
                inserted += 1
                with db.no_autoflush:
                    init_new_prospect(db, b, lead_source="csv_import")
                db.flush()
                if hint_idx is not None:
                    duplicate_hints[hint_idx]["new_id"] = b.id
                    duplicate_hints[hint_idx]["existing_id"] = soft.id

            b.name = name or b.name or "Imported business"
            b.country = col("Country") or b.country
            b.city = col("City") or b.city
            category = col("Category")
            if category:
                if not b.category:
                    b.category = category
                b.search_labels = append_search_label(b.search_labels or b.category, category)
            b.address = col("Address") or b.address
            b.phone = col("Phone") or b.phone
            b.international_phone = col("International phone", "International Phone") or b.international_phone
            b.email = col("Email") or b.email
            b.website = col("Website") or b.website
            b.google_maps_url = col("Google Maps", "Google Maps URL") or b.google_maps_url
            try:
                socials = json.loads(b.social_links_json or "{}")
            except Exception:
                socials = {}
            for key, header in (
                ("instagram", "Instagram"), ("facebook", "Facebook"), ("tiktok", "TikTok"),
                ("linkedin", "LinkedIn"), ("youtube", "YouTube"), ("x", "X"),
            ):
                val = col(header)
                if val:
                    socials[key] = val
            b.social_links_json = json.dumps(socials)
            rating = col("Rating")
            if rating:
                try:
                    b.rating = float(rating)
                except ValueError:
                    pass
            reviews = col("Review count", "Reviews")
            if reviews:
                try:
                    b.reviews_count = int(float(reviews))
                except ValueError:
                    pass
            b.business_status = col("Business status") or b.business_status
            b.primary_type = col("Primary type") or b.primary_type
            b.editorial_summary = col("Editorial summary") or b.editorial_summary
            if col("Contacted"):
                b.contacted = truthy(col("Contacted"))
            if col("Lost"):
                b.lost = truthy(col("Lost"))
            if col("Email sent"):
                b.email_sent = truthy(col("Email sent"))
            if col("WhatsApp sent"):
                b.whatsapp_sent = truthy(col("WhatsApp sent"))
            if col("Instagram sent"):
                b.instagram_sent = truthy(col("Instagram sent"))
            if col("Marked", "Marked for contact"):
                b.marked_for_contact = truthy(col("Marked", "Marked for contact"))
            if col("Archived"):
                b.archived = truthy(col("Archived"))
            if col("Outcome"):
                b.outcome = col("Outcome")[:80]
            if col("Notes"):
                b.notes = col("Notes")[:5000]
            if col("Search labels"):
                b.search_labels = col("Search labels")[:500]
            # Ladder dues are system-owned — ignore CSV "Next follow up" columns.
            last = col("Last contacted")
            if last:
                try:
                    b.last_contacted_at = parse_follow_up(last)
                except HTTPException:
                    pass
            b.updated_at = utcnow()
        db.commit()
    return {
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "duplicate_hints": duplicate_hints[:100],
        "duplicate_hint_count": len(duplicate_hints),
        "note": "Uncertain matches are reported only — records are never auto-merged.",
    }
