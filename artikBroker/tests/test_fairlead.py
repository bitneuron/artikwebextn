"""Fairlead Analysis store + routes: validation, admin-only access, latest/specific run."""
import importlib

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("USERS_DB_PATH", str(tmp_path / "u.db"))
    import fairlead_store
    importlib.reload(fairlead_store)
    return fairlead_store


def test_save_and_get_latest(store):
    a = store.save_run(1, "Nov 24, 2026", [{"ticker": "mu", "stance": "Hold"}], "t")
    b = store.save_run(1, "Nov 25, 2026", [{"ticker": "NVDA"}, {"ticker": "AAPL"}], "t", guide_text="g")
    assert b > a
    latest = store.get_run(1, True)
    assert latest["id"] == b and latest["count"] == 2 and latest["guide_text"] == "g"
    assert store.get_run(1, True, a)["records"][0]["ticker"] == "MU"
    assert [r["id"] for r in store.list_runs(1, True)] == [b, a]


@pytest.mark.parametrize("records", [[], "x", [{"ticker": "bad ticker!"}], [{"ticker": "MU"}, {"ticker": "mu"}], [1]])
def test_rejects_bad_records(store, records):
    with pytest.raises(store.FairleadError):
        store.save_run(1, "Nov 24, 2026", records)


def test_requires_as_of(store):
    with pytest.raises(store.FairleadError):
        store.save_run(1, "", [{"ticker": "MU"}])


def test_non_admin_scoped_to_own_runs(store):
    store.save_run(1, "d", [{"ticker": "MU"}])
    assert store.get_run(2, False) is None
    assert store.list_runs(2, False) == []
    assert store.get_run(1, False)["count"] == 1


def test_routes_are_admin_only():
    src = open("app.py").read()
    assert '"/api/fairlead")' in src or '"/api/fairlead"' in src.split("_ADMIN_ONLY")[1][:400]
