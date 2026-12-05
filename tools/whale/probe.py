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

Q = {
    "full_balances": f"""
WITH o AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.outputs`, UNNEST(addresses) a GROUP BY a),
     i AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.inputs`, UNNEST(addresses) a GROUP BY a)
SELECT o.address, (o.v - IFNULL(i.v, 0)) / 1e8 AS btc
FROM o LEFT JOIN i USING (address)
WHERE (o.v - IFNULL(i.v, 0)) >= 10 * 1e8""",
    "week_delta": f"""
WITH o AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.outputs`, UNNEST(addresses) a
           WHERE block_timestamp_month >= DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH)
             AND block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY) GROUP BY a),
     i AS (SELECT a AS address, SUM(value) AS v FROM `{DS}.inputs`, UNNEST(addresses) a
           WHERE block_timestamp_month >= DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH)
             AND block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY) GROUP BY a)
SELECT address, (IFNULL(o.v, 0) - IFNULL(i.v, 0)) / 1e8 AS delta
FROM o FULL JOIN i USING (address)""",
    "hour_transfers": f"""
SELECT `hash`, block_timestamp, input_value / 1e8 AS in_btc, output_value / 1e8 AS out_btc,
       ARRAY(SELECT AS STRUCT addresses, value / 1e8 AS btc FROM UNNEST(inputs)) AS ins,
       ARRAY(SELECT AS STRUCT addresses, value / 1e8 AS btc FROM UNNEST(outputs)) AS outs
FROM `{DS}.transactions`
WHERE block_timestamp_month >= DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH)
  AND block_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 HOUR)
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
