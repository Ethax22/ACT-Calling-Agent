"""Sign-in for the college admin dashboard (/admin).

How it works:
  1. The login page shows Google's "Sign in with Google" button (Google Identity Services).
     Google hands the page a signed ID token for the person who clicked.
  2. The page POSTs it to /admin/api/login. We verify it with Google's public keys (it must be
     issued for OUR client id, be unexpired, and have a verified email) and check the email is on
     the allow-list. If so we set a signed session cookie.
  3. Every /admin request (pages, API, recordings, the browser call) is checked against that cookie.

No passwords exist anywhere. Only people on ADMIN_ALLOWED_EMAILS can get in, and they are looked up
again on every request, so removing an address takes effect at once.

Settings (phone-agent/.env, or the host's environment):
  GOOGLE_CLIENT_ID       OAuth "Web application" client id; its authorised JavaScript origin must be
                         the dashboard's address (https://...). No client secret is needed.
  ADMIN_SESSION_SECRET   32+ random characters; signs the cookie. Changing it signs everyone out.
  ADMIN_ALLOWED_EMAILS   "a@gmail.com:admin, b@gmail.com, c@gmail.com"  (no role = staff)
  ADMIN_SESSION_HOURS    how long a sign-in lasts (default 8)
Roles: "admin" can start and cancel campaigns, edit the do-not-call list, update sentiment, open the audit
log; "staff" can look at everything else (calls, chats, leads, analytics). Every sign-in, every transcript
or recording opened and every change is written to the audit log (admin_audit.py).
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from fastapi import HTTPException, WebSocketException
from loguru import logger
from starlette.requests import HTTPConnection

import admin_accounts
import admin_audit

COOKIE = "agni_admin"
ROLES = ("admin", "staff")
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
LOGIN_ATTEMPTS = 10          # per address ...
LOGIN_WINDOW_S = 300         # ... per this many seconds
_attempts: dict[str, deque] = defaultdict(deque)


class AuthError(Exception):
    pass


# ------------------------------------------------------------------ settings
def client_id() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "").strip()


def _secret() -> bytes:
    return os.environ.get("ADMIN_SESSION_SECRET", "").strip().encode()


def allowed() -> dict[str, str]:
    """email (lower case) -> role, from ADMIN_ALLOWED_EMAILS."""
    out = {}
    for item in os.environ.get("ADMIN_ALLOWED_EMAILS", "").replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        email, _, role = item.partition(":")
        role = role.strip().lower() or "staff"
        out[email.strip().lower()] = role if role in ROLES else "staff"
    return out


def session_hours() -> float:
    try:
        return max(0.25, float(os.environ.get("ADMIN_SESSION_HOURS", "8")))
    except ValueError:
        return 8.0


def google_enabled() -> bool:
    return bool(client_id())


def role_of(email: str) -> str | None:
    """A person's role: the server's ADMIN_ALLOWED_EMAILS list (Google sign-in) first, else an active
    email-and-password account. None means no access."""
    email = (email or "").strip().lower()
    return allowed().get(email) or admin_accounts.role_of(email)


def enabled() -> bool:
    """The dashboard opens when the session secret is set and someone can sign in (a Google client
    id with an allow-list, or at least one password account); otherwise /admin says so."""
    if len(_secret()) < 32:
        return False
    return bool((client_id() and allowed()) or admin_accounts.count_active())


# ------------------------------------------------------------------ session cookie
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(email: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    body = _b64(json.dumps({"e": email, "x": int(now + session_hours() * 3600)}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(token: str, now: float | None = None) -> str | None:
    """The email in a valid, unexpired token, else None."""
    try:
        body, sig = (token or "").split(".", 1)
        good = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(_unb64(body))
        if data["x"] < (time.time() if now is None else now):
            return None
        return str(data["e"]).lower()
    except Exception:
        return None


def current_user(conn: HTTPConnection) -> dict | None:
    """{"email", "role"} for a valid session whose address is still on the allow-list, else None."""
    if not enabled():
        return None
    email = read_token(conn.cookies.get(COOKIE, ""))
    role = role_of(email or "")
    if not (email and role):
        return None
    account = admin_accounts.get(email)
    return {"email": email, "role": role, "must_change": bool(account and account["must_change"]),
            "has_password": account is not None}


def client_address(conn: HTTPConnection) -> str:
    """The visitor's address: the last X-Forwarded-For entry (the proxy's own), else the socket's."""
    forwarded = conn.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return conn.client.host if conn.client else ""


def is_https(conn: HTTPConnection) -> bool:
    return conn.headers.get("x-forwarded-proto", conn.url.scheme).split(",")[0].strip() == "https"


# ------------------------------------------------------------------ Google sign-in
def _verify_google(credential: str) -> dict:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(credential, google_requests.Request(), client_id())


async def login(credential: str, address: str) -> tuple[str, dict]:
    """Check a Google ID token and the allow-list. Returns (session token, user) or raises AuthError.
    Every refusal is written to the audit log."""
    _count_attempt(address)
    if not google_enabled():
        raise AuthError("Google sign-in is not set up.")
    try:
        claims = await asyncio.to_thread(_verify_google, credential)
    except Exception as e:
        logger.warning(f"admin login: Google token rejected: {e}")
        admin_audit.log("", "login_failed", detail="token rejected", ip=address)
        raise AuthError("Google sign-in could not be verified.") from e
    email = str(claims.get("email", "")).lower()
    if not claims.get("email_verified") or not email:
        admin_audit.log(email, "login_failed", detail="email not verified", ip=address)
        raise AuthError("Google sign-in could not be verified.")
    role = role_of(email)
    if not role:
        admin_audit.log(email, "login_denied", detail="not on the allow-list", ip=address)
        raise AuthError("This Google account does not have access.")
    admin_audit.log(email, "login", detail=f"{role}, Google", ip=address)
    return make_token(email), {"email": email, "role": role}


def _count_attempt(address: str) -> None:
    now = time.time()
    tries = _attempts[address]
    while tries and now - tries[0] > LOGIN_WINDOW_S:
        tries.popleft()
    if len(tries) >= LOGIN_ATTEMPTS:
        raise AuthError("Too many attempts. Wait a few minutes and try again.")
    tries.append(now)


async def login_password(email: str, password: str, address: str) -> tuple[str, dict]:
    """Check an email and password against the accounts. Returns (session token, user) or raises
    AuthError. Wrong password, unknown email, disabled and locked accounts all get the same words."""
    _count_attempt(address)
    account = await asyncio.to_thread(admin_accounts.check_login, email, password)
    if not account or not role_of(account["email"]):
        admin_audit.log((email or "")[:120].lower(), "login_failed", detail="email or password", ip=address)
        raise AuthError("The email or password is wrong, or the account is locked for a while.")
    admin_audit.log(account["email"], "login", detail=f"{account['role']}, password", ip=address)
    return make_token(account["email"]), {"email": account["email"], "role": role_of(account["email"])}


# ------------------------------------------------------------------ FastAPI dependencies
def _deny(conn: HTTPConnection, status: int, detail: str):
    if conn.scope["type"] == "websocket":
        raise WebSocketException(code=4401 if status == 401 else 4403)
    raise HTTPException(status, detail)


def check_origin(conn: HTTPConnection) -> None:
    """A browser tags a cross-site POST with its own origin; refuse one that is not this site.
    (SameSite=Strict on the cookie already stops these; this is the second lock.)"""
    origin = conn.headers.get("origin")
    if not origin:
        return
    host = conn.headers.get("x-forwarded-host") or conn.headers.get("host", "")
    if urlparse(origin).netloc != host:
        raise HTTPException(403, "cross-site request refused")


def staff_only(conn: HTTPConnection) -> None:
    """Router-level dependency for everything under /admin: a signed-in, allow-listed person."""
    user = current_user(conn)
    if not user:
        _deny(conn, 401, "sign in required")
    if conn.scope["type"] == "http" and conn.scope.get("method") in UNSAFE_METHODS:
        check_origin(conn)
    if user["must_change"] and not conn.url.path.startswith("/admin/static/"):
        _deny(conn, 403, "change your password first")      # nothing else opens until they do (the page's own script does)
    conn.state.user = user


def guard(action: str, admin: bool = False):
    """Per-route dependency: on /admin, require a role and write the audit entry; on /test, nothing."""
    def dependency(conn: HTTPConnection) -> None:
        if not conn.url.path.startswith("/admin"):
            return
        user = getattr(conn.state, "user", None) or current_user(conn)
        if not user:
            _deny(conn, 401, "sign in required")
        if admin and user["role"] != "admin":
            admin_audit.log(user["email"], "refused", target=action, detail="admins only", ip=client_address(conn))
            _deny(conn, 403, "administrators only")
        target = "/".join(str(v) for v in conn.path_params.values())
        admin_audit.log(user["email"], action, target=target, ip=client_address(conn))
    return dependency
