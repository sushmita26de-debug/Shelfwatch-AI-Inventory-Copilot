"""
ShelfWatch - score the message parser against the true labels.

Labels:
- ops_messages -> shelfwatch_answer_key.answer_key_messages (made by the generator)
- eval/parser_messy.csv -> the label columns in that file (written by hand)

Scores every parser run found in data/parsed/ (ops_events_<mode>[_parser_messy].parquet):
- auto-accept accuracy: of the rows nobody reviews, how many are fully right (target 95%+)
- silent misses: real events that ended up auto-accepted as "no event" (the dangerous error)
- messages handled with no human: share of messages where every row was auto-accepted
- event recall and field accuracy: store, item, quantity in units, arrival time
- duplicates caught

Writes eval/parser_scores.csv (the eval table) and data/parsed/errors_<run>.csv (every wrong
event, for eval/failure_log.md).

Run:  python eval/score_parser.py
"""

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bq  # noqa: E402

PARSED = ROOT / "data" / "parsed"
ROUTINE = {"supplier_shortfall", "delivery_delay"}


# =====================================================================
# 1. labels
# =====================================================================
def read_labels(source):
    if source == "ops_messages":
        labels = bq.query("select * from `{p}.{d}_answer_key.answer_key_messages`")
        texts = bq.query("select msg_id, raw_text from `{p}.{d}.ops_messages`")
    else:
        labels = pd.read_csv(ROOT / "eval" / "parser_messy.csv", parse_dates=["received_ts", "eta_ts"])
        texts = labels.drop_duplicates("msg_id")[["msg_id", "raw_text"]]
        # store_id in the file is the chat the message came in; event_store_id is the true store
        labels = labels.drop(columns=["store_id"]).rename(columns={"event_store_id": "store_id"})
    return labels, dict(zip(texts["msg_id"], texts["raw_text"]))


# =====================================================================
# 2. compare one predicted event with one true event
# =====================================================================
def same(a, b):
    if pd.isna(a) and pd.isna(b):
        return True
    if pd.isna(a) or pd.isna(b):
        return False
    return a == b


def field_errors(pred, true):
    """List of wrong fields (empty = fully right). Arrival time is only checked for delays."""
    wrong = []
    if same(pred["store_id"], true["store_id"]) is False:
        wrong.append("store")
    if same(pred["sku_id"], true["sku_id"]) is False:
        wrong.append("item")
    if true["event_type"] in ROUTINE | {"stock_mismatch"} and same(pred["qty_units"], true["qty_units"]) is False:
        wrong.append("qty_units")
    if true["event_type"] == "delivery_delay":
        if same(pred["eta_ts"], true["eta_ts"]) is False or same(pred["eta_window"], true["eta_window"]) is False:
            wrong.append("eta")
    return wrong


# =====================================================================
# 3. score one run
# =====================================================================
def score_run(pred, labels, texts, run):
    true_events = labels[labels["event_type"] != "none"]
    errors, auto_right, auto_total, silent_misses = [], 0, 0, 0
    found, fully_right = 0, 0
    field_wrong = {"store": 0, "item": 0, "qty_units": 0, "eta": 0}

    for msg_id, p_rows in pred.groupby("msg_id"):
        t_rows = true_events[true_events["msg_id"] == msg_id]
        p_events = p_rows[p_rows["event_type"] != "none"]
        used = set()

        # 3.1 pair each true event with a predicted one of the same type (same item first)
        for _, t in t_rows.iterrows():
            options = p_events[(p_events["event_type"] == t["event_type"]) & ~p_events.index.isin(used)]
            if options.empty:
                silent = (p_rows["status"] == "auto_accepted").all()
                silent_misses += int(silent)
                errors.append(dict(run=run, msg_id=msg_id, text=texts.get(msg_id), problem="event missed",
                                   true=t["event_type"], predicted=", ".join(p_rows["event_type"]),
                                   status=", ".join(p_rows["status"]), silent=silent))
                continue
            best = options[options["sku_id"] == t["sku_id"]]
            p = (best if len(best) else options).iloc[0]
            used.add(p.name)
            found += 1
            wrong = field_errors(p, t)
            for w in wrong:
                field_wrong[w] += 1
            fully_right += int(not wrong)
            if p["status"] == "auto_accepted":
                auto_total += 1
                auto_right += int(not wrong)
            if wrong:
                errors.append(dict(run=run, msg_id=msg_id, text=texts.get(msg_id), problem="wrong " + ", ".join(wrong),
                                   true=f"{t['event_type']} {t['store_id']} {t['sku_id']} {t['qty_units']} {t['eta_ts']} {t['eta_window']}",
                                   predicted=f"{p['event_type']} {p['store_id']} {p['sku_id']} {p['qty_units']} {p['eta_ts']} {p['eta_window']}",
                                   status=p["status"], silent=p["status"] == "auto_accepted"))

        # 3.2 predicted events with no true event behind them (invented)
        for i, p in p_events[~p_events.index.isin(used)].iterrows():
            if p["status"] == "auto_accepted":
                auto_total += 1
            errors.append(dict(run=run, msg_id=msg_id, text=texts.get(msg_id), problem="extra event",
                               true=", ".join(t_rows["event_type"]) or "none", predicted=p["event_type"],
                               status=p["status"], silent=p["status"] == "auto_accepted"))

        # 3.3 "no event" rows that were auto-accepted: right only if the message truly has none
        for _, p in p_rows[(p_rows["event_type"] == "none") & (p_rows["status"] == "auto_accepted")].iterrows():
            auto_total += 1
            auto_right += int(t_rows.empty)

    by_msg = pred.groupby("msg_id")["status"].apply(lambda s: (s == "auto_accepted").all())
    dup_true = labels[labels["duplicate_of_msg_id"].notna() & labels["event_type"].isin(ROUTINE)]["msg_id"]
    dup_caught = pred[pred["msg_id"].isin(dup_true) & pred["duplicate_of_msg_id"].notna()]["msg_id"].nunique()

    n_true = len(true_events)
    scores = {
        "run": run,
        "messages": pred["msg_id"].nunique(),
        "true_events": n_true,
        "auto_accept_accuracy_pct": round(100 * auto_right / auto_total, 1) if auto_total else None,
        "auto_accepted_rows": auto_total,
        "silent_misses": silent_misses,
        "messages_no_human_pct": round(100 * by_msg.mean(), 1),
        "event_recall_pct": round(100 * found / n_true, 1) if n_true else None,
        "events_fully_right_pct": round(100 * fully_right / n_true, 1) if n_true else None,
        **{f"wrong_{k}": v for k, v in field_wrong.items()},
        "duplicates_caught": f"{dup_caught}/{dup_true.nunique()}",
        "ai_fallback_messages": int((pred.drop_duplicates("msg_id")["parse_path"] == "regex_fallback").sum()),
    }
    return scores, pd.DataFrame(errors)


# =====================================================================
# 4. main: every run in data/parsed/
# =====================================================================
if __name__ == "__main__":
    runs = sorted(PARSED.glob("ops_events_*.parquet"))
    if not runs:
        raise SystemExit("No parser output in data/parsed/. Run scripts/10_parse_messages.py first.")
    label_cache, rows = {}, []
    for path in runs:
        run = path.stem.replace("ops_events_", "")
        source = "parser_messy" if run.endswith("_parser_messy") else "ops_messages"
        if source not in label_cache:
            label_cache[source] = read_labels(source)
        labels, texts = label_cache[source]
        pred = pd.read_parquet(path)
        labels = labels[labels["msg_id"].isin(pred["msg_id"])]       # a --limit run is scored on its messages
        scores, errors = score_run(pred, labels, texts, run)
        rows.append(scores)
        errors.to_csv(PARSED / f"errors_{run}.csv", index=False)

    table = pd.DataFrame(rows).set_index("run").T
    print(table.to_string())
    table.to_csv(ROOT / "eval" / "parser_scores.csv")
    print("\nSaved eval/parser_scores.csv; every error in data/parsed/errors_<run>.csv")
