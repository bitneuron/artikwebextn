"""One-shot copy of Strategy plans and Fairlead runs from one users DB into another.

Exists because those rows are created on the Mac and the AWS container's DB never had them.
`export_all()` reads every strategy_* and fairlead_runs row; `restore_all()` inserts them into
an EMPTY target (it refuses if any plan or run already exists, so it can never overwrite or
duplicate), remapping every id and re-owning the rows to the caller. Rows are copied verbatim:
item statuses, sale dates, report supersede chains and the audit log all survive.
"""
from __future__ import annotations

import fairlead_store
import strategy_store

# Copied in this order so parents get their new ids before children reference them.
_TABLES = ("strategy_plans", "strategy_items", "strategy_keeps", "strategy_sales",
           "strategy_cash", "strategy_reports", "strategy_audit", "fairlead_runs")
MAX_ROWS = 20000


class TransferError(ValueError):
    pass


def _cols(c, table: str) -> list[str]:
    return [r[1] for r in c.execute(f"PRAGMA table_info({table})")]  # noqa: S608 — fixed names


def export_all() -> dict:
    strategy_store.init()
    fairlead_store.init()
    out = {}
    with strategy_store._conn() as c:
        for t in _TABLES:
            out[t] = [dict(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY id")]  # noqa: S608
    return out


def restore_all(data: dict, user_id: int | None, actor: str) -> dict:
    if not isinstance(data, dict):
        raise TransferError("payload must be an object of table → rows")
    if sum(len(data.get(t) or []) for t in _TABLES) > MAX_ROWS:
        raise TransferError(f"too many rows (max {MAX_ROWS})")
    strategy_store.init()
    fairlead_store.init()
    counts = {}
    with strategy_store._lock, strategy_store._conn() as c:
        n_plans = c.execute("SELECT COUNT(*) FROM strategy_plans").fetchone()[0]
        n_runs = c.execute("SELECT COUNT(*) FROM fairlead_runs").fetchone()[0]
        if n_plans or n_runs:
            raise TransferError(f"target is not empty ({n_plans} plans, {n_runs} Fairlead runs) — refusing to merge")
        plan_map, item_map, report_map, report_rows = {}, {}, {}, []

        def insert(table: str, row: dict) -> int:
            cols = [k for k in _cols(c, table) if k != "id" and k in row]
            cur = c.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",  # noqa: S608
                            [row[k] for k in cols])
            return int(cur.lastrowid)

        for t in _TABLES:
            rows = data.get(t) or []
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise TransferError(f"{t} must be a list of row objects")
            for r in rows:
                r = dict(r)
                old = r.get("id")
                if t in ("strategy_plans", "fairlead_runs"):
                    r["user_id"] = user_id
                elif "plan_id" in r and r["plan_id"] is not None:
                    if r["plan_id"] not in plan_map:
                        raise TransferError(f"{t} row {old} references unknown plan {r['plan_id']}")
                    r["plan_id"] = plan_map[r["plan_id"]]
                if t == "strategy_sales" and r.get("item_id") is not None:
                    r["item_id"] = item_map.get(r["item_id"])
                sup = r.pop("superseded_by", None) if t == "strategy_reports" else None  # fixed up below
                new = insert(t, r)
                if t == "strategy_plans":
                    plan_map[old] = new
                elif t == "strategy_items":
                    item_map[old] = new
                elif t == "strategy_reports":
                    report_map[old] = new
                    report_rows.append((new, sup))
            counts[t] = len(rows)
        for new, old_sup in report_rows:
            if old_sup is not None:
                c.execute("UPDATE strategy_reports SET superseded_by=? WHERE id=?", (report_map.get(old_sup), new))
        strategy_store._audit(c, None, actor, "restored_from_transfer", counts)
    return counts
