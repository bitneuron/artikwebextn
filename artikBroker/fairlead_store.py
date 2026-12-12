"""Fairlead Technical Intelligence readings (Fairlead Analysis page) — SQLite in the users DB.

Each run is one batch of per-ticker readings copied from Fairlead's Technical Intelligence
pages (read in the user's own logged-in browser session), plus our own stance derived from
Fairlead's reading rules. Lives in USERS_DB_PATH so it rides Litestream like strategy plans.
Fairlead marks its pages "not for redistribution": the routes are admin-only and nothing here
is shared or published.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("USERS_DB_PATH", str(_HERE / "config" / "users.db")))
_lock = threading.Lock()
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
MAX_RECORDS = 300
MAX_PAYLOAD = 2_000_000


class FairleadError(ValueError):
    """Invalid input — the message is safe to show the user."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_PATH), timeout=10, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def init() -> None:
    with _lock, _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS fairlead_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, as_of TEXT NOT NULL,
            title TEXT, created_at TEXT NOT NULL, actor TEXT,
            records_json TEXT NOT NULL, guide_text TEXT, notes_json TEXT NOT NULL DEFAULT '{}')""")


def _validate(records) -> list[dict]:
    if not isinstance(records, list) or not records:
        raise FairleadError("records must be a non-empty list")
    if len(records) > MAX_RECORDS:
        raise FairleadError(f"at most {MAX_RECORDS} records per run")
    seen, out = set(), []
    for i, r in enumerate(records):
        if not isinstance(r, dict):
            raise FairleadError(f"record {i + 1} is not an object")
        t = str(r.get("ticker", "")).strip().upper()
        if not _SYMBOL.match(t):
            raise FairleadError(f"record {i + 1}: invalid ticker")
        if t in seen:
            raise FairleadError(f"duplicate ticker {t}")
        seen.add(t)
        out.append({**r, "ticker": t})
    return out


def save_run(user_id: int | None, as_of: str, records, actor: str | None = None, title: str | None = None,
             guide_text: str | None = None, notes: dict | None = None) -> int:
    if not isinstance(as_of, str) or not as_of.strip() or len(as_of) > 40:
        raise FairleadError("as_of is required")
    recs = _validate(records)
    payload = json.dumps(recs)
    if len(payload) > MAX_PAYLOAD:
        raise FairleadError("run is too large")
    init()
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO fairlead_runs (user_id, as_of, title, created_at, actor, records_json, guide_text, notes_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (user_id, as_of.strip(), (title or "")[:200] or None, _now(), actor, payload,
             (guide_text or "")[:100_000] or None, json.dumps(notes or {})))
        return int(cur.lastrowid)


def _row(r: sqlite3.Row, full: bool) -> dict:
    d = {"id": r["id"], "as_of": r["as_of"], "title": r["title"], "created_at": r["created_at"],
         "actor": r["actor"], "count": len(json.loads(r["records_json"]))}
    if full:
        d["records"] = json.loads(r["records_json"])
        d["guide_text"] = r["guide_text"]
        d["notes"] = json.loads(r["notes_json"] or "{}")
    return d


def _scope(user_id: int | None, is_admin: bool) -> tuple[str, tuple]:
    return ("", ()) if is_admin else (" WHERE user_id IS ?", (user_id,))


def list_runs(user_id: int | None, is_admin: bool) -> list[dict]:
    init()
    w, a = _scope(user_id, is_admin)
    with _conn() as c:
        return [_row(r, False) for r in c.execute(f"SELECT * FROM fairlead_runs{w} ORDER BY id DESC", a)]


def get_run(user_id: int | None, is_admin: bool, run_id: int | None = None) -> dict | None:
    init()
    w, a = _scope(user_id, is_admin)
    with _conn() as c:
        if run_id is None:
            r = c.execute(f"SELECT * FROM fairlead_runs{w} ORDER BY id DESC LIMIT 1", a).fetchone()
        else:
            q = f"SELECT * FROM fairlead_runs{w}{' AND' if w else ' WHERE'} id = ?"
            r = c.execute(q, a + (int(run_id),)).fetchone()
    return _row(r, True) if r else None
