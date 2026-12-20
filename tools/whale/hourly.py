"""Hourly whale feed, exchange flows and Binance taker volume.

Runs every hour (whale.yml mode=hourly). One BigQuery query from the newest block of the last run (min 2 h, max 26 h)
(about 0.08 GB) keeps:
  - every transaction that moves 100+ BTC (the whale feed), and
  - every transaction touching a labelled exchange wallet (the exchange netflow, any size).
Overlapping 2-hour windows are de-duplicated by transaction hash, so a late block is never counted twice.

Files in data/whale/:
  feed.json          last 7 days of 100+ BTC transfers, newest first, each classified:
                     outflow (exchange -> unknown, bullish), inflow (unknown -> exchange, bearish),
                     internal (exchange -> same exchange), exchange (exchange -> other exchange),
                     whale (unknown -> unknown), old_coins flag when a spending address was idle 365+ days
  flows_hourly.csv   hour (UTC), ex_in, ex_out, ex_net, whale_to_ex, whale_from_ex   (BTC; one row per hour)
                     ex_in  = BTC sent to exchange wallets from non-exchange wallets
                     ex_out = BTC sent from exchange wallets to non-exchange wallets; net = in - out
                     whale_to_ex / whale_from_ex = the same, counting only transfers of 100+ BTC
  taker_1h.csv       time, volume, taker_buy (BTCUSDT 1H base volume from Binance; taker_buy = market buys)
  taker_1d.csv       time, close, volume, taker_buy (BTCUSDT daily since Aug 2017, rewritten each run; for the backtest)
  seen.json          hashes counted in the last 48 hours (de-duplication)
  state.json         month_gb: BigQuery GB billed this month (free allowance 1 TB); hourly runs stop at 960
Labels: labels.csv (hand) wins over labels_auto.csv (behaviour rule) and labels_follow.csv; kinds exchange/etf/custody
count as exchanges. labels_follow.csv grows every hour from two standard chain-analysis rules:
  - shared spending: an address spent in the same transaction as an exchange wallet belongs to that exchange;
  - change: the sender's own change is not a transfer. In a transaction with 3+ new outputs, an output holding
    half or more of the value is change; with 2 new outputs, the larger one is change when it is 5x the other
    and not a round amount (payments tend to be round). An output to a labelled exchange wallet is never
    treated as someone else's change. Change of an exchange wallet inherits the exchange label.
Follow labels expire after 30 days without use; labels_follow.csv records why (spend / change).
labels_follow.csv is stored split into labels_follow/0.csv .. f.csv (by the first hex digit of the address's MD5),
because one file passed GitHub's 100 MB file limit on 19 Dec 2026 and every push was refused.
Wallets with 100+ BTC linked by shared spending are promoted to labels_auto.csv (sticky) for the tiers.
"""
import csv, datetime as dt, hashlib, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "..", "data", "whale")
DS = "bigquery-public-data.crypto_bitcoin.transactions"
WHALE_BTC = 100
MONTH_CAP_GB = 960
RUN_CAP_GB = 2.0
UTC = dt.timezone.utc
now = dt.datetime.now(UTC)


def P(n):
    return os.path.join(OUT, n)


def read_csv(n):
    if not os.path.exists(P(n)):
        return []
    with open(P(n)) as f:
        return list(csv.DictReader(f))


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


state = json.load(open(P("state.json"))) if os.path.exists(P("state.json")) else {}
month = now.strftime("%Y-%m")
if state.get("month") != month:
    state["month"], state["month_gb"] = month, 0.0

# ---------- 1. Binance taker volume (independent of BigQuery) ----------
def taker():
    rows = {r["time"]: r for r in read_csv("taker_1h.csv")}
    start = (max(int(t) for t in rows) + 3600) * 1000 if rows else int((now - dt.timedelta(days=400)).timestamp()) * 1000
    added = 0
    for _ in range(12):
        if start > now.timestamp() * 1000:
            break
        data = None
        for host in ["https://data-api.binance.vision", "https://api.binance.com"]:
            try:
                req = urllib.request.Request(f"{host}/api/v3/klines?symbol=BTCUSDT&interval=1h&startTime={start}&limit=1000",
                                             headers={"User-Agent": "market-data-whale"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read()); break
            except Exception as e:
                print("binance", host, e)
        if not data:
            break
        for k in data:
            t = int(k[0]) // 1000
            if t + 3600 <= now.timestamp():                      # closed candles only
                rows[str(t)] = {"time": str(t), "volume": k[5], "taker_buy": k[9]}
                added += 1
        start = int(data[-1][0]) + 3600 * 1000
        if len(data) < 1000:
            break
        time.sleep(0.3)
    with open(P("taker_1h.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(["time", "volume", "taker_buy"])
        for t in sorted(rows, key=int):
            w.writerow([t, rows[t]["volume"], rows[t]["taker_buy"]])
    print(f"taker: +{added} candles, {len(rows)} total")


def taker_daily():
    """BTCUSDT daily candles with taker buy volume, full history from Aug 2017 (3 calls), for the backtest."""
    rows, start = [], 1500000000000
    for _ in range(5):
        data = None
        for host in ["https://data-api.binance.vision", "https://api.binance.com"]:
            try:
                req = urllib.request.Request(f"{host}/api/v3/klines?symbol=BTCUSDT&interval=1d&startTime={start}&limit=1000",
                                             headers={"User-Agent": "market-data-whale"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read()); break
            except Exception as e:
                print("binance 1d", host, e)
        if not data:
            return
        rows += [[int(k[0]) // 1000, k[4], k[5], k[9]] for k in data if int(k[0]) // 1000 + 86400 <= now.timestamp()]
        start = int(data[-1][0]) + 86400 * 1000
        if len(data) < 1000:
            break
    with open(P("taker_1d.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(["time", "close", "volume", "taker_buy"]); w.writerows(rows)
    print(f"taker 1d: {len(rows)} days")


for fn in (taker, taker_daily):
    try:
        fn()
    except Exception as e:
        print(f"::warning::{fn.__name__} not updated:", e)

# ---------- 2. BigQuery: whale feed + exchange flows ----------
if state["month_gb"] + RUN_CAP_GB > MONTH_CAP_GB:
    print(f"::warning::Skipping BigQuery: {state['month_gb']:.1f} GB used this month (cap {MONTH_CAP_GB})")
    json.dump(state, open(P("state.json"), "w"), indent=1); sys.exit(0)

from google.cloud import bigquery
from google.oauth2 import service_account
info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])

FOLLOW_DIR = "labels_follow"
FOLLOW_SHARDS = "0123456789abcdef"
def follow_shard(a):
    return hashlib.md5(a.encode()).hexdigest()[0]
def read_follow():
    rows = []
    for k in FOLLOW_SHARDS:
        rows += read_csv(os.path.join(FOLLOW_DIR, k + ".csv"))
    if not rows:                                 # first run after the split: read the old single file
        rows = read_csv("labels_follow.csv")
    return rows
follow = {r["address"]: r for r in read_follow()}
lab = dict(follow)
lab.update({r["address"]: r for r in read_csv("labels_auto.csv")})
lab.update({r["address"]: r for r in read_csv("labels.csv")})
EXK = {"exchange", "etf", "custody"}
ex = {a: r for a, r in lab.items() if r["kind"] in EXK}
idle = {}
for r in read_csv("balances.csv"):
    if r["last_active"]:
        idle[r["address"]] = r["last_active"]

first = not os.path.exists(P("seen.json"))
# Window: from where the last run got to (newest block seen, minus 1 h for late blocks), at least 2 h, at most 26 h.
# GitHub sometimes skips scheduled runs for many hours; this closes the gap on the next run instead of losing it.
# HOURLY_SINCE (ISO time, from the workflow input) forces an earlier start for a one-off backfill.
# Overlaps are safe: transactions are de-duplicated by hash (seen.json keeps 48 h).
def window_start():
    lo, hi = now - dt.timedelta(hours=26), now - dt.timedelta(hours=2)
    if first:
        return lo
    force = os.environ.get("HOURLY_SINCE", "").strip()
    if force:
        return max(lo, dt.datetime.fromisoformat(force.replace("Z", "+00:00")))
    got = state.get("covered_to") or state.get("newest_block")
    if not got:
        return hi
    return max(lo, min(hi, dt.datetime.fromisoformat(got.replace("Z", "+00:00")) - dt.timedelta(hours=1)))


def build_sql(start):
    m0 = (start.date().replace(day=1)).isoformat()
    return f"""
SELECT `hash` AS h, block_timestamp AS ts, block_number AS bn,
  ARRAY(SELECT AS STRUCT i.addresses[SAFE_OFFSET(0)] AS a, i.value / 1e8 AS v FROM UNNEST(inputs) i) AS ins,
  ARRAY(SELECT AS STRUCT o.addresses[SAFE_OFFSET(0)] AS a, o.value / 1e8 AS v FROM UNNEST(outputs) o) AS outs
FROM `{DS}`
WHERE block_timestamp_month >= DATE '{m0}' AND block_timestamp >= TIMESTAMP '{iso(start)}'"""


start = window_start()
sql = build_sql(start)
# The exchange-wallet filter runs here, not in SQL: with ~200k follow labels the address list sent as a query
# parameter outgrew BigQuery's request size limit (HTTP 413). Bytes scanned are the same either way, since
# inputs/outputs were already read for the EXISTS checks; only the downloaded result is bigger.
cfg = bigquery.QueryJobConfig()
dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
gb = dry.total_bytes_processed / 1e9
print(f"window from {iso(start)} ({(now - start).total_seconds() / 3600:.1f} h); query will scan {gb:.3f} GB (run cap {RUN_CAP_GB})")
if gb > RUN_CAP_GB and now - start > dt.timedelta(hours=2):
    print(f"::warning::Backfill window over the run cap; falling back to the last 2 hours")
    start = now - dt.timedelta(hours=2)
    sql = build_sql(start)
    gb = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)).total_bytes_processed / 1e9
    print(f"query will scan {gb:.3f} GB")
if gb > RUN_CAP_GB:
    sys.exit(f"Refusing: {gb:.2f} GB is over the {RUN_CAP_GB} GB run cap")
job = bq.query(sql, job_config=cfg)
ex0 = frozenset(ex)                                           # labels as of query time, as the SQL filter used


def relevant(t):
    return (sum(float(o["v"] or 0) for o in t.outs) >= WHALE_BTC
            or any(x["a"] in ex0 for x in t.ins) or any(x["a"] in ex0 for x in t.outs))


txs = [t for t in job.result(timeout=600, page_size=20000) if relevant(t)]
billed = (job.total_bytes_billed or 0) / 1e9
state["month_gb"] = round(state["month_gb"] + billed, 3)
newest = max((t.ts for t in txs), default=None)

seen = json.load(open(P("seen.json"))) if os.path.exists(P("seen.json")) else {}
cut48 = (now - dt.timedelta(hours=48)).timestamp()
seen = {h: t for h, t in seen.items() if t >= cut48}
feed = json.load(open(P("feed.json"))) if os.path.exists(P("feed.json")) else []
hourly = {r["hour"]: r for r in read_csv("flows_hourly.csv")}


def name(a):
    r = ex.get(a)
    if not r:
        return None
    e = r["entity"]
    if e.startswith("follow: "):
        return e[8:]
    return "Exchange (unnamed)" if e.startswith("auto:") else e.split(" (")[0].split("-")[0]


def is_round(v):
    return abs(v * 100 - round(v * 100)) < 1e-6


def change_of(moved):
    """indexes of outputs that are the sender's own change"""
    cand = [(i, v) for i, (a, v) in enumerate(moved) if a not in ex]
    tot = sum(v for _, v in moved)
    if len(moved) >= 3:
        big = max(cand, key=lambda x: x[1], default=None)
        return {big[0]} if big and big[1] >= 0.5 * tot else set()
    if len(moved) == 2 and cand:
        (i1, v1), (i2, v2) = sorted(enumerate(v for _, v in moved), key=lambda x: -x[1])
        if moved[i1][0] not in ex and v1 >= 5 * v2 and not is_round(v1):
            return {i1}
    return set()


def follow_label(a, src, t, why):
    if a in ex:
        return
    r = {"address": a, "entity": f"follow: {name(src)}", "kind": "exchange", "seen": str(int(t)), "why": why}
    ex[a] = r; follow[a] = r


new_feed = 0
for t in sorted(txs, key=lambda x: x.ts):
    if t.h in seen:
        continue
    seen[t.h] = t.ts.timestamp()
    ins = [(x["a"], float(x["v"])) for x in t.ins if x["a"]]
    outs = [(x["a"], float(x["v"])) for x in t.outs if x["a"]]
    in_addrs = {a for a, _ in ins}
    src = next((a for a in in_addrs if a in ex), None)
    src_ex = src is not None
    if src_ex:                                                   # shared spending
        for a in in_addrs:
            follow_label(a, src, t.ts.timestamp(), "spend")
        for a in in_addrs:
            if a in follow:
                follow[a]["seen"] = str(int(t.ts.timestamp()))
    # BTC that really changes hands: outputs that are not change (back to an input address, or detected change)
    moved = [(a, v) for a, v in outs if a not in in_addrs]
    ch = change_of(moved)
    if src_ex:
        for i in ch:
            follow_label(moved[i][0], src, t.ts.timestamp(), "change")
    moved = [m for i, m in enumerate(moved) if i not in ch]
    to_ex = sum(v for a, v in moved if a in ex)
    to_other = sum(v for a, v in moved if a not in ex)
    hour = str(int(t.ts.timestamp()) // 3600 * 3600)
    h = hourly.setdefault(hour, {"hour": hour, "ex_in": 0.0, "ex_out": 0.0, "ex_net": 0.0, "whale_to_ex": 0.0, "whale_from_ex": 0.0})
    for k in ("ex_in", "ex_out", "whale_to_ex", "whale_from_ex"):
        h[k] = float(h[k])
    total = to_ex + to_other
    if not src_ex:
        h["ex_in"] += to_ex
        if total >= WHALE_BTC:
            h["whale_to_ex"] += to_ex
    else:
        h["ex_out"] += to_other
        if total >= WHALE_BTC:
            h["whale_from_ex"] += to_other
    h["ex_net"] = float(h["ex_in"]) - float(h["ex_out"])
    if total < WHALE_BTC:
        continue
    src_names = sorted({name(a) for a in in_addrs if a in ex})
    dst_names = sorted({name(a) for a, v in moved if a in ex and v >= 1})
    if src_ex and not to_other:
        kind = "internal" if set(dst_names) <= set(src_names) else "exchange"
    elif src_ex:
        kind = "outflow"
    elif to_ex >= to_other:
        kind = "inflow"
    else:
        kind = "whale"
    old = [a for a in in_addrs if a in idle and (t.ts - dt.datetime.fromisoformat(idle[a].replace("Z", "+00:00"))).days >= 365]
    btc = to_other if kind == "outflow" else to_ex if kind == "inflow" else total
    if btc < WHALE_BTC:
        continue
    feed.append({"h": t.h, "t": int(t.ts.timestamp()), "btc": round(btc, 2), "kind": kind,
                 "from": ", ".join(src_names) or "Unknown wallet",
                 "to": ", ".join(dst_names) if kind in ("inflow", "internal", "exchange") else "Unknown wallet",
                 "old": bool(old)})
    new_feed += 1

cut30 = now.timestamp() - 30 * 86400
keep = sorted((r for r in follow.values() if int(r["seen"]) >= cut30), key=lambda r: r["address"])
os.makedirs(P(FOLLOW_DIR), exist_ok=True)
parts = {k: [] for k in FOLLOW_SHARDS}
for r in keep:
    parts[follow_shard(r["address"])].append(r)
for k, rows in parts.items():
    with open(P(os.path.join(FOLLOW_DIR, k + ".csv")), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(["address", "entity", "kind", "seen", "why"])
        w.writerows([[r["address"], r["entity"], r["kind"], r["seen"], r.get("why", "")] for r in rows])
if os.path.exists(P("labels_follow.csv")):
    os.remove(P("labels_follow.csv"))          # replaced by the split files above

# Wallets holding 100+ BTC that shared spending ties to an exchange join the tier labels for good
# (labels_auto.csv is sticky), so the weekly/daily tiers count them as exchanges, not whales.
# The weaker change rule is never promoted: a big withdrawal can look like exchange change.
auto_p = P("labels_auto.csv")
auto_rows = read_csv("labels_auto.csv")
have = {r["address"] for r in auto_rows} | {r["address"] for r in read_csv("labels.csv")}
bal100 = {r["address"] for r in read_csv("balances.csv") if float(r["btc"]) >= 100}
promo = [r for r in keep if r.get("why") == "spend" and r["address"] in bal100 and r["address"] not in have]
if promo:
    for r in promo:
        auto_rows.append({"address": r["address"], "entity": "linked by shared spending: " + r["entity"][8:], "kind": "exchange"})
    with open(auto_p, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(["address", "entity", "kind"])
        w.writerows(sorted([[r["address"], r["entity"], r["kind"]] for r in auto_rows]))
    print(f"promoted {len(promo)} exchange-linked 100+ BTC wallets to the tier labels")

week_ago = now.timestamp() - 7 * 86400
feed = sorted([f for f in feed if f["t"] >= week_ago], key=lambda f: -f["t"])
json.dump(feed, open(P("feed.json"), "w"), indent=0)
json.dump(seen, open(P("seen.json"), "w"))
with open(P("flows_hourly.csv"), "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n"); w.writerow(["hour", "ex_in", "ex_out", "ex_net", "whale_to_ex", "whale_from_ex"])
    for k in sorted(hourly, key=int):
        r = hourly[k]
        w.writerow([k] + [round(float(r[c]), 4) for c in ("ex_in", "ex_out", "ex_net", "whale_to_ex", "whale_from_ex")])
state.update(hourly_run=iso(now), hourly_gb=round(billed, 4), newest_block=iso(newest) if newest else state.get("newest_block"),
             covered_to=iso(newest) if newest else state.get("covered_to"), hourly_from=iso(start),
             exchange_wallets=len(ex), follow_labels=len(keep))
json.dump(state, open(P("state.json"), "w"), indent=1)
print(f"hourly: {len(txs)} txs, {new_feed} new 100+ BTC transfers, billed {billed:.3f} GB, month {state['month_gb']:.1f} GB")
