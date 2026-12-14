"""
ShelfWatch - the morning run: parse the last 24 hours of ops messages, then write the briefs.

Nothing is sent. The briefs wait in the app (app/app.py) for a person to approve or reject.

Steps (each one is logged to data/logs/run_log.jsonl):
  0. pre-checks: BigQuery answers (if not, stop: no brief without facts); a Gemini key is set
     (if not, run without AI: regex parser and template briefs)
  1. parse: messages received in the 24 hours before as_of go through AI 1 (regex fallback per batch).
     Their rows in ops_events are swapped for the new ones: read the table, drop that window, add
     the new rows, load it back. Running the same morning twice gives the same table, and it works
     in a BigQuery project that blocks DELETE. This runs first because the brief facts read
     the last 24 hours of ops_events.
  2. briefs: 4 briefs (3 stores + all stores) from fn_brief_facts(as_of): AI 2, template fallback
  3. hand-off: print what is waiting for approval

Run:
  python scripts/run_daily.py --as-of "2026-11-06 07:00"
  python scripts/run_daily.py --as-of "2026-11-06 07:00" --no-ai        (regex parser + template briefs)
  python scripts/run_daily.py --as-of "2026-11-06 07:00" --skip-parse   (briefs only)
Without --as-of it runs for today 07:00. The demo data ends on 30 Nov 2026, so use --as-of.
The 10 test mornings in 11_write_brief.py are the brief eval set: re-running one of them replaces
its saved briefs (re-score with eval/score_brief.py afterwards).

Production path: new data lands overnight -> a scheduled query rebuilds the marts (01, 02, 04)
around 05:30 -> a scheduler runs this script at 06:30 -> the analyst approves in the app at 07:00.
"""

import argparse
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

import bq

ROOT = Path(__file__).resolve().parents[1]
RUN_LOG = ROOT / "data" / "logs" / "run_log.jsonl"
APP_URL = "http://localhost:8501"


def load_script(name, file):
    """The parser and writer file names start with a digit, so they are loaded by path."""
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


parser = load_script("parse_messages", "10_parse_messages.py")
writer = load_script("write_brief", "11_write_brief.py")


# =====================================================================
# 1. the steps
# =====================================================================
def pre_checks(as_of):
    """BigQuery must answer (an error here stops the run). Returns the last hour of data loaded."""
    last = bq.query(f"select max(ts) as last_ts from `{{p}}.{{d}}.fact_store_hourly` "
                    f"where ts < datetime '{as_of:%Y-%m-%d %H:%M:%S}'")["last_ts"].iloc[0]
    return None if pd.isna(last) else pd.Timestamp(last).to_pydatetime()


def parse_window(as_of, use_ai, run_id):
    """Parse the messages received in the 24 hours before as_of and swap them into ops_events."""
    start = as_of - timedelta(hours=24)
    msgs, skus, names, pos_by_store, usual_qty = parser.read_inputs()
    msgs = msgs[(msgs["received_ts"] >= start) & (msgs["received_ts"] < as_of)].reset_index(drop=True)
    if msgs.empty:
        return dict(messages=0, events=0, note="no messages in the last 24 hours")

    # 1.1 the same reading and code steps as 10_parse_messages.py
    read, path = parser.read_messages(msgs, "ai" if use_ai else "regex", names, run_id)
    events = parser.build_events(msgs, read, path, (names, pos_by_store, usual_qty, skus))

    # 1.2 swap this window's rows: keep every other row, add the new ones, load the table back
    current = bq.query("select * from `{p}.{d}.ops_events`")
    keep = current[(current["received_ts"] < start) | (current["received_ts"] >= as_of)]
    table = pd.concat([keep, events[current.columns]], ignore_index=True)
    rows = bq.load(table, "ops_events", keep_schema=True)

    events = events[events["event_type"] != "none"]
    return dict(messages=len(msgs), events=len(events),
                auto_accepted=int((events["status"] == "auto_accepted").sum()),
                needs_review=int((events["status"] == "needs_review").sum()),
                regex_fallback=int((events["parse_path"] == "regex_fallback").sum()),
                replaced_rows=len(current) - len(keep), table_rows=rows)


def write_briefs(as_of, use_ai):
    """Write and save the 4 briefs. Returns counts for the log."""
    briefs = writer.write_morning(as_of, template_only=not use_ai)
    stem = writer.save(as_of, briefs)
    return dict(briefs=len(briefs),
                ai=sum(b["writer"] == "ai" for b in briefs),
                template=sum(b["writer"] == "template" for b in briefs),
                numbers=f"{sum(b['numbers_passed'] for b in briefs)}/{sum(b['numbers_checked'] for b in briefs)}",
                problems=sum(len(b["final_problems"]) for b in briefs),
                file=str(stem.relative_to(ROOT)) + ".json")


def timed(step, func, *args):
    """Run one step; return its log entry (status, seconds, counts or the error)."""
    started = time.time()
    try:
        result = func(*args)
        return dict(status="ok", seconds=round(time.time() - started, 1), **result)
    except Exception as e:                         # logged, and the run decides what to do next
        return dict(status="error", seconds=round(time.time() - started, 1), error=f"{type(e).__name__}: {e}"[:300])


# =====================================================================
# 2. main
# =====================================================================
if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--as-of", help='e.g. "2026-11-06 07:00" (default: today 07:00)')
    args.add_argument("--no-ai", action="store_true", help="regex parser and template briefs only")
    args.add_argument("--skip-parse", action="store_true", help="write the briefs only")
    args = args.parse_args()

    as_of = (datetime.strptime(args.as_of, "%Y-%m-%d %H:%M") if args.as_of
             else datetime.combine(datetime.now().date(), datetime.min.time()).replace(hour=7))
    run_id = f"daily-{as_of:%Y%m%d-%H%M}-{datetime.now():%H%M%S}"
    use_ai = not args.no_ai and bool(os.getenv("GEMINI_API_KEY"))
    log = dict(run_id=run_id, as_of=f"{as_of:%Y-%m-%d %H:%M}", started=datetime.now().isoformat(timespec="seconds"),
               ai="on" if use_ai else "off", steps={})
    print(f"Morning run for {as_of:%a %d %b %Y %H:%M} (AI {log['ai']})")
    if not use_ai and not args.no_ai:
        print("  no GEMINI_API_KEY in .env: regex parser and template briefs")

    # 2.1 pre-checks: no BigQuery, no run
    check = timed("pre_checks", lambda: dict(last_data_hour=str(pre_checks(as_of))))
    log["steps"]["pre_checks"] = check
    if check["status"] == "error":
        print(f"  BigQuery not reachable, nothing written: {check['error']}")
    else:
        print(f"  data loaded up to {check['last_data_hour']}")

        # 2.2 parse (a failure here still lets the briefs be written, from the ops_events already loaded)
        if args.skip_parse:
            log["steps"]["parse"] = dict(status="skipped")
        else:
            p = timed("parse", parse_window, as_of, use_ai, run_id)
            log["steps"]["parse"] = p
            if p["status"] == "error":
                print(f"  parse FAILED, briefs use the messages already loaded: {p['error']}")
            elif p["messages"] == 0:
                print("  parse: no messages in the last 24 hours")
            else:
                print(f"  parse: {p['messages']} messages -> {p['events']} events "
                      f"({p['auto_accepted']} auto-accepted, {p['needs_review']} need review"
                      f"{', ' + str(p['regex_fallback']) + ' by regex fallback' if p['regex_fallback'] else ''})")

        # 2.3 briefs
        b = timed("briefs", write_briefs, as_of, use_ai)
        log["steps"]["briefs"] = b
        if b["status"] == "error":
            print(f"  briefs FAILED: {b['error']}")
        else:
            print(f"  briefs: {b['briefs']} written ({b['ai']} AI, {b['template']} template), "
                  f"numbers {b['numbers']} verified -> {b['file']}")

    # 2.4 overall status: ok, partial (briefs written but parsing failed) or failed (no briefs)
    steps = log["steps"]
    if steps.get("briefs", {}).get("status") != "ok":
        log["status"] = "failed"
    elif steps.get("parse", {}).get("status") == "error":
        log["status"] = "partial"
    else:
        log["status"] = "ok"
    log["finished"] = datetime.now().isoformat(timespec="seconds")
    RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
    with RUN_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(log) + "\n")

    # 2.5 hand-off: a person approves in the app; this script never sends
    print(f"Run {log['status']}. Logged to {RUN_LOG.relative_to(ROOT)}")
    if log["status"] != "failed":
        print(f"  waiting for approval: streamlit run app/app.py -> {APP_URL}")
    sys.exit(0 if log["status"] != "failed" else 1)
