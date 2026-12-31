"""Top up tv/COINBASE_BTC-USD/1D (TradingView's COINBASE:BTCUSD daily candles) from Coinbase Exchange's public candles API.
Run by .github/workflows/coinbase.yml. Added 31 Dec 2026 for SMA Movement conditions 5 and 6 (repo sma-status), which the owner
asked to be counted on Coinbase BTCUSD.

- The series was started with TradingView's own candles (13 Nov to 30 Dec 2026; older days: the frozen tv/COINBASE_BTCUSD/1D).
  It has its own id so the dashboards that read the frozen history and then Binance do not change.
- Asks for the days from 5 before the stored last one. Those overlapping days must match the stored closes within 0.1%, and the
  new days must follow on without a gap; otherwise nothing is uploaded and the run fails (GitHub emails you).
- Writes only the new closed days to incoming/tv-<time>/, and import.yml merges them like any TradingView upload.
--dry-run: fetch and compare, write nothing. No third-party packages.
"""
import datetime as dt
import json
import sys
import time
import urllib.request

from mdlib import ROOT, read_series, write_csv

SID, NAME = "tv/COINBASE_BTC-USD/1D", "COINBASE_BTC-USD_1D.csv"
DAY, OVERLAP, TOLERANCE, MARGIN_S = 86400, 5, 0.001, 60


def candles(start, end):
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity={DAY}&start={iso(start)}&end={iso(end)}"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "market-data-fetch"}), timeout=30) as r:
                return {int(x[0]): x for x in json.loads(r.read())}  # [time, low, high, open, close, volume]
        except (OSError, ValueError) as e:
            if attempt == 3:
                raise SystemExit(f"::error::Coinbase did not answer: {e}")
            time.sleep(3 + attempt * 5)


def new_rows(old, got, now):
    """The closed days after the stored ones, as CSV rows. Raises ValueError when the overlap differs or a day is missing."""
    last = max(old)
    both = [t for t in got if t in old]
    if not both:
        raise ValueError("no overlapping day to compare")
    for t in both:
        a, b = float(old[t][4]), float(got[t][4])
        if abs(b / a - 1) > TOLERANCE:
            raise ValueError(f"day {t}: Coinbase close {b} differs from the stored {a}")
    rows, t = {}, last + DAY
    while t + DAY <= now - MARGIN_S:
        if t not in got:
            raise ValueError(f"day {t} is missing in the answer")
        _, lo, hi, o, c, v = got[t]
        rows[t] = [str(t)] + [json.dumps(x) for x in (o, hi, lo, c, v)]
        t += DAY
    return rows


def main():
    old, now = read_series(SID), int(time.time())
    last = max(old)
    got = candles(last - OVERLAP * DAY, min(now, last + 290 * DAY))
    try:
        rows = new_rows(old, got, min(now, last + 290 * DAY))
    except ValueError as e:
        print(f"::error::{SID}: {e}; nothing uploaded")
        return 1
    print(f"{SID}: {sum(t in old for t in got)} overlapping days match, {len(rows)} new closed day(s)")
    if rows and "--dry-run" not in sys.argv:
        out = ROOT / "incoming" / f"tv-{now}"
        write_csv(out / NAME, rows)
        (out / "fetch.json").write_text(json.dumps({"source": "tv", "fetched_at": now, "margin_s": MARGIN_S, "via": "github-coinbase-fetch"}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
