"""Whale tier snapshot from Google BigQuery (bigquery-public-data.crypto_bitcoin).

python3 snapshot.py full    -> rebuild every address balance >= 10 BTC (about 440 GB, run at most monthly),
                               plus balances at each of the last 156 Mondays 00:00 UTC (3-year tier history, WEEKS_BACK)
python3 snapshot.py daily   -> bring balances forward to today 00:00 UTC, one day at a time (~0.15 GB a day);
                               every day adds tiers_daily.csv rows, Mondays also balances_weekly/tiers_weekly
python3 snapshot.py weekly  -> the same, up to the latest Monday only
python3 snapshot.py dailyback -> one-off: tier totals for the last DAYS_BACK (37) days, rebuilt backwards
python3 snapshot.py recent  -> last 13 weeks only (~15 GB): 90-day activity per address (for the behaviour
                               labels) and balances_weekly.csv rebuilt backwards from balances.csv
python3 snapshot.py hist    -> older weeks only: exact 100+ BTC balances at every Monday from HIST_FROM (2021-01-04) up to the
                               first week already held, plus labels_hist.csv (exchange-like wallets of those years).
                               Reads only the months before that week. hist_dry prints the scan size (free).
python3 snapshot.py retier  -> no BigQuery: rebuild tiers_weekly.csv from balances_weekly.csv + labels
                               (run after editing labels.csv)

Files in data/whale/:
  balances.csv         address, btc, first_seen, last_active, approx, n_in_90, days_90
                       approx 1 = entered from below 10 BTC (balance +-10); n_in_90 = received outputs of 0.1+ BTC
                       in the 90 days to the cutoff (dust ignored), days_90 = days with activity in those 90 days
  balances_weekly.csv  week, address, btc   (every address holding 100+ BTC at that Monday 00:00 UTC, recent weeks)
  history/balances_weekly_YYYY.csv.gz   the same for older weeks (written by full; retier reads both)
  tiers_weekly.csv     week, group, btc, addresses
  tiers_daily.csv      day, group, btc, addresses   (each day 00:00 UTC; from 30 Oct 2026, rebuilt backwards before 6 Dec)
  dormant.csv          week, address, btc_before, spent_btc, idle_days
  labels.csv           address, entity, kind   (by hand: exchange / etf / custody / gov / other / holder) - wins over auto;
                       holder = known individual, kept in the whale tiers
  labels_auto.csv      address, entity, kind   (behaviour rule, rebuilt every run)
  labels_hist.csv      address, entity, kind   (same behaviour rule, run on each quarter of the hist years; weakest label)
  state.json           cutoff of balances.csv, last run info
Behaviour rule (auto): an address with 100+ BTC that in the last 90 days received AUTO_N_IN+ outputs of
0.1+ BTC, or was active on AUTO_DAYS+ separate days, is treated as an exchange/custody wallet.
Only single-address outputs are counted (bare multisig skipped), so a coin is never counted twice.
"""
import csv, datetime as dt, gzip, json, os, sys

MODE = sys.argv[1] if len(sys.argv) > 1 else "weekly"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "whale")
DS = "bigquery-public-data.crypto_bitcoin.transactions"
MIN_BTC = 10
AUTO_N_IN, AUTO_DAYS = 50, 20
LIMIT_GB = {"full": 480, "hist": 480, "weekly": 20, "recent": 40}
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
    """bal: address -> dict with btc, n_in_90, days_90 (current values).
    Sticky: a wallet once marked exchange-like keeps the label, so its past moves never turn into whale moves
    when its balance or activity later drops."""
    rows = [[r["address"], r["entity"], r["kind"]] for r in read_csv("labels_auto.csv")]
    have = {r[0] for r in rows}
    for a, b in bal.items():
        n, d = int(b.get("n_in_90") or 0), int(b.get("days_90") or 0)
        if a not in have and float(b["btc"]) >= 100 and (n >= AUTO_N_IN or d >= AUTO_DAYS):
            rows.append([a, f"auto: {n} deposits, {d} active days in 90 days", "exchange"])
    write_csv("labels_auto.csv", ["address", "entity", "kind"], sorted(rows))


def labels():
    lab = {r["address"]: r for r in read_csv("labels_hist.csv")}
    lab.update({r["address"]: r for r in read_csv("labels_auto.csv")})
    lab.update({r["address"]: r for r in read_csv("labels.csv")})      # hand labels win
    return lab


def group_of(addr, btc, lab):
    if btc < 100:
        return None
    if addr in lab and lab[addr]["kind"] != "holder":                  # holder = known individual, stays a whale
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


HIST = os.path.join(OUT, "history")        # balances_weekly_YYYY.csv.gz: weeks older than the ones in balances_weekly.csv


def read_hist():
    rows = []
    if os.path.isdir(HIST):
        for n in sorted(os.listdir(HIST)):
            if n.startswith("balances_weekly_") and n.endswith(".csv.gz"):
                with gzip.open(os.path.join(HIST, n), "rt", newline="") as f:
                    rows += list(csv.DictReader(f))
    return rows


def write_hist(by_year):
    os.makedirs(HIST, exist_ok=True)
    for y, pts in by_year.items():
        with gzip.open(os.path.join(HIST, f"balances_weekly_{y}.csv.gz"), "wt", newline="") as f:
            wr = csv.writer(f, lineterminator="\n"); wr.writerow(["week", "address", "btc"])
            wr.writerows(sorted(pts, key=lambda p: (p[0], p[1])))


def retier():
    lab = labels()
    by_week = {}
    recent = read_csv("balances_weekly.csv")
    have = {r["week"] for r in recent}
    for r in read_hist():                                              # long history (full run), recent file wins
        if r["week"] not in have:
            by_week.setdefault(r["week"], {})[r["address"]] = float(r["btc"])
    for r in recent:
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
    job = bq.query(sql)
    rows = list(job.result(timeout=3 * 3600))
    m = now.strftime("%Y-%m")
    if state.get("month") != m:
        state["month"], state["month_gb"] = m, 0.0
    state["month_gb"] = round(state.get("month_gb", 0) + (job.total_bytes_billed or 0) / 1e9, 3)   # free allowance: 1 TB a month
    return rows, round(gb, 2)


def flows(where):
    return f"""
  SELECT o.addresses[OFFSET(0)] AS a, o.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.outputs) o WHERE ARRAY_LENGTH(o.addresses) = 1 AND {where}
  UNION ALL
  SELECT i.addresses[OFFSET(0)] AS a, -i.value AS v, t.block_timestamp AS ts
  FROM `{DS}` t, UNNEST(t.inputs) i WHERE ARRAY_LENGTH(i.addresses) = 1 AND {where}"""


HDR = ["address", "btc", "first_seen", "last_active", "approx", "n_in_90", "days_90"]

if MODE in ("full", "full_dry"):
    # Exact balances at the current cutoff (so the daily job carries on from it) and at every Monday 00:00 UTC
    # for the last WEEKS_BACK weeks (default 156 = 3 years of whale-tier history). Same scan as before (~440 GB):
    # the extra weeks only add aggregate columns. Weeks stay in BigQuery as an array of 100+ BTC points only.
    WEEKS_BACK = int(os.environ.get("WEEKS_BACK", "156"))
    KEEP_RECENT = 13                                                   # Mondays kept in balances_weekly.csv
    cut = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00")) if state.get("cutoff") else monday(now)
    mon = [monday(cut) - dt.timedelta(weeks=k) for k in range(WEEKS_BACK, -1, -1)]
    c = f"TIMESTAMP '{iso(cut)}'"
    bcols = ",\n".join(f"  SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) AS w{k}" for k, w in enumerate(mon))
    big = " OR ".join([f"SUM(IF(ts < {c}, v, 0)) >= {MIN_BTC}e8"] +
                      [f"SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) >= 100e8" for w in mon])
    arr = ",\n    ".join(f"STRUCT({k} AS k, w{k} AS b)" for k in range(len(mon)))
    sql = f"""WITH f AS ({flows("TRUE")}),
g AS (
SELECT a,
  SUM(IF(ts < {c}, v, 0)) AS bcut,
{bcols},
  MIN(ts) AS first_seen,
  MAX(IF(ts < {c}, ts, NULL)) AS last_active,
  COUNTIF(v >= 1e7 AND ts < {c} AND ts >= TIMESTAMP_SUB({c}, INTERVAL 90 DAY)) AS n_in_90,
  COUNT(DISTINCT IF(ts < {c} AND ts >= TIMESTAMP_SUB({c}, INTERVAL 90 DAY), DATE(ts), NULL)) AS days_90
FROM f GROUP BY a HAVING {big})
SELECT a, bcut / 1e8 AS bcut, first_seen, last_active, n_in_90, days_90,
  ARRAY(SELECT AS STRUCT x.k, x.b / 1e8 AS b FROM UNNEST([
    {arr}
  ]) x WHERE x.b >= 100e8) AS wk
FROM g"""
    if os.environ.get("DRY_ONLY") or MODE == "full_dry":
        dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
        gb = dry.total_bytes_processed / 1e9
        print(f"full_dry: {len(mon)} Mondays from {mon[0].date()} to cutoff {iso(cut)}; query would scan {gb:.2f} GB "
              f"(guard {LIMIT_GB['full']}); this month so far {state.get('month_gb')} GB")
        sys.exit(0)
    rows, gb = run(sql, "full")
    bal = {}
    for r in rows:
        b = float(r.bcut)
        if b >= MIN_BTC:
            bal[r.a] = {"btc": f"{b:.8f}".rstrip("0").rstrip("."), "first_seen": iso(r.first_seen),
                        "last_active": iso(r.last_active), "approx": 0,
                        "n_in_90": r.n_in_90 or 0, "days_90": r.days_90 or 0}
    write_csv("balances.csv", HDR, [[a] + [bal[a][k] for k in HDR[1:]] for a in sorted(bal)])
    auto_labels(bal)
    by_k = {}
    for r in rows:
        for p in r.wk:
            by_k.setdefault(p["k"], []).append([r.a, round(float(p["b"]), 4)])
    recent_k = set(range(len(mon) - KEEP_RECENT, len(mon)))
    wk, hist = [], {}
    for k, w in enumerate(mon):
        day = w.date().isoformat()
        pts = [[day] + x for x in sorted(by_k.get(k, []))]
        if k in recent_k:
            wk += pts
        else:
            hist.setdefault(w.year, []).extend(pts)
    write_csv("balances_weekly.csv", ["week", "address", "btc"], wk)
    os.makedirs(HIST, exist_ok=True)
    first = mon[0].date().isoformat()                                  # weeks before this run's window are kept
    for r in read_hist():
        if r["week"] < first:
            hist.setdefault(int(r["week"][:4]), []).append([r["week"], r["address"], r["btc"]])
    write_hist(hist)
    # the cutoff day's daily tier row now comes from the exact balances
    lab = labels()
    cday = cut.date().isoformat()
    td = [[r["day"], r["group"], r["btc"], r["addresses"]] for r in read_csv("tiers_daily.csv") if r["day"] != cday]
    td += tier_rows(cday, {a: float(v["btc"]) for a, v in bal.items()}, lab)
    write_csv("tiers_daily.csv", ["day", "group", "btc", "addresses"], sorted(td, key=lambda r: (r[0], GROUPS.index(r[1]))))
    if not os.path.exists(P("dormant.csv")):
        write_csv("dormant.csv", ["week", "address", "btc_before", "spent_btc", "idle_days"], [])
    retier()
    state.update(cutoff=iso(cut), full_run=iso(now), full_gb=gb, addresses=len(bal),
                 full_weeks=len(mon), full_from=mon[0].date().isoformat())
    print(f"full: {len(rows)} rows, {len(bal)} addresses >= {MIN_BTC} BTC at {iso(cut)}, "
          f"{len(mon)} Mondays from {mon[0].date()}, {gb} GB")

elif MODE in ("hist", "hist_dry"):
    # Weeks before the ones already held. Coins move only forward in time, so a balance at a Monday needs every
    # transaction before it and none after: months from the first held week onwards are not read (not billed).
    start = dt.datetime.fromisoformat(os.environ.get("HIST_FROM") or "2021-01-04").replace(tzinfo=UTC)
    held = min(r["week"] for r in read_csv("tiers_weekly.csv"))
    end = dt.datetime.fromisoformat(held).replace(tzinfo=UTC)
    if start.weekday() or start >= end:
        sys.exit(f"HIST_FROM must be a Monday before {held}")
    mon = []
    while start < end:
        mon.append(start); start += dt.timedelta(weeks=1)
    qs = sorted({dt.datetime(w.year, 3 * ((w.month - 1) // 3) + 1, 1, tzinfo=UTC) for w in mon})
    qe = qs[1:] + [end]
    where = f"t.block_timestamp_month <= DATE '{end.date().replace(day=1)}' AND t.block_timestamp < TIMESTAMP '{iso(end)}'"
    bcols = ",\n".join(f"  SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) AS w{k}" for k, w in enumerate(mon))
    # behaviour rule per quarter: deposits of 0.1+ BTC, and active days (a 60-slot day mask, so 61+ can only undercount)
    inq = [f"ts >= TIMESTAMP '{iso(a)}' AND ts < TIMESTAMP '{iso(b)}'" for a, b in zip(qs, qe)]
    qcols = ",\n".join(f"  COUNTIF(v >= 1e7 AND {c}) AS n{k},\n"
                       f"  BIT_COUNT(BIT_OR(IF({c}, 1 << MOD(UNIX_DATE(DATE(ts)), 60), 0))) AS d{k}" for k, c in enumerate(inq))
    big = " OR ".join(f"SUM(IF(ts < TIMESTAMP '{iso(w)}', v, 0)) >= 100e8" for w in mon)
    arr = ", ".join(f"STRUCT({k} AS k, w{k} AS b)" for k in range(len(mon)))
    sql = f"""WITH f AS ({flows(where)}),
g AS (SELECT a,
{bcols},
{qcols}
FROM f GROUP BY a HAVING {big})
SELECT a, GREATEST({", ".join(f"n{k}" for k in range(len(qs)))}) AS n_max,
  GREATEST({", ".join(f"d{k}" for k in range(len(qs)))}) AS d_max,
  ARRAY(SELECT AS STRUCT x.k, x.b / 1e8 AS b FROM UNNEST([{arr}]) x WHERE x.b >= 100e8) AS wk
FROM g"""
    if MODE == "hist_dry":
        dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
        gb = dry.total_bytes_processed / 1e9
        print(f"hist_dry: {len(mon)} Mondays {mon[0].date()} to {mon[-1].date()}; query would scan {gb:.2f} GB "
              f"(guard {LIMIT_GB['hist']}); this month so far {state.get('month_gb')} GB")
        sys.exit(0)
    rows, gb = run(sql, "hist")
    by_year, lh = {}, []
    for r in rows:
        if r.n_max >= AUTO_N_IN or r.d_max >= AUTO_DAYS:
            lh.append([r.a, f"auto: up to {r.n_max} deposits, {r.d_max} active days in a quarter, {mon[0].year}-{mon[-1].year}", "exchange"])
        for p in r.wk:
            w = mon[p["k"]]
            by_year.setdefault(w.year, []).append([w.date().isoformat(), r.a, round(float(p["b"]), 4)])
    write_hist(by_year)
    write_csv("labels_hist.csv", ["address", "entity", "kind"], sorted(lh))
    retier()
    state.update(hist_run=iso(now), hist_gb=gb, hist_from=mon[0].date().isoformat())
    print(f"hist: {len(rows)} addresses, {len(lh)} exchange-like, {len(mon)} Mondays from {mon[0].date()}, {gb} GB")

elif MODE == "recent":
    cut = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00"))
    weeks = [cut - dt.timedelta(weeks=k) for k in range(12, -1, -1)]          # oldest .. cutoff
    start = weeks[0]
    c = f"TIMESTAMP '{iso(cut)}'"
    m0 = start.date().replace(day=1).isoformat()
    where = (f"t.block_timestamp_month >= DATE '{m0}' AND t.block_timestamp >= TIMESTAMP '{iso(start)}' "
             f"AND t.block_timestamp < {c}")
    # f{k}: net flow from week k's Monday up to the cutoff, so balance at week k = balance at cutoff - f{k}
    cols = ",\n".join(f"  SUM(IF(ts >= TIMESTAMP '{iso(w)}', v, 0)) / 1e8 AS f{k}" for k, w in enumerate(weeks[:-1]))
    sql = f"""WITH f AS ({flows(where)})
SELECT a,
{cols},
  COUNTIF(v >= 1e7 AND ts >= TIMESTAMP_SUB({c}, INTERVAL 90 DAY)) AS n_in_90,
  COUNT(DISTINCT IF(ts >= TIMESTAMP_SUB({c}, INTERVAL 90 DAY), DATE(ts), NULL)) AS days_90
FROM f GROUP BY a
HAVING SUM(ABS(v)) >= 10e8"""
    rows, gb = run(sql, "recent")
    bal = {r["address"]: r for r in read_csv("balances.csv")}
    for b in bal.values():
        b["n_in_90"], b["days_90"] = 0, 0
    flow = {}
    for r in rows:
        flow[r.a] = [float(r[f"f{k}"]) for k in range(len(weeks) - 1)]
        if r.a in bal:
            bal[r.a]["n_in_90"], bal[r.a]["days_90"] = r.n_in_90, r.days_90
    write_csv("balances.csv", HDR, [[a] + [bal[a].get(k, "") for k in HDR[1:]] for a in sorted(bal)])
    auto_labels(bal)
    wk = []
    for k, w in enumerate(weeks):
        day = w.date().isoformat()
        for a in sorted(set(bal) | set(flow)):
            now_b = float(bal[a]["btc"]) if a in bal else 0.0        # not in list = under 10 BTC now (+-10)
            b = now_b - (flow[a][k] if a in flow and k < len(weeks) - 1 else 0.0)
            if b >= 100:
                wk.append([day, a, round(b, 4)])
    write_csv("balances_weekly.csv", ["week", "address", "btc"], wk)
    retier()
    state.update(recent_run=iso(now), recent_gb=gb)
    print(f"recent: {len(rows)} active addresses, {len(wk)} week-address rows, {gb} GB")

elif MODE == "dailyback":
    # one-off: tier totals for each of the last DAYS_BACK days, rebuilt backwards from balances.csv
    # (addresses that moved under 10 BTC in the window are taken as unchanged)
    DAYS_BACK = int(os.environ.get("DAYS_BACK", "37"))
    cut = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00"))
    days = [cut - dt.timedelta(days=k) for k in range(DAYS_BACK, -1, -1)]          # ... up to the cutoff day itself
    m0 = days[0].date().replace(day=1).isoformat()
    where = (f"t.block_timestamp_month >= DATE '{m0}' AND t.block_timestamp >= TIMESTAMP '{iso(days[0])}' "
             f"AND t.block_timestamp < TIMESTAMP '{iso(cut)}'")
    cols = ",\n".join(f"  SUM(IF(ts >= TIMESTAMP '{iso(d)}', v, 0)) / 1e8 AS f{k}" for k, d in enumerate(days[:-1]))
    sql = f"""WITH f AS ({flows(where)})
SELECT a,
{cols}
FROM f GROUP BY a HAVING SUM(ABS(v)) >= 10e8"""
    rows, gb = run(sql, "recent")
    lab = labels()
    now_bal = {r["address"]: float(r["btc"]) for r in read_csv("balances.csv")}
    flow = {r.a: [float(r[f"f{k}"]) for k in range(len(days) - 1)] + [0.0] for r in rows}
    out = []
    for k, d in enumerate(days):
        m = dict(now_bal)
        for a, fl in flow.items():
            m[a] = m.get(a, 0.0) - fl[k]
        out += tier_rows(d.date().isoformat(), m, lab)
    old_rows = [r for r in read_csv("tiers_daily.csv") if r["day"] not in {d.date().isoformat() for d in days}]
    allr = [[r["day"], r["group"], r["btc"], r["addresses"]] for r in old_rows] + out
    write_csv("tiers_daily.csv", ["day", "group", "btc", "addresses"], sorted(allr, key=lambda r: (r[0], GROUPS.index(r[1]))))
    state.update(dailyback_run=iso(now), dailyback_gb=gb)
    print(f"dailyback: {len(days)} days, {len(rows)} active addresses, {gb} GB")

else:
    # daily (and weekly): bring balances.csv forward one day at a time to today's (or Monday's) 00:00 UTC.
    # Every day adds a row set to tiers_daily.csv; Mondays also go to balances_weekly.csv and tiers_weekly.csv.
    old = dt.datetime.fromisoformat(state["cutoff"].replace("Z", "+00:00"))
    today = dt.datetime(now.year, now.month, now.day, tzinfo=UTC)
    cut = monday(now) if MODE == "weekly" else today
    if cut <= old:
        print("Already up to date for", iso(old)); sys.exit(0)
    days = []
    d = old + dt.timedelta(days=1)
    while d <= cut:
        days.append(d); d += dt.timedelta(days=1)
    m0 = old.date().replace(day=1).isoformat()
    where = (f"t.block_timestamp_month >= DATE '{m0}' AND t.block_timestamp >= TIMESTAMP '{iso(old)}' "
             f"AND t.block_timestamp < TIMESTAMP '{iso(cut)}'")
    cols = ",\n".join(f"  SUM(IF(ts < TIMESTAMP '{iso(d)}', v, 0)) / 1e8 AS c{k}" for k, d in enumerate(days))
    sql = f"""WITH f AS ({flows(where)})
SELECT a,
{cols},
  SUM(IF(v < 0, -v, 0)) / 1e8 AS spent, MIN(IF(v < 0, ts, NULL)) AS first_spend, MAX(ts) AS last_ts
FROM f GROUP BY a"""
    rows, gb = run(sql, "weekly")
    bal = {r["address"]: r for r in read_csv("balances.csv")}
    lab = labels()
    base = {a: float(b["btc"]) for a, b in bal.items()}
    dorm = []
    for r in rows:
        b = bal.get(r.a)
        if b and r.first_spend and b["last_active"]:
            idle = (r.first_spend - dt.datetime.fromisoformat(b["last_active"].replace("Z", "+00:00"))).days
            if idle >= 365:
                dorm.append([r.first_spend.date().isoformat(), r.a, b["btc"], round(float(r.spent), 4), idle])
    daily_rows = []
    for k, d in enumerate(days):
        m = dict(base)
        for r in rows:
            m[r.a] = m.get(r.a, 0.0) + float(r[f"c{k}"])
        day = d.date().isoformat()
        daily_rows += tier_rows(day, m, lab)
        if d.weekday() == 0:
            append_csv("balances_weekly.csv", ["week", "address", "btc"],
                       [[day, a, round(v, 4)] for a, v in sorted(m.items()) if v >= 100])
    last = len(days) - 1
    for r in rows:
        dlt = float(r[f"c{last}"])
        b = bal.get(r.a)
        if b:
            b["btc"] = str(round(float(b["btc"]) + dlt, 8))
            b["last_active"] = iso(r.last_ts)
        elif dlt >= MIN_BTC:
            bal[r.a] = {"address": r.a, "btc": str(round(dlt, 8)), "first_seen": iso(r.last_ts),
                        "last_active": iso(r.last_ts), "approx": 1, "n_in_90": "", "days_90": ""}
    keep = {a: b for a, b in bal.items() if float(b["btc"]) >= MIN_BTC}
    write_csv("balances.csv", HDR, [[a] + [keep[a].get(k, "") for k in HDR[1:]] for a in sorted(keep)])
    auto_labels(keep)
    append_csv("tiers_daily.csv", ["day", "group", "btc", "addresses"], daily_rows)
    append_csv("dormant.csv", ["week", "address", "btc_before", "spent_btc", "idle_days"], dorm)
    retier()
    state.update(cutoff=iso(cut), daily_run=iso(now), daily_gb=gb, addresses=len(keep))
    print(f"{MODE} to {cut.date()}: {len(days)} day(s), {len(rows)} active addresses, {len(keep)} kept, {len(dorm)} dormant wake-ups, {gb} GB")

json.dump(state, open(P("state.json"), "w"), indent=1)
