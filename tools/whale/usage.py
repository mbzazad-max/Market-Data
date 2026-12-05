"""BigQuery usage this month for the whale project (free: 1 TB of queries a month).
Reads INFORMATION_SCHEMA.JOBS_BY_PROJECT (a few MB) and writes data/whale/usage.json."""
import json, os, datetime as dt
from google.cloud import bigquery
from google.oauth2 import service_account

info = json.loads(os.environ["GCP_SA_KEY"])
bq = bigquery.Client(credentials=service_account.Credentials.from_service_account_info(info), project=info["project_id"])
sql = """
SELECT job_id, creation_time, state, cache_hit, error_result.reason AS err,
       ROUND(total_bytes_processed / 1e9, 2) AS gb_processed, ROUND(total_bytes_billed / 1e9, 2) AS gb_billed
FROM `region-us`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
WHERE creation_time >= TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), MONTH) AND job_type = 'QUERY'
ORDER BY creation_time"""
rows = list(bq.query(sql).result())
jobs = [{"time": r.creation_time.isoformat(timespec="seconds"), "state": r.state, "cache_hit": r.cache_hit,
         "error": r.err, "gb_processed": r.gb_processed or 0, "gb_billed": r.gb_billed or 0} for r in rows]
billed = round(sum(j["gb_billed"] for j in jobs), 2)
out = {"run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "month_gb_billed": billed,
       "free_gb_left": round(1000 - billed, 2), "big_jobs": [j for j in jobs if j["gb_processed"] > 1]}
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "..", "..", "data", "whale", "usage.json"), "w") as f:
    json.dump(out, f, indent=1)
print(json.dumps(out, indent=1))
