"""Strategy page — indicator maths, progress and the sell/hold recommendation rules.

Pure functions only: no DB, no network. The recommendation is deterministic — the
same plan state and market inputs always give the same answer — and no model ever
feeds into it (the optional AI "Explain" text is produced elsewhere and only
describes the result).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

STEPS = ("WEEK1", "T1", "T2", "T3")
STEP_LABELS = {"WEEK1": "Week 1 — pay off margin", "T1": "Step 1", "T2": "Step 2", "T3": "Step 3"}
_EPS = 1e-6
SHARE_TOL = 0.01        # broker snapshots round fractional shares differently from statements
WASH_DAYS = 30          # no buy-back on days 1..30 after a loss sale (31-day window incl. sale day)


# ── indicators ────────────────────────────────────────────────────────────────
def _ema(values: list[float], span: int) -> list[float]:
    k = 2 / (span + 1)
    out, prev = [], None
    for v in values:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def _sma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def rsi(values: list[float], n: int = 14) -> float | None:
    """Wilder RSI on closing prices."""
    if len(values) <= n:
        return None
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def macd(values: list[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict | None:
    """MACD line/signal/histogram for the last two bars (for cross detection)."""
    if len(values) < slow + signal:
        return None
    line = [a - b for a, b in zip(_ema(values, fast), _ema(values, slow))]
    sig = _ema(line, signal)
    hist = [a - b for a, b in zip(line, sig)]
    return {"line": line[-1], "signal": sig[-1], "hist": hist[-1], "prev_hist": hist[-2]}


def weekly_closes(daily: list[tuple[date, float]], today: date | None = None) -> list[float]:
    """Last close of each COMPLETED week (Mon–Fri). The current week is dropped until
    its Friday close is in, so an intraday Tuesday print never counts as a weekly close."""
    if not daily:
        return []
    weeks: dict[tuple[int, int], float] = {}
    order: list[tuple[int, int]] = []
    for d, c in daily:
        k = d.isocalendar()[:2]
        if k not in weeks:
            order.append(k)
        weeks[k] = c
    last_day = daily[-1][0]
    today = today or last_day
    cur = today.isocalendar()[:2]
    if order and order[-1] == cur and last_day.weekday() < 4:
        order = order[:-1]
    return [weeks[k] for k in order]


def market_snapshot(daily: list[tuple[date, float]], today: date | None = None) -> dict:
    """Everything the rules and the market panel need, from daily closes (oldest first)."""
    if len(daily) < 30:
        return {"available": False, "reason": "not enough price history"}
    closes = [c for _, c in daily]
    wk = weekly_closes(daily, today)
    dm, wm = macd(closes), macd(wk)
    return {
        "available": True,
        "as_of": daily[-1][0].isoformat(),
        "close": closes[-1], "prev_close": closes[-2],
        "ma50": _sma(closes, 50), "ma200": _sma(closes, 200),
        "rsi": rsi(closes),
        "macd": dm,
        "weekly_close": wk[-1] if wk else None,
        "weekly_rsi": rsi(wk),
        "weekly_macd": wm,
    }


# ── plan progress ─────────────────────────────────────────────────────────────
def item_progress(items: list[dict], sales: list[dict]) -> list[dict]:
    """Attach sold/remaining/status to each item from the (non-deleted) sales linked to it."""
    sold: dict[int, float] = {}
    for s in sales:
        if s.get("deleted_at") or not s.get("item_id"):
            continue
        sold[s["item_id"]] = sold.get(s["item_id"], 0.0) + float(s["shares"])
    out = []
    for it in items:
        planned = float(it["planned_shares"])
        done = sold.get(it["id"], 0.0)
        remaining = max(planned - done, 0.0)
        if it.get("status") == "skipped":
            status = "skipped"
        elif remaining <= _EPS:
            status = "done"
        elif done > _EPS:
            status = "partial"
        else:
            status = "pending"
        out.append({**it, "sold_shares": round(done, 6), "remaining_shares": round(remaining, 6),
                    "oversold": done - planned > _EPS, "status": status})
    return out


def latest_margin(cash: list[dict]) -> dict[str, float]:
    """Most recent logged margin balance per account."""
    best: dict[str, tuple[str, int, float]] = {}
    for c in cash:
        if c.get("kind") != "margin_balance" or c.get("deleted_at"):
            continue
        key = (c.get("date") or "", int(c.get("id") or 0))
        if c["account"] not in best or key > best[c["account"]][:2]:
            best[c["account"]] = (key[0], key[1], float(c["amount"]))
    return {a: v[2] for a, v in best.items()}


def progress(plan: dict, items: list[dict], sales: list[dict], cash: list[dict]) -> dict:
    """Summary numbers for the header: margin per account, cash waterfall, percent done."""
    targets = plan.get("targets") or {}
    margin_t = targets.get("margin") or {}
    live = [s for s in sales if not s.get("deleted_at")]
    proceeds_by_acct: dict[str, float] = {}
    for s in live:
        proceeds_by_acct[s["account"]] = proceeds_by_acct.get(s["account"], 0.0) + float(s.get("proceeds") or 0)
    mlatest = latest_margin(cash)
    margin = {}
    for acct, start in margin_t.items():
        start = float(start)
        logged = mlatest.get(acct)
        est_left = max(start - proceeds_by_acct.get(acct, 0.0), 0.0)
        left = logged if logged is not None else est_left
        margin[acct] = {"start": start, "remaining": left, "paid": max(start - left, 0.0),
                        "confirmed_zero": logged is not None and logged <= 0.005,
                        "source": "logged" if logged is not None else "estimated from sales"}

    def total(kind: str) -> float:
        return sum(float(c["amount"]) for c in cash if c.get("kind") == kind and not c.get("deleted_at"))

    planned_value = sum(float(i.get("planned_value") or 0) for i in items)
    prog_items = item_progress(items, sales)
    done_value = sum(float(i.get("planned_value") or 0) * (float(i["sold_shares"]) / float(i["planned_shares"]))
                     for i in prog_items if float(i["planned_shares"]) > 0)
    steps = {}
    for st in STEPS:
        si = [i for i in prog_items if i["step"] == st]
        if not si:
            continue
        pv = sum(float(i.get("planned_value") or 0) for i in si)
        dv = sum(float(i.get("planned_value") or 0) * (float(i["sold_shares"]) / float(i["planned_shares"]))
                 for i in si if float(i["planned_shares"]) > 0)
        steps[st] = {"label": STEP_LABELS[st], "items": len(si),
                     "done": sum(1 for i in si if i["status"] in ("done", "skipped")),
                     "planned_value": pv, "done_value": dv,
                     "pct": (dv / pv * 100) if pv else 0.0}
    proceeds = sum(proceeds_by_acct.values())
    margin_start = sum(m["start"] for m in margin.values())
    margin_left = sum(m["remaining"] for m in margin.values())
    return {
        "margin": margin,
        "margin_total": {"start": margin_start, "remaining": margin_left, "paid": margin_start - margin_left},
        "proceeds": proceeds,
        "withdrawn": total("withdrawal"),
        "cards": {"target": float(targets.get("credit_cards") or 0), "paid": total("card_payment")},
        "reserve": {"target": float(targets.get("reserve") or 0), "funded": total("reserve_deposit")},
        "tax": {"target": float(targets.get("tax_set_aside") or 0), "funded": total("tax_deposit")},
        "paycheck_contribution": float(targets.get("paycheck_contribution") or 0),
        "planned_value": planned_value, "done_value": done_value,
        "pct_done": (done_value / planned_value * 100) if planned_value else 0.0,
        "steps": steps,
    }


# ── recommendation ────────────────────────────────────────────────────────────
def _pending(items: list[dict], steps: tuple[str, ...] | None = None, account: str | None = None) -> list[dict]:
    return [i for i in items
            if i["status"] in ("pending", "partial")
            and (steps is None or i["step"] in steps)
            and (account is None or i["account"] == account)]


def _brief(items: list[dict]) -> list[dict]:
    return [{"id": i["id"], "step": i["step"], "account": i["account"], "symbol": i["symbol"],
             "remaining_shares": i["remaining_shares"]} for i in items]


def _parse_day(s) -> date | None:
    if isinstance(s, date):
        return s
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def recommend(plan: dict, items: list[dict], cash: list[dict], market: dict,
              today: date | None = None, sales: list[dict] | None = None) -> dict:
    """First matching rule wins. `items` must already carry progress (item_progress)."""
    today = today or date.today()
    trig = plan.get("triggers") or {}
    margin_t = (plan.get("targets") or {}).get("margin") or {}
    mlatest = latest_margin(cash)
    proceeds_by_acct: dict[str, float] = {}
    for s in sales or []:
        if not s.get("deleted_at"):
            proceeds_by_acct[s["account"]] = proceeds_by_acct.get(s["account"], 0.0) + float(s.get("proceeds") or 0)
    mk = market if market and market.get("available") else None
    inputs = {"market_available": bool(mk), "today": today.isoformat()}
    if mk:
        inputs.update({k: mk.get(k) for k in ("as_of", "close", "ma50", "ma200", "rsi", "weekly_close")})
        inputs["macd_hist"] = (mk.get("macd") or {}).get("hist")
        inputs["weekly_macd_hist"] = (mk.get("weekly_macd") or {}).get("hist")

    def out(action, rule, reason, its=None, nxt=None):
        return {"action": action, "rule": rule, "reason": reason, "items": _brief(its or []),
                "next_trigger": nxt, "inputs": inputs,
                "data_note": None if mk else "S&P 500 data unavailable — only the margin and deadline rules were checked."}

    remaining_all = _pending(items)
    if not remaining_all:
        return out("complete", "done", "Every planned sale is logged. Nothing left to sell.")

    # 1. finish margin payoff first, per account
    week1_due = []
    for acct in sorted({i["account"] for i in _pending(items, ("WEEK1",))}):
        logged = mlatest.get(acct)
        if logged is not None and logged <= 0.005:
            continue        # margin confirmed $0 — leftover WEEK1 items wait for the normal steps
        week1_due += _pending(items, ("WEEK1",), acct)
    if week1_due:
        return out("sell_now", "margin_first",
                   "Finish paying off margin: sell the remaining Week 1 items in each account that still has a margin balance.",
                   week1_due)
    unconfirmed = [a for a in margin_t if not (mlatest.get(a) is not None and mlatest[a] <= 0.005)
                   and proceeds_by_acct.get(a, 0.0) + 0.005 < float(margin_t[a])]
    if unconfirmed:
        return out("confirm_margin", "margin_check",
                   "Week 1 sales are logged, but margin isn't confirmed $0 in: " + ", ".join(unconfirmed)
                   + ". Check the account and log its margin balance before withdrawing anything.")

    # 2. deadline
    deadline = _parse_day(trig.get("deadline"))
    if deadline and today >= deadline:
        return out("sell_all", "deadline", f"Deadline {deadline.isoformat()} reached — sell everything left in the plan.",
                   remaining_all)

    if mk:
        close, wclose, ma50 = mk.get("close"), mk.get("weekly_close"), mk.get("ma50")
        lvl_d = trig.get("sell_all_daily_close_below")
        lvl_w = trig.get("sell_all_weekly_close_below")
        # 3. hard stop
        if lvl_d is not None and close is not None and close < float(lvl_d):
            return out("sell_all", "stop_daily",
                       f"S&P 500 closed at {close:,.0f}, below the sell-all level {float(lvl_d):,.0f} — sell everything left at the next session.",
                       remaining_all)
        if lvl_w is not None and wclose is not None and wclose < float(lvl_w):
            return out("sell_all", "stop_weekly",
                       f"S&P 500 weekly close {wclose:,.0f} is below {float(lvl_w):,.0f} — sell everything left at the next session.",
                       remaining_all)
        # 4. below the 50-day average → accelerate the next two pending steps
        if trig.get("accelerate_below_daily_ma") and ma50 is not None and close is not None and close < ma50:
            pend_steps = [s for s in STEPS if s != "WEEK1" and _pending(items, (s,))]
            nxt2 = tuple(pend_steps[:2])
            return out("accelerate", "below_ma50",
                       f"S&P 500 closed at {close:,.0f}, below its 50-day average ({ma50:,.0f}) — sell the next two pending steps this week.",
                       _pending(items, nxt2 + ("WEEK1",)))

    # 5. steps due: T1 once margin is done, T2/T3 at their index levels
    t2, t3 = trig.get("t2_spx_at_or_above"), trig.get("t3_spx_at_or_above")
    close = mk.get("close") if mk else None
    due = ["WEEK1", "T1"]
    if close is not None and t2 is not None and close >= float(t2):
        due.append("T2")
    if close is not None and t3 is not None and close >= float(t3):
        due.append("T3")
    due_items = _pending(items, tuple(due))
    if due_items:
        top = max((i["step"] for i in due_items), key=STEPS.index)
        steps_due = sorted({i["step"] for i in due_items}, key=STEPS.index)
        reason = ("Margin is paid off, so Step 1 is due." if steps_due == ["T1"] or steps_due == ["WEEK1", "T1"]
                  else f"S&P 500 at {close:,.0f} — " + ", ".join(STEP_LABELS[s] for s in steps_due) + " due.")
        return out("sell_due", f"step_due_{top.lower()}", reason, due_items, _next_trigger(trig, items, close))

    # 6. momentum fading: daily MACD crosses down while weekly MACD is already bearish
    if mk:
        dm, wm = mk.get("macd") or {}, mk.get("weekly_macd") or {}
        if (dm.get("hist") is not None and dm.get("prev_hist") is not None and wm.get("hist") is not None
                and dm["hist"] < 0 <= dm["prev_hist"] and wm["hist"] < 0):
            nxt = next((s for s in STEPS if _pending(items, (s,))), None)
            return out("bring_forward", "macd_cross",
                       "Daily MACD just crossed below its signal while the weekly MACD is already bearish — bring the next step forward.",
                       _pending(items, (nxt,)) if nxt else [])

    # 7. hold
    nt = _next_trigger(trig, items, close)
    return out("hold", "hold", "Hold. " + (nt["text"] if nt else "No price trigger left; the deadline applies."), [], nt)


def _next_trigger(trig: dict, items: list[dict], close: float | None) -> dict | None:
    for step, key in (("T2", "t2_spx_at_or_above"), ("T3", "t3_spx_at_or_above")):
        lvl = trig.get(key)
        if lvl is None or not _pending(items, (step,)):
            continue
        if close is None or close < float(lvl):
            dist = None if close is None else (float(lvl) / close - 1) * 100
            txt = f"{STEP_LABELS[step]} triggers when the S&P 500 reaches {float(lvl):,.0f}"
            if dist is not None:
                txt += f" ({dist:+.1f}% from here)"
            dl = trig.get("deadline")
            return {"step": step, "level": float(lvl), "distance_pct": dist,
                    "text": txt + (f", or by {dl} at the latest." if dl else ".")}
    return None


# ── wash-sale watch ───────────────────────────────────────────────────────────
def wash_watch(sales: list[dict], snapshots_after: list[dict], allowed: dict[tuple[str, str], float],
               today: date | None = None) -> list[dict]:
    """One row per loss sale: the no-buy window and whether a later snapshot shows more
    shares than the plan allows (keep shares + planned-but-unsold) → possible buy-back.

    snapshots_after: [{account, created_at, holdings: {symbol: qty}}] newest per account.
    allowed: {(account, symbol): max shares the plan expects to still be held}.
    """
    today = today or date.today()
    rows = []
    for s in sales:
        if s.get("deleted_at") or s.get("est_realized_gain") is None or float(s["est_realized_gain"]) >= 0:
            continue
        sold_on = _parse_day(s.get("trade_date"))
        if not sold_on:
            continue
        ends = sold_on + timedelta(days=WASH_DAYS)
        flags = []
        for snap in snapshots_after:
            snap_day = _parse_day(snap.get("created_at"))
            if not snap_day or snap_day <= sold_on or snap_day > ends:
                continue
            qty = float((snap.get("holdings") or {}).get(s["symbol"], 0) or 0)
            cap = allowed.get((snap["account"], s["symbol"]), 0.0)
            if qty > cap + SHARE_TOL:
                flags.append({"account": snap["account"], "snapshot": snap.get("created_at"),
                              "shares": qty, "allowed": cap})
        rows.append({"sale_id": s.get("id"), "symbol": s["symbol"], "account": s["account"],
                     "trade_date": sold_on.isoformat(), "window_ends": ends.isoformat(),
                     "active": today <= ends, "est_loss": float(s["est_realized_gain"]),
                     "possible_buyback": flags})
    return rows


# ══════════════════════════════════════════════════════════════════════════════
# Buy plans ("kind": "buy") — deploy a budget in tranches as the S&P 500 falls.
# Same contract as the sell rules: pure, deterministic, never places an order.
# Items carry alloc_pct (share of the budget), so the plan rescales when the
# budget changes. Wash-sale blocks come from LOSS sales in any of the owner's plans.
# ══════════════════════════════════════════════════════════════════════════════
BUY_STEPS = ("BUY1", "BUY2", "BUY3")
BUY_STEP_LABELS = {"BUY1": "Tranche 1 — now (S&P below 50-day)", "BUY2": "Tranche 2 — deeper dip",
                   "BUY3": "Tranche 3 — near 200-day / oversold"}
# Held names the engine does not rate BUY: listed with their live rating, 0% of the budget,
# never "open" — so they can't be bought by the plan or block it from completing.
WATCH_STEP = "WATCH"
_MONEY_TOL = 1.0          # dollars: a tranche item within $1 of its target counts as filled


def buy_item_progress(items: list[dict], buys: list[dict], budget: float) -> list[dict]:
    """Attach target/bought/remaining dollars to each buy item from the linked buys."""
    spent: dict[int, float] = {}
    shares: dict[int, float] = {}
    for b in buys:
        if b.get("deleted_at") or not b.get("item_id"):
            continue
        spent[b["item_id"]] = spent.get(b["item_id"], 0.0) + float(b["shares"]) * float(b["price"])
        shares[b["item_id"]] = shares.get(b["item_id"], 0.0) + float(b["shares"])
    out = []
    for it in items:
        target = round(float(it.get("alloc_pct") or 0) / 100.0 * max(budget, 0.0), 2)
        done = spent.get(it["id"], 0.0)
        remaining = max(target - done, 0.0)
        if it.get("step") == WATCH_STEP:
            status = "watch"
        elif it.get("status") == "skipped":
            status = "skipped"
        elif target > 0 and remaining <= _MONEY_TOL:
            status = "done"
        elif done > _EPS:
            status = "partial"
        else:
            status = "pending"
        out.append({**it, "target_value": target, "bought_value": round(done, 2),
                    "bought_shares": round(shares.get(it["id"], 0.0), 6),
                    "remaining_value": round(remaining, 2), "overbought": target > 0 and done - target > _MONEY_TOL,
                    "status": status})
    return out


def buy_progress(plan: dict, items: list[dict]) -> dict:
    """Budget deployed overall and per tranche. `items` must carry buy_item_progress."""
    budget = float((plan.get("targets") or {}).get("buy_budget") or 0)
    steps = {}
    for s in BUY_STEPS:
        its = [i for i in items if i["step"] == s]
        steps[s] = {"label": BUY_STEP_LABELS[s], "items": len(its),
                    "done": sum(1 for i in its if i["status"] in ("done", "skipped")),
                    "alloc_pct": round(sum(float(i.get("alloc_pct") or 0) for i in its), 2),
                    "target_value": round(sum(i["target_value"] for i in its), 2),
                    "bought_value": round(sum(i["bought_value"] for i in its), 2)}
    deployed = sum(i["bought_value"] for i in items)
    return {"budget": budget, "deployed": round(deployed, 2), "remaining": round(max(budget - deployed, 0.0), 2),
            "pct_deployed": (deployed / budget * 100) if budget > 0 else 0.0,
            "alloc_pct_total": round(sum(float(i.get("alloc_pct") or 0) for i in items), 2), "steps": steps}


def wash_blocks(loss_sales: list[dict], today: date | None = None) -> list[dict]:
    """Symbols you must not buy yet: a loss sale on day 0 blocks a buy-back on days 1..30
    in ANY account. One row per symbol, keyed on its latest loss sale; cleared rows drop out."""
    today = today or date.today()
    latest: dict[str, date] = {}
    for s in loss_sales:
        if s.get("deleted_at"):
            continue
        d = _parse_day(s.get("trade_date"))
        if d and (s["symbol"] not in latest or d > latest[s["symbol"]]):
            latest[s["symbol"]] = d
    out = []
    for sym, d in sorted(latest.items()):
        clear = d + timedelta(days=WASH_DAYS + 1)
        if today < clear:
            out.append({"symbol": sym, "loss_sale_date": d.isoformat(), "clear_on": clear.isoformat(),
                        "days_left": (clear - today).days})
    return out


def _buy_brief(items: list[dict]) -> list[dict]:
    return [{"id": i["id"], "step": i["step"], "account": i["account"], "symbol": i["symbol"],
             "remaining_value": i["remaining_value"]} for i in items]


def buy_recommend(plan: dict, items: list[dict], market: dict, blocks: list[dict] | None = None,
                  today: date | None = None) -> dict:
    """First matching rule wins. `items` must carry buy_item_progress.

    Order: revisit-debt date → no budget → no market data → stop-buying floor →
    unlocked tranches (BUY1 below the 50-day, BUY2/BUY3 at their S&P levels, BUY3 also on
    an oversold RSI) → wait for the next level."""
    today = today or date.today()
    trig = plan.get("triggers") or {}
    budget = float((plan.get("targets") or {}).get("buy_budget") or 0)
    blocked = {b["symbol"]: b for b in (blocks or [])}
    mk = market if market and market.get("available") else None
    inputs = {"market_available": bool(mk), "today": today.isoformat(), "budget": budget}
    if mk:
        inputs.update({k: mk.get(k) for k in ("as_of", "close", "ma50", "ma200", "rsi")})

    def out(action, rule, reason, its=None, nxt=None, held=None):
        return {"action": action, "rule": rule, "reason": reason, "items": _buy_brief(its or []),
                "blocked": [{"symbol": i["symbol"], "step": i["step"], **blocked[i["symbol"]]} for i in (held or [])],
                "next_trigger": nxt, "inputs": inputs,
                "data_note": None if mk else "S&P 500 data unavailable — no tranche can be unlocked until it is back."}

    open_items = [i for i in items if i["status"] in ("pending", "partial")]
    revisit = _parse_day(trig.get("revisit_debt_on"))
    if revisit and today >= revisit:
        return out("revisit_debt", "revisit_date",
                   f"It is {revisit.isoformat()} or later — stop new buys and go back to the debt-payoff plan.")
    if budget <= 0:
        return out("set_budget", "no_budget",
                   "Enter the margin you want to deploy. Every tranche is a percentage of that budget.")
    if not open_items:
        return out("complete", "done", "The whole buy budget is deployed. Nothing left to buy.")
    if not mk:
        return out("hold", "no_market_data", "Wait — the S&P 500 level is needed to know which tranche is open.")

    close, ma50, rsi = mk.get("close"), mk.get("ma50"), mk.get("rsi")
    floor = trig.get("stop_buying_daily_close_below")
    if floor and close is not None and close < floor:
        return out("stand_down", "stop_buying_floor",
                   f"The S&P 500 closed at {close:,.0f}, below the {floor:,.0f} stop-buying level. "
                   "Don't add on margin into a falling market — wait for a close back above it.")

    unlocked = []
    if close is not None and ma50 is not None and close < ma50:
        unlocked.append("BUY1")
    b2 = trig.get("buy2_spx_at_or_below")
    if b2 and close is not None and close <= b2:
        unlocked.append("BUY2")
    b3, r3 = trig.get("buy3_spx_at_or_below"), trig.get("buy3_rsi_at_or_below")
    if (b3 and close is not None and close <= b3) or (r3 and rsi is not None and rsi <= r3):
        unlocked.append("BUY3")

    due = [i for i in open_items if i["step"] in unlocked]
    ready = [i for i in due if i["symbol"] not in blocked]
    held = [i for i in due if i["symbol"] in blocked]
    nxt = _next_buy_trigger(trig, open_items, unlocked, close, ma50)
    if ready:
        names = ", ".join(BUY_STEP_LABELS[s].split(" — ")[0] for s in unlocked)
        return out("buy_now", "tranche_open",
                   f"{names} open (S&P 500 {close:,.0f}). Buy the open items below with limit orders.",
                   ready, nxt, held)
    if held:
        return out("wait", "wash_sale_block",
                   "The open tranche only has wash-sale-blocked names left. Wait for their windows to clear.",
                   None, nxt, held)
    return out("wait", "no_tranche_open",
               f"No tranche is open at S&P 500 {close:,.0f}. Wait for the next level.", None, nxt)


def _next_buy_trigger(trig: dict, open_items: list[dict], unlocked: list[str], close, ma50) -> dict | None:
    waiting = {i["step"] for i in open_items} - set(unlocked)
    if "BUY1" in waiting and ma50:
        return {"step": "BUY1", "level": ma50, "text": f"Tranche 1 opens on a close below the 50-day average ({ma50:,.0f})."}
    for step, key in (("BUY2", "buy2_spx_at_or_below"), ("BUY3", "buy3_spx_at_or_below")):
        if step in waiting and trig.get(key):
            lvl = trig[key]
            dist = f" ({(lvl / close - 1) * 100:+.1f}% from here)" if close else ""
            return {"step": step, "level": lvl,
                    "text": f"{BUY_STEP_LABELS[step].split(' — ')[0]} opens at S&P 500 ≤ {lvl:,.0f}{dist}."}
    return None


_ET_CLOSE_HOUR = 16       # NYSE regular session ends 4:00 pm Eastern


def trade_after_snapshot(trade_date: str, trade_logged_at: str | None, snapshot_at: str | None) -> bool:
    """Is a logged trade NOT yet reflected in a broker snapshot?

    Trades carry a market date; snapshots a UTC timestamp, read here on the Eastern clock.
    Earlier day → already in the snapshot. Later day → not in it. Same day: a snapshot taken
    after the 4 pm close already holds every fill from that session; one taken during the
    session holds only what was logged before it (the best evidence we have)."""
    if not snapshot_at:
        return True
    try:
        from zoneinfo import ZoneInfo
        snap = datetime.strptime(snapshot_at[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/New_York"))
    except (ValueError, KeyError):
        return (trade_date or "") >= (snapshot_at or "")[:10]
    day = snap.date().isoformat()
    if (trade_date or "") != day:
        return (trade_date or "") > day
    if snap.hour >= _ET_CLOSE_HOUR:
        return False
    return bool(trade_logged_at) and trade_logged_at > snapshot_at
