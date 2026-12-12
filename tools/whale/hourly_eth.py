"""Hourly ETH whale feed, exchange flows and Binance ETHUSDT taker volume (runs right after hourly.py).

One BigQuery query over the last 2 hours of Ethereum transactions (~0.03 GB; the first run looks back 26 h):
plain ETH transfers of 1,000+ ETH, plus every ETH transfer to or from a labelled exchange wallet.
Not covered (cost): ETH moved inside contract calls (traces: ~0.3 GB/hour), and tokens such as WETH or stETH.

Files in data/whale/eth/:
  labels.csv         address, entity, kind   (by hand: Etherscan name tags; kind exchange / etf / custody / staking /
                     bridge / contract / gov / other / holder). Exchanges = exchange, etf, custody.
  feed.json          last 7 days of 1,000+ ETH transfers: outflow (exchange -> unknown), inflow (unknown -> exchange),
                     internal (exchange -> same exchange), exchange (exchange -> other exchange), whale (unknown -> unknown);
                     from/to name the labelled side (staking, bridge, contract ... shown by name)
  flows_hourly.csv   hour, ex_in, ex_out, ex_net, whale_to_ex, whale_from_ex   (ETH)
  taker_1h.csv       time, volume, taker_buy   (ETHUSDT 1H)
  taker_1d.csv       time, close, volume, taker_buy   (ETHUSDT daily since Aug 2017, rewritten each run)
  seen.json          hashes counted in the last 48 hours
Shares data/whale/state.json month/month_gb with the BTC jobs (one 1 TB allowance); skips BigQuery above 960 GB.
"""
import csv, datetime as dt, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
W = os.path.join(HERE, "..", "..", "data", "whale")
OUT = os.path.join(W, "eth")
DS = "bigquery-public-data.crypto_ethereum.transactions"
WHALE = 1000
MONTH_CAP_GB, RUN_CAP_GB = 960, 1.0
UTC = dt.timezone.utc
now = dt.datetime.now(UTC)
os.makedirs(OUT, exist_ok=True)


def P(n):
    return os.path.join(OUT, n)


def read_csv(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return list(csv.DictReader(f))


def write_csv(p, header, rows):
    with open(p, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(header); w.writerows(rows)


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def klines(symbol, interval, start):
    for host in ["https://data-api.binance.vision", "https://api.binance.com"]:
        try:
            req = urllib.request.Request(f"{host}/api/v3/klines?symbol={symbol}&interval={interval}&startTime={start}&limit=1000",
                                         headers={"User-Agent": "market-data-whale"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:
            print("binance", host, e)
    return None


def taker():
    rows = {r["time"]: r for r in read_csv(P("taker_1h.csv"))}
    start = (max(int(t) for t in rows) + 3600) * 1000 if rows else int((now - dt.timedelta(days=400)).timestamp()) * 1000
    for _ in range(12):
        if start > now.timestamp() * 1000:
            break
        data = klines("ETHUSDT", "1h", start)
        if not data:
            break
        for k in data:
            t = int(k[0]) // 1000
            if t + 3600 <= now.timestamp():
                rows[str(t)] = {"time": str(t), "volume": k[5], "taker_buy": k[9]}
        start = int(data[-1][0]) + 3600 * 1000
        if len(data) < 1000:
            break
        time.sleep(0.3)
    write_csv(P("taker_1h.csv"), ["time", "volume", "taker_buy"], [[t, rows[t]["volume"], rows[t]["taker_buy"]] for t in sorted(rows, key=int)])
    rows_d, start = [], 1500000000000
    for _ in range(5):
        data = klines("ETHUSDT", "1d", start)
        if not data:
            break
        rows_d += [[int(k[0]) // 1000, k[4], k[5], k[9]] for k in data if int(k[0]) // 1000 + 86400 <= now.timestamp()]
        start = int(data[-1][0]) + 86400 * 1000
        if len(data) < 1000:
            break
    if rows_d:
        write_csv(P("taker_1d.csv"), ["time", "close", "volume", "taker_buy"], rows_d)
    print(f"eth taker: {len(rows)} hours, {len(rows_d)} days")


try:
    taker()
except Exception as e:
    print("::warning::ETH taker volume not updated:", e)

state = json.load(open(os.path.join(W, "state.json"))) if os.path.exists(os.path.join(W, "state.json")) else {}
month = now.strftime("%Y-%m")
if state.get("month") != month:
    state["month"], state["month_gb"] = month, 0.0
if state["month_gb"] + RUN_CAP_GB > MONTH_CAP_GB:
    print(f"::warning::Skipping ETH BigQuery: {state['month_gb']:.1f} GB used this month (cap {MONTH_CAP_GB})")
    sys.exit(0)

from google.cloud import bigquery
from google.oauth2 import service_account
info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])

lab = {r["address"].lower(): r for r in read_csv(P("labels.csv"))}
EXK = {"exchange", "etf", "custody"}
ex = {a: r for a, r in lab.items() if r["kind"] in EXK}
first = not os.path.exists(P("seen.json"))
# Same gap-closing window as hourly.py: from the last run's newest block minus 1 h, at least 2 h, at most 26 h.
lo, hi = now - dt.timedelta(hours=26), now - dt.timedelta(hours=2)
force = os.environ.get("HOURLY_SINCE", "").strip()
got = state.get("eth_covered_to") or state.get("eth_newest_block")
if first:
    start = lo
elif force:
    start = max(lo, dt.datetime.fromisoformat(force.replace("Z", "+00:00")))
elif got:
    start = max(lo, min(hi, dt.datetime.fromisoformat(got.replace("Z", "+00:00")) - dt.timedelta(hours=1)))
else:
    start = hi
sql = f"""
SELECT `hash` AS h, block_timestamp AS ts, LOWER(from_address) AS f, LOWER(to_address) AS t, value / 1e18 AS eth
FROM `{DS}`
WHERE block_timestamp >= TIMESTAMP '{iso(start)}' AND receipt_status = 1 AND value > 0
  AND (value >= {WHALE} * 1e18 OR LOWER(from_address) IN UNNEST(@ex) OR LOWER(to_address) IN UNNEST(@ex))"""
params = [bigquery.ArrayQueryParameter("ex", "STRING", sorted(ex))]
gb = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False, query_parameters=params)).total_bytes_processed / 1e9
print(f"eth query will scan {gb:.3f} GB (run cap {RUN_CAP_GB})")
if gb > RUN_CAP_GB:
    sys.exit(f"Refusing: {gb:.2f} GB is over the {RUN_CAP_GB} GB run cap")
job = bq.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))
txs = list(job.result(timeout=600))
billed = (job.total_bytes_billed or 0) / 1e9
state["month_gb"] = round(state["month_gb"] + billed, 3)
newest = max((x.ts for x in txs), default=None)

seen = json.load(open(P("seen.json"))) if os.path.exists(P("seen.json")) else {}
seen = {h: t for h, t in seen.items() if t >= now.timestamp() - 48 * 3600}
feed = json.load(open(P("feed.json"))) if os.path.exists(P("feed.json")) else []
hourly = {r["hour"]: r for r in read_csv(P("flows_hourly.csv"))}


def name(a):
    r = lab.get(a)
    return r["entity"].split(" (")[0] if r else None


new = 0
for x in sorted(txs, key=lambda x: x.ts):
    if x.h in seen:
        continue
    seen[x.h] = x.ts.timestamp()
    v = float(x.eth)
    fe, te = x.f in ex, (x.t or "") in ex
    hour = str(int(x.ts.timestamp()) // 3600 * 3600)
    h = hourly.setdefault(hour, {"hour": hour, "ex_in": 0.0, "ex_out": 0.0, "ex_net": 0.0, "whale_to_ex": 0.0, "whale_from_ex": 0.0})
    for k in ("ex_in", "ex_out", "whale_to_ex", "whale_from_ex"):
        h[k] = float(h[k])
    if te and not fe:
        h["ex_in"] += v
        if v >= WHALE:
            h["whale_to_ex"] += v
    elif fe and not te:
        h["ex_out"] += v
        if v >= WHALE:
            h["whale_from_ex"] += v
    h["ex_net"] = h["ex_in"] - h["ex_out"]
    if v < WHALE:
        continue
    if fe and te:
        kind = "internal" if name(x.f) == name(x.t) else "exchange"
    elif fe:
        kind = "outflow"
    elif te:
        kind = "inflow"
    else:
        kind = "whale"
    feed.append({"h": x.h, "t": int(x.ts.timestamp()), "btc": round(v, 2), "kind": kind,
                 "from": name(x.f) or "Unknown wallet", "to": name(x.t or "") or "Unknown wallet", "old": False})
    new += 1

feed = sorted([f for f in feed if f["t"] >= now.timestamp() - 7 * 86400], key=lambda f: -f["t"])
json.dump(feed, open(P("feed.json"), "w"), indent=0)
json.dump(seen, open(P("seen.json"), "w"))
write_csv(P("flows_hourly.csv"), ["hour", "ex_in", "ex_out", "ex_net", "whale_to_ex", "whale_from_ex"],
          [[k] + [round(float(hourly[k][c]), 4) for c in ("ex_in", "ex_out", "ex_net", "whale_to_ex", "whale_from_ex")] for k in sorted(hourly, key=int)])
state.update(eth_hourly_run=iso(now), eth_hourly_gb=round(billed, 4), eth_newest_block=iso(newest) if newest else state.get("eth_newest_block"),
             eth_exchange_wallets=len(ex))
json.dump(state, open(os.path.join(W, "state.json"), "w"), indent=1)
if not os.path.exists(P("labels.csv")):
    write_csv(P("labels.csv"), ["address", "entity", "kind"], [])
print(f"eth hourly: {len(txs)} txs, {new} new 1,000+ ETH transfers, billed {billed:.3f} GB, month {state['month_gb']:.1f} GB")
