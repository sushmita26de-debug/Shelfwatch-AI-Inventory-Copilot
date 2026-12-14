"""
ShelfWatch - read and check the data dictionary (docs/data_dictionary.md).

The dictionary is the reference for every metric name: each brief fact from sql/05_brief_facts.sql
carries its metric name from it. The file is the only copy; nothing is loaded to BigQuery.

Checks (run with the command below after changing a SQL file or the dictionary):
- every table row has a column name and a meaning
- no column is listed twice for the same table
- every derived column in Part 2 really appears in the SQL (or Python) file named in its heading,
  so the log cannot drift from the code

Run:  python scripts/data_dictionary.py
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DICT_FILE = ROOT / "docs" / "data_dictionary.md"


# =====================================================================
# 1. read the file into one row per column
# =====================================================================
def read_dictionary(path=DICT_FILE):
    """Return a list of dicts: part, table, sql_file, column, meaning."""
    rows, part, table, sql_file = [], None, None, None
    for line in path.read_text(encoding="utf-8").splitlines():
        # 1.1 "## Part 1 ..." / "## Part 2 ..." sets the part
        if line.startswith("## "):
            part = "source" if "Part 1" in line else "derived" if "Part 2" in line else None
            continue
        # 1.2 "### `table` (sql/file.sql, date) - ..." sets the table and, in Part 2, its SQL file
        if line.startswith("### "):
            table = re.search(r"`([^`]+)`", line).group(1)
            found = re.search(r"\(((?:sql|scripts)/[^,]+\.(?:sql|py))", line)
            sql_file = found.group(1) if found else None
            continue
        # 1.3 table rows; skip the header and the |---| line
        if part is None or line.startswith("|") is False:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0] in ("column", "") or set(cells[0]) <= set("-: "):
            continue
        # 1.4 "a, b, c" in the column cell = several columns sharing one meaning
        for column in cells[0].split(","):
            rows.append({"part": part, "table": table, "sql_file": sql_file,
                         "column": column.strip(), "meaning": cells[1] if len(cells) > 1 else ""})
    return rows


# =====================================================================
# 2. checks: return a list of problems (empty = all good)
# =====================================================================
def check_dictionary(rows):
    problems, seen = [], set()
    if len(rows) == 0:
        problems.append("no columns found")
    for r in rows:
        key = (r["table"], r["column"])
        if r["meaning"] == "":
            problems.append(f"{r['table']}.{r['column']}: no meaning")
        if key in seen:
            problems.append(f"{r['table']}.{r['column']}: listed twice")
        seen.add(key)
        if r["part"] == "derived":
            if r["sql_file"] is None:
                problems.append(f"{r['table']}: no sql or script file in the heading")
            elif r["column"] not in (ROOT / r["sql_file"]).read_text(encoding="utf-8"):
                problems.append(f"{r['table']}.{r['column']}: not found in {r['sql_file']}")
    return problems


if __name__ == "__main__":
    rows = read_dictionary()
    problems = check_dictionary(rows)
    source = sum(1 for r in rows if r["part"] == "source")
    derived = sum(1 for r in rows if r["part"] == "derived")
    print(f"{source} source columns, {derived} derived columns")
    if problems:
        raise SystemExit("Checks failed:\n  - " + "\n  - ".join(problems))
    print("Checks passed")
