"""Print the TradingView fetches needed now, as JSON, for the daily Claude task.
Only stale series are listed. A series with no history yet is 'seeded' with its seed_count;
at most --max-seed seeds per run, because one large TradingView answer is expensive to load.
usage: python tools/tv_plan.py [--max-seed 2] [--task macro]
--task macro (3 Dec 2026, MACRO_TASK.md): only series with "tv_task": "macro" (the Metal Macro tab's yields and dollar),
no readings. Without --task those series are skipped too, so the old daily task never picks them up."""
import json
import math
import sys
import time

import datetime as dt

from mdlib import PERIOD, ROOT, load_json, series_registry, snapshot_registry

TV_INTERVAL = {"1H": "1h", "4H": "4h", "1D": "1D"}


def main():
    max_seed = int(sys.argv[sys.argv.index("--max-seed") + 1]) if "--max-seed" in sys.argv else 2
    task = sys.argv[sys.argv.index("--task") + 1] if "--task" in sys.argv else None
    man = load_json(ROOT / "manifest.json", {"series": {}})["series"]
    now = int(time.time())
    jobs, seeds, waiting = [], 0, []
    for sid, s in series_registry().items():
        if s["source"] != "tv" or s.get("frozen"):
            continue  # frozen = stored history only; it is never fetched again
        if s.get("tv_task") != task:
            continue  # each task loads only its own series
        P = PERIOD[s["tf"]]
        m = man.get(sid)
        if not m:
            if seeds >= max_seed:
                waiting.append(sid)
                continue
            seeds += 1
            jobs.append({"id": sid, "symbol": s["symbol"], "interval": TV_INTERVAL[s["tf"]],
                         "count": s["seed_count"], "format": "columns", "seed": True})
            continue
        latest_closed_open = (now // P) * P - P  # open time of the newest candle that has closed
        if m["last_open"] >= latest_closed_open:
            continue  # already current
        missing = math.ceil((latest_closed_open - m["last_open"]) / P)
        jobs.append({"id": sid, "symbol": s["symbol"], "interval": TV_INTERVAL[s["tf"]],
                     "count": min(5000, missing + 6), "format": "columns", "seed": False})
    # non-candle readings this task also loads (the economic calendar; CoinMarketCap and CoinGlass are in READINGS_TASK.md).
    # No age check (owner, 14 Nov 2026): every run loads them, so a late load one day never skips the next day's.
    snaps = load_json(ROOT / "manifest.json", {}).get("snapshots", {})
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    snap_jobs = []
    for sid, s in snapshot_registry().items():
        if task or s.get("task") != "daily-tv":
            continue
        args = {k: (str(today - dt.timedelta(days=1)) if v == "<yesterday>" else str(today + dt.timedelta(days=15)) if v == "<today+15>" else v)
                for k, v in s.get("args", {}).items()}
        snap_jobs.append({"id": sid, "name": sid.split("/", 1)[1], "tool": s["tool"], "args": args})
    print(json.dumps({"now": now, "jobs": jobs, "seed_waiting": waiting, "snapshot_jobs": snap_jobs}, indent=1))


if __name__ == "__main__":
    main()
