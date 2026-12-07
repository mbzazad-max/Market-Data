"""ETH whale probe: free dry runs of the planned Ethereum queries + table facts. Writes data/whale/probe_eth.json.
Nothing here is billed except two tiny metadata reads (table info, newest block of the current day)."""
import json, os, datetime as dt
from google.cloud import bigquery
from google.oauth2 import service_account

info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])
DS = "bigquery-public-data.crypto_ethereum"
D2 = "block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 HOUR)"
D7 = "block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)"
EX = "('0x28c6c06298d514db089934071355e5743bf21d60','0x21a31ee1afc51d94c2efccaa2092ad1028285549')"   # sample exchange wallets (labels come later)

Q = {
    # tiers from the ready-made current balances table
    "balances_1000plus": f"SELECT address, eth_balance / 1e18 AS eth FROM `{DS}.balances` WHERE eth_balance >= 1000 * 1e18",
    "balances_with_contract_flag": f"""
SELECT b.address, b.eth_balance / 1e18 AS eth, c.address IS NOT NULL AS is_contract
FROM `{DS}.balances` b LEFT JOIN `{DS}.contracts` c ON c.address = b.address
WHERE b.eth_balance >= 1000 * 1e18""",
    # hourly feed: plain ETH transfers of 1,000+ ETH, last 2 hours
    "hour_big_transfers": f"""
SELECT `hash`, block_timestamp, from_address, to_address, value / 1e18 AS eth FROM `{DS}.transactions`
WHERE {D2} AND value >= 1000 * 1e18""",
    # hourly exchange flows (any size) for a list of exchange wallets, last 2 hours
    "hour_exchange_flows": f"""
SELECT `hash`, block_timestamp, from_address, to_address, value / 1e18 AS eth FROM `{DS}.transactions`
WHERE {D2} AND value > 0 AND (from_address IN {EX} OR to_address IN {EX})""",
    # internal ETH transfers (contracts sending ETH: bridges, some exchanges), last 2 hours
    "hour_traces_big": f"""
SELECT transaction_hash, block_timestamp, from_address, to_address, value / 1e18 AS eth FROM `{DS}.traces`
WHERE {D2} AND value >= 1000 * 1e18 AND status = 1""",
    # a week of net flows per address (to move tiers day by day without rescanning balances)
    "week_net_flows_tx": f"""
WITH f AS (SELECT to_address AS a, value AS v FROM `{DS}.transactions` WHERE {D7} AND receipt_status = 1
           UNION ALL SELECT from_address, -value FROM `{DS}.transactions` WHERE {D7} AND receipt_status = 1)
SELECT a, SUM(v) / 1e18 AS d FROM f GROUP BY a HAVING ABS(SUM(v)) >= 100 * 1e18""",
    "week_net_flows_traces": f"""
WITH f AS (SELECT to_address AS a, value AS v FROM `{DS}.traces` WHERE {D7} AND status = 1 AND value > 0
           UNION ALL SELECT from_address, -value FROM `{DS}.traces` WHERE {D7} AND status = 1 AND value > 0)
SELECT a, SUM(v) / 1e18 AS d FROM f GROUP BY a HAVING ABS(SUM(v)) >= 100 * 1e18""",
    # full history of ETH value movement (what a from-scratch tier history would scan)
    "full_history_traces": f"""
SELECT to_address, SUM(value) FROM `{DS}.traces` WHERE status = 1 AND value > 0 GROUP BY to_address""",
}

out = {"run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "dry_runs": {}, "tables": {}}
cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
for name, sql in Q.items():
    try:
        out["dry_runs"][name] = {"gb": round(bq.query(sql, job_config=cfg).total_bytes_processed / 1e9, 3)}
    except Exception as e:
        out["dry_runs"][name] = {"error": str(e)[:400]}
for t in ["balances", "transactions", "traces", "contracts", "blocks"]:
    try:
        tb = bq.get_table(f"{DS}.{t}")
        out["tables"][t] = {"type": tb.table_type, "partition": str(tb.time_partitioning), "cluster": tb.clustering_fields,
                            "rows": tb.num_rows, "gb": round((tb.num_bytes or 0) / 1e9, 1),
                            "modified": tb.modified.isoformat() if tb.modified else None,
                            "schema": [f.name + ":" + f.field_type for f in tb.schema][:25]}
    except Exception as e:
        out["tables"][t] = {"error": str(e)[:300]}
# newest block (today's partition only; tiny)
try:
    sql = f"SELECT MAX(timestamp) AS t, MAX(number) AS n FROM `{DS}.blocks` WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 6 HOUR)"
    gb = bq.query(sql, job_config=cfg).total_bytes_processed / 1e9
    if gb < 0.5:
        r = list(bq.query(sql).result())[0]
        out["newest_block"] = {"time": r.t.isoformat() if r.t else None, "number": r.n, "gb": round(gb, 4)}
    else:
        out["newest_block"] = {"skipped_gb": round(gb, 2)}
except Exception as e:
    out["newest_block"] = {"error": str(e)[:300]}
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "..", "..", "data", "whale", "probe_eth.json"), "w") as f:
    json.dump(out, f, indent=1)
print(json.dumps({k: v for k, v in out.items() if k != "tables"}, indent=1))
