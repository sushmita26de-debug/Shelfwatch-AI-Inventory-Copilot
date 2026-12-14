"""
ShelfWatch - AI 1: ops message parser.

Turns chat messages ("toned milk 500 short 3 crates", "Rival A sec 49 shut since 2pm") into rows
of ops_events: event type, store, item, quantity in units, new arrival time, and a status
(auto_accepted or needs_review, with the reasons).

Split of work:
- The AI only reads: event type, and the item / quantity / unit / store / time words copied
  exactly from the message (prompts/parser.md).
- Code does everything that must be exact: item code (alias table + fuzzy score + same-day
  purchase orders), crates -> units (case_pack), the arrival date, duplicates, and the checks
  that decide auto-accept vs review.
- The regex parser does the reading step with fixed patterns. It is both the fallback when the
  AI fails and the baseline the AI is scored against. Both go through the same code checks.

Run:
  python scripts/10_parse_messages.py --mode ai              (all messages, AI + regex fallback)
  python scripts/10_parse_messages.py --mode regex           (all messages, regex only: the baseline)
  python scripts/10_parse_messages.py --mode ai --limit 40   (a quick test on the first 40)
  python scripts/10_parse_messages.py --mode ai --messages eval/parser_messy.csv
  add --reuse-reads (AI mode) to skip the AI and reuse its saved reads: re-runs only the code steps, no AI calls
  add --load to replace the ops_events table in BigQuery (AI mode, all messages only)
Output: data/parsed/ops_events_<mode>[_<input>].parquet; score it with eval/score_parser.py
"""

import argparse
import json
import re
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

import pandas as pd

import bq
from ai_client import call_ai

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "parsed"

# =====================================================================
# 1. settings
# =====================================================================
EVENT_TYPES = ["supplier_shortfall", "delivery_delay", "stock_mismatch", "recall", "rival_outage",
               "rival_sale", "rival_opening", "store_closure", "payment_issue", "rider_shortage",
               "weather", "demand_spike", "local_event"]
ROUTINE = {"supplier_shortfall", "delivery_delay"}     # the only events that may be auto-accepted
WINDOWS = ["09:00-12:00", "13:00-16:00", "16:00-20:00", "20:00-23:59"]

BATCH_SIZE = 20          # messages per AI call
PAUSE_SECONDS = 4        # between AI calls, to stay under the API's per-minute limit
MATCH_MIN = 0.80         # item match score needed to auto-accept
MATCH_MARGIN = 0.05      # the best item must beat the second best by this much
PO_BONUS = 0.03          # small boost for items with a purchase order at this store around now
PO_HOURS = 24            # "around now" = eta within 24 hours of the message
MAX_PO_MULTIPLE = 3      # a quantity above 3x the usual order goes to review
MIN_CONFIDENCE = 0.70    # AI confidence below this goes to review (never used alone to accept)
DUPLICATE_HOURS = 6      # same event, store and item within 6 hours = a repeat report

# how people name our stores in chat (the store version of sku_alias)
STORE_PATTERNS = {
    "GGN-01": r"ggn-?0?1\b|\bs(ec(tor)?)?\.?\s*49\b",
    "GGN-02": r"ggn-?0?2\b|\bdlf\s*(ph(ase)?\.?\s*)?(iv|4)\b",
    "GGN-03": r"ggn-?0?3\b|\bsohna\s*r(oa)?d\b",
}
PACK_WORDS = {"crate": "crate", "crates": "crate", "case": "case", "cases": "case", "box": "box",
              "boxes": "box", "tray": "tray", "trays": "tray", "bag": "bag", "bags": "bag"}


def norm(text):
    """Lower case, one spelling for litres, numbers split from units: 'Toned 1 Ltr' -> 'toned 1 l'."""
    t = str(text).lower()
    t = re.sub(r"(litres?|liters?|ltrs?)\b", "l", t)
    t = re.sub(r"(\d)([a-z])", r"\1 \2", t)            # 500ml -> 500 ml
    t = re.sub(r"[^a-z0-9. ]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def chat_store(msg):
    """The store whose chat the message came in; None for city ops and supplier broadcasts.
    (pandas 3 turns None into NaN in text columns, so test for a real string.)"""
    return msg.store_id if isinstance(msg.store_id, str) else None


def in_text(words, raw_text):
    return words is not None and norm(words) in norm(raw_text)


# =====================================================================
# 2. inputs: messages, items and their names, purchase orders
# =====================================================================
def read_inputs(messages_csv=None):
    if messages_csv:
        msgs = pd.read_csv(messages_csv, parse_dates=["received_ts"])
        msgs = msgs.drop_duplicates("msg_id")[["msg_id", "received_ts", "store_id", "sender_role", "raw_text"]]
    else:
        msgs = bq.query("select msg_id, received_ts, store_id, sender_role, raw_text from `{p}.{d}.ops_messages`")
    msgs = msgs.sort_values(["received_ts", "msg_id"]).reset_index(drop=True)

    skus = bq.query("select sku_id, sku_name, case_pack, pack_unit from `{p}.{d}.dim_sku`").set_index("sku_id")
    aliases = bq.query("select sku_id, alias_text from `{p}.{d}.sku_alias`")
    names = pd.concat([aliases.rename(columns={"alias_text": "name"}),
                       skus.reset_index()[["sku_id", "sku_name"]].rename(columns={"sku_name": "name"})])
    names["name"] = names["name"].map(norm)
    names = names.drop_duplicates()

    pos = bq.query("select store_id, sku_id, ordered_ts, eta_ts, qty_ordered from `{p}.{d}.fact_inbound`")
    usual_qty = pos.groupby(["store_id", "sku_id"])["qty_ordered"].median().to_dict()
    pos_by_store = {s: g for s, g in pos.groupby("store_id")}
    return msgs, skus, names, pos_by_store, usual_qty


# =====================================================================
# 3. AI reading step (batches of 20 messages)
# =====================================================================
NULLABLE = lambda t: {"type": [t, "null"]}
SCHEMA = {
    "type": "object", "required": ["messages"],
    "properties": {"messages": {"type": "array", "items": {
        "type": "object", "required": ["msg_id", "events"],
        "properties": {
            "msg_id": {"type": "string"},
            "events": {"type": "array", "items": {
                "type": "object",
                "required": ["event_type", "item_text", "qty", "unit_word", "store_text",
                             "eta_text", "eta_time", "eta_window", "confidence"],
                "properties": {
                    "event_type": {"type": "string", "enum": EVENT_TYPES},
                    "item_text": NULLABLE("string"), "qty": NULLABLE("number"),
                    "unit_word": NULLABLE("string"), "store_text": NULLABLE("string"),
                    "eta_text": NULLABLE("string"), "eta_time": NULLABLE("string"),
                    "eta_window": {"type": ["string", "null"], "enum": WINDOWS + [None]},
                    "confidence": {"type": "number"},
                }}}}}}},
}
SYSTEM_PROMPT = (ROOT / "prompts" / "parser.md").read_text(encoding="utf-8")


def ai_read(batch, run_id):
    """Send one batch; return {msg_id: [events]} or None if the AI failed (-> regex fallback)."""
    texts = dict(zip(batch["msg_id"], batch["raw_text"]))
    lines = [f"{r.msg_id} | {r.received_ts:%Y-%m-%d %H:%M} | chat of {r.store_id or 'all stores'} | "
             f"{r.sender_role} | {r.raw_text}" for r in batch.itertuples()]
    prompt = "Messages (msg_id | received | chat | sender | text):\n" + "\n".join(lines)

    def check(data):
        """Code checks on the AI answer; any problem -> the client retries with this list."""
        problems = []
        ids = [m["msg_id"] for m in data["messages"]]
        if sorted(ids) != sorted(texts):
            problems.append(f"return each msg_id exactly once; missing {sorted(set(texts) - set(ids))}, "
                            f"extra {sorted(set(ids) - set(texts))}")
        for m in data["messages"]:
            raw = texts.get(m["msg_id"], "")
            for ev in m["events"]:
                for field in ("item_text", "store_text", "eta_text"):
                    if ev[field] is not None and in_text(ev[field], raw) is False:
                        problems.append(f"{m['msg_id']}: {field} '{ev[field]}' is not in the message; copy the words exactly")
                if ev["item_text"] and re.search(r"\bx\s*\d|\d+\s*(crates?|cases?|boxes|trays?|bags?|pcs|pkts)\b", ev["item_text"].lower()):
                    problems.append(f"{m['msg_id']}: item_text '{ev['item_text']}' includes the quantity; put it in qty and unit_word")
                if ev["qty"] is not None and re.search(rf"\b{int(ev['qty'])}\b", raw) is None:
                    problems.append(f"{m['msg_id']}: qty {ev['qty']} is not in the message")
                if ev["eta_time"] is not None and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", ev["eta_time"]) is None:
                    problems.append(f"{m['msg_id']}: eta_time must be HH:MM in 24 hours")
        return problems

    result = call_ai("parser", prompt, SCHEMA, system=SYSTEM_PROMPT, check=check, run_id=run_id)
    if result["ok"] is False:
        return None
    return {m["msg_id"]: m["events"] for m in result["data"]["messages"]}


# =====================================================================
# 4. regex reading step (fallback and baseline): fixed patterns, same output shape as the AI
# =====================================================================
KEYWORDS = {
    "supplier_shortfall": r"\bshort\b|less than po",
    "delivery_delay": r"delay|\blate\b|stuck|will reach|coming (by|tonight|after)",
    "stock_mismatch": r"in system but|count (does not|doesn.t) match",
    "recall": r"\brecall",
    "rival_outage": r"rival.*\b(down|shut|unavailable|closed)\b",
    "rival_sale": r"rival.*\b(off|sale|discount)\b",
    "rival_opening": r"rival.*\bopen(ed|ing)?\b",
    "store_closure": r"power cut|store (is )?offline|store (is )?shut",
    "payment_issue": r"\bupi\b|payment|checkout",
    "rider_shortage": r"riders? (protest|strike)|logged in",
    "weather": r"\brain|waterlog|heatwave",
    "demand_spike": r"selling (crazy|fast|out)|demand (spike|surge)",
    "local_event": r"\bmela\b|wedding|screening",
}
# wider word lists for the sanity check in 5.5 (does the message back up the AI's event type?).
# kept apart from KEYWORDS so loosening the check does not change what the regex parser reads
EVENT_WORDS = {
    "supplier_shortfall": r"\bsho?rt\b|\bless\b|balance",
    "delivery_delay": r"delay|\blate\b|stuck|breakdown|will (reach|come)|coming|\btill\b",
}
WINDOW_WORDS = [(r"later this morning|by noon", "09:00-12:00"), (r"after lunch|afternoon", "13:00-16:00"),
                (r"evening", "16:00-20:00"), (r"tonight|late night", "20:00-23:59")]


def regex_read(raw_text, names):
    text = raw_text.lower()
    types = [t for t, pattern in KEYWORDS.items() if re.search(pattern, text)]
    if "rival_outage" in types or "rival_sale" in types or "rival_opening" in types:
        types = [t for t in types if t != "store_closure"]
    if not types:
        return []
    # two routine events in one message ("milk short 10, bread delayed"): read each clause separately
    if set(types) == ROUTINE and "," in raw_text:
        events = []
        for clause in raw_text.split(","):
            events += regex_read(clause, names)
        return events
    return [regex_fields(t, raw_text, names) for t in types]


def regex_fields(event_type, raw_text, names):
    text = norm(raw_text)
    # 4.1 item: the longest known name that appears in the text
    item = None
    if event_type in ROUTINE | {"stock_mismatch", "recall", "demand_spike"}:
        found = [n for n in names["name"].unique() if re.search(rf"(^| ){re.escape(n)}( |$)", text)]
        item = max(found, key=len) if found else None
    # 4.2 store words
    store_text = None
    for pattern in STORE_PATTERNS.values():
        m = re.search(pattern, raw_text.lower())
        if m:
            store_text = m.group(0)
            break
    # 4.3 quantity: first number left after removing the item and store words
    rest = text.replace(item, " ") if item else text
    if store_text:
        rest = rest.replace(norm(store_text), " ")
    qty, unit_word = None, None
    if event_type in {"supplier_shortfall", "stock_mismatch"}:
        m = re.search(r"\b(\d+)\s*(crates?|cases?|box(es)?|trays?|bags?|pcs|pkts)?\b", rest)
        if m:
            qty, unit_word = int(m.group(1)), m.group(2)
    # 4.4 arrival time
    eta_text = eta_time = eta_window = None
    if event_type == "delivery_delay":
        m = re.search(r"by (\d{1,2})(:(\d{2}))?\s*(am|pm)?\b", raw_text.lower())
        if m:
            hour, minute = int(m.group(1)), int(m.group(3) or 0)
            hour = hour + 12 if m.group(4) == "pm" and hour < 12 else 0 if m.group(4) == "am" and hour == 12 else hour
            if hour <= 23 and minute <= 59:       # "short by 24 pcs" is not a time
                eta_text, eta_time = m.group(0), f"{hour:02d}:{minute:02d}"
        else:
            for pattern, window in WINDOW_WORDS:
                m = re.search(pattern, raw_text.lower())
                if m:
                    eta_text, eta_window = m.group(0), window
                    break
    return dict(event_type=event_type, item_text=item, qty=qty, unit_word=unit_word, store_text=store_text,
                eta_text=eta_text, eta_time=eta_time, eta_window=eta_window, confidence=None)


# =====================================================================
# 5. code steps shared by both paths: store, item, units, time, checks, status
# =====================================================================
def match_store(words):
    for store_id, pattern in STORE_PATTERNS.items():
        if re.search(pattern, str(words).lower()):
            return store_id
    return None


def match_item(item_text, store_id, ts, names, pos_by_store):
    """Best item code for the words, the runner-up, and the score (0 to 1)."""
    t = norm(item_text)
    t_words = set(t.split())

    def score(name):
        name_words = name.split()
        if t == name:
            return 1.0                          # exact name or alias
        if t_words <= set(name_words):          # every word of the text is in the name:
            return 0.80 + 0.20 * len(t_words) / len(name_words)   # more of the name covered = better
        # a typo or a different size ("diapers l" vs "diapers m"): kept below MATCH_MIN,
        # so it can be suggested to the reviewer but never auto-accepted
        return min(SequenceMatcher(None, t, name).ratio(), MATCH_MIN - 0.01)

    scores = names.assign(score=names["name"].map(score)).groupby("sku_id")["score"].max()
    # small boost for items with an order at this store due around now (known at message time)
    if store_id in pos_by_store:
        p = pos_by_store[store_id]
        near = p[(p["ordered_ts"] <= ts) & ((p["eta_ts"] - ts).abs() <= pd.Timedelta(hours=PO_HOURS))]
        on_order = scores.index.isin(near["sku_id"].unique())
        # only between proper matches: the bonus never lifts a typo over the auto-accept bar
        scores = scores + (on_order & (scores >= MATCH_MIN)) * PO_BONUS
    top = scores.sort_values(ascending=False)
    return top.index[0], round(float(min(top.iloc[0], 1.0)), 3), top.index[1], round(float(top.iloc[1]), 3)


def resolve_eta(eta_time, received_ts):
    """Exact time -> the next time the clock shows it after the message."""
    hour, minute = map(int, eta_time.split(":"))
    eta = received_ts.replace(hour=hour, minute=minute, second=0)
    return eta if eta > received_ts else eta + timedelta(days=1)


def finish_event(msg, ev, event_no, parse_path, ctx):
    names, pos_by_store, usual_qty, skus = ctx
    reasons = []
    row = dict(msg_id=msg.msg_id, received_ts=msg.received_ts, event_no=event_no, event_type=ev["event_type"],
               store_id=None, item_text=ev["item_text"], sku_id=None, match_score=None, runner_up_sku_id=None,
               qty=ev["qty"], unit=None, qty_units=None, eta_ts=None, eta_window=ev["eta_window"],
               llm_confidence=ev["confidence"], parse_path=parse_path)

    # 5.1 store: the words in the text if any, else the chat it came in, else all stores
    text_store = match_store(ev["store_text"]) if ev["store_text"] else None
    if ev["store_text"] and text_store is None:
        reasons.append(f"store words '{ev['store_text']}' not recognised")
    if text_store and chat_store(msg) and text_store != chat_store(msg):
        reasons.append(f"text names {text_store} but came in the {chat_store(msg)} chat")
    row["store_id"] = text_store or chat_store(msg) or "ALL"

    # 5.2 item: must be in the message, then matched by code
    if ev["item_text"] and in_text(ev["item_text"], msg.raw_text) is False:
        reasons.append("item words not in the message (dropped)")
        row["item_text"] = None
    if row["item_text"]:
        sku, score, runner_up, runner_up_score = match_item(row["item_text"], row["store_id"], msg.received_ts,
                                                           names, pos_by_store)
        row.update(sku_id=sku, match_score=score, runner_up_sku_id=runner_up)
        if score < MATCH_MIN:
            reasons.append(f"item match weak ({score})")
        elif score - runner_up_score < MATCH_MARGIN:
            reasons.append(f"item unclear: {skus.loc[sku, 'sku_name']} or {skus.loc[runner_up, 'sku_name']}")
    elif ev["event_type"] in ROUTINE:
        reasons.append("no item")

    # 5.3 quantity in selling units: pack words (crates, cases ...) x case_pack
    if row["qty"] is not None:
        pack = PACK_WORDS.get(str(ev["unit_word"]).lower().strip())
        row["unit"] = pack or "units"
        if pack and row["sku_id"]:
            row["qty_units"] = int(row["qty"] * skus.loc[row["sku_id"], "case_pack"])
            if pack != skus.loc[row["sku_id"], "pack_unit"]:
                reasons.append(f"says {pack} but the item comes in a {skus.loc[row['sku_id'], 'pack_unit']}")
        elif pack is None:
            row["qty_units"] = int(row["qty"])
        usual = usual_qty.get((row["store_id"], row["sku_id"]))
        if usual and row["qty_units"] and row["qty_units"] > MAX_PO_MULTIPLE * usual:
            reasons.append(f"{row['qty_units']} units is over {MAX_PO_MULTIPLE}x the usual order of {usual:.0f}")
    elif ev["event_type"] == "supplier_shortfall" and row["item_text"]:
        reasons.append("no quantity")

    # 5.4 arrival time: an exact time becomes a date-time; a vague one stays a window
    if ev["eta_time"]:
        row["eta_ts"] = resolve_eta(ev["eta_time"], msg.received_ts)
    elif ev["event_type"] == "delivery_delay" and ev["eta_text"] and ev["eta_window"] is None:
        reasons.append(f"arrival time '{ev['eta_text']}' not understood")   # e.g. "in 2 hrs"

    # 5.5 the words must back up the event type (catches a misread type)
    if ev["event_type"] in ROUTINE and re.search(EVENT_WORDS[ev["event_type"]], msg.raw_text.lower()) is None:
        reasons.append(f"no {ev['event_type']} words in the message")

    # 5.6 high-stakes types always go to a human; AI confidence alone never accepts
    if ev["event_type"] not in ROUTINE:
        reasons.append(f"{ev['event_type']}: always reviewed")
    if ev["confidence"] is not None and ev["confidence"] < MIN_CONFIDENCE:
        reasons.append(f"low AI confidence ({ev['confidence']})")

    row["status"] = "needs_review" if reasons else "auto_accepted"
    row["review_reason"] = "; ".join(reasons) or None
    return row


def no_event_row(msg, parse_path):
    """A message with no event. The regex parser cannot be sure, so a human glances at it."""
    unsure = parse_path != "llm"
    return dict(msg_id=msg.msg_id, received_ts=msg.received_ts, event_no=1, event_type="none",
                store_id=chat_store(msg) or "ALL", parse_path=parse_path,
                status="needs_review" if unsure else "auto_accepted",
                review_reason="regex found no event: check by hand" if unsure else None)


# =====================================================================
# 6. duplicates: the same event, store and item reported again within 6 hours
# =====================================================================
def mark_duplicates(events):
    events["duplicate_of_msg_id"] = None
    first_seen = {}
    for i, r in events.iterrows():
        if r["event_type"] not in ROUTINE or pd.isna(r["sku_id"]):
            continue
        key = (r["event_type"], r["store_id"], r["sku_id"])
        if key in first_seen and r["received_ts"] - first_seen[key][1] <= pd.Timedelta(hours=DUPLICATE_HOURS):
            events.at[i, "duplicate_of_msg_id"] = first_seen[key][0]
        else:
            first_seen[key] = (r["msg_id"], r["received_ts"])
    return events


# =====================================================================
# 7. parse a set of messages (used by main below and by scripts/run_daily.py)
# =====================================================================
def read_messages(msgs, mode, names, run_id, saved_reads=None):
    """Reading step for every message. Returns (read, path): {msg_id: [events]}, {msg_id: how it was read}.
    mode "ai": AI in batches of 20 (a failed batch falls back to regex); "regex": regex only.
    saved_reads: earlier AI reads to reuse instead of calling the AI (re-runs the code steps with no AI calls)."""
    read, path = {}, {}
    if mode == "ai" and saved_reads is not None:
        for r in msgs.itertuples():
            read[r.msg_id], path[r.msg_id] = saved_reads[r.msg_id]["events"], saved_reads[r.msg_id]["path"]
    elif mode == "ai":
        for start in range(0, len(msgs), BATCH_SIZE):
            batch = msgs.iloc[start:start + BATCH_SIZE]
            answer = ai_read(batch, run_id)
            if answer is None:                    # e.g. Gemini busy (503) on all 3 attempts
                print("  AI failed, one more try in 60 s")
                time.sleep(60)
                answer = ai_read(batch, run_id)
            for r in batch.itertuples():
                if answer is not None:
                    read[r.msg_id], path[r.msg_id] = answer.get(r.msg_id, []), "llm"
                else:
                    read[r.msg_id], path[r.msg_id] = regex_read(r.raw_text, names), "regex_fallback"
            print(f"  batch {start // BATCH_SIZE + 1}: {'ok' if answer is not None else 'AI failed -> regex'}")
            time.sleep(PAUSE_SECONDS)
    else:
        for r in msgs.itertuples():
            read[r.msg_id], path[r.msg_id] = regex_read(r.raw_text, names), "regex"
    return read, path


def build_events(msgs, read, path, ctx):
    """Code steps for every event read (item, units, time, checks), then repeats marked."""
    rows = []
    for msg in msgs.itertuples():
        events = read[msg.msg_id]
        if not events:
            rows.append(no_event_row(msg, path[msg.msg_id]))
        for i, ev in enumerate(events, start=1):
            rows.append(finish_event(msg, ev, i, path[msg.msg_id], ctx))
    events = mark_duplicates(pd.DataFrame(rows))
    events["parsed_ts"] = datetime.now().replace(microsecond=0)
    return events


# =====================================================================
# 8. main
# =====================================================================
if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--mode", choices=["ai", "regex"], required=True)
    args.add_argument("--messages", help="CSV of messages instead of the ops_messages table")
    args.add_argument("--limit", type=int, help="only the first N messages")
    args.add_argument("--load", action="store_true", help="replace ops_events in BigQuery")
    args.add_argument("--reuse-reads", action="store_true",
                      help="AI mode: reuse the saved AI reads (no AI calls), to re-run only the code steps")
    args = args.parse_args()

    msgs, skus, names, pos_by_store, usual_qty = read_inputs(args.messages)
    if args.limit:
        msgs = msgs.head(args.limit)
    ctx = (names, pos_by_store, usual_qty, skus)
    run_id = f"parser-{datetime.now():%Y%m%d-%H%M%S}"
    print(f"{len(msgs)} messages, mode {args.mode}")

    # 8.1 reading step: AI in batches (a failed batch falls back to regex), or regex only.
    #     the AI's raw reads are saved, so a change to the code steps can be re-scored with no AI calls
    suffix = f"_{Path(args.messages).stem}" if args.messages else ""
    reads_file = OUT_DIR / f"reads_ai{suffix}.json"
    saved = None
    if args.mode == "ai" and args.reuse_reads:
        saved = json.loads(reads_file.read_text(encoding="utf-8"))
        print(f"  reusing AI reads from {reads_file.name}")
    read, path = read_messages(msgs, args.mode, names, run_id, saved)
    if args.mode == "ai" and saved is None:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        reads_file.write_text(json.dumps({m: {"path": path[m], "events": read[m]} for m in read}), encoding="utf-8")

    # 8.2 code steps for every event
    events = build_events(msgs, read, path, ctx)

    # 8.3 save, summarise, optionally load
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"ops_events_{args.mode}{suffix}.parquet"
    events.to_parquet(out, index=False)
    print(f"{len(events)} events -> {out.relative_to(ROOT)}")
    print(events["status"].value_counts().to_string())
    print(events["parse_path"].value_counts().to_string())

    if args.load:
        if args.mode != "ai" or args.messages or args.limit:
            raise SystemExit("--load is only for a full AI run on ops_messages")
        print(f"Loaded {bq.load(events, 'ops_events')} rows into ops_events")
