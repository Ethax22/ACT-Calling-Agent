"""Email-and-password accounts for the admin dashboard (the alternative to Google sign-in).

Stored in the same SQLite file as the audit log (data/admin.db). A password is never stored: only a
salted scrypt hash (Python's standard library, no extra package). Sign-in is slowed down for a
guesser two ways: after 5 wrong passwords an account is locked for 15 minutes, and admin_auth.py
limits attempts per address as well. An unknown email takes as long to refuse as a known one, and
gets the same words, so the sign-in page does not reveal who has an account.

An administrator creates an account with a first password and the person must change it at their
first sign-in (must_change). The first administrator is created from the command line
(manage_admin.py), because nobody can sign in yet to create one.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone

import admin_audit

ROLES = ("admin", "staff")
MIN_PASSWORD = 10
MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
_N, _R, _P = 2 ** 14, 8, 1          # scrypt cost: about 50 ms and 16 MB per check
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,120}\.[^@\s]{2,}")

_SCHEMA = """CREATE TABLE IF NOT EXISTS accounts (
    email TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    pw_hash TEXT NOT NULL,
    must_change INTEGER NOT NULL DEFAULT 1,
    disabled INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_ts TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    last_login TEXT NOT NULL DEFAULT ''
)"""


def _db() -> sqlite3.Connection:
    path = admin_audit._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute(_SCHEMA)
    return con


# ------------------------------------------------------------------ passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except Exception:
        return False


_DUMMY = hash_password("not-a-real-password")      # checked when the email is unknown, to take the same time


def check_strength(password: str, email: str = "") -> None:
    """Raises ValueError saying what is wrong with a new password."""
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"The password must be at least {MIN_PASSWORD} characters.")
    if len(set(password)) < 4:
        raise ValueError("The password is too simple.")
    if email and password.lower() == email.lower():
        raise ValueError("The password cannot be the email address.")


def valid_email(email: str) -> bool:
    return bool(_EMAIL.fullmatch(email or ""))


# ------------------------------------------------------------------ accounts
def _clean(email: str) -> str:
    return (email or "").strip().lower()


def get(email: str) -> dict | None:
    con = _db()
    try:
        row = con.execute("SELECT * FROM accounts WHERE email = ?", (_clean(email),)).fetchone()
    finally:
        con.close()
    return dict(row) if row else None


def role_of(email: str) -> str | None:
    """The role of an active account, else None (no account, or disabled)."""
    account = get(email)
    return account["role"] if account and not account["disabled"] else None


def count_active() -> int:
    con = _db()
    try:
        return con.execute("SELECT COUNT(*) FROM accounts WHERE disabled = 0").fetchone()[0]
    finally:
        con.close()


def list_all() -> list[dict]:
    con = _db()
    try:
        rows = con.execute("SELECT email, role, must_change, disabled, locked_until, created_ts, created_by, last_login "
                           "FROM accounts ORDER BY email").fetchall()
    finally:
        con.close()
    now = time.time()
    return [{**dict(r), "locked": r["locked_until"] > now} for r in rows]


def create(email: str, role: str, password: str, by: str = "", must_change: bool = True) -> None:
    email = _clean(email)
    if not valid_email(email):
        raise ValueError("That does not look like an email address.")
    if role not in ROLES:
        raise ValueError("The role must be admin or staff.")
    check_strength(password, email)
    con = _db()
    try:
        with con:
            try:
                con.execute("INSERT INTO accounts (email, role, pw_hash, must_change, created_ts, created_by) VALUES (?,?,?,?,?,?)",
                            (email, role, hash_password(password), int(must_change),
                             datetime.now(timezone.utc).isoformat(), by))
            except sqlite3.IntegrityError:
                raise ValueError("There is already an account for that email.") from None
    finally:
        con.close()


def set_password(email: str, password: str, must_change: bool) -> None:
    email = _clean(email)
    check_strength(password, email)
    con = _db()
    try:
        with con:
            n = con.execute("UPDATE accounts SET pw_hash = ?, must_change = ?, failed = 0, locked_until = 0 WHERE email = ?",
                            (hash_password(password), int(must_change), email)).rowcount
    finally:
        con.close()
    if not n:
        raise ValueError("No account for that email.")


def set_disabled(email: str, disabled: bool) -> None:
    con = _db()
    try:
        with con:
            n = con.execute("UPDATE accounts SET disabled = ?, failed = 0, locked_until = 0 WHERE email = ?",
                            (int(disabled), _clean(email))).rowcount
    finally:
        con.close()
    if not n:
        raise ValueError("No account for that email.")


def delete(email: str) -> None:
    con = _db()
    try:
        with con:
            n = con.execute("DELETE FROM accounts WHERE email = ?", (_clean(email),)).rowcount
    finally:
        con.close()
    if not n:
        raise ValueError("No account for that email.")


def check_login(email: str, password: str) -> dict | None:
    """The account if the email and password are right and it is active and not locked, else None.
    Counts failures and locks the account after MAX_FAILURES."""
    email = _clean(email)
    con = _db()
    try:
        row = con.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
        if row is None:
            verify_password(password, _DUMMY)
            return None
        now = time.time()
        good = verify_password(password, row["pw_hash"])      # always checked, even when locked
        if row["disabled"] or row["locked_until"] > now:
            return None
        with con:
            if good:
                con.execute("UPDATE accounts SET failed = 0, locked_until = 0, last_login = ? WHERE email = ?",
                            (datetime.now(timezone.utc).isoformat(), email))
                return dict(row)
            failed = row["failed"] + 1
            locked = now + LOCK_SECONDS if failed >= MAX_FAILURES else 0
            con.execute("UPDATE accounts SET failed = ?, locked_until = ? WHERE email = ?",
                        (0 if locked else failed, locked, email))
        return None
    finally:
        con.close()
