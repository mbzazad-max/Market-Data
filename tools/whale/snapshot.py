"""Whale tier snapshot from Google BigQuery (bigquery-public-data.crypto_bitcoin).

python3 snapshot.py full    -> rebuild every address balance >= 10 BTC (about 440 GB, run at most monthly),
                               plus balances at each of the last 12 Mondays 00:00 UTC (tier history)
python3 snapshot.py weekly  -> apply the flows since the last cutoff (about 1 GB) and add one week
python3 snapshot.py retier  -> no BigQuery: rebuild tiers_weekly.csv from balances_weekly.csv + labels
                               (run after editing labels.csv)

Files in data/whale/:
  balances.csv         address, btc, first_seen, last_active, approx, n_in, n_out, days
                       approx 1 = entered from below 10 BTC (balance +-10); n_in = received outputs of 0.1+ BTC,
                       n_out = spends, days = days with any activity (dust under 0.1 BTC is ignored for n_in)
  balances_weekly.csv  week, address, btc   (every address holding 100+ BTC at that Monday 00:00 UTC)
  tiers_weekly.csv     week, group, btc, addresses
  dormant.csv          week, address, btc_before, spent_btc, idle_days
  labels.csv           address, entity, kind   (by hand: exchange / etf / custody / gov / other) - wins over auto
  labels_auto.csv      address, entity, kind   (behaviour rule, rebuilt every run)
  state.json           cutoff of balances.csv, last run info
Behaviour rule (auto): an address with 100+ BTC that received 300+ outputs of 0.1+ BTC, or was active on
150+ separate days, is treated as an exchange/custody wallet. Individual holders rarely do either.
Only single-address outputs are counted (bare multisig skipped), so a coin is never counted twice.
"""
import csv, datetime as dt, json, os, sys

MODE = sys.argv[1] if len(sys.argv) > 1 else "weekly"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "whale")
DS = "bigquery-public-data.crypto_bitcoin.transactions"
MIN_BTC = 10
AUTO_N_IN, AUTO_DAYS = 300, 150
LIMIT_GB = {"full": 480, "weekly": 20}
TIERS = [("large", 100, 1000), ("whale", 1000, 5000), ("mega", 5000, 10000), ("super", 10000, 10**12)]
LABEL_GROUP = {"exchange": "exchanges", "etf": "exchanges", "custody": "exchanges", "gov": "government"}
GROUPS = [t[0] for t in TIERS] + ["exchanges", "government", "other_labelled"]
UTC = dt.timezone.utc
now = dt.datetime.now(UTC)
os.makedirs(OUT, exist_ok=True)


def P(name):
    return os.path.join(OUT, name)


def monday(t):
    d = t.date() - dt.timedelta(days=t.weekday())
    return dt.datetime(d.year, d.month, d.day, tzinfo=UTC)


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if t else ""


def read_csv(name):
    if not os.path.exists(P(name)):
        return []
    with open(P(name)) as f:
        return list(csv.DictReader(f))


def write_csv(name, header, rows):
    with open(P(name), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(header); w.writerows(rows)


def append_csv(name, header, rows):
    new = not os.path.exists(P(name))
    with open(P(name), "a", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(header)
        w.writerows(rows)


def auto_labels(bal):
    """bal: address -> dict with btc, n_in, days (current values)."""
    rows = []
    for a, b in bal.items():
        if float(b["btc"]) >= 100 and (int(b.get("n_in") or 0) >= AUTO_N_IN or int(b.get("days") or 0) >= AUTO_DAYS):
            rows.append([a, f"auto: {b.get('n_in')} deposits, {b.get('days')} active days", "exchange"])
    write_csv("labels_auto.csv", ["address", "entity", "kind"], sorted(rows))


def labels():
    lab = {r["address"]: r for r in read_csv("labels_auto.csv")}
    lab.update({r["address"]: r for r in read_csv("labels.csv")})      # hand labels win
    return lab


def group_of(addr, btc, lab):
    if btc < 100:
        return None
    if addr in lab:
        return LABEL_GROUP.get(lab[addr]["kind"], "other_labelled")
    for name, lo, hi in TIERS:
        if lo <= btc < hi:
            return name
    return None


def tier_rows(week, bal, lab):
    agg = {}
    for a, b in bal.items():
        g = group_of(a, b, lab)
        if g:
            s = agg.setdefault(g, [0.0, 0]); s[0] += b; s[1] += 1
    return [[week, g, round(agg[g][0], 2), agg[g][1]] for g in GROUPS if g in agg]


def retier():
    lab = labels()
    by_week = {}
    for r in read_csv("balances_weekly.csv"):
        by_week.setdefault(r["week"], {})[r["address"]] = float(r["btc"])
    rows = []
    for w in sorted(by_week):
        rows += tier_rows(w, by_week[w], lab)
    write_csv("tiers_weekly.csv", ["week", "group", "btc", "addresses"], rows)
    print(f"retier: {len(by_week)} weeks, {len(lab)} labelled addresses")


if MODE == "retier":
    retier(); sys.exit(0)

from google.cloud import bigquery
from google.oauth2 import service_account
info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])
state = json.load(open(P("state.json"))) if os.path.exists(P("state.json")) else {}


def run(sql, mode):
    dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    gb = dry.total_bytes_processed / 1e9
    print(f"query will scan {gb:.2f} GB (limit {LIMIT_GB[mode]})")
    if gb > LIMIT_GB[mode]:
        sys.exit(f"Refusing: {gb:.1f} GB is over the {LIMIT_GB[mode]} GB guard")
    return list(bq.query(sql).result(timeout=3 * 3600)), round(gb, 2)


def flows(where):
    return f"""
  SELECT o.addresses[OFFSET(0)] AS a, o.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.outputs) o WHERE ARRAY_LENGTH(o.addresses) = 1 AND {where}
  UNION ALL
  SELECT i.addresses[OFFSET(0)] AS a, -i.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.inputs) i WHERE ARRAY_LENGTH(i.addresses) = 1 AND {where}"""


ACT = "COUNTIF(v >= 1e7) AS n_in, COUNTIF(v < 0) AS n_out, COUNT(DISTINCT DATE(ts)) AS days"
HDR = ["address", "btc", "first_seen", "last_active", "approx", "n_in", "n_out", "days"]

if MODE == "full":
    cut = monday(now)
    weeks = [cut - dt.timedelta(weeks=k) for k in range(12, -1, -1)]
    cols = ",\n".join(f"  SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) / 1e8 AS b{k}" for k, w in enumerate(weeks))
    big = " OR ".join(f"SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) >= {MIN_BTC}e8" for w in weeks)
    c = f"TIMESTAMP '{iso(cut)}'"
    sql = f"""WITH f AS ({flows("TRUE")})
SELECT a,
{cols},
  MIN(ts) AS first_seen,
  MAX(IF(ts < {c}, ts, NULL)) AS last_active,
  COUNTIF(v >= 1e7 AND ts < {c}) AS n_in, COUNTIF(v < 0 AND ts < {c}) AS n_out,
  COUNT(DISTINCT IF(ts < {c}, DATE(ts), NULL)) AS days
FROM f GROUP BY a HAVING {big}"""
    rows, gb = run(sql, "full")
    last = len(weeks) - 1
    bal = {}
    for r in rows:
        b = float(r[f"b{last}"])
        if b >= MIN_BTC:
            bal[r.a] = {"btc": f"{b:.8f}".rstrip("0").rstrip("."), "first_seen": iso(r.first_seen),
                        "last_active": iso(r.last_active), "approx": 0,
                        "n_in": r.n_in or 0, "n_out": r.n_out or 0, "days": r.days or 0}
    write_csv("balances.csv", HDR, [[a] + [bal[a][k] for k in HDR[1:]] for a in sorted(bal)])
    auto_labels(bal)
    wk = []
    for k, w in enumerate(weeks):
        wk += [[w.date().isoformat(), r.a, round(float(r[f"b{k}"]), 4)] for r in rows if float(r[f"b{k}"]) >= 100]
    write_csv("balances_weekly.csv", ["week", "address", "btc"], wk)
    if not os.path.exists(P("dormant.csv")):
        write_csv("dormant.csv", ["week", "address", "btc_before", "spent_btc", "idle_days"], [])
    retier()
    state.update(cutoff=iso(cut), full_run=iso(now), full_gb=gb, addresses=len(bal))
    print(f"full: {len(rows)} rows, {len(bal)} addresses >= {MIN_BTC} BTC at {iso(cut)}, {gb} GB")

else:
    old = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00"))
    cut = monday(now)
    if cut <= old:
        print("Already up to date for", iso(old)); sys.exit(0)
    m0 = old.date().replace(day=1).isoformat()
    where = (f"t.block_timestamp_month >= DATE '{m0}' AND t.block_timestamp >= TIMESTAMP '{iso(old)}' "
             f"AND t.block_timestamp < TIMESTAMP '{iso(cut)}'")
    sql = f"""WITH f AS ({flows(where)})
SELECT a, SUM(v) / 1e8 AS d, SUM(IF(v < 0, -v, 0)) / 1e8 AS spent, MIN(IF(v < 0, ts, NULL)) AS first_spend,
  MAX(ts) AS last_ts, {ACT}
FROM f GROUP BY a"""
    rows, gb = run(sql, "weekly")
    bal = {r["address"]: r for r in read_csv("balances.csv")}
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
            for k in ("n_in", "n_out", "days"):
                b[k] = int(b.get(k) or 0) + int(r[k] or 0)
        elif d >= MIN_BTC:
            bal[r.a] = {"address": r.a, "btc": str(round(d, 8)), "first_seen": iso(r.last_ts),
                        "last_active": iso(r.last_ts), "approx": 1, "n_in": r.n_in, "n_out": r.n_out, "days": r.days}
    keep = {a: b for a, b in bal.items() if float(b["btc"]) >= MIN_BTC}
    write_csv("balances.csv", HDR, [[a] + [keep[a].get(k, "") for k in HDR[1:]] for a in sorted(keep)])
    auto_labels(keep)
    append_csv("balances_weekly.csv", ["week", "address", "btc"],
               [[week, a, round(float(b["btc"]), 4)] for a, b in sorted(keep.items()) if float(b["btc"]) >= 100])
    append_csv("dormant.csv", ["week", "address", "btc_before", "spent_btc", "idle_days"], dorm)
    retier()
    state.update(cutoff=iso(cut), weekly_run=iso(now), weekly_gb=gb, addresses=len(keep))
    print(f"weekly {week}: {len(rows)} active addresses, {len(keep)} kept, {len(dorm)} dormant wake-ups, {gb} GB")

json.dump(state, open(P("state.json"), "w"), indent=1)
