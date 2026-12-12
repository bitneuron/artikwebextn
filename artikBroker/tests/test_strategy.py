"""Strategy page — rules engine, progress, wash-sale watch, store and API.

All data here is synthetic (made-up tickers and account endings); real plans are
imported from a JSON file kept outside the repo.
    cd artikBroker && ../artikAPIs/venv/bin/python -m pytest tests/test_strategy.py -q
"""
from __future__ import annotations

import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import strategy_rules as R  # noqa: E402

A1, A2 = "Schwab ••1111", "E*TRADE ••2222"
TRIG = {"accelerate_below_daily_ma": 50, "sell_all_daily_close_below": 7000,
        "sell_all_weekly_close_below": 7050, "t2_spx_at_or_above": 7900,
        "t3_spx_at_or_above": 8000, "deadline": "2030-01-01"}
PLAN = {"id": 1, "targets": {"margin": {A1: 1000.0, A2: 500.0}, "credit_cards": 300, "reserve": 900,
                             "tax_set_aside": 200}, "triggers": TRIG}
TODAY = date(2029, 6, 1)


def _items():
    rows = [("WEEK1", A1, "AAA", 10, 1000), ("WEEK1", A2, "BBB", 5, 500),
            ("T1", A1, "CCC", 4, 400), ("T2", A2, "DDD", 3, 300), ("T3", A1, "EEE", 2, 200)]
    return [{"id": n + 1, "step": s, "account": a, "symbol": sym, "planned_shares": sh,
             "planned_value": pv, "status": "pending"} for n, (s, a, sym, sh, pv) in enumerate(rows)]


def _sale(item_id, shares, account=A1, symbol="AAA", proceeds=None, gain=None, day="2029-05-01", sid=1):
    return {"id": sid, "item_id": item_id, "account": account, "symbol": symbol, "shares": shares,
            "proceeds": proceeds if proceeds is not None else shares * 100, "est_realized_gain": gain,
            "trade_date": day, "deleted_at": None}


def _mk(close=7500.0, ma50=7400.0, wclose=7450.0, hist=1.0, prev_hist=1.0, whist=1.0):
    return {"available": True, "as_of": "2029-05-31", "close": close, "ma50": ma50, "ma200": 7000.0,
            "rsi": 55.0, "weekly_close": wclose,
            "macd": {"line": 0, "signal": 0, "hist": hist, "prev_hist": prev_hist},
            "weekly_macd": {"line": 0, "signal": 0, "hist": whist, "prev_hist": whist}}


def _week1_done():
    return [_sale(1, 10, A1, "AAA", proceeds=1000, sid=1), _sale(2, 5, A2, "BBB", proceeds=500, sid=2)]


def _rec(sales, market, cash=None, plan=PLAN, today=TODAY):
    items = R.item_progress(_items(), sales)
    return R.recommend(plan, items, cash or [], market, today=today, sales=sales)


# ── indicators ────────────────────────────────────────────────────────────────
def test_rsi_extremes_and_macd_sign():
    up = [float(i) for i in range(1, 80)]
    assert R.rsi(up) == 100.0
    down = list(reversed(up))
    assert R.rsi(down) < 1
    assert R.macd(up)["line"] > 0 and R.macd(down)["line"] < 0
    assert R.macd(up[:20]) is None            # not enough bars


def test_weekly_closes_drop_the_unfinished_week():
    start = date(2029, 1, 1)                  # a Monday
    daily = [(start + timedelta(days=d), float(d)) for d in range(0, 60) if (start + timedelta(days=d)).weekday() < 5]
    tue = [p for p in daily if p[0] <= date(2029, 2, 27)]       # ends on a Tuesday
    wk = R.weekly_closes(tue)
    assert wk[-1] == float((date(2029, 2, 23) - start).days)   # last COMPLETED Friday
    fri = [p for p in daily if p[0] <= date(2029, 2, 23)]
    assert R.weekly_closes(fri)[-1] == float((date(2029, 2, 23) - start).days)


def test_market_snapshot_needs_history():
    assert R.market_snapshot([(date(2029, 1, 1), 1.0)])["available"] is False
    start = date(2028, 1, 3)
    daily = [(start + timedelta(days=d), 7000 + d) for d in range(400) if (start + timedelta(days=d)).weekday() < 5]
    m = R.market_snapshot(daily)
    assert m["available"] and m["ma50"] < m["close"] and m["ma200"] < m["ma50"]


# ── progress ──────────────────────────────────────────────────────────────────
def test_item_progress_partial_done_oversold_skipped():
    items = _items()
    items[4]["status"] = "skipped"
    sales = [_sale(1, 4, sid=1), _sale(2, 5, A2, "BBB", sid=2), _sale(3, 6, symbol="CCC", sid=3),
             {**_sale(1, 6, sid=4), "deleted_at": "x"}]
    p = {i["id"]: i for i in R.item_progress(items, sales)}
    assert p[1]["status"] == "partial" and p[1]["remaining_shares"] == 6
    assert p[2]["status"] == "done"
    assert p[3]["status"] == "done" and p[3]["oversold"]
    assert p[5]["status"] == "skipped"


def test_progress_margin_waterfall():
    cash = [{"id": 1, "kind": "margin_balance", "account": A2, "amount": 0, "date": "2029-05-02"},
            {"id": 2, "kind": "card_payment", "account": None, "amount": 300, "date": "2029-05-03"},
            {"id": 3, "kind": "reserve_deposit", "account": None, "amount": 400, "date": "2029-05-03",
             "deleted_at": "x"}]
    p = R.progress(PLAN, _items(), [_sale(1, 6, proceeds=600, sid=1)], cash)
    assert p["margin"][A1]["remaining"] == 400 and p["margin"][A1]["source"] == "estimated from sales"
    assert p["margin"][A2]["confirmed_zero"] and p["margin"][A2]["remaining"] == 0
    assert p["cards"]["paid"] == 300 and p["reserve"]["funded"] == 0      # deleted entry ignored
    assert p["steps"]["WEEK1"]["pct"] == pytest.approx(600 / 1500 * 100)


# ── recommendation rules (first match wins) ───────────────────────────────────
def test_rule1_margin_first_lists_only_unpaid_accounts():
    cash = [{"id": 1, "kind": "margin_balance", "account": A2, "amount": 0, "date": "2029-05-02"}]
    r = _rec([], _mk(), cash)
    assert r["action"] == "sell_now" and r["rule"] == "margin_first"
    assert {i["symbol"] for i in r["items"]} == {"AAA"}     # A2 confirmed $0 → its WEEK1 item waits


def test_margin_check_when_week1_logged_but_not_covered():
    sales = [_sale(1, 10, A1, "AAA", proceeds=900, sid=1), _sale(2, 5, A2, "BBB", proceeds=500, sid=2)]
    r = _rec(sales, _mk())
    assert r["action"] == "confirm_margin" and A1 in r["reason"]


def test_rule2_deadline_beats_market():
    r = _rec(_week1_done(), _mk(close=7600), today=date(2030, 1, 1))
    assert r["action"] == "sell_all" and r["rule"] == "deadline"
    assert {i["symbol"] for i in r["items"]} == {"CCC", "DDD", "EEE"}


def test_rule3_stops():
    assert _rec(_week1_done(), _mk(close=6990))["rule"] == "stop_daily"
    assert _rec(_week1_done(), _mk(close=7500, wclose=7040))["rule"] == "stop_weekly"


def test_rule4_below_ma50_accelerates_next_two_steps():
    r = _rec(_week1_done(), _mk(close=7300, ma50=7400))
    assert r["action"] == "accelerate"
    assert {i["step"] for i in r["items"]} == {"T1", "T2"}


def test_rule5_steps_due_by_level():
    r = _rec(_week1_done(), _mk(close=7500))
    assert r["action"] == "sell_due" and {i["step"] for i in r["items"]} == {"T1"}
    sales = _week1_done() + [_sale(3, 4, A1, "CCC", sid=3)]
    assert _rec(sales, _mk(close=7500))["action"] == "hold"
    r2 = _rec(sales, _mk(close=7905))
    assert {i["step"] for i in r2["items"]} == {"T2"}
    r3 = _rec(sales, _mk(close=8001))
    assert {i["step"] for i in r3["items"]} == {"T2", "T3"} and r3["rule"] == "step_due_t3"


def test_rule6_macd_cross_brings_next_step_forward():
    sales = _week1_done() + [_sale(3, 4, A1, "CCC", sid=3)]
    r = _rec(sales, _mk(close=7500, hist=-0.5, prev_hist=0.3, whist=-2))
    assert r["action"] == "bring_forward" and {i["step"] for i in r["items"]} == {"T2"}
    # weekly still bullish → no signal
    assert _rec(sales, _mk(close=7500, hist=-0.5, prev_hist=0.3, whist=2))["action"] == "hold"


def test_rule7_hold_reports_next_trigger():
    sales = _week1_done() + [_sale(3, 4, A1, "CCC", sid=3)]
    r = _rec(sales, _mk(close=7500))
    assert r["next_trigger"]["step"] == "T2" and r["next_trigger"]["level"] == 7900
    assert "7,900" in r["reason"]


def test_triggers_are_editable():
    plan = {**PLAN, "triggers": {**TRIG, "t2_spx_at_or_above": 7400}}
    sales = _week1_done() + [_sale(3, 4, A1, "CCC", sid=3)]
    assert {i["step"] for i in _rec(sales, _mk(close=7500), plan=plan)["items"]} == {"T2"}


def test_market_unavailable_only_checks_margin_and_deadline():
    r = _rec(_week1_done(), {"available": False})
    assert r["data_note"] and r["action"] == "sell_due" and {i["step"] for i in r["items"]} == {"T1"}
    assert _rec([], {"available": False})["rule"] == "margin_first"


def test_complete_when_everything_sold():
    sales = _week1_done() + [_sale(3, 4, A1, "CCC", sid=3), _sale(4, 3, A2, "DDD", sid=4),
                             _sale(5, 2, A1, "EEE", sid=5)]
    assert _rec(sales, _mk())["action"] == "complete"


# ── wash-sale watch ───────────────────────────────────────────────────────────
def test_wash_watch_window_and_buyback_flag():
    sales = [_sale(1, 10, A1, "AAA", gain=-50, day="2029-05-01", sid=1),
             _sale(2, 5, A2, "BBB", gain=20, day="2029-05-01", sid=2)]
    snaps = [{"account": A1, "created_at": "2029-05-10T00:00:00Z", "holdings": {"AAA": 3}},
             {"account": A1, "created_at": "2029-07-01T00:00:00Z", "holdings": {"AAA": 9}}]
    rows = R.wash_watch(sales, snaps, {(A1, "AAA"): 1.0}, today=date(2029, 5, 15))
    assert len(rows) == 1                                   # only the loss sale
    w = rows[0]
    assert w["window_ends"] == "2029-05-31" and w["active"]
    assert len(w["possible_buyback"]) == 1 and w["possible_buyback"][0]["shares"] == 3   # July is outside


# ── store ─────────────────────────────────────────────────────────────────────
@pytest.fixture
def store(tmp_path, monkeypatch):
    import strategy_store
    import portfolio_store
    db = tmp_path / "users.db"
    monkeypatch.setattr(strategy_store, "DB_PATH", db)
    monkeypatch.setattr(portfolio_store, "DB_PATH", db)
    return strategy_store


def _seed(**over):
    s = {"name": "Test Plan", "baseline_date": "2029-04-30",
         "targets": {"margin": {A1: 1000, A2: 500}, "credit_cards": 300, "reserve": 900},
         "triggers": TRIG,
         "items": [{"step": "WEEK1", "account": A1, "symbol": "AAA", "planned_shares": 10,
                    "full_exit": True, "planned_value_0930": 1000, "est_gain_0930": 200},
                   {"step": "T2", "account": A2, "symbol": "DDD", "planned_shares": 3, "full_exit": False,
                    "planned_value_0930": 300, "est_gain_0930": -30}],
         "keep": [{"account": A2, "symbol": "DDD", "keep_shares": 2}]}
    s.update(over)
    return s


@pytest.mark.parametrize("bad,msg", [
    ({"items": []}, "items"),
    ({"items": [{"step": "T9", "account": A1, "symbol": "AAA", "planned_shares": 1}]}, "step"),
    ({"items": [{"step": "T1", "account": A1, "symbol": "<script>", "planned_shares": 1}]}, "symbol"),
    ({"items": [{"step": "T1", "account": A1, "symbol": "AAA", "planned_shares": -1}]}, "planned_shares"),
    ({"baseline_date": "30/09/2029"}, "baseline_date"),
    ({"triggers": {"deadline": "2029-02-30"}}, "deadline"),
])
def test_import_validation_rejects_bad_plans(store, bad, msg):
    with pytest.raises(store.StrategyError) as e:
        store.import_plan(1, _seed(**bad), "t")
    assert msg in str(e.value).lower()


def test_import_round_trip_duplicate_and_replace(store):
    pid = store.import_plan(1, _seed(), "t")
    b = store.bundle(pid)
    assert len(b["items"]) == 2 and len(b["keeps"]) == 1
    assert b["items"][0]["cost_per_share"] == pytest.approx(80.0)        # (1000-200)/10
    with pytest.raises(store.StrategyError):
        store.import_plan(1, _seed(), "t")
    pid2 = store.import_plan(1, _seed(), "t", replace=True)
    assert store.get_plan(pid, 1, True)["status"] == "archived"
    assert [p["id"] for p in store.list_plans(1, True)] == [pid2]


def test_plan_ownership(store):
    pid = store.import_plan(1, _seed(), "t")
    assert store.get_plan(pid, 1, False) is not None
    assert store.get_plan(pid, 2, False) is None                       # another user can't read it
    assert store.get_plan(pid, 2, True) is not None                    # admin can


def test_sales_cash_and_audit(store):
    pid = store.import_plan(1, _seed(), "t")
    item = store.bundle(pid)["items"][0]
    s = store.add_sale(pid, {"item_id": item["id"], "shares": "4", "price": "$90", "trade_date": "2029-05-02"}, "t")
    assert s["account"] == A1 and s["est_realized_gain"] == pytest.approx(40.0)
    with pytest.raises(store.StrategyError):
        store.add_sale(pid, {"item_id": item["id"], "shares": 0, "price": 1, "trade_date": "2029-05-02"}, "t")
    with pytest.raises(store.StrategyError):
        store.add_sale(pid, {"item_id": 99999, "shares": 1, "price": 1, "trade_date": "2029-05-02"}, "t")
    store.update_sale(pid, s["id"], {"price": 70}, "t")
    assert store.bundle(pid)["sales"][0]["est_realized_gain"] == pytest.approx(-40.0)
    store.delete_sale(pid, s["id"], "t")
    assert store.bundle(pid)["sales"][0]["deleted_at"]
    with pytest.raises(store.StrategyError):
        store.add_cash(pid, {"kind": "bitcoin", "amount": 1, "date": "2029-05-02"}, "t")
    with pytest.raises(store.StrategyError):
        store.add_cash(pid, {"kind": "margin_balance", "amount": 0, "date": "2029-05-02"}, "t")   # needs account
    store.add_cash(pid, {"kind": "margin_balance", "account": A1, "amount": 0, "date": "2029-05-02"}, "t")
    actions = [a["action"] for a in store.audit_log(pid)]
    assert {"imported", "sale_logged", "sale_edited", "sale_deleted", "cash_logged"} <= set(actions)


def test_patch_plan_validates(store):
    pid = store.import_plan(1, _seed(), "t")
    store.patch_plan(pid, {"triggers": {**TRIG, "t2_spx_at_or_above": 7800}, "fairlead_stance": "bullish"}, "t")
    p = store.get_plan(pid, 1, True)
    assert p["triggers"]["t2_spx_at_or_above"] == 7800 and p["fairlead_stance"] == "bullish"
    with pytest.raises(store.StrategyError):
        store.patch_plan(pid, {"status": "deleted"}, "t")
    with pytest.raises(store.StrategyError):
        store.patch_plan(pid, {"triggers": {"t3_spx_at_or_above": "lots"}}, "t")


# ── API ───────────────────────────────────────────────────────────────────────
ADMIN = {"id": 1, "username": "admin", "role": "admin", "must_reset_password": 0, "is_active": 1}
USER = {"id": 2, "username": "bob", "role": "user", "must_reset_password": 0, "is_active": 1}


@pytest.fixture
def api(store, monkeypatch):
    from fastapi.testclient import TestClient
    import app as appmod
    who = {"u": ADMIN}
    monkeypatch.setattr(appmod, "OPEN_MODE", False)
    monkeypatch.setattr(appmod, "_current_user", lambda request: who["u"])
    start = date(2028, 1, 3)
    daily = [(start + timedelta(days=d), 7400.0 + d) for d in range(400) if (start + timedelta(days=d)).weekday() < 5]
    monkeypatch.setattr(appmod, "_spx_daily", lambda: daily)
    return TestClient(appmod.app), who, appmod


def test_api_non_admin_gets_403_everywhere(api):
    client, who, _ = api
    who["u"] = USER
    calls = [("get", "/api/strategy/plans"), ("post", "/api/strategy/plans/import"),
             ("get", "/api/strategy/plans/1"), ("patch", "/api/strategy/plans/1"),
             ("patch", "/api/strategy/plans/1/items/1"), ("post", "/api/strategy/plans/1/sales"),
             ("patch", "/api/strategy/sales/1"), ("delete", "/api/strategy/sales/1"),
             ("post", "/api/strategy/plans/1/cash"), ("delete", "/api/strategy/plans/1/cash/1"),
             ("get", "/api/strategy/plans/1/recommendation"), ("post", "/api/strategy/plans/1/explain"),
             ("get", "/api/strategy/plans/1/snapshot-diff"), ("get", "/api/strategy/plans/1/prices"),
             ("get", "/api/strategy/plans/1/scores?symbols=AAA")]
    for m, url in calls:
        r = getattr(client, m)(url, **({"json": {}} if m in ("post", "patch") else {}))
        assert r.status_code == 403, (m, url, r.status_code)


def test_api_flow_import_log_recommend_and_snapshot_diff(api, store):
    import portfolio_store
    client, who, _ = api
    portfolio_store.create(user_id=1, source="etrade", label="E*TRADE ••2222", account_ending="2222",
                           holdings=[{"ticker": "DDD", "qty": 5, "price": 100}], total_value=500, total_gain=0)
    r = client.post("/api/strategy/plans/import", json={"plan": _seed()})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    assert client.post("/api/strategy/plans/import", json={"plan": _seed()}).status_code == 400
    view = client.get(f"/api/strategy/plans/{pid}").json()
    assert len(view["items"]) == 2 and view["progress"]["margin_total"]["start"] == 1500
    rec = client.get(f"/api/strategy/plans/{pid}/recommendation").json()
    assert rec["recommendation"]["rule"] == "margin_first" and rec["market"]["available"]
    item = view["items"][0]
    assert client.post(f"/api/strategy/plans/{pid}/sales",
                       json={"item_id": item["id"], "shares": "abc", "price": 1, "trade_date": "2029-05-02"}
                       ).status_code == 400
    ok = client.post(f"/api/strategy/plans/{pid}/sales",
                     json={"item_id": item["id"], "shares": 10, "price": 100, "trade_date": "2029-05-02"})
    assert ok.status_code == 200
    # a snapshot after import showing 2 DDD left → propose the 3 planned shares
    with store._conn() as c:
        c.execute("UPDATE strategy_plans SET created_at='2000-01-01T00:00:00Z' WHERE id=?", (pid,))
    portfolio_store.create(user_id=1, source="etrade", label="E*TRADE ••2222", account_ending="2222",
                           holdings=[{"ticker": "DDD", "qty": 2, "price": 101}], total_value=202, total_gain=0)
    d = client.get(f"/api/strategy/plans/{pid}/snapshot-diff").json()
    assert [(p["symbol"], p["shares"]) for p in d["proposals"]] == [("DDD", 3)]
    assert any("Schwab ••1111" in n and "no snapshot" in n for n in d["notes"])   # asks for a fresh snapshot
    # nothing was auto-applied
    assert len([s for s in client.get(f"/api/strategy/plans/{pid}").json()["sales"] if not s["deleted_at"]]) == 1
    # unknown plan → 404
    assert client.get("/api/strategy/plans/99999").status_code == 404


def test_api_scores_only_plan_symbols_and_failures_not_cached(api, monkeypatch):
    client, who, appmod = api
    calls = []

    def fake(t, allow_llm=True):
        calls.append((t, allow_llm))
        return {"ticker": t, "score": 81.5, "status": "BUY", "breakdown": {}} if t == "AAA" else {"ticker": t, "error": "x"}
    monkeypatch.setattr(appmod, "analyze_one", fake)
    monkeypatch.setattr(appmod, "_ST_SCORE_CACHE", {})
    pid = client.post("/api/strategy/plans/import", json={"plan": _seed()}).json()["id"]
    d = client.get(f"/api/strategy/plans/{pid}/scores?symbols=AAA,DDD,ZZZ").json()["scores"]
    assert d["AAA"]["status"] == "BUY" and "error" in d["DDD"] and "ZZZ" not in d     # ZZZ isn't in the plan
    assert all(not a for _, a in calls)                                                  # never calls a model
    client.get(f"/api/strategy/plans/{pid}/scores?symbols=AAA,DDD")
    assert [t for t, _ in calls].count("AAA") == 1 and [t for t, _ in calls].count("DDD") == 2   # AAA cached, DDD retried


def test_strategy_code_never_touches_broker_order_endpoints():
    here = Path(__file__).resolve().parent.parent
    src = (here / "strategy_store.py").read_text() + (here / "strategy_rules.py").read_text()
    app_src = (here / "app.py").read_text()
    section = app_src[app_src.index("# Strategy page — imported sell plans"):app_src.index('@app.get("/")\ndef index')]
    for text in (src, section):
        assert not re.search(r"\b(etrade|schwab|ibkr|trading_desk)\.", text)
        assert not re.search(r"place_order|preview_order|order/place|order/preview", text)


# ══════════════════════════════════════════════════════════════════════════════
# Buy plans (kind "buy") — tranche ladder, budget rescaling, cross-plan wash-sale blocks
# ══════════════════════════════════════════════════════════════════════════════
BTRIG = {"buy2_spx_at_or_below": 7300, "buy3_spx_at_or_below": 7100, "buy3_rsi_at_or_below": 30,
         "stop_buying_daily_close_below": 6900, "revisit_debt_on": "2030-01-01"}
BPLAN = {"id": 9, "kind": "buy", "targets": {"buy_budget": 10000.0}, "triggers": BTRIG}


def _bitems():
    rows = [("BUY1", "AAA", 40), ("BUY2", "BBB", 30), ("BUY3", "CCC", 20), ("BUY3", "WSH", 10)]
    return [{"id": n + 1, "step": s, "account": "Any account", "symbol": sym, "alloc_pct": pct,
             "status": "pending"} for n, (s, sym, pct) in enumerate(rows)]


def _buy(item_id, shares, price, sym="AAA", day="2029-05-02", sid=1):
    return {"id": sid, "item_id": item_id, "account": A1, "symbol": sym, "shares": shares, "price": price,
            "trade_date": day, "deleted_at": None, "side": "buy"}


def _brec(market, buys=(), plan=BPLAN, blocks=None, today=TODAY):
    budget = float(plan["targets"].get("buy_budget") or 0)
    return R.buy_recommend(plan, R.buy_item_progress(_bitems(), list(buys), budget), market, blocks, today=today)


def test_buy_item_progress_targets_scale_with_budget():
    its = R.buy_item_progress(_bitems(), [_buy(1, 10, 150)], 10000)
    a = its[0]
    assert (a["target_value"], a["bought_value"], a["remaining_value"], a["status"]) == (4000, 1500, 2500, "partial")
    assert R.buy_item_progress(_bitems(), [], 20000)[0]["target_value"] == 8000     # rescales with the budget
    done = R.buy_item_progress(_bitems(), [_buy(1, 40, 100.01)], 10000)[0]
    assert done["status"] == "done" and not done["overbought"]                     # within the $1 tolerance
    over = R.buy_item_progress(_bitems(), [_buy(1, 50, 100)], 10000)[0]
    assert over["overbought"] and over["remaining_value"] == 0
    deleted = R.buy_item_progress(_bitems(), [{**_buy(1, 10, 100), "deleted_at": "x"}], 10000)[0]
    assert deleted["bought_value"] == 0
    p = R.buy_progress(BPLAN, its)
    assert p["budget"] == 10000 and p["deployed"] == 1500 and p["alloc_pct_total"] == 100
    assert p["steps"]["BUY3"]["target_value"] == 3000


def test_buy_recommend_ladder_order():
    above = _mk(close=7500, ma50=7400)
    assert _brec(above, plan={**BPLAN, "targets": {}})["action"] == "set_budget"
    assert _brec(above, plan={**BPLAN, "triggers": {**BTRIG, "revisit_debt_on": "2029-05-01"}})["action"] == "revisit_debt"
    r = _brec(above)                                       # above the 50-day → nothing open
    assert r["action"] == "wait" and r["next_trigger"]["step"] == "BUY1"
    r = _brec(_mk(close=7350, ma50=7400))                  # below the 50-day → tranche 1 only
    assert r["action"] == "buy_now" and {i["symbol"] for i in r["items"]} == {"AAA"}
    assert r["next_trigger"]["step"] == "BUY2"
    r = _brec(_mk(close=7250, ma50=7400))                  # ≤ tranche-2 level
    assert {i["symbol"] for i in r["items"]} == {"AAA", "BBB"}
    rsi = {**_mk(close=7250, ma50=7400), "rsi": 29.0}      # oversold RSI also opens tranche 3
    assert {i["symbol"] for i in _brec(rsi)["items"]} == {"AAA", "BBB", "CCC", "WSH"}
    r = _brec(_mk(close=6850, ma50=7400))                  # under the floor beats every open tranche
    assert r["action"] == "stand_down" and not r["items"]
    assert _brec({"available": False})["data_note"] and _brec({"available": False})["action"] == "hold"
    full = [_buy(n, 1, pct * 100, sid=n) for n, pct in ((1, 40), (2, 30), (3, 20), (4, 10))]
    assert _brec(_mk(close=7000, ma50=7400), buys=full)["action"] == "complete"


def test_buy_recommend_holds_back_wash_sale_names():
    blocks = R.wash_blocks([{"symbol": "WSH", "trade_date": "2029-05-20"}], today=TODAY)
    r = _brec({**_mk(close=7000, ma50=7400), "rsi": 25.0}, blocks=blocks)
    assert "WSH" not in {i["symbol"] for i in r["items"]}
    assert [b["symbol"] for b in r["blocked"]] == ["WSH"] and r["blocked"][0]["clear_on"] == "2029-06-20"
    only = [_buy(n, 1, pct * 100, sid=n) for n, pct in ((1, 40), (2, 30), (3, 20))]
    r = _brec({**_mk(close=7000, ma50=7400), "rsi": 25.0}, buys=only, blocks=blocks)
    assert r["action"] == "wait" and r["rule"] == "wash_sale_block"


def test_wash_blocks_window_uses_latest_loss_and_clears():
    sales = [{"symbol": "XXX", "trade_date": "2029-05-01"}, {"symbol": "XXX", "trade_date": "2029-05-10"},
             {"symbol": "YYY", "trade_date": "2029-04-01"}, {"symbol": "ZZZ", "trade_date": "2029-05-31", "deleted_at": "x"}]
    b = R.wash_blocks(sales, today=TODAY)
    assert [(x["symbol"], x["clear_on"], x["days_left"]) for x in b] == [("XXX", "2029-06-10", 9)]
    day30 = R.wash_blocks([{"symbol": "Q", "trade_date": "2029-05-02"}], today=TODAY)   # day 30 still blocked
    assert day30 and day30[0]["clear_on"] == "2029-06-02"
    assert R.wash_blocks([{"symbol": "Q", "trade_date": "2029-05-01"}], today=TODAY) == []  # day 31 is clear


def _bseed(**over):
    s = {"name": "Buy Plan", "kind": "buy", "baseline_date": "2029-05-01", "targets": {"margin": {}},
         "triggers": BTRIG,
         "items": [{"step": "BUY1", "symbol": "AAA", "alloc_pct": 60, "thesis": "test"},
                   {"step": "BUY2", "symbol": "WSH", "alloc_pct": 40}]}
    s.update(over)
    return s


@pytest.mark.parametrize("bad,msg", [
    ({"kind": "hold"}, "kind"),
    ({"items": [{"step": "WEEK1", "symbol": "AAA", "alloc_pct": 10}]}, "step"),
    ({"items": [{"step": "BUY1", "symbol": "AAA"}]}, "alloc_pct"),
    ({"items": [{"step": "BUY1", "symbol": "AAA", "alloc_pct": 0}]}, "alloc_pct"),
    ({"items": [{"step": "BUY1", "symbol": "AAA", "alloc_pct": 70},
                {"step": "BUY2", "symbol": "BBB", "alloc_pct": 40}]}, "100%"),    ({"items": [{"step": "WATCH", "symbol": "AAA", "alloc_pct": 5}]}, "no budget"),
])
def test_buy_import_validation(store, bad, msg):
    with pytest.raises(store.StrategyError, match=msg):
        store.import_plan(1, _bseed(**bad), "t")


def test_buy_store_budget_side_and_loss_sales(store):
    sell = store.import_plan(1, _seed(), "t")
    buy = store.import_plan(1, _bseed(), "t")
    assert {p["id"]: p["kind"] for p in store.list_plans(1, False)} == {sell: "sell", buy: "buy"}
    with pytest.raises(store.StrategyError, match="buy plan"):
        store.patch_plan(sell, {"buy_budget": 5000}, "t")        # a sell plan's targets stay untouched
    store.patch_plan(buy, {"buy_budget": "5,000"}, "t")
    plan = store.get_plan(buy, 1, False)
    assert plan["targets"]["buy_budget"] == 5000 and plan["targets"]["margin"] == {}
    it = store.bundle(buy)["items"][0]
    assert it["account"] == "Any account" and it["alloc_pct"] == 60 and it["thesis"] == "test"
    b = store.add_sale(buy, {"item_id": it["id"], "account": A1, "shares": 2, "price": 100,
                             "trade_date": "2029-05-02"}, "t")
    assert b["account"] == A1 and b["est_realized_gain"] is None
    s_it = store.bundle(sell)["items"][1]                        # DDD, cost 110/share
    store.add_sale(sell, {"item_id": s_it["id"], "shares": 1, "price": 90, "trade_date": "2029-05-03"}, "t")
    sides = {(r["plan_id"], r["side"]) for r in (store.bundle(sell)["sales"] + store.bundle(buy)["sales"])}
    assert sides == {(sell, "sell"), (buy, "buy")}
    losses = store.loss_sales(1, False)
    assert [(x["symbol"], x["plan_name"]) for x in losses] == [("DDD", "Test Plan")]
    assert store.loss_sales(2, False) == []                      # another user's losses never leak


def test_watch_items_get_no_budget_and_never_open():
    items = _bitems() + [{"id": 5, "step": "WATCH", "account": "Any account", "symbol": "HLD", "alloc_pct": 0,
                          "status": "pending"}]
    its = R.buy_item_progress(items, [], 10000)
    w = its[-1]
    assert w["status"] == "watch" and w["target_value"] == 0 and w["remaining_value"] == 0
    p = R.buy_progress(BPLAN, its)
    assert "WATCH" not in p["steps"] and p["alloc_pct_total"] == 100
    r = R.buy_recommend(BPLAN, its, {**_mk(close=7000, ma50=7400), "rsi": 25.0}, today=TODAY)
    assert r["action"] == "buy_now" and "HLD" not in {i["symbol"] for i in r["items"]}
    full = [_buy(n, 1, pct * 100, sid=n) for n, pct in ((1, 40), (2, 30), (3, 20), (4, 10))]
    done = R.buy_item_progress(items, full, 10000)
    assert R.buy_recommend(BPLAN, done, _mk(close=7000, ma50=7400), today=TODAY)["action"] == "complete"


def test_watch_item_imports_and_refuses_a_buy(store):
    pid = store.import_plan(1, _bseed(items=[{"step": "BUY1", "symbol": "AAA", "alloc_pct": 60},
                                             {"step": "WATCH", "symbol": "HLD", "thesis": "engine HOLD"}]), "t")
    w = store.bundle(pid)["items"][1]
    assert w["step"] == "WATCH" and w["alloc_pct"] == 0
    with pytest.raises(store.StrategyError, match="watch list"):
        store.add_sale(pid, {"item_id": w["id"], "account": A1, "shares": 1, "price": 10,
                             "trade_date": "2029-05-02"}, "t")


def test_migration_adds_buy_columns_and_keeps_old_rows_as_sells(store):
    import sqlite3
    c = sqlite3.connect(str(store.DB_PATH))
    c.executescript("""
        CREATE TABLE strategy_plans (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT NOT NULL,
            baseline_date TEXT, status TEXT NOT NULL DEFAULT 'active', targets_json TEXT NOT NULL DEFAULT '{}',
            triggers_json TEXT NOT NULL DEFAULT '{}', notes TEXT, fairlead_stance TEXT, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL);
        CREATE TABLE strategy_sales (id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL, item_id INTEGER,
            account TEXT NOT NULL, symbol TEXT NOT NULL, shares REAL NOT NULL, price REAL NOT NULL,
            trade_date TEXT NOT NULL, proceeds REAL NOT NULL, est_realized_gain REAL,
            source TEXT NOT NULL DEFAULT 'manual', created_by TEXT, created_at TEXT NOT NULL, deleted_at TEXT);
        INSERT INTO strategy_plans (user_id, name, created_at, updated_at) VALUES (1, 'Old', 'x', 'x');
        INSERT INTO strategy_sales (plan_id, account, symbol, shares, price, trade_date, proceeds, est_realized_gain,
            created_at) VALUES (1, 'A', 'OLD', 1, 1, '2029-05-01', 1, -5, 'x');""")
    c.commit(); c.close()
    store.init(); store.init()                                   # idempotent
    assert store.list_plans(1, False)[0]["kind"] == "sell"
    assert store.bundle(1)["sales"][0]["side"] == "sell"
    assert [x["symbol"] for x in store.loss_sales(1, False)] == ["OLD"]


def test_api_buy_plan_flow(api, store):
    import portfolio_store
    client, who, _ = api
    portfolio_store.create(user_id=1, source="schwab", label=A1, account_ending="1111",
                           holdings=[{"ticker": "AAA", "qty": 5, "price": 100}], total_value=500, total_gain=0)
    with store._conn() as c:                  # a snapshot from before any trade below
        c.execute("UPDATE portfolio_snapshots SET created_at='2000-01-03T15:00:00Z'")
    sell = client.post("/api/strategy/plans/import", json={"plan": _seed()}).json()["id"]
    sell_view = client.get(f"/api/strategy/plans/{sell}").json()
    sell_rec = client.get(f"/api/strategy/plans/{sell}/recommendation").json()["recommendation"]
    # a loss sale of WSH in the sell plan must block WSH in the buy plan
    ddd = sell_view["items"][1]
    with store._conn() as c:
        c.execute("UPDATE strategy_items SET symbol='WSH' WHERE id=?", (ddd["id"],))
    today = date.today().isoformat()
    assert client.post(f"/api/strategy/plans/{sell}/sales", json={"item_id": ddd["id"], "shares": 1, "price": 1,
                                                                  "trade_date": today}).status_code == 200
    trig = {**BTRIG, "buy2_spx_at_or_below": 99999, "revisit_debt_on": "2099-01-01"}   # test market sits above its 50-day
    r = client.post("/api/strategy/plans/import", json={"plan": _bseed(triggers=trig)})
    assert r.status_code == 200, r.text
    buy = r.json()["id"]
    assert client.get(f"/api/strategy/plans/{buy}/recommendation").json()["recommendation"]["action"] == "set_budget"
    assert client.patch(f"/api/strategy/plans/{buy}", json={"buy_budget": "abc"}).status_code == 400
    assert client.patch(f"/api/strategy/plans/{buy}", json={"buy_budget": 1000}).status_code == 200
    rec = client.get(f"/api/strategy/plans/{buy}/recommendation").json()["recommendation"]
    assert rec["action"] == "wait" and rec["rule"] == "wash_sale_block"     # BUY2 open, but WSH is blocked
    assert [b["symbol"] for b in rec["blocked"]] == ["WSH"]
    view = client.get(f"/api/strategy/plans/{buy}").json()
    assert [b["symbol"] for b in view["wash_blocks"]] == ["WSH"]
    assert view["positions"]["AAA"]["shares"] == 5 and view["progress"]["budget"] == 1000
    aaa = next(i for i in view["items"] if i["symbol"] == "AAA")
    assert aaa["target_value"] == 600
    ok = client.post(f"/api/strategy/plans/{buy}/sales", json={"item_id": aaa["id"], "account": A1, "shares": 3,
                                                                "price": 100, "trade_date": today})
    assert ok.status_code == 200
    view = client.get(f"/api/strategy/plans/{buy}").json()
    aaa = next(i for i in view["items"] if i["symbol"] == "AAA")
    assert (aaa["bought_value"], aaa["remaining_value"], aaa["status"]) == (300, 300, "partial")
    assert view["positions"]["AAA"]["accounts"][A1] == 8                # snapshot 5 + logged buy 3
    sid = view["buys"][0]["id"]
    assert client.patch(f"/api/strategy/sales/{sid}", json={"shares": 6}).status_code == 200
    assert client.get(f"/api/strategy/plans/{buy}").json()["progress"]["deployed"] == 600
    assert client.delete(f"/api/strategy/sales/{sid}").status_code == 200
    assert client.get(f"/api/strategy/plans/{buy}").json()["progress"]["deployed"] == 0
    d = client.get(f"/api/strategy/plans/{buy}/snapshot-diff").json()
    assert d["proposals"] == [] and d["notes"]
    # the sell plan is untouched by everything above
    after = client.get(f"/api/strategy/plans/{sell}").json()
    assert after["plan"]["targets"] == sell_view["plan"]["targets"] and after["plan"]["kind"] == "sell"
    assert client.get(f"/api/strategy/plans/{sell}/recommendation").json()["recommendation"]["rule"] == sell_rec["rule"]


def test_trade_after_snapshot_same_day_rules():
    f = R.trade_after_snapshot
    midday = "2029-05-02T16:00:00Z"            # 12:00 ET, market open
    evening = "2029-05-02T21:30:00Z"           # 17:30 ET, after the close
    assert not f("2029-05-01", "2029-05-01T15:00:00Z", midday)       # earlier day → in the snapshot
    assert f("2029-05-03", "2029-05-03T15:00:00Z", evening)          # later day → not yet
    assert not f("2029-05-02", "2029-05-02T22:00:00Z", evening)      # snapshot after the close holds the session
    assert f("2029-05-02", "2029-05-02T17:00:00Z", midday)           # logged after a midday snapshot
    assert not f("2029-05-02", "2029-05-02T15:00:00Z", midday)       # logged before it
    late_utc = "2029-05-03T02:00:00Z"                                # 22:00 ET on 05-02, already 05-03 in UTC
    assert not f("2029-05-02", "2029-05-03T03:00:00Z", late_utc)     # Eastern date wins over the UTC date
    assert f("2029-05-02", None, None)                               # no snapshot → count it


def test_buy_plan_account_balances_validate_and_patch(store):
    acc = {"Schwab ••1111": {"as_of": "2029-05-01", "market_value": "1,000", "margin_owed": 400, "buying_power": 900,
                             "equity_pct": 60, "engine_score": 71.5, "buy_value": 500, "positions": 3, "bogus": "x"}}
    pid = store.import_plan(1, _bseed(targets={"margin": {}, "accounts": acc}), "t")
    got = store.get_plan(pid, 1, False)["targets"]["accounts"]["Schwab ••1111"]
    assert got["market_value"] == 1000 and got["positions"] == 3 and "bogus" not in got
    store.patch_plan(pid, {"buy_budget": 5000}, "t")                       # budget patch keeps the accounts
    store.patch_plan(pid, {"accounts": {"E*TRADE ••2222": {"as_of": "2029-05-02", "buying_power": 50}}}, "t")
    tg = store.get_plan(pid, 1, False)["targets"]
    assert tg["buy_budget"] == 5000 and list(tg["accounts"]) == ["E*TRADE ••2222"]
    with pytest.raises(store.StrategyError, match="as_of"):
        store.patch_plan(pid, {"accounts": {"X": {"buying_power": 1}}}, "t")
    with pytest.raises(store.StrategyError, match="buying_power"):
        store.patch_plan(pid, {"accounts": {"X": {"as_of": "2029-05-02", "buying_power": "lots"}}}, "t")
    sell = store.import_plan(1, _seed(), "t")
    with pytest.raises(store.StrategyError, match="buy plan"):
        store.patch_plan(sell, {"accounts": {"X": {"as_of": "2029-05-02"}}}, "t")


def _report(title="R1"):
    return {"title": title, "as_of": "broker data 2029-05-01 09:00 ET", "summary": "s",
            "sections": [{"key": "recommendation", "title": "Recommendation", "basis": "mixed", "paragraphs": ["p"],
                          "bullets": ["b"], "tables": [{"title": "t", "columns": ["Ticker", {"label": "Score", "num": True}],
                                                        "rows": [["AAA", 81.5], ["BBB", None]]}]}]}


def test_reports_supersede_and_keep_history(store):
    pid = store.import_plan(1, _bseed(), "t")
    assert store.get_report(pid) is None
    r1 = store.add_report(pid, _report("R1"), "t")
    r2 = store.add_report(pid, _report("R2"), "t")
    cur = store.get_report(pid)
    assert cur["id"] == r2 and cur["superseded_at"] is None and cur["content"]["sections"][0]["tables"][0]["columns"][1]["num"]
    old = store.get_report(pid, r1)
    assert old["superseded_by"] == r2 and old["superseded_at"] and old["content"]["title"] == "R1"
    assert [r["id"] for r in store.list_reports(pid)] == [r2, r1]
    assert any(a["action"] == "report_saved" for a in store.audit_log(pid))


@pytest.mark.parametrize("bad,msg", [
    ({"sections": []}, "sections"),
    ({"sections": [{"title": "x", "basis": "guess"}]}, "basis"),
    ({"sections": [{"title": "x", "tables": [{"columns": ["a", "b"], "rows": [["only one"]]}]}]}, "expected 2"),
    ({"sections": [{"title": "x", "tables": [{"columns": ["a"], "rows": [[{"html": "<b>"}]]}]}]}, "text or numbers"),
    ({"title": ""}, "title"),
])
def test_report_validation(store, bad, msg):
    pid = store.import_plan(1, _bseed(), "t")
    with pytest.raises(store.StrategyError, match=msg):
        store.add_report(pid, {**_report(), **bad}, "t")
    with pytest.raises(store.StrategyError, match="plan not found"):
        store.add_report(999, _report(), "t")


def test_report_kpis(store):
    pid = store.import_plan(1, _bseed(), "t")
    rid = store.add_report(pid, {**_report(), "kpis": [{"label": "Proposed", "value": "$7,946", "sub": "Schwab only", "tone": "good"}]}, "t")
    assert store.get_report(pid, rid)["content"]["kpis"][0]["value"] == "$7,946"
    with pytest.raises(store.StrategyError, match="tone"):
        store.add_report(pid, {**_report(), "kpis": [{"label": "x", "value": "1", "tone": "loud"}]}, "t")


# ── one-shot transfer (Mac DB → AWS DB) ──────────────────────────────────────
def test_restore_copies_rows_exactly_and_refuses_a_non_empty_target(api, store, tmp_path, monkeypatch):
    import fairlead_store
    import strategy_transfer
    client, who, _ = api
    monkeypatch.setattr(fairlead_store, "DB_PATH", tmp_path / "users.db")
    pid = store.import_plan(1, _seed(), "t")
    item = store.bundle(pid)["items"][0]
    store.add_sale(pid, {"item_id": item["id"], "shares": 4, "price": 100, "trade_date": "2029-05-02"}, "t")
    store.set_item_status(pid, store.bundle(pid)["items"][1]["id"], "skipped", "t")
    store.add_report(pid, {"title": "R1", "as_of": "2029-05-02", "sections": [{"title": "S", "text": "x"}]}, "t")
    store.add_report(pid, {"title": "R2", "as_of": "2029-05-03", "sections": [{"title": "S", "text": "y"}]}, "t")
    fairlead_store.save_run(1, "May 3, 2029", [{"ticker": "AAA", "stance": "Positive"}], "t")
    dump = strategy_transfer.export_all()

    who["u"] = USER
    assert client.post("/api/strategy/restore", json=dump).status_code == 403
    who["u"] = ADMIN
    assert client.post("/api/strategy/restore", json=dump).status_code == 409     # source DB is not empty

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "aws.db")
    monkeypatch.setattr(fairlead_store, "DB_PATH", tmp_path / "aws.db")
    r = client.post("/api/strategy/restore", json=dump)
    assert r.status_code == 200, r.text
    assert r.json()["restored"]["strategy_sales"] == 1
    new = strategy_transfer.export_all()
    strip = lambda rows, *k: [{x: v for x, v in row.items() if x not in ("id",) + k} for row in rows]  # noqa: E731
    for t in ("strategy_items", "strategy_keeps", "strategy_sales"):
        assert strip(new[t], "plan_id", "item_id") == strip(dump[t], "plan_id", "item_id")
    assert new["strategy_sales"][0]["item_id"] == new["strategy_items"][0]["id"]
    r1, r2 = new["strategy_reports"]
    assert r1["superseded_by"] == r2["id"] and r2["superseded_by"] is None
    assert len(new["fairlead_runs"]) == 1
    assert client.post("/api/strategy/restore", json=dump).status_code == 409     # never twice
