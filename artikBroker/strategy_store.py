"""Strategy plans (Strategy page) — SQLite tables in the users DB.

Lives in USERS_DB_PATH so it rides the Litestream→S3 replication like snapshots and
finance data. The plan itself is IMPORTED from a JSON file kept outside the repo;
nothing here hard-codes holdings. Records sales and cash movements the user logs —
it never talks to a broker.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from strategy_rules import BUY_STEPS, STEPS, WATCH_STEP

_HERE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("USERS_DB_PATH", str(_HERE / "config" / "users.db")))
_lock = threading.Lock()

CASH_KINDS = ("withdrawal", "margin_balance", "card_payment", "reserve_deposit", "tax_deposit")
PLAN_STATUSES = ("active", "completed", "archived")
PLAN_KINDS = ("sell", "buy")
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRIGGER_NUM = ("accelerate_below_daily_ma", "sell_all_daily_close_below", "sell_all_weekly_close_below",
                "t2_spx_at_or_above", "t3_spx_at_or_above",
                # buy plans
                "buy2_spx_at_or_below", "buy3_spx_at_or_below", "buy3_rsi_at_or_below",
                "stop_buying_daily_close_below")
MAX_ITEMS = 2000


class StrategyError(ValueError):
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
        c.executescript("""
            CREATE TABLE IF NOT EXISTS strategy_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT NOT NULL,
                baseline_date TEXT, status TEXT NOT NULL DEFAULT 'active',
                targets_json TEXT NOT NULL DEFAULT '{}', triggers_json TEXT NOT NULL DEFAULT '{}',
                notes TEXT, fairlead_stance TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS strategy_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL, step TEXT NOT NULL,
                account TEXT NOT NULL, symbol TEXT NOT NULL, planned_shares REAL NOT NULL,
                full_exit INTEGER NOT NULL DEFAULT 0, planned_value REAL, est_gain REAL,
                cost_per_share REAL, sort_order INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending');
            CREATE TABLE IF NOT EXISTS strategy_keeps (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL,
                account TEXT NOT NULL, symbol TEXT NOT NULL, keep_shares REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS strategy_sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL, item_id INTEGER,
                account TEXT NOT NULL, symbol TEXT NOT NULL, shares REAL NOT NULL, price REAL NOT NULL,
                trade_date TEXT NOT NULL, proceeds REAL NOT NULL, est_realized_gain REAL,
                source TEXT NOT NULL DEFAULT 'manual', created_by TEXT, created_at TEXT NOT NULL,
                deleted_at TEXT);
            CREATE TABLE IF NOT EXISTS strategy_cash (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL, account TEXT,
                kind TEXT NOT NULL, amount REAL NOT NULL, date TEXT NOT NULL, note TEXT,
                created_at TEXT NOT NULL, deleted_at TEXT);
            CREATE TABLE IF NOT EXISTS strategy_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER, actor TEXT, action TEXT NOT NULL,
                detail_json TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS strategy_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL, title TEXT NOT NULL, as_of TEXT NOT NULL,
                content_json TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL,
                superseded_at TEXT, superseded_by INTEGER);
            CREATE INDEX IF NOT EXISTS ix_strategy_reports_plan ON strategy_reports(plan_id);
            CREATE INDEX IF NOT EXISTS ix_strategy_items_plan ON strategy_items(plan_id);
            CREATE INDEX IF NOT EXISTS ix_strategy_sales_plan ON strategy_sales(plan_id);
            CREATE INDEX IF NOT EXISTS ix_strategy_cash_plan ON strategy_cash(plan_id);
        """)
        # Buy plans (added 2026-10): existing rows default to the sell semantics they always had.
        for table, col, ddl in (("strategy_plans", "kind", "TEXT NOT NULL DEFAULT 'sell'"),
                                ("strategy_items", "alloc_pct", "REAL"),
                                ("strategy_items", "thesis", "TEXT"),
                                ("strategy_sales", "side", "TEXT NOT NULL DEFAULT 'sell'")):
            if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")  # noqa: S608 — fixed names


# ── validation ────────────────────────────────────────────────────────────────
def _text(v, field: str, maxlen: int, required: bool = True) -> str | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise StrategyError(f"{field} is required")
        return None
    if not isinstance(v, (str, int, float)):
        raise StrategyError(f"{field} must be text")
    s = re.sub(r"[<>]", "", str(v)).strip()
    if len(s) > maxlen:
        raise StrategyError(f"{field} is too long (max {maxlen})")
    return s


def _num(v, field: str, *, positive: bool = False, allow_zero: bool = True, required: bool = True):
    if v is None or v == "":
        if required:
            raise StrategyError(f"{field} is required")
        return None
    try:
        n = float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        raise StrategyError(f"{field} must be a number") from None
    if n != n or n in (float("inf"), float("-inf")):
        raise StrategyError(f"{field} must be a number")
    if positive and (n < 0 or (n == 0 and not allow_zero)):
        raise StrategyError(f"{field} must be {'greater than' if not allow_zero else 'at least'} 0")
    return n


def _date(v, field: str, required: bool = True) -> str | None:
    if not v:
        if required:
            raise StrategyError(f"{field} is required")
        return None
    s = str(v)[:10]
    if not _DATE.match(s):
        raise StrategyError(f"{field} must be YYYY-MM-DD")
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise StrategyError(f"{field} is not a real date") from None
    return s


def _symbol(v) -> str:
    s = str(v or "").strip().upper()
    if not _SYMBOL.match(s):
        raise StrategyError(f"invalid symbol: {str(v)[:20]!r}")
    return s


def validate_triggers(t: dict) -> dict:
    if not isinstance(t, dict):
        raise StrategyError("triggers must be an object")
    out = {}
    for k in _TRIGGER_NUM:
        if k in t and t[k] is not None:
            out[k] = _num(t[k], k, positive=True)
    for k in ("deadline", "revisit_debt_on"):
        if t.get(k):
            out[k] = _date(t[k], k)
    return out


_ACCOUNT_NUM = ("net_value", "market_value", "margin_owed", "buying_power", "nonmargin_buying_power",
                "intraday_buying_power", "cash", "maint_req", "maint_excess", "margin_rate",
                "equity_pct", "engine_score", "buy_value", "hold_value", "sell_value", "unscored_value")
_ACCOUNT_INT = ("positions", "buy_count", "hold_count", "sell_count", "unscored_count")
MAX_ACCOUNTS = 20


def validate_accounts(a: dict) -> dict:
    """Per-account balances + engine summary, as read from the broker (buy plans show it).
    {account label: {as_of, net_value, market_value, margin_owed, buying_power, ...}}."""
    if not isinstance(a, dict):
        raise StrategyError("accounts must be an object of account → balances")
    if len(a) > MAX_ACCOUNTS:
        raise StrategyError(f"too many accounts (max {MAX_ACCOUNTS})")
    out = {}
    for name, v in a.items():
        label = _text(name, "account", 40)
        if not isinstance(v, dict):
            raise StrategyError(f"{label}: balances must be an object")
        row = {"as_of": _date(v.get("as_of"), f"{label} as_of")}
        for k in _ACCOUNT_NUM:
            if v.get(k) is not None:
                row[k] = _num(v[k], f"{label} {k}")
        for k in _ACCOUNT_INT:
            if v.get(k) is not None:
                row[k] = int(_num(v[k], f"{label} {k}", positive=True))
        out[label] = row
    return out


def validate_targets(t: dict) -> dict:
    if not isinstance(t, dict):
        raise StrategyError("targets must be an object")
    out = {}
    m = t.get("margin") or {}
    if not isinstance(m, dict):
        raise StrategyError("targets.margin must be an object of account → amount")
    out["margin"] = {_text(a, "margin account", 40): _num(v, f"margin for {a}", positive=True) for a, v in m.items()}
    for k in ("credit_cards", "reserve", "tax_set_aside", "paycheck_contribution", "buy_budget"):
        if t.get(k) is not None:
            out[k] = _num(t[k], k, positive=True)
    if t.get("accounts"):
        out["accounts"] = validate_accounts(t["accounts"])
    return out


def validate_plan(p: dict) -> dict:
    """Schema-check an imported plan (the seed JSON format)."""
    if not isinstance(p, dict):
        raise StrategyError("plan must be a JSON object")
    items = p.get("items")
    if not isinstance(items, list) or not items:
        raise StrategyError("plan.items must be a non-empty list")
    if len(items) > MAX_ITEMS:
        raise StrategyError(f"too many items (max {MAX_ITEMS})")
    kind = str(p.get("kind") or "sell").lower()
    if kind not in PLAN_KINDS:
        raise StrategyError(f"kind must be one of {', '.join(PLAN_KINDS)}")
    clean_items = []
    for n, it in enumerate(items):
        if not isinstance(it, dict):
            raise StrategyError(f"item {n + 1} must be an object")
        step = str(it.get("step") or "").upper()
        if kind == "buy":
            clean_items.append(_validate_buy_item(it, n, step))
            continue
        if step not in STEPS:
            raise StrategyError(f"item {n + 1}: step must be one of {', '.join(STEPS)}")
        shares = _num(it.get("planned_shares"), f"item {n + 1} planned_shares", positive=True, allow_zero=False)
        pv = _num(it.get("planned_value_0930", it.get("planned_value")), f"item {n + 1} planned value",
                  positive=True, required=False)
        eg = _num(it.get("est_gain_0930", it.get("est_gain")), f"item {n + 1} est gain", required=False)
        cps = ((pv - eg) / shares) if (pv is not None and eg is not None and shares) else None
        clean_items.append({"step": step, "account": _text(it.get("account"), f"item {n + 1} account", 40),
                            "symbol": _symbol(it.get("symbol")), "planned_shares": shares,
                            "full_exit": bool(it.get("full_exit")), "planned_value": pv, "est_gain": eg,
                            "cost_per_share": cps, "sort_order": n})
    if kind == "buy":
        total = sum(i["alloc_pct"] for i in clean_items)
        if total > 100 + 1e-6:
            raise StrategyError(f"buy allocations add up to {total:.2f}% — they must not exceed 100% of the budget")
    keeps = []
    for n, k in enumerate(p.get("keep") or []):
        if not isinstance(k, dict):
            raise StrategyError(f"keep {n + 1} must be an object")
        keeps.append({"account": _text(k.get("account"), f"keep {n + 1} account", 40),
                      "symbol": _symbol(k.get("symbol")),
                      "keep_shares": _num(k.get("keep_shares"), f"keep {n + 1} keep_shares", positive=True)})
    return {"name": _text(p.get("name"), "name", 100), "kind": kind,
            "baseline_date": _date(p.get("baseline_date"), "baseline_date"),
            "targets": validate_targets(p.get("targets") or {}),
            "triggers": validate_triggers(p.get("triggers") or {}),
            "notes": _text(p.get("notes"), "notes", 4000, required=False),
            "items": clean_items, "keep": keeps}


def _validate_buy_item(it: dict, n: int, step: str) -> dict:
    if step not in BUY_STEPS + (WATCH_STEP,):
        raise StrategyError(f"item {n + 1}: step must be one of {', '.join(BUY_STEPS + (WATCH_STEP,))}")
    if step == WATCH_STEP:
        if it.get("alloc_pct") not in (None, 0, 0.0):
            raise StrategyError(f"item {n + 1}: a {WATCH_STEP} item gets no budget — alloc_pct must be 0")
        pct = 0.0
    else:
        pct = _num(it.get("alloc_pct"), f"item {n + 1} alloc_pct", positive=True, allow_zero=False)
    if pct > 100:
        raise StrategyError(f"item {n + 1}: alloc_pct must be at most 100")
    return {"step": step, "account": _text(it.get("account") or "Any account", f"item {n + 1} account", 40),
            "symbol": _symbol(it.get("symbol")), "planned_shares": 0.0, "full_exit": False,
            "planned_value": None, "est_gain": None, "cost_per_share": None, "sort_order": n,
            "alloc_pct": pct, "thesis": _text(it.get("thesis"), f"item {n + 1} thesis", 500, required=False)}


# ── audit ─────────────────────────────────────────────────────────────────────
def _audit(c: sqlite3.Connection, plan_id: int | None, actor: str | None, action: str, detail: dict) -> None:
    c.execute("INSERT INTO strategy_audit (plan_id, actor, action, detail_json, created_at) VALUES (?,?,?,?,?)",
              (plan_id, actor, action, json.dumps(detail, default=str)[:8000], _now()))


def audit_log(plan_id: int, limit: int = 100) -> list[dict]:
    init()
    with _conn() as c:
        rows = c.execute("SELECT * FROM strategy_audit WHERE plan_id=? ORDER BY id DESC LIMIT ?",
                         (plan_id, limit)).fetchall()
    return [{**dict(r), "detail": json.loads(r["detail_json"] or "{}")} for r in rows]


# ── plans ─────────────────────────────────────────────────────────────────────
def _plan_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["targets"] = json.loads(d.pop("targets_json") or "{}")
    d["triggers"] = json.loads(d.pop("triggers_json") or "{}")
    return d


def import_plan(user_id: int | None, raw: dict, actor: str | None, replace: bool = False) -> int:
    """Create a plan from the seed JSON. A plan with the same name for the same owner is
    refused unless replace=True, which archives the old one (its log is kept)."""
    init()
    p = validate_plan(raw)
    now = _now()
    with _lock, _conn() as c:
        dup = c.execute("SELECT id FROM strategy_plans WHERE user_id IS ? AND name=? AND status!='archived'",
                        (user_id, p["name"])).fetchone()
        if dup and not replace:
            raise StrategyError(f"a plan named {p['name']!r} already exists — import with replace to archive it")
        if dup:
            c.execute("UPDATE strategy_plans SET status='archived', updated_at=? WHERE id=?", (now, dup["id"]))
            _audit(c, dup["id"], actor, "archived_by_reimport", {})
        cur = c.execute(
            """INSERT INTO strategy_plans (user_id, name, baseline_date, status, targets_json, triggers_json,
               notes, created_at, updated_at, kind) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (user_id, p["name"], p["baseline_date"], "active", json.dumps(p["targets"]),
             json.dumps(p["triggers"]), p["notes"], now, now, p["kind"]))
        pid = int(cur.lastrowid)
        c.executemany(
            """INSERT INTO strategy_items (plan_id, step, account, symbol, planned_shares, full_exit,
               planned_value, est_gain, cost_per_share, sort_order, alloc_pct, thesis)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(pid, i["step"], i["account"], i["symbol"], i["planned_shares"], int(i["full_exit"]),
              i["planned_value"], i["est_gain"], i["cost_per_share"], i["sort_order"],
              i.get("alloc_pct"), i.get("thesis")) for i in p["items"]])
        c.executemany("INSERT INTO strategy_keeps (plan_id, account, symbol, keep_shares) VALUES (?,?,?,?)",
                      [(pid, k["account"], k["symbol"], k["keep_shares"]) for k in p["keep"]])
        _audit(c, pid, actor, "imported", {"kind": p["kind"], "items": len(p["items"]), "keeps": len(p["keep"]),
                                           "replace": replace})
    return pid


def list_plans(user_id: int | None, is_admin: bool) -> list[dict]:
    init()
    with _conn() as c:
        if is_admin:
            rows = c.execute("SELECT * FROM strategy_plans WHERE status!='archived' ORDER BY id").fetchall()
        else:
            rows = c.execute("SELECT * FROM strategy_plans WHERE status!='archived' AND user_id=? ORDER BY id",
                             (user_id,)).fetchall()
    return [{k: v for k, v in _plan_row(r).items() if k in ("id", "name", "kind", "baseline_date", "status", "created_at")}
            for r in rows]


def get_plan(plan_id: int, user_id: int | None, is_admin: bool) -> dict | None:
    """Ownership check lives here: a non-admin only sees their own plans."""
    init()
    with _conn() as c:
        r = c.execute("SELECT * FROM strategy_plans WHERE id=?", (plan_id,)).fetchone()
    if not r:
        return None
    plan = _plan_row(r)
    if not is_admin and (plan.get("user_id") is None or plan["user_id"] != user_id):
        return None
    return plan


def bundle(plan_id: int) -> dict:
    init()
    with _conn() as c:
        items = [dict(r) for r in c.execute("SELECT * FROM strategy_items WHERE plan_id=? ORDER BY sort_order, id",
                                            (plan_id,))]
        keeps = [dict(r) for r in c.execute("SELECT * FROM strategy_keeps WHERE plan_id=? ORDER BY account, symbol",
                                            (plan_id,))]
        sales = [dict(r) for r in c.execute("SELECT * FROM strategy_sales WHERE plan_id=? ORDER BY trade_date, id",
                                            (plan_id,))]
        cash = [dict(r) for r in c.execute("SELECT * FROM strategy_cash WHERE plan_id=? ORDER BY date, id",
                                           (plan_id,))]
    for i in items:
        i["full_exit"] = bool(i["full_exit"])
    return {"items": items, "keeps": keeps, "sales": sales, "cash": cash}


def patch_plan(plan_id: int, patch: dict, actor: str | None) -> None:
    sets, vals, changed = [], [], {}
    if "triggers" in patch:
        t = validate_triggers(patch["triggers"] or {})
        sets.append("triggers_json=?"); vals.append(json.dumps(t)); changed["triggers"] = t
    if "notes" in patch:
        n = _text(patch["notes"], "notes", 4000, required=False)
        sets.append("notes=?"); vals.append(n); changed["notes"] = n
    if "fairlead_stance" in patch:
        f = _text(patch["fairlead_stance"], "Fairlead stance", 2000, required=False)
        sets.append("fairlead_stance=?"); vals.append(f); changed["fairlead_stance"] = f
    if "status" in patch:
        st = str(patch["status"])
        if st not in PLAN_STATUSES:
            raise StrategyError(f"status must be one of {', '.join(PLAN_STATUSES)}")
        sets.append("status=?"); vals.append(st); changed["status"] = st
    accounts = None
    if "accounts" in patch:
        accounts = validate_accounts(patch["accounts"] or {})
        changed["accounts"] = sorted(accounts)
    budget = None
    if "buy_budget" in patch:
        budget = _num(patch["buy_budget"], "buy budget", positive=True)
        changed["buy_budget"] = budget
    if not sets and budget is None and accounts is None:
        raise StrategyError("nothing to update")
    init()
    with _lock, _conn() as c:
        if budget is not None or accounts is not None:
            r = c.execute("SELECT kind, targets_json FROM strategy_plans WHERE id=?", (plan_id,)).fetchone()
            if not r or r["kind"] != "buy":
                raise StrategyError("a buy budget and account balances only apply to a buy plan")
            tg = json.loads(r["targets_json"] or "{}")
            if budget is not None:
                tg["buy_budget"] = budget
            if accounts is not None:
                tg["accounts"] = accounts
            sets.append("targets_json=?"); vals.append(json.dumps(tg))
        c.execute(f"UPDATE strategy_plans SET {', '.join(sets)}, updated_at=? WHERE id=?",  # noqa: S608 — fixed column list
                  (*vals, _now(), plan_id))
        _audit(c, plan_id, actor, "plan_updated", changed)


def set_item_status(plan_id: int, item_id: int, status: str, actor: str | None) -> None:
    if status not in ("pending", "skipped"):
        raise StrategyError("status must be pending or skipped (done/partial come from logged sales)")
    init()
    with _lock, _conn() as c:
        n = c.execute("UPDATE strategy_items SET status=? WHERE id=? AND plan_id=?", (status, item_id, plan_id)).rowcount
        if not n:
            raise StrategyError("item not found in this plan")
        _audit(c, plan_id, actor, "item_status", {"item_id": item_id, "status": status})


# ── sales ─────────────────────────────────────────────────────────────────────
def _item(c: sqlite3.Connection, plan_id: int, item_id) -> sqlite3.Row | None:
    if item_id in (None, ""):
        return None
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        raise StrategyError("invalid item") from None
    r = c.execute("SELECT * FROM strategy_items WHERE id=? AND plan_id=?", (iid, plan_id)).fetchone()
    if not r:
        raise StrategyError("item not found in this plan")
    return r


def add_sale(plan_id: int, data: dict, actor: str | None) -> dict:
    """Log a sale. Linked to a plan item when item_id is given (account/symbol come from it)."""
    init()
    shares = _num(data.get("shares"), "shares", positive=True, allow_zero=False)
    price = _num(data.get("price"), "price", positive=True, allow_zero=False)
    trade_date = _date(data.get("trade_date"), "trade date")
    source = data.get("source") or "manual"
    if source not in ("manual", "snapshot"):
        raise StrategyError("source must be manual or snapshot")
    with _lock, _conn() as c:
        pk = c.execute("SELECT kind FROM strategy_plans WHERE id=?", (plan_id,)).fetchone()
        side = "buy" if (pk and pk["kind"] == "buy") else "sell"
        it = _item(c, plan_id, data.get("item_id"))
        if it and it["step"] == WATCH_STEP:
            raise StrategyError(f"{it['symbol']} is on the watch list, not the buy list — it has no budget")
        if it:
            account, symbol, cps = it["account"], it["symbol"], it["cost_per_share"]
            if side == "buy" and data.get("account"):      # buy items are "Any account" until filled
                account = _text(data.get("account"), "account", 40)
        else:
            account = _text(data.get("account"), "account", 40)
            symbol = _symbol(data.get("symbol"))
            cps = None
        gain = round((price - cps) * shares, 2) if (cps is not None and side == "sell") else None
        cur = c.execute(
            """INSERT INTO strategy_sales (plan_id, item_id, account, symbol, shares, price, trade_date, proceeds,
               est_realized_gain, source, created_by, created_at, side) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (plan_id, it["id"] if it else None, account, symbol, shares, price, trade_date,
             round(shares * price, 2), gain, source, actor, _now(), side))
        sid = int(cur.lastrowid)
        _audit(c, plan_id, actor, f"{side}_logged" if side == "buy" else "sale_logged",
               {"sale_id": sid, "account": account, "symbol": symbol,
                                                  "shares": shares, "price": price, "trade_date": trade_date,
                                                  "source": source})
    return {"id": sid, "account": account, "symbol": symbol, "est_realized_gain": gain}


def _sale(c: sqlite3.Connection, plan_id: int, sale_id: int) -> sqlite3.Row:
    r = c.execute("SELECT * FROM strategy_sales WHERE id=? AND plan_id=? AND deleted_at IS NULL",
                  (sale_id, plan_id)).fetchone()
    if not r:
        raise StrategyError("sale not found")
    return r


def sale_plan_id(sale_id: int) -> int | None:
    init()
    with _conn() as c:
        r = c.execute("SELECT plan_id FROM strategy_sales WHERE id=?", (sale_id,)).fetchone()
    return int(r["plan_id"]) if r else None


def update_sale(plan_id: int, sale_id: int, data: dict, actor: str | None) -> None:
    init()
    with _lock, _conn() as c:
        s = _sale(c, plan_id, sale_id)
        shares = _num(data.get("shares", s["shares"]), "shares", positive=True, allow_zero=False)
        price = _num(data.get("price", s["price"]), "price", positive=True, allow_zero=False)
        trade_date = _date(data.get("trade_date", s["trade_date"]), "trade date")
        cps = None
        if s["item_id"]:
            r = c.execute("SELECT cost_per_share FROM strategy_items WHERE id=?", (s["item_id"],)).fetchone()
            cps = r["cost_per_share"] if r else None
        gain = round((price - cps) * shares, 2) if cps is not None else None
        c.execute("""UPDATE strategy_sales SET shares=?, price=?, trade_date=?, proceeds=?, est_realized_gain=?
                     WHERE id=?""", (shares, price, trade_date, round(shares * price, 2), gain, sale_id))
        _audit(c, plan_id, actor, "sale_edited", {"sale_id": sale_id,
                                                  "before": {k: s[k] for k in ("shares", "price", "trade_date")},
                                                  "after": {"shares": shares, "price": price, "trade_date": trade_date}})


def delete_sale(plan_id: int, sale_id: int, actor: str | None) -> None:
    init()
    with _lock, _conn() as c:
        s = _sale(c, plan_id, sale_id)
        c.execute("UPDATE strategy_sales SET deleted_at=? WHERE id=?", (_now(), sale_id))
        _audit(c, plan_id, actor, "sale_deleted", {"sale_id": sale_id, "symbol": s["symbol"], "shares": s["shares"]})


# ── cash ──────────────────────────────────────────────────────────────────────
def add_cash(plan_id: int, data: dict, actor: str | None) -> int:
    init()
    kind = str(data.get("kind") or "")
    if kind not in CASH_KINDS:
        raise StrategyError(f"kind must be one of {', '.join(CASH_KINDS)}")
    amount = _num(data.get("amount"), "amount", positive=True)
    day = _date(data.get("date"), "date")
    account = _text(data.get("account"), "account", 40, required=(kind == "margin_balance"))
    note = _text(data.get("note"), "note", 300, required=False)
    with _lock, _conn() as c:
        cur = c.execute("""INSERT INTO strategy_cash (plan_id, account, kind, amount, date, note, created_at)
                           VALUES (?,?,?,?,?,?,?)""", (plan_id, account, kind, amount, day, note, _now()))
        cid = int(cur.lastrowid)
        _audit(c, plan_id, actor, "cash_logged", {"cash_id": cid, "kind": kind, "account": account,
                                                  "amount": amount, "date": day})
    return cid


def delete_cash(plan_id: int, cash_id: int, actor: str | None) -> None:
    init()
    with _lock, _conn() as c:
        n = c.execute("UPDATE strategy_cash SET deleted_at=? WHERE id=? AND plan_id=? AND deleted_at IS NULL",
                      (_now(), cash_id, plan_id)).rowcount
        if not n:
            raise StrategyError("entry not found")
        _audit(c, plan_id, actor, "cash_deleted", {"cash_id": cash_id})


def loss_sales(user_id: int | None, is_admin: bool) -> list[dict]:
    """Every logged LOSS sale across the owner's plans (an admin sees all) — the wash-sale
    source for buy plans. Archived plans count: a wash sale doesn't care about plan status."""
    init()
    q = ("SELECT s.symbol, s.account, s.trade_date, s.shares, s.est_realized_gain, p.name AS plan_name "
         "FROM strategy_sales s JOIN strategy_plans p ON p.id = s.plan_id "
         "WHERE s.deleted_at IS NULL AND s.side = 'sell' AND s.est_realized_gain < 0")
    with _conn() as c:
        rows = c.execute(q).fetchall() if is_admin else c.execute(q + " AND p.user_id = ?", (user_id,)).fetchall()
    return [dict(r) for r in rows]


# ── analysis reports ──────────────────────────────────────────────────────────
# A dated, structured write-up saved onto a plan (sections of paragraphs, bullets and
# tables). Saving a new one marks the previous current report superseded — never deleted.
MAX_REPORT_SECTIONS = 40
MAX_REPORT_TABLES = 12
MAX_REPORT_ROWS = 400
MAX_REPORT_BYTES = 1_500_000
REPORT_BASES = ("verified", "engine", "conditional", "assumption", "context", "mixed")


def _cell(v, where: str):
    if v is None or isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    if isinstance(v, str):
        if len(v) > 600:
            raise StrategyError(f"{where}: cell too long")
        return v
    raise StrategyError(f"{where}: cells must be text or numbers")


def validate_report(r: dict) -> dict:
    if not isinstance(r, dict):
        raise StrategyError("report must be an object")
    secs = r.get("sections")
    if not isinstance(secs, list) or not secs:
        raise StrategyError("report.sections must be a non-empty list")
    if len(secs) > MAX_REPORT_SECTIONS:
        raise StrategyError(f"too many sections (max {MAX_REPORT_SECTIONS})")
    out = []
    for n, sec in enumerate(secs, 1):
        if not isinstance(sec, dict):
            raise StrategyError(f"section {n} must be an object")
        basis = sec.get("basis")
        if basis is not None and basis not in REPORT_BASES:
            raise StrategyError(f"section {n}: basis must be one of {', '.join(REPORT_BASES)}")
        clean = {"key": _text(sec.get("key") or f"s{n}", f"section {n} key", 40),
                 "title": _text(sec.get("title"), f"section {n} title", 160), "basis": basis,
                 "paragraphs": [_text(x, f"section {n} paragraph", 4000) for x in (sec.get("paragraphs") or [])],
                 "bullets": [_text(x, f"section {n} bullet", 1500) for x in (sec.get("bullets") or [])], "tables": []}
        tabs = sec.get("tables") or []
        if len(tabs) > MAX_REPORT_TABLES:
            raise StrategyError(f"section {n}: too many tables")
        for t_i, t in enumerate(tabs, 1):
            where = f"section {n} table {t_i}"
            cols = t.get("columns") if isinstance(t, dict) else None
            rows = t.get("rows") if isinstance(t, dict) else None
            if not isinstance(cols, list) or not cols or not isinstance(rows, list):
                raise StrategyError(f"{where}: needs columns and rows")
            if len(rows) > MAX_REPORT_ROWS:
                raise StrategyError(f"{where}: too many rows")
            ccols = []
            for c in cols:
                c = c if isinstance(c, dict) else {"label": c}
                ccols.append({"label": _text(c.get("label"), f"{where} column", 80), "num": bool(c.get("num"))})
            crow = []
            for r_i, row in enumerate(rows, 1):
                if not isinstance(row, list) or len(row) != len(ccols):
                    raise StrategyError(f"{where} row {r_i}: expected {len(ccols)} cells")
                crow.append([_cell(v, f"{where} row {r_i}") for v in row])
            clean["tables"].append({"title": _text(t.get("title"), f"{where} title", 160, required=False),
                                    "note": _text(t.get("note"), f"{where} note", 1500, required=False),
                                    "columns": ccols, "rows": crow})
        out.append(clean)
    kpis = []
    for n, k in enumerate((r.get("kpis") or [])[:8], 1):
        if not isinstance(k, dict):
            raise StrategyError(f"kpi {n} must be an object")
        tone = k.get("tone")
        if tone not in (None, "good", "warn", "bad"):
            raise StrategyError(f"kpi {n}: tone must be good, warn or bad")
        kpis.append({"label": _text(k.get("label"), f"kpi {n} label", 60), "value": _text(k.get("value"), f"kpi {n} value", 40),
                     "sub": _text(k.get("sub"), f"kpi {n} sub", 120, required=False), "tone": tone})
    rep = {"title": _text(r.get("title"), "title", 160), "as_of": _text(r.get("as_of"), "as_of", 600),
           "summary": _text(r.get("summary"), "summary", 3000, required=False), "kpis": kpis, "sections": out}
    if len(json.dumps(rep)) > MAX_REPORT_BYTES:
        raise StrategyError("report is too large")
    return rep


def add_report(plan_id: int, raw: dict, actor: str | None) -> int:
    """Save a report as the plan's current one; the previous current report is superseded."""
    init()
    rep = validate_report(raw)
    now = _now()
    with _lock, _conn() as c:
        if not c.execute("SELECT 1 FROM strategy_plans WHERE id=?", (plan_id,)).fetchone():
            raise StrategyError("plan not found")
        prev = [r["id"] for r in c.execute(
            "SELECT id FROM strategy_reports WHERE plan_id=? AND superseded_at IS NULL", (plan_id,))]
        cur = c.execute("""INSERT INTO strategy_reports (plan_id, title, as_of, content_json, created_by, created_at)
                           VALUES (?,?,?,?,?,?)""", (plan_id, rep["title"], rep["as_of"], json.dumps(rep), actor, now))
        rid = int(cur.lastrowid)
        if prev:
            c.executemany("UPDATE strategy_reports SET superseded_at=?, superseded_by=? WHERE id=?",
                          [(now, rid, p) for p in prev])
        _audit(c, plan_id, actor, "report_saved", {"report_id": rid, "title": rep["title"], "supersedes": prev,
                                                   "sections": len(rep["sections"])})
    return rid


def list_reports(plan_id: int) -> list[dict]:
    """Every report on the plan, newest first, without content."""
    init()
    with _conn() as c:
        rows = c.execute("""SELECT id, title, as_of, created_by, created_at, superseded_at, superseded_by
                            FROM strategy_reports WHERE plan_id=? ORDER BY id DESC""", (plan_id,)).fetchall()
    return [dict(r) for r in rows]


def get_report(plan_id: int, report_id: int | None = None) -> dict | None:
    """One report with content; the current one when report_id is None."""
    init()
    with _conn() as c:
        if report_id is None:
            r = c.execute("""SELECT * FROM strategy_reports WHERE plan_id=? AND superseded_at IS NULL
                             ORDER BY id DESC LIMIT 1""", (plan_id,)).fetchone()
        else:
            r = c.execute("SELECT * FROM strategy_reports WHERE plan_id=? AND id=?", (plan_id, report_id)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["content"] = json.loads(d.pop("content_json"))
    return d
