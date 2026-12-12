"""Import a Strategy plan (seed JSON) into the users DB.

The seed lives outside the repo (it contains holdings), e.g.
artikAgents/agents/knowledge_bases/stock_portfolio/Sep-2026/strategy_seed_sep2026.json

    cd artikBroker
    ../artikAPIs/venv/bin/python scripts/import_strategy.py PATH/TO/seed.json [--user admin] [--replace]

Respects USERS_DB_PATH like the app. --replace archives an existing active plan with the
same name (its sales log is kept) instead of refusing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import strategy_store  # noqa: E402
import users_db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("seed", help="path to the plan JSON")
    ap.add_argument("--user", default="admin", help="owner username or email (default: admin)")
    ap.add_argument("--replace", action="store_true", help="archive an existing plan with the same name")
    a = ap.parse_args()
    owner = users_db.get_by_login(a.user)
    if not owner:
        print(f"no user {a.user!r} in {strategy_store.DB_PATH}", file=sys.stderr)
        return 2
    with open(a.seed, encoding="utf-8") as f:
        raw = json.load(f)
    try:
        pid = strategy_store.import_plan(owner["id"], raw, actor=f"script:{a.user}", replace=a.replace)
    except strategy_store.StrategyError as e:
        print(f"import refused: {e}", file=sys.stderr)
        return 1
    print(f"imported plan {pid} ({raw.get('name')}) for {a.user} into {strategy_store.DB_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
