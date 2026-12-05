"""Whale tier snapshot from Google BigQuery (bigquery-public-data.crypto_bitcoin).

python3 snapshot.py full    -> rebuild every address balance >= 10 BTC (about 430 GB, run at most monthly),
                               plus balances at each of the last 12 Mondays 00:00 UTC (tier history)
python3 snapshot.py weekly  -> apply the flows since the last cutoff (about 1 GB) and add one week

Files in data/whale/:
  balances.csv      address, btc, first_seen, last_active, approx (1 = entered from below 10 BTC, balance +-10)
  tiers_weekly.csv  week (Monday 00:00 UTC), group, btc, addresses
  dormant.csv       week, address, btc_before, spent_btc, idle_days  (10+ BTC address spends after 365+ idle days)
  state.json        cutoff of balances.csv, last run info
  labels.csv        address, entity, kind   (maintained by hand: exchange / etf / custody / gov / other)
Only single-address outputs are counted (bare multisig skipped), so a coin is never counted twice.
Labelled exchange/ETF/custody addresses are reported as their own group, not as whales.
"""
import csv, datetime as dt, json, os, sys
from google.cloud import bigquery
from google.oauth2 import service_account

MODE = sys.argv[1] if len(sys.argv) > 1 else "weekly"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "whale")
DS = "bigquery-public-data.crypto_bitcoin.transactions"
MIN_BTC = 10
LIMIT_GB = {"full": 480, "weekly": 20}
TIERS = [("large", 100, 1000), ("whale", 1000, 5000), ("mega", 5000, 10000), ("super", 10000, 10**12)]
LABEL_GROUP = {"exchange": "exchanges", "etf": "exchanges", "custody": "exchanges", "gov": "government"}

info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])
UTC = dt.timezone.utc
now = dt.datetime.now(UTC)


def monday(t):
    d = t.date() - dt.timedelta(days=t.weekday())
    return dt.datetime(d.year, d.month, d.day, tzinfo=UTC)


def run(sql, mode):
    dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    gb = dry.total_bytes_processed / 1e9
    print(f"query will scan {gb:.2f} GB (limit {LIMIT_GB[mode]})")
    if gb > LIMIT_GB[mode]:
        sys.exit(f"Refusing: {gb:.1f} GB is over the {LIMIT_GB[mode]} GB guard")
    job = bq.query(sql)
    rows = list(job.result(timeout=3 * 3600))
    return rows, round(gb, 2)


def flows(where):
    return f"""
  SELECT o.addresses[OFFSET(0)] AS a, o.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.outputs) o WHERE ARRAY_LENGTH(o.addresses) = 1 AND {where}
  UNION ALL
  SELECT i.addresses[OFFSET(0)] AS a, -i.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.inputs) i WHERE ARRAY_LENGTH(i.addresses) = 1 AND {where}"""


def load_labels():
    p = os.path.join(OUT, "labels.csv")
    if not os.path.exists(p):
        return {}
    with open(p) as f:
        return {r["address"]: r for r in csv.DictReader(f)}


def group_of(addr, btc, labels):
    lab = labels.get(addr)
    if lab:
        return LABEL_GROUP.get(lab["kind"], "other_labelled") if btc >= 100 else None
    for name, lo, hi in TIERS:
        if lo <= btc < hi:
            return name
    return None


def tier_rows(week, bal, labels):
    agg = {}
    for a, b in bal.items():
        g = group_of(a, b, labels)
        if g:
            s = agg.setdefault(g, [0.0, 0])
            s[0] += b; s[1] += 1
    order = [t[0] for t in TIERS] + ["exchanges", "government", "other_labelled"]
    return [[week, g, round(agg[g][0], 2), agg[g][1]] for g in order if g in agg]


def write_csv(name, header, rows):
    with open(os.path.join(OUT, name), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(header); w.writerows(rows)


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if t else ""


os.makedirs(OUT, exist_ok=True)
labels = load_labels()
state_p = os.path.join(OUT, "state.json")
state = json.load(open(state_p)) if os.path.exists(state_p) else {}

if MODE == "full":
    cut = monday(now)                                   # balances as of the latest Monday 00:00 UTC
    weeks = [cut - dt.timedelta(weeks=k) for k in range(12, -1, -1)]   # 13 Mondays, oldest first
    cols = ",\n".join(f"  SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) / 1e8 AS b{k}" for k, w in enumerate(weeks))
    big = " OR ".join(f"SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) >= {MIN_BTC}e8" for w in weeks)
    sql = f"""WITH f AS ({flows("TRUE")})
SELECT a,
{cols},
  MIN(ts) AS first_seen,
  MAX(IF(ts < TIMESTAMP '{iso(cut)}', ts, NULL)) AS last_active
FROM f GROUP BY a
HAVING {big}"""
    rows, gb = run(sql, "full")
    hist = []
    for k, w in enumerate(weeks):
        bal = {r.a: float(r[f"b{k}"]) for r in rows if float(r[f"b{k}"]) >= MIN_BTC}
        hist += tier_rows(w.date().isoformat(), bal, labels)
    last = len(weeks) - 1
    keep = sorted((r for r in rows if float(r[f"b{last}"]) >= MIN_BTC), key=lambda r: r.a)
    write_csv("balances.csv", ["address", "btc", "first_seen", "last_active", "approx"],
              [[r.a, f"{float(r[f'b{last}']):.8f}".rstrip("0").rstrip("."), iso(r.first_seen), iso(r.last_active), 0] for r in keep])
    write_csv("tiers_weekly.csv", ["week", "group", "btc", "addresses"], hist)
    if not os.path.exists(os.path.join(OUT, "dormant.csv")):
        write_csv("dormant.csv", ["week", "address", "btc_before", "spent_btc", "idle_days"], [])
    state.update(cutoff=iso(cut), full_run=iso(now), full_gb=gb, addresses=len(keep))
    print(f"full: {len(rows)} rows, {len(keep)} addresses >= {MIN_BTC} BTC at {iso(cut)}, {gb} GB")

else:
    old = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00"))
    cut = monday(now)
    if cut <= old:
        print("Already up to date for", iso(old)); sys.exit(0)
    m0 = old.date().replace(day=1).isoformat()
    where = f"t.block_timestamp_month >= DATE '{m0}' AND t.block_timestamp >= TIMESTAMP '{iso(old)}' AND t.block_timestamp < TIMESTAMP '{iso(cut)}'"
    sql = f"""WITH f AS ({flows(where)})
SELECT a, SUM(v) / 1e8 AS d, SUM(IF(v < 0, -v, 0)) / 1e8 AS spent, MIN(IF(v < 0, ts, NULL)) AS first_spend, MAX(ts) AS last_ts
FROM f GROUP BY a"""
    rows, gb = run(sql, "weekly")
    with open(os.path.join(OUT, "balances.csv")) as f:
        bal = {r["address"]: r for r in csv.DictReader(f)}
    week = cut.date().isoformat()
    dorm = []
    for r in rows:
        d = float(r.d)
        b = bal.get(r.a)
        if b:
            la = b["last_active"]
            if r.first_spend and la:
                idle = (r.first_spend - dt.datetime.fromisoformat(la.replace("Z", "+00:00"))).days
                if idle >= 365:
                    dorm.append([week, r.a, b["btc"], round(float(r.spent), 4), idle])
            b["btc"] = str(round(float(b["btc"]) + d, 8))
            b["last_active"] = iso(r.last_ts)
        elif d >= MIN_BTC:
            bal[r.a] = {"address": r.a, "btc": str(round(d, 8)), "first_seen": iso(r.last_ts), "last_active": iso(r.last_ts), "approx": 1}
    keep = {a: b for a, b in bal.items() if float(b["btc"]) >= MIN_BTC}
    write_csv("balances.csv", ["address", "btc", "first_seen", "last_active", "approx"],
              [[a, keep[a]["btc"], keep[a]["first_seen"], keep[a]["last_active"], keep[a]["approx"]] for a in sorted(keep)])
    with open(os.path.join(OUT, "tiers_weekly.csv"), "a", newline="") as f:
        csv.writer(f, lineterminator="\n").writerows(tier_rows(week, {a: float(b["btc"]) for a, b in keep.items()}, labels))
    with open(os.path.join(OUT, "dormant.csv"), "a", newline="") as f:
        csv.writer(f, lineterminator="\n").writerows(dorm)
    state.update(cutoff=iso(cut), weekly_run=iso(now), weekly_gb=gb, addresses=len(keep))
    print(f"weekly {week}: {len(rows)} active addresses, {len(keep)} kept, {len(dorm)} dormant wake-ups, {gb} GB")

json.dump(state, open(state_p, "w"), indent=1)
