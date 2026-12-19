"""Fetch the daily Fear & Greed inputs that have free history: order book, whale positioning and search interest.

Feeds three of the ten signals of the CFGI-style Fear & Greed index (Structure Shift repo, build/cfgi.js). The owner
asked on 19 Dec 2026 to fill Order book, Search and Whale from free sources and to skip Social.

Sources (all public, no key):
  orderbook  Binance USD-M futures daily `bookDepth` archive (data.binance.vision, served from its S3 bucket). Each file
             holds a snapshot about every 30-60 s of the cumulative bid and ask notional within 1-5% of price.
             Per UTC day we store the mean over the day's snapshots of (bid - ask) / (bid + ask) at 1%, 2% and 5%.
             History starts 2023-01-01 at Binance (later for newer listings).
  whale      Binance USD-M futures daily `metrics` archive: 5-minute top-trader long/short ratios. "Top traders" are
             Binance's top 20% of accounts by margin balance, i.e. the large accounts. Per UTC day we store the mean of
             the top-trader position ratio (long/short by size), the top-trader account ratio and the all-account
             ratio, plus the day's last open-interest value. History from 2020-09 for BTC (later for others).
             Large-trade share of volume from aggTrades was considered and dropped: BTC futures aggTrades alone is
             about 100 GB for three years.
  search     Wikipedia page views (Wikimedia REST API, daily, from 2015-07-01), the free stand-in for Google Trends,
             which has no official API. One English article per coin, the candidate in tools/sentiment.json `wiki`
             with the most recent views, if it averages 20+ views a day over the last 90 days; other coins have no search series.

Outputs, one CSV per coin, oldest first, time = UTC midnight in unix seconds (same key as the 1D candles):
  data/sentiment/orderbook/<SYM>.csv  time,imb1,imb2,imb5,snaps
  data/sentiment/whale/<SYM>.csv      time,top_pos,top_acc,all_acc,oi_usd,rows
  data/sentiment/search/<SYM>.csv     time,views

Order book and whale are append-only: each run lists the archive after the last stored day and adds only the new days
(the archive publishes a day's file the next morning UTC). Search is rewritten in full each run (page views are
occasionally restated), like fetch_fng.py.

usage: python3 -I tools/fetch_sentiment.py [--only orderbook,whale,search] [--coins BTC,ETH] [--workers 8]
"""
import argparse
import csv
import datetime as dt
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((Path(__file__).resolve().parent / "sentiment.json").read_text())
OUT = ROOT / "data" / "sentiment"
S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"   # the bucket behind data.binance.vision
WIKI = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/{a}/daily/{s}/{e}"
UAS = ["market-data-sentiment/1.0 (daily Fear & Greed inputs; python-urllib)", "curl/8.5.0"]
DAY = 86400
MIN_VIEWS = 20   # search: the article needs at least this many views a day over the last 90 days
COLS = {"orderbook": ["time", "imb1", "imb2", "imb5", "snaps"],
        "whale": ["time", "top_pos", "top_acc", "all_acc", "oi_usd", "rows"],
        "search": ["time", "views"]}
KIND = {"orderbook": "bookDepth", "whale": "metrics"}


def get(url, tries=5, ua=0):
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UAS[min(ua + k // 2, len(UAS) - 1)]})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if k == tries - 1:
                raise
            if e.code == 429:   # rate limited (Wikimedia): wait as asked, or a while
                ra = e.headers.get("Retry-After", "")
                time.sleep(min(int(ra), 120) if ra.isdigit() else 20 * (k + 1))
                continue
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if k == tries - 1:
                raise
        time.sleep(2 * (k + 1) ** 2)


def day_ts(s):
    return int(dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())


def read_csv(path):
    if not path.exists():
        return []
    with path.open() as f:
        return list(csv.reader(f))[1:]


def write_csv(path, cols, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(cols)
        w.writerows(rows)
    tmp.replace(path)


def list_days(fut, kind, after):
    """Days with an archive file for this futures symbol, newer than `after` (YYYY-MM-DD or '')."""
    pre = f"data/futures/um/daily/{kind}/{fut}/"
    marker = pre + f"{fut}-{kind}-{after}.zip.CHECKSUM" if after else ""
    days = []
    while True:
        q = urllib.parse.urlencode({"prefix": pre, "marker": marker, "max-keys": 1000})
        x = get(f"{S3}?{q}").decode()
        keys = [k.split("<")[0] for k in x.split("<Key>")[1:]]
        days += [k[len(pre) + len(fut) + len(kind) + 2:-4] for k in keys if k.endswith(".zip")]
        if "<IsTruncated>true" not in x or not keys:
            break
        marker = keys[-1]
    return sorted(d for d in set(days) if d > after)


def unzip_rows(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(text)))
    if rows and not rows[0][0][:1].isdigit():
        hdr, rows = rows[0], rows[1:]
    else:
        hdr = None
    return hdr, rows


def day_orderbook(fut, d):
    blob = get(f"{S3}/data/futures/um/daily/bookDepth/{fut}/{fut}-bookDepth-{d}.zip")
    if not blob:
        return None
    _, rows = unzip_rows(blob)
    snaps = {}
    for r in rows:   # timestamp, percentage, depth, notional (bids are negative percentages, cumulative)
        if len(r) < 4:
            continue
        try:
            snaps.setdefault(r[0], {})[int(float(r[1]))] = float(r[3])
        except ValueError:
            continue
    acc = {1: [], 2: [], 5: []}
    for s in snaps.values():
        for p in acc:
            b, a = s.get(-p), s.get(p)
            if b is not None and a is not None and b + a > 0:
                acc[p].append((b - a) / (b + a))
    if not acc[5]:
        return None
    m = lambda v: f"{sum(v) / len(v):.5f}" if v else ""
    return [day_ts(d), m(acc[1]), m(acc[2]), m(acc[5]), len(acc[5])]


def day_whale(fut, d):
    blob = get(f"{S3}/data/futures/um/daily/metrics/{fut}/{fut}-metrics-{d}.zip")
    if not blob:
        return None
    hdr, rows = unzip_rows(blob)
    hdr = hdr or ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value", "count_toptrader_long_short_ratio",
                  "sum_toptrader_long_short_ratio", "count_long_short_ratio", "sum_taker_long_short_vol_ratio"]
    ix = {h: i for i, h in enumerate(hdr)}
    cols = {"top_pos": "sum_toptrader_long_short_ratio", "top_acc": "count_toptrader_long_short_ratio", "all_acc": "count_long_short_ratio"}
    acc = {k: [] for k in cols}
    oi = ""
    for r in rows:
        for k, c in cols.items():
            try:
                v = float(r[ix[c]])
                if v > 0:
                    acc[k].append(v)
            except (ValueError, IndexError, KeyError):
                pass
        try:
            if float(r[ix["sum_open_interest_value"]]) > 0:
                oi = f"{float(r[ix['sum_open_interest_value']]):.0f}"
        except (ValueError, IndexError, KeyError):
            pass
    if not acc["top_pos"]:
        return None
    m = lambda v: f"{sum(v) / len(v):.5f}" if v else ""
    return [day_ts(d), m(acc["top_pos"]), m(acc["top_acc"]), m(acc["all_acc"]), oi, len(acc["top_pos"])]


def run_archive(name, coins, workers):
    fn = day_orderbook if name == "orderbook" else day_whale
    report = []
    for c in coins:
        fut = c.get("futures")
        if not fut:
            continue
        path = OUT / name / f"{c['sym']}.csv"
        old = read_csv(path)
        last = dt.datetime.fromtimestamp(int(old[-1][0]), dt.timezone.utc).strftime("%Y-%m-%d") if old else ""
        days = list_days(fut, KIND[name], last)
        if not days:
            report.append(f"{c['sym']} +0")
            continue
        with ThreadPoolExecutor(workers) as ex:
            new = [r for r in ex.map(lambda d: fn(fut, d), days) if r]
        have = {int(r[0]) for r in old}
        rows = old + [[str(x) for x in r] for r in new if r[0] not in have]
        rows.sort(key=lambda r: int(r[0]))
        write_csv(path, COLS[name], rows)
        report.append(f"{c['sym']} +{len(new)}")
        print(f"{name} {c['sym']}: +{len(new)} days (now {len(rows)})", flush=True)
    return report


def run_search(coins):
    end = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y%m%d")
    report = []
    for c in coins:
        best, best_recent, used = [], -1, ""
        for a in c.get("wiki") or []:
            t = a.replace(" ", "_")
            try:
                blob = get(WIKI.format(a=urllib.parse.quote(t, safe=""), s="20150701", e=end), tries=6)
            except Exception as e:   # one coin's failure keeps its last good file and the others going
                print(f"::warning::search {c['sym']} {t}: {e}", flush=True)
                blob = None
            time.sleep(3)   # Wikimedia asks for gentle, serial use
            items = json.loads(blob or b"{}").get("items", [])
            rows = sorted([day_ts(f"{i['timestamp'][:4]}-{i['timestamp'][4:6]}-{i['timestamp'][6:8]}"), int(i["views"])] for i in items)
            recent = sum(v for _, v in rows[-90:])
            if rows and recent > best_recent:
                best, best_recent, used = rows, recent, t
        if not c.get("wiki"):
            continue
        rows = best
        path = OUT / "search" / f"{c['sym']}.csv"
        if not rows or best_recent < MIN_VIEWS * 90:   # a redirect or a stub: too few readers to measure interest
            print(f"search {c['sym']}: skipped, under {MIN_VIEWS} views a day ({c['wiki']})", flush=True)
            if rows and path.exists():
                path.unlink()
            continue
        write_csv(path, COLS["search"], rows)
        report.append(f"{c['sym']} {len(rows)}")
        print(f"search {c['sym']}: {len(rows)} days from {used}", flush=True)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="orderbook,whale,search")
    ap.add_argument("--coins", default="")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    want = set(a.coins.split(",")) if a.coins else None
    coins = [c for c in CFG["coins"] if want is None or c["sym"] in want]
    fails = 0
    for name in a.only.split(","):
        try:
            rep = run_search(coins) if name == "search" else run_archive(name, coins, a.workers)
            print(f"{name}: " + ", ".join(rep))
        except Exception as e:   # keep the other inputs going; the workflow turns red at the end
            fails += 1
            print(f"::error::{name} failed: {e}", flush=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
