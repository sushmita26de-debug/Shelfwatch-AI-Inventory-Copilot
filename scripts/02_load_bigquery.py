"""
ShelfWatch - step 2 of the data pipeline: load the generated parquet files into BigQuery.

- Every file in data/ becomes one table with the same name.
- answer_key* tables go to a separate dataset (shelfwatch_answer_key), so the AI, which may
  only read the shelfwatch dataset, can never see the planted truth.
- WRITE_TRUNCATE: each run replaces the tables. After the project's 60-day table expiry,
  just run 01 and 02 again.
- Load jobs, not INSERT: the project blocks DML, but load jobs are allowed.
- No date partitioning on purpose: in this project, partitions older than 60 days expire,
  and all our data is older than that. Big tables are clustered by store and SKU instead.
- Times are local India time, so they load as DATETIME (no time zone), not TIMESTAMP.

Run:  python scripts/02_load_bigquery.py      (needs the gcloud login from Phase 0)
"""

import os
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from google.cloud import bigquery

# =====================================================================
# 1. settings
# =====================================================================
load_dotenv()
PROJECT = os.getenv("GCP_PROJECT_ID")
DATASET = os.getenv("BQ_DATASET", "shelfwatch")
ANSWER_DATASET = f"{DATASET}_answer_key"
LOCATION = "asia-south2"
DATA_DIR = Path(__file__).resolve().parents[1] / "data"

# columns that hold a date (no time); every other date-time column loads as DATETIME
DATE_COLUMNS = {"dim_calendar": ["date"], "dim_sku": ["launch_date"]}

# cluster big tables by the columns most queries filter on
CLUSTER_BY = {
    "fact_sku_hourly": ["store_id", "sku_id"],
    "fact_store_hourly": ["store_id"],
    "fact_inbound": ["store_id", "sku_id"],
    "answer_key_lost_demand": ["store_id", "sku_id"],
}

client = bigquery.Client(project=PROJECT, location=LOCATION)

# =====================================================================
# 2. make sure both datasets exist
# =====================================================================
for name in (DATASET, ANSWER_DATASET):
    ds = bigquery.Dataset(f"{PROJECT}.{name}")
    ds.location = LOCATION
    client.create_dataset(ds, exists_ok=True)

# =====================================================================
# 3. load each parquet file
# =====================================================================
files = sorted(DATA_DIR.glob("*.parquet"))
if not files:
    raise SystemExit("No parquet files in data/. Run scripts/01_generate_data.py first.")

print(f"Loading {len(files)} tables into {PROJECT} ({LOCATION})")
for path in files:
    table = path.stem
    dataset = ANSWER_DATASET if table.startswith("answer_key") else DATASET
    table_id = f"{PROJECT}.{dataset}.{table}"
    df = pd.read_parquet(path)

    # 3.1 set types for date and date-time columns; let BigQuery read the rest from pandas
    schema = []
    for col in df.columns:
        # category columns (store_id, sku_id in the big tables) -> plain text.
        # if we skip this, the client can't read their type, drops our whole schema,
        # and BigQuery guesses ts as TIMESTAMP instead of DATETIME
        if isinstance(df[col].dtype, pd.CategoricalDtype):
            df[col] = df[col].astype(str)
        if col in DATE_COLUMNS.get(table, []):
            df[col] = pd.to_datetime(df[col]).dt.date
            schema.append(bigquery.SchemaField(col, "DATE"))
        elif pd.api.types.is_datetime64_any_dtype(df[col]):
            schema.append(bigquery.SchemaField(col, "DATETIME"))

    job_config = bigquery.LoadJobConfig(
        write_disposition="WRITE_TRUNCATE",
        schema=schema,
        clustering_fields=CLUSTER_BY.get(table),
    )

    # 3.2 run the load job and wait for it
    job = client.load_table_from_dataframe(df, table_id, job_config=job_config)
    job.result()
    loaded = client.get_table(table_id)
    print(f"  {dataset}.{table:<24} {loaded.num_rows:>10,} rows  {loaded.num_bytes / 1e6:>7.1f} MB")

print("Done.")
