"""What the admin dashboard shows about the WEBSITE bot: its voice calls, typed chats and leads.

Conversations are read from the folders the bot already writes (no new storage):
  website voice   voice-pipeline/logs/<UTC date>/<hex id>/   transcript.json, audio.wav
  website chat    rag-backend/logs/<UTC date>/<session id>/  transcript.json
Opening one uses the same detail and audio routes as phone calls (call_history.py).
Leads: rag-backend keeps a local copy of every captured lead (rag-backend/data/leads.db) as well as
the Google Sheet row; this module reads that copy.
"""
import csv
import io
import os
import sqlite3
from pathlib import Path

import call_history as H
import sentiment

KINDS = {"voice": "website voice", "chat": "website chat"}


def _folders(kind: str) -> list[Path]:
    if kind == "chat":
        root = H.CHAT_LOGS_DIR
        return [p for p in root.glob("*/*") if p.is_dir()] if root.exists() else []
    root = H.LOGS_DIR
    return [p for p in root.glob("*/*") if p.is_dir() and not p.name.startswith("phone-")] if root.exists() else []


def list_conversations(kind: str, page: int = 1, per_page: int = 20, language: str = "") -> dict:
    """Website voice calls ("voice") or typed chats ("chat"), newest first."""
    if kind not in KINDS:
        raise ValueError("kind must be voice or chat")
    rows = []
    for folder in _folders(kind):
        if not (folder / "transcript.json").exists():
            continue
        row = H._summary(folder)
        if language and row["language"] != language:
            continue
        rows.append(row)
    rows.sort(key=lambda r: r["ended_at"], reverse=True)
    per_page = max(1, min(int(per_page), 100))
    page = max(1, int(page))
    return {"kind": kind, "total": len(rows), "page": page, "per_page": per_page,
            "conversations": rows[(page - 1) * per_page: page * per_page]}


# ------------------------------------------------------------------ leads
LEAD_COLUMNS = ("id", "ts_ist", "name", "phone", "email", "preferred_course", "language", "source", "in_sheet")


def _leads_db() -> Path:
    return Path(os.environ.get("LEADS_DB", "").strip() or sentiment.RAG_BACKEND_DIR / "data" / "leads.db")


def _leads_con():
    path = _leads_db()
    if not path.exists():
        return None
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    return con


def list_leads(page: int = 1, per_page: int = 50, q: str = "") -> dict:
    per_page = max(1, min(int(per_page), 200))
    page = max(1, int(page))
    con = _leads_con()
    if con is None:
        return {"total": 0, "page": page, "per_page": per_page, "leads": []}
    try:
        where, args = "", []
        if q.strip():
            where = " WHERE name LIKE ? OR phone LIKE ? OR email LIKE ? OR preferred_course LIKE ?"
            args = [f"%{q.strip()}%"] * 4
        total = con.execute(f"SELECT COUNT(*) FROM leads{where}", args).fetchone()[0]
        rows = con.execute(
            f"SELECT {', '.join(LEAD_COLUMNS)} FROM leads{where} ORDER BY ts_ist DESC, id DESC LIMIT ? OFFSET ?",
            [*args, per_page, (page - 1) * per_page]).fetchall()
    finally:
        con.close()
    return {"total": total, "page": page, "per_page": per_page, "leads": [dict(zip(LEAD_COLUMNS, r)) for r in rows]}


def leads_csv() -> str:
    con = _leads_con()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(LEAD_COLUMNS)
    if con is not None:
        try:
            writer.writerows(con.execute(f"SELECT {', '.join(LEAD_COLUMNS)} FROM leads ORDER BY ts_ist DESC, id DESC"))
        finally:
            con.close()
    return out.getvalue()
