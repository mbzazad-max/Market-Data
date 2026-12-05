"""Whale pipeline probe: dry-run the planned BigQuery queries (free, nothing is billed)
and read the newest block time. Writes data/whale/probe.json.
Needs env GCP_SA_KEY (service-account JSON)."""
import json, os, datetime
from google.cloud import bigquery
from google.oauth2 import service_account

info = json.loads(os.environ["GCP_SA_KEY"])
creds = service_account.Credentials.from_service_account_info(info)
bq = bigquery.Client(credentials=creds, project=info["project_id"])
DS = "bigquery-public-data.crypto_bitcoin"

M2 = "block_timestamp_month >= DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH)"
W7 = "block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)"
Q = {
    "full_balances_views": f"""
WITH o AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.outputs`, UNNEST(addresses) a GROUP BY a),
     i AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.inputs`, UNNEST(addresses) a GROUP BY a)
SELECT o.address, (o.v - IFNULL(i.v, 0)) / 1e8 AS btc
FROM o LEFT JOIN i USING (address)
WHERE (o.v - IFNULL(i.v, 0)) >= 10 * 1e8""",
    "full_balances_tx": f"""
WITH f AS (
  SELECT a AS address, o.value AS v FROM `{DS}.transactions` t, UNNEST(t.outputs) o, UNNEST(o.addresses) a
  UNION ALL
  SELECT a AS address, -i.value AS v FROM `{DS}.transactions` t, UNNEST(t.inputs) i, UNNEST(i.addresses) a)
SELECT address, SUM(v) / 1e8 AS btc FROM f GROUP BY address HAVING SUM(v) >= 10 * 1e8""",
    "week_delta_tx": f"""
WITH f AS (
  SELECT a AS address, o.value AS v FROM `{DS}.transactions` t, UNNEST(t.outputs) o, UNNEST(o.addresses) a WHERE {M2} AND {W7}
  UNION ALL
  SELECT a AS address, -i.value AS v FROM `{DS}.transactions` t, UNNEST(t.inputs) i, UNNEST(i.addresses) a WHERE {M2} AND {W7})
SELECT address, SUM(v) / 1e8 AS delta FROM f GROUP BY address HAVING ABS(SUM(v)) >= 1e8""",
    "week_old_coins": f"""
WITH big AS (
  SELECT i.spent_transaction_hash AS h, i.value / 1e8 AS btc, t.block_timestamp AS spent_at
  FROM `{DS}.transactions` t, UNNEST(t.inputs) i WHERE {M2} AND {W7} AND i.value >= 10 * 1e8)
SELECT big.h, big.btc, big.spent_at, src.block_timestamp AS born_at
FROM big JOIN `{DS}.transactions` src ON src.hash = big.h
WHERE src.block_timestamp < TIMESTAMP_SUB(big.spent_at, INTERVAL 365 DAY)""",
    "hour_transfers": f"""
SELECT `hash`, block_timestamp, input_value / 1e8 AS in_btc, output_value / 1e8 AS out_btc,
       ARRAY(SELECT AS STRUCT addresses, value / 1e8 AS btc FROM UNNEST(inputs)) AS ins,
       ARRAY(SELECT AS STRUCT addresses, value / 1e8 AS btc FROM UNNEST(outputs)) AS outs
FROM `{DS}.transactions`
WHERE {M2} AND block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 HOUR)
  AND output_value >= 100 * 1e8""",
}

out = {"run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
       "project": info["project_id"], "dry_runs": {}}
cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
for name, sql in Q.items():
    try:
        job = bq.query(sql, job_config=cfg)
        out["dry_runs"][name] = {"gb": round(job.total_bytes_processed / 1e9, 2)}
    except Exception as e:
        out["dry_runs"][name] = {"error": str(e)[:500]}

for t in ["outputs", "inputs", "transactions"]:
    try:
        tbl = bq.get_table(f"{DS}.{t}")
        out.setdefault("schema", {})[t] = [f.name + ":" + f.field_type for f in tbl.schema]
        out.setdefault("tables", {})[t] = {"type": tbl.table_type, "partition": str(tbl.time_partitioning), "cluster": tbl.clustering_fields, "rows": tbl.num_rows, "gb": round((tbl.num_bytes or 0) / 1e9, 1)}
    except Exception as e:
        out.setdefault("schema", {})[t] = "error: " + str(e)[:200]

# small real query: newest block (tiny scan of the blocks table, current month only)
try:
    sql = f"""SELECT MAX(timestamp) AS t, MAX(number) AS h FROM `{DS}.blocks`
              WHERE timestamp_month >= DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH)"""
    dry = bq.query(sql, job_config=cfg).total_bytes_processed
    if dry < 1e9:
        r = list(bq.query(sql).result())[0]
        out["newest_block"] = {"time": r.t.isoformat(), "height": r.h, "gb": round(dry / 1e9, 4)}
except Exception as e:
    out["newest_block"] = {"error": str(e)[:500]}

os.makedirs("../../data/whale", exist_ok=True)
with open("../../data/whale/probe.json", "w") as f:
    json.dump(out, f, indent=1)
print(json.dumps({k: v for k, v in out.items() if k != "schema"}, indent=1))
