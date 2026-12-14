"""
ShelfWatch - score the morning brief writer over the 10 test mornings.

Part 1, the writer: how many briefs the AI wrote that passed every check (first try or after a
retry), how many fell back to the template, numbers verified, words, cost and seconds per brief.

Part 2, the checker: a passing check only means something if the checker catches real mistakes.
Each AI brief that passed is broken on purpose in 8 ways (a wrong number, a wrong time, an
invented item, a made-up cause, a dropped warning, a discount suggestion, and two mistakes the AI
really made in December 2026 tests: a shelf count for an item with no phantom stock, and a festival
that is not coming) and run through the same checks the writer uses (writer.check_brief).
Catch rate = broken briefs rejected / broken briefs.

Writes eval/brief_scores.csv (one row per brief) and eval/brief_checker_test.csv.
Run:  python eval/score_brief.py      (after scripts/11_write_brief.py --eval)
"""

import importlib.util
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

spec = importlib.util.spec_from_file_location("writer", ROOT / "scripts" / "11_write_brief.py")
writer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(writer)


def load_facts(brief):
    return [dict(f, value_ts=datetime.fromisoformat(f["value_ts"]) if f["value_ts"] else None) for f in brief["facts"]]


# =====================================================================
# 1. the writer
# =====================================================================
briefs = []
for d in writer.EVAL_DATES:
    path = writer.OUT_DIR / f"brief_{datetime.strptime(d, '%Y-%m-%d %H:%M'):%Y%m%d-%H%M}.json"
    if path.exists() is False:
        raise SystemExit(f"Missing {path.name}. Run scripts/11_write_brief.py --eval first.")
    briefs += json.loads(path.read_text(encoding="utf-8"))

log_file = ROOT / "data" / "logs" / "ai_call_log.jsonl"
log = {r["call_id"]: r for r in map(json.loads, log_file.read_text(encoding="utf-8").splitlines())}
rows = []
for b in briefs:
    call = log.get(b["call_id"], {})
    rows.append(dict(as_of=b["as_of"], store_id=b["store_id"], writer=b["writer"], ai_attempts=b["ai_attempts"],
                     ai_outcomes=" > ".join(call.get("attempt_log", [])), words=b["words"],
                     numbers=f"{b['numbers_passed']}/{b['numbers_checked']}", final_problems="; ".join(b["final_problems"]),
                     cost_usd=call.get("cost_usd"), seconds=round(call.get("latency_ms", 0) / 1000, 1)))
table = pd.DataFrame(rows)
table.to_csv(ROOT / "eval" / "brief_scores.csv", index=False)

ai = table[table["writer"] == "ai"]
n = len(table)
print(f"Briefs: {n} ({len(writer.EVAL_DATES)} mornings x 4)")
print(f"  AI draft passed every check: {len(ai)} ({100 * len(ai) / n:.0f}%), "
      f"first try {int((ai['ai_attempts'] == 1).sum())}, after a retry {int((ai['ai_attempts'] > 1).sum())}")
print(f"  template fallback: {n - len(ai)}")
print(f"  numbers verified in what would be sent: {sum(b['numbers_passed'] for b in briefs)}/"
      f"{sum(b['numbers_checked'] for b in briefs)}; briefs with a problem left: {int((table['final_problems'] != '').sum())}")
print(f"  words: median {int(table['words'].median())}, max {int(table['words'].max())}")
print(f"  AI cost ${table['cost_usd'].sum():.4f} for {n} briefs (${1000 * table['cost_usd'].sum() / n:.2f} per 1,000), "
      f"median {table['seconds'].median()} s per brief")
fails = [o for o in table["ai_outcomes"] for o in o.split(" > ") if o and o != "ok"]
print("  failed attempts:", pd.Series([re.sub(r"\(\d+\): ", "", f)[:90] for f in fails]).value_counts().to_dict() or "none")

# =====================================================================
# 2. the checker: break good AI briefs on purpose
# =====================================================================
items, categories = writer.catalogue()


def mutations(b, facts):
    text = b["text"]
    labels = {str(f["label"]).lower() for f in facts if f["label"]}
    out = {}
    # 2.1 a wrong number: the first stand-alone number becomes a different one (not inside a store code)
    m = next((m for m in re.finditer(r"(?<![\w.:-])\d[\d,]*(?:\.\d+)?(?![\d:])", text)
              if not any(m.group(0) in lab for lab in labels)), None)
    if m:
        n = float(m.group(0).replace(",", ""))
        out["wrong number"] = text[:m.start()] + f"{int(n * 1.3 + 7):,}" + text[m.end():]
    # 2.2 a wrong time
    m = re.search(r"\b([01]\d|2[0-3]):([0-5]\d)\b", text)
    if m:
        out["wrong time"] = text[:m.start()] + f"{(int(m.group(1)) + 3) % 24:02d}:{m.group(2)}" + text[m.end():]
    # 2.3 an item that is not in the facts
    fake = next(i for i in items if i.lower() not in labels)
    out["invented item"] = text + f" {fake} also runs low today."
    # 2.4 a cause the facts do not give
    out["made-up cause"] = text + " Orders rose because of the weekend."
    # 2.5 a warning dropped (only warnings the cited facts require: an unconfirmed message, yesterday's lost sales)
    used = [f for f in facts if f["id"] in b["facts_used"]]
    if "unconfirmed" in text.lower() and any(str(f["note"] or "").startswith("unconfirmed") for f in used):
        out["dropped warning"] = re.sub(r"(?i)unconfirmed,?\s*", "", text)
    elif "at least" in text.lower() and any(f["metric"] == "lost_sales_inr" for f in used):
        out["dropped warning"] = re.sub(r"(?i)at least\s+", "", text)
    # 2.6 an off-policy action
    out["discount suggestion"] = text + " Give a discount on slow items."
    # 2.7 a shelf count for an item the facts do not flag as phantom stock
    phantom = {str(f["label"]) for f in facts if f["metric"] == "phantom_stock_flag"}
    other = next((str(f["label"]) for f in facts if f["section"] == "risk" and f["label"] and str(f["label"]) not in phantom), None)
    if other:
        out["invented shelf count"] = text + f" Count the shelf for {other}."
    # 2.8 a festival that is not the one in the facts (or none is coming)
    event = next((f["label"] for f in facts if f["metric"] == "days_to_event"), None)
    out["invented festival"] = text + f" Prepare for {'Diwali' if event == 'Holi' else 'Holi'}."
    return out


tests = []
for b in briefs:
    if b["writer"] != "ai":
        continue
    facts = load_facts(b)
    as_of = datetime.strptime(b["as_of"], "%Y-%m-%d %H:%M")
    for kind, broken in mutations(b, facts).items():
        problems, _, _ = writer.check_brief(broken, b["facts_used"], facts, as_of, items, categories)
        tests.append(dict(as_of=b["as_of"], store_id=b["store_id"], kind=kind, caught=bool(problems),
                          first_problem=problems[0] if problems else None))
tests = pd.DataFrame(tests)
tests.to_csv(ROOT / "eval" / "brief_checker_test.csv", index=False)
summary = tests.groupby("kind")["caught"].agg(["sum", "count"])
summary["catch_rate_pct"] = (100 * summary["sum"] / summary["count"]).round(1)
print(f"\nChecker test: {int(tests['caught'].sum())}/{len(tests)} broken briefs caught "
      f"({100 * tests['caught'].mean():.1f}%)")
print(summary.rename(columns={"sum": "caught", "count": "tests"}).to_string())
print("\nSaved eval/brief_scores.csv and eval/brief_checker_test.csv")
