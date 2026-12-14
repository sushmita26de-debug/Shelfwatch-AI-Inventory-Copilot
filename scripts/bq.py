"""
ShelfWatch - two small BigQuery helpers shared by the copilots.

- query(sql): run a SELECT and get a pandas DataFrame
- load(df, table): replace a table with a DataFrame (a load job: the project blocks INSERT)

Table names in SQL use {p} for the project and {d} for the dataset, e.g.
    query("select * from `{p}.{d}.dim_sku`")
"""

import os
import warnings

from dotenv import load_dotenv
from google.cloud import bigquery

load_dotenv()
# small tables: the plain download is fine, so hide the hint to install the faster reader
warnings.filterwarnings("ignore", message="BigQuery Storage module not found")
PROJECT = os.getenv("GCP_PROJECT_ID")
DATASET = os.getenv("BQ_DATASET", "shelfwatch")
LOCATION = "asia-south2"

_client = None


def _get_client():
    global _client
    if _client is None:
        _client = bigquery.Client(project=PROJECT, location=LOCATION)
    return _client


def query(sql):
    """Run a SELECT; {p} and {d} are replaced by the project and dataset."""
    sql = sql.replace("{p}", PROJECT).replace("{d}", DATASET)
    return _get_client().query(sql).to_dataframe()


def load(df, table, dataset=DATASET, keep_schema=False):
    """Replace a table with df (WRITE_TRUNCATE). Date-time columns load as DATETIME.
    keep_schema=True: reuse the table's current column types (for a table that already exists),
    so a column that happens to be empty in df cannot change type."""
    table_id = f"{PROJECT}.{dataset}.{table}"
    if keep_schema:
        schema = _get_client().get_table(table_id).schema
    else:
        schema = [bigquery.SchemaField(c, "DATETIME") for c in df.columns
                  if str(df[c].dtype).startswith("datetime64")]
    job_config = bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE", schema=schema)
    _get_client().load_table_from_dataframe(df, table_id, job_config=job_config).result()
    return _get_client().get_table(table_id).num_rows
