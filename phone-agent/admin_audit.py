"""Audit log for the admin dashboard: who signed in, who looked at what, who changed what.

One SQLite file (data/admin.db, git-ignored). Kept 90 days like the call logs. The dashboard's
"Audit log" tab (admins only) reads it. Writing must never break the request it records, so a
failure to write is logged and swallowed.
"""
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

RETENTION_DAYS = 90
_SCHEMA = """CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    email TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT ''
)"""


def _path() -> Path:
    return Path(os.environ.get("ADMIN_DB", "").strip() or Path(__file__).parent / "data" / "admin.db")


def _db() -> sqlite3.Connection:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.execute(_SCHEMA)
    return con


def log(email: str, action: str, target: str = "", detail: str = "", ip: str = "") -> None:
    try:
        con = _db()
        with con:
            con.execute("INSERT INTO audit (ts, email, action, target, detail, ip) VALUES (?,?,?,?,?,?)",
                        (datetime.now(timezone.utc).isoformat(), email[:120], action[:60], str(target)[:200],
                         str(detail)[:300], ip[:64]))
        con.close()
    except Exception:
        logger.exception(f"audit log write failed ({action})")


def list_entries(page: int = 1, per_page: int = 50, email: str = "", action: str = "") -> dict:
    per_page = max(1, min(int(per_page), 200))
    page = max(1, int(page))
    where, args = [], []
    if email:
        where.append("email = ?")
        args.append(email.lower())
    if action:
        where.append("action = ?")
        args.append(action)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    con = _db()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM audit{clause}", args).fetchone()[0]
        rows = con.execute(
            f"SELECT ts, email, action, target, detail, ip FROM audit{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*args, per_page, (page - 1) * per_page]).fetchall()
    finally:
        con.close()
    keys = ("ts", "email", "action", "target", "detail", "ip")
    return {"total": total, "page": page, "per_page": per_page, "entries": [dict(zip(keys, r)) for r in rows]}


def prune(days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    con = _db()
    try:
        with con:
            return con.execute("DELETE FROM audit WHERE ts < ?", (cutoff,)).rowcount
    finally:
        con.close()
