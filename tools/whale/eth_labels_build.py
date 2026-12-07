"""Build data/whale/eth/labels.csv from the owner's Etherscan top-1,000 export (quarterly).

Usage: python3 -I tools/whale/eth_labels_build.py <eth_top1000_YYYY-MM-DD.csv> data/whale/eth/labels.csv
Export columns: rank,address,name_tag,balance_eth,txn_count (Claude browser extension, etherscan.io/accounts pages 1-10, 100 a page).
Kinds from the Etherscan name tag: exchange / custody / etf (= exchanges on the board), staking, bridge, contract,
other (hacks, fee recipients, burn, foundations) and holder (no tag). Check the printed list for new brands before pushing:
an exchange brand missing from EXCH falls to "other".
"""
import csv, datetime as dt, re, sys
rows = list(csv.DictReader(open(sys.argv[1])))
_m = re.search(r"(\d{4})-(\d{2})-(\d{2})", sys.argv[1])
DATE = dt.date(*map(int, _m.groups())).strftime("%-d %b %Y") if _m else dt.date.today().strftime("%-d %b %Y")
OTHER_PAT = r"Exploit|Hacker|Phishing|Ponzi|QuadrigaCX|Fee Recipient|Null:"
EXCH = ["Binance","Robinhood","Upbit","Bitfinex","Kraken","Gemini","Bybit","OKX","Crypto.com","Gate","Bitget","Coinhako","BtcTurk",
        "eToro","Coinbase","Coinone","Bitpanda","Bithumb","KuCoin","bitFlyer","Bitstamp","MEXC","BingX","Bitso","Revolut","Bitbank",
        "Coincheck","Trade Republic","LMAX Digital","FalconX","Amina"]
CUST = {"BitGo":"BitGo","Ceffu":"Ceffu","Cobo":"Cobo","Prime Trust":"Prime Trust","Paxos":"Paxos","Coinbase Prime Custody":"Coinbase Prime"}
ETF = {"VanEck":"VanEck ETHV"}
STAKE = ["Beacon Deposit","Lido","MetaMask: Pooled Staking","Kelp DAO"]
BRIDGE = ["Bridge","Portal","ETHLockbox","Mantle","Linea","StarkGate","ZkLighter","Unit: Treasury"]
CONTRACT = ["Wrapped Ether","Uniswap","Liquity","Tornado","WithdrawDAO","Digix","Token Sale","IDEX","EtherDelta"]
out, n = [], {}
for r in rows:
    t, a = r["name_tag"].strip(), r["address"]
    if not t:
        kind, ent = "holder", f"Top {r['rank']} (Etherscan {DATE})"
    else:
        kind = ent = None
        if re.search(OTHER_PAT, t): kind, ent = "other", t
        if not kind:
            for k, v in CUST.items():
                if k in t: kind, ent = "custody", v
        if not kind:
            for k, v in ETF.items():
                if k in t: kind, ent = "etf", v
        if not kind:
            for k in STAKE:
                if k in t: kind, ent = "staking", t.split(":")[0]
        if not kind:
            for k in CONTRACT:
                if k in t: kind, ent = "contract", t
        if not kind:
            for k in BRIDGE:
                if k in t: kind, ent = "bridge", t.split(":")[0] + " bridge"
        if not kind:
            for k in EXCH:
                if t.startswith(k) or t.lower().startswith(k.lower()): kind, ent = "exchange", k
        if not kind: kind, ent = "other", t
        ent = f"{ent} (Etherscan tag: {t if not t.startswith(('Gate Dep','FalconX Dep','Amina Dep','LMAX','Trade Republic Dep')) else t.split(':')[0]}, {DATE})"
    n[kind] = n.get(kind, 0) + 1
    out.append({"address": a, "entity": ent, "kind": kind})
w = csv.DictWriter(open(sys.argv[2], "w", newline=""), ["address", "entity", "kind"]); w.writeheader(); w.writerows(out)
print(n)
for o in out:
    if o["kind"] != "holder": print(o["kind"].ljust(9), o["entity"])
