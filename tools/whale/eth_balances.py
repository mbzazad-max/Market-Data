"""Daily ETH holder tiers from Etherscan balances (free API, no BigQuery).

Runs after the daily BTC snapshot (00:30 UTC). Checks the ETH balance of every wallet in data/whale/eth/labels.csv
(the Etherscan top 1,000 export, refreshed by hand each quarter) with the free Etherscan API: 20 wallets a request,
about 4 requests a second, ~50 requests a day of the 100,000 allowed.
Needs the repository secret ETHERSCAN_API_KEY.

Limit: a fixed list. Wallets outside the export (new whales, deposit wallets) are not counted until the next export.

Files in data/whale/eth/ (column "btc" holds ETH, kept for the page code):
  balances.csv         address, eth, day             latest balance of each listed wallet
  balances_weekly.csv  week, address, eth            Monday balances (for the tier history)
  tiers_daily.csv      day, group, btc, addresses    each day (date of the run, UTC)
  tiers_weekly.csv     week, group, btc, addresses   Mondays
Tiers (holder wallets only): large 1,000-9,999, whale 10,000-49,999, mega 50,000-99,999, super 100,000+ ETH.
Labelled wallets go to exchanges (exchange, custody, etf) or other_labelled (staking, bridge, contract, other).
State key in data/whale/state.json: eth_cutoff (time of the balance check).
"""
import csv, datetime as dt, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
W = os.path.join(HERE, "..", "..", "data", "whale")
OUT = os.path.join(W, "eth")
KEY = os.environ.get("ETHERSCAN_API_KEY", "").strip()
TIERS = [("large", 1000, 10000), ("whale", 10000, 50000), ("mega", 50000, 100000), ("super", 100000, 1e18)]
GROUPS = [t[0] for t in TIERS] + ["exchanges", "other_labelled"]
UTC = dt.timezone.utc
now = dt.datetime.now(UTC)
day = now.date().isoformat()
P = lambda n: os.path.join(OUT, n)


def read_csv(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return list(csv.DictReader(f))


def write_csv(p, header, rows):
    with open(p, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(header); w.writerows(rows)


if not KEY:
    sys.exit("ETHERSCAN_API_KEY is not set")
lab = read_csv(P("labels.csv"))
if not lab:
    sys.exit("labels.csv is empty")


def fetch(addrs):
    url = ("https://api.etherscan.io/v2/api?chainid=1&module=account&action=balancemulti&tag=latest"
           f"&address={','.join(addrs)}&apikey={KEY}")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "market-data-whale"}), timeout=30) as r:
                j = json.loads(r.read())
            if j.get("status") == "1":
                return {x["account"].lower(): int(x["balance"]) / 1e18 for x in j["result"]}
            msg = str(j.get("result") or j.get("message"))
        except Exception as e:
            msg = str(e)
        print(f"etherscan retry {attempt + 1}: {msg[:200]}")
        time.sleep(2 + attempt * 3)
    raise SystemExit("Etherscan balancemulti failed: " + msg[:300])


bal, addrs = {}, [r["address"] for r in lab]
for i in range(0, len(addrs), 20):
    bal.update(fetch(addrs[i:i + 20]))
    time.sleep(0.26)
missing = [a for a in addrs if a.lower() not in bal]
if len(missing) > len(addrs) * 0.02:
    sys.exit(f"Etherscan returned no balance for {len(missing)} wallets")


def group_of(kind, eth):
    if kind in ("exchange", "custody", "etf"):
        return "exchanges"
    if kind != "holder":
        return "other_labelled"
    for g, lo, hi in TIERS:
        if lo <= eth < hi:
            return g
    return None                                       # holder below 1,000 ETH: not counted


agg = {}
for r in lab:
    e = bal.get(r["address"].lower())
    if e is None:
        continue
    g = group_of(r["kind"], e)
    if g:
        a = agg.setdefault(g, [0.0, 0]); a[0] += e; a[1] += 1
rows = [[day, g, round(agg[g][0], 2), agg[g][1]] for g in GROUPS if g in agg]

write_csv(P("balances.csv"), ["address", "eth", "day"], [[r["address"], round(bal.get(r["address"].lower(), 0), 4), day] for r in lab])
old = [r for r in read_csv(P("tiers_daily.csv")) if r["day"] != day]
write_csv(P("tiers_daily.csv"), ["day", "group", "btc", "addresses"],
          sorted([[r["day"], r["group"], r["btc"], r["addresses"]] for r in old] + rows, key=lambda r: (r[0], GROUPS.index(r[1]))))
if now.weekday() == 0:                                # Monday: weekly history
    old = [r for r in read_csv(P("tiers_weekly.csv")) if r["week"] != day]
    write_csv(P("tiers_weekly.csv"), ["week", "group", "btc", "addresses"],
              sorted([[r["week"], r["group"], r["btc"], r["addresses"]] for r in old] + rows, key=lambda r: (r[0], GROUPS.index(r[1]))))
    oldb = [r for r in read_csv(P("balances_weekly.csv")) if r["week"] != day]
    write_csv(P("balances_weekly.csv"), ["week", "address", "eth"],
              [[r["week"], r["address"], r["eth"]] for r in oldb] + [[day, r["address"], round(bal.get(r["address"].lower(), 0), 4)] for r in lab])

sp = os.path.join(W, "state.json")
state = json.load(open(sp)) if os.path.exists(sp) else {}
state["eth_cutoff"] = now.isoformat(timespec="seconds").replace("+00:00", "Z")
json.dump(state, open(sp, "w"), indent=1)
print(f"eth balances: {len(bal)} wallets, " + ", ".join(f"{g} {agg[g][0]:,.0f} ETH / {agg[g][1]}" for g in GROUPS if g in agg))
