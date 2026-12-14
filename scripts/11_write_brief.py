"""
ShelfWatch - AI 2: morning brief writer.

For one morning (as_of, normally 07:00) it writes 4 briefs: one per store for the store manager,
and one 3-store summary ("ALL") for the category manager. Each brief is the morning email:
"today's focus" (a few lines the AI writes) above tables built from SQL.

Steps for each brief:
1. Facts from SQL: fn_brief_facts(as_of) and fn_order_sheet(as_of) (sql/05_brief_facts.sql).
   Each fact gets an id (F01, F02 ...).
2. The AI writes "today's focus": at most 3 lines, 70 words or less, and lists the fact ids it used
   (prompts/brief.md). It never sees raw tables and never computes anything.
3. Code checks the text (scripts/brief_checks.py): every number, time and date from a cited fact,
   no invented items, warnings kept ("unconfirmed", "at least", "DATA GAP"), no made-up causes,
   no off-policy actions, the rush order mentioned when one saves sales. A failed check -> the AI
   tries again with the list of problems (up to 3 tries).
4. If the AI still fails (or is down), a template built by code from the same facts is used.
   The brief always goes out on time; AI prose is a nice-to-have.
5. Code adds the tables: running out before the next delivery (top 5 risk items, and whether each can
   be rushed), rush orders (most saved first), shelves to count, messages, tonight's order (totals here,
   every line in the CSV attachment), festival, yesterday. Every number in them comes from SQL as it is;
   Python only formats it (Rs 3,35,017, "today 10:00").
   Then the footer: data as of, tables from SQL, AI or template, numbers verified x/y, approved by.

Run:
  python scripts/11_write_brief.py --as-of "2026-11-05 07:00"
  python scripts/11_write_brief.py --eval                      (the 10 test mornings)
  python scripts/11_write_brief.py --as-of "2026-11-05 07:00" --template-only
Output: data/briefs/brief_<yyyymmdd-hhmm>.json and .md; score with eval/score_brief.py
"""

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

import bq
from ai_client import call_ai
from brief_checks import MAX_WORDS, fmt_number, validate, word_count

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "briefs"
SYSTEM_PROMPT = (ROOT / "prompts" / "brief.md").read_text(encoding="utf-8")

# =====================================================================
# 1. settings
# =====================================================================
STORES = ["GGN-01", "GGN-02", "GGN-03"]
ORDER_CUTOFF = "22:00"
# 10 test mornings, each with something to get right
EVAL_DATES = [
    "2026-11-05 07:00",  # demo: diwali build, phantom paneer, kaju katli runs out, rush milk chocolate
    "2026-11-07 07:00",  # unconfirmed supplier broadcast (dairy 45% short), diwali tomorrow
    "2026-09-10 07:00",  # data gap at GGN-02 yesterday
    "2026-06-17 07:00",  # an ordinary day
    "2026-03-03 07:00",  # holi tomorrow
    "2026-08-27 07:00",  # raksha bandhan tomorrow
    "2026-07-15 07:00",  # recall message (mango drink)
    "2026-05-28 07:00",  # store closure message (GGN-03 power cut)
    "2026-02-12 07:00",  # payment issue message
    "2026-10-18 07:00",  # rival outage message
]
SCHEMA = {
    "type": "object", "required": ["brief", "facts_used"],
    "properties": {"brief": {"type": "string"},
                   "facts_used": {"type": "array", "items": {"type": "string"}}},
}


# =====================================================================
# 2. facts from SQL
# =====================================================================
def read_facts(as_of):
    df = bq.query(f"select * from `{{p}}.{{d}}.fn_brief_facts`(datetime '{as_of:%Y-%m-%d %H:%M:%S}') "
                  "order by store_id, section, rank, metric")
    facts = []
    for r in df.itertuples():
        label = r.label if isinstance(r.label, str) else None
        if r.metric == "days_to_event":
            label = label.replace("_", " ").title()        # raksha_bandhan -> Raksha Bandhan
        facts.append(dict(store_id=r.store_id, section=r.section, rank=int(r.rank), metric=r.metric,
                          label=label,
                          value=None if pd.isna(r.value) else float(r.value),
                          value_ts=None if pd.isna(r.value_ts) else r.value_ts.to_pydatetime(),
                          note=r.note if isinstance(r.note, str) else None))
    return facts


def read_order_sheet(as_of):
    """fn_order_sheet(as_of): one row per store x item, as plain Python values (None for an empty cell)."""
    df = bq.query(f"select * from `{{p}}.{{d}}.fn_order_sheet`(datetime '{as_of:%Y-%m-%d %H:%M:%S}')")
    rows = df.astype(object).where(pd.notna(df), None).to_dict("records")
    for r in rows:
        for column in ("run_out_ts", "next_delivery", "rush_arrival"):
            if r[column] is not None:
                r[column] = pd.Timestamp(r[column]).to_pydatetime()
    return rows


def catalogue():
    """Every item name, multi-word category and festival name, to catch names the facts do not contain."""
    skus = bq.query("select sku_name, category from `{p}.{d}.dim_sku`")
    categories = [c for c in skus["category"].unique() if " and " in c]   # "dairy" alone is too generic to check
    events = bq.query("select distinct event_name from `{p}.{d}.dim_calendar` where event_name is not null")
    festivals = [e.replace("_", " ").title() for e in events["event_name"]]   # as the facts write them: Raksha Bandhan
    return skus["sku_name"].tolist(), categories + festivals


def facts_for(store, facts):
    """The facts one brief may use, numbered F01, F02 ..."""
    if store == "ALL":
        # the 3-store totals, every store's headline numbers and top item, and every shelf to count
        per_store = ("orders_vs_expected_pct", "osa_pct", "hours_loaded", "risk_high_items", "reorder_items",
                     "lost_sales_risk_total_inr", "rush_items", "rush_saves_total_inr")
        keep = [f for f in facts if f["store_id"] == "ALL"
                or f["section"] == "phantom"
                or (f["section"] == "risk" and f["rank"] == 1)
                or (f["rank"] == 0 and f["metric"] in per_store)]
    else:
        keep = [f for f in facts if f["store_id"] == store
                or (f["store_id"] == "ALL" and f["section"] in ("festival", "ops"))]
    # in the order of the brief: what to act on first
    order = {"risk": 0, "rush": 1, "phantom": 2, "ops": 3, "festival": 4, "yesterday": 5}
    keep = sorted(keep, key=lambda f: (order[f["section"]], f["store_id"], f["rank"], f["metric"]))
    return [dict(f, id=f"F{i:02d}") for i, f in enumerate(keep, start=1)]


# =====================================================================
# 3. numbers and times as the email shows them (formatting only, nothing computed)
# =====================================================================
def show_ts(ts):
    """'5 Nov 09:00', or '8 Nov' for a whole date (what the AI sees)."""
    if ts is None:
        return "-"
    return f"{ts.day} {ts:%b}" if ts.hour == 0 and ts.minute == 0 else f"{ts.day} {ts:%b %H:%M}"


def indian(v):
    """A whole number with Indian grouping: 335017 -> '3,35,017' (the last 3 digits, then pairs)."""
    digits = str(abs(int(round(v))))
    if len(digits) > 3:
        head, groups = digits[:-3], []
        while head:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join(groups) + "," + digits[-3:]
    return ("-" if v < 0 else "") + digits


def money(v):
    """'Rs 3,35,017'"""
    return f"Rs {indian(v)}"


def when(ts, as_of):
    """A time for the tables: 'today 10:00', 'tomorrow 07:00', 'yesterday 09:00' or '8 Nov 15:00'."""
    if ts is None:
        return "-"
    if ts.date() == as_of.date():
        return f"today {ts:%H:%M}"
    if ts.date() == as_of.date() + timedelta(days=1):
        return f"tomorrow {ts:%H:%M}"
    if ts.date() == as_of.date() - timedelta(days=1):
        return f"yesterday {ts:%H:%M}"
    return f"{ts.day} {ts:%b %H:%M}"


def cap(text):
    """First letter upper case, the rest as it is: 'today 10:00' -> 'Today 10:00'."""
    return text[:1].upper() + text[1:]


def signed_pct(v):
    return f"{v:+g}%"


def plain_pct(v):
    return f"{fmt_number(v)}%"


# =====================================================================
# 4. AI draft: "today's focus"
# =====================================================================
def ai_draft(store, as_of, facts, check, run_id):
    yday = (as_of - timedelta(hours=1)).date() - timedelta(days=1)
    lines = [f"{f['id']} | {f['store_id']} | {f['section']} | {f['label'] or '-'} | {f['metric']} | "
             f"{fmt_number(f['value']) if f['value'] is not None else '-'} | {show_ts(f['value_ts'])} | {f['note'] or '-'}"
             for f in facts]
    prompt = (f"Brief for: {'all 3 stores (category manager)' if store == 'ALL' else store}\n"
              f"Now: {as_of:%a} {as_of.day} {as_of:%b %Y %H:%M}. Yesterday: {yday:%a} {yday.day} {yday:%b}. "
              f"Tonight's order cutoff: {ORDER_CUTOFF}.\n\n"
              "Facts (id | store | section | label | metric | value | time | note):\n" + "\n".join(lines))
    return call_ai("brief", prompt, SCHEMA, system=SYSTEM_PROMPT,
                   check=lambda d: check(d["brief"], d["facts_used"]), run_id=run_id)


# =====================================================================
# 5. template "today's focus": same facts, fixed sentences (the fallback; always on time)
# =====================================================================
def template_brief(store, facts):
    used = []

    def cite(f):
        """Use a fact in the text: remember its id."""
        if f is not None:
            used.append(f["id"])
        return f

    def find(metric, label=None, section=None, rank=None, st=None):
        """The first fact that matches, or None."""
        for f in facts:
            if (f["metric"] == metric and (label is None or f["label"] == label)
                    and (section is None or f["section"] == section) and (rank is None or f["rank"] == rank)
                    and (st is None or f["store_id"] == st)):
                return f
        return None

    lines = []
    stores = STORES if store == "ALL" else [store]

    # 5.1 data gap first (it does not count toward the 3 lines)
    for s in stores:
        h = find("hours_loaded", st=s)
        if h and h["value"] < 18:
            cite(h)
            lines.append(f"DATA GAP: {s} has {fmt_number(h['value'])} of 18 hours loaded for yesterday; its numbers are incomplete.")

    # 5.2 line 1: the item with the most sales at risk (3-store brief: the store with the most sales at risk)
    if store == "ALL":
        totals = [f for f in facts if f["metric"] == "lost_sales_risk_total_inr" and f["store_id"] != "ALL"]
        worst = max(totals, key=lambda f: f["value"]) if totals else None
        top = find("on_hand", section="risk", rank=1, st=worst["store_id"]) if worst else None
        if worst and worst["value"] > 0 and top:
            high = cite(find("risk_high_items", st=worst["store_id"]))
            cite(worst)
            lines.append(f"- {worst['store_id']}: {fmt_number(high['value'])} items run out before tonight's order, "
                         f"{money(worst['value'])} of sales at risk; most at risk: {top['label']}.")
        else:
            lines.append("- No item runs out before tonight's order at any store.")
    else:
        left = cite(find("on_hand", section="risk", rank=1))
        if left:
            nxt = cite(find("next_delivery", section="risk", rank=1))
            if left["value"] == 0:
                stock = "out of stock now"
            else:
                out = cite(find("run_out_ts", section="risk", rank=1))
                stock = f"{fmt_number(left['value'])} left, runs out {show_ts(out['value_ts'])}"
            lines.append(f"- {left['label']}: {stock}, next delivery {show_ts(nxt['value_ts'])}.")
        else:
            lines.append("- No item runs out before tonight's order can arrive.")

    # 5.3 line 2: the rush order that saves the most (3-store brief: the rush totals)
    if store == "ALL":
        n, v = find("rush_items", st="ALL"), find("rush_saves_total_inr", st="ALL")
        if n and n["value"] > 0:
            cite(n)
            cite(v)
            lines.append(f"- Rush orders: {fmt_number(n['value'])} items would save {money(v['value'])} if placed this morning.")
    else:
        saves = [f for f in facts if f["metric"] == "rush_saves_inr"]
        if saves:
            best = cite(max(saves, key=lambda f: f["value"]))      # picking the biggest, not computing
            qty = cite(find("rush_qty", label=best["label"]))
            arrives = cite(find("rush_arrival", label=best["label"]))
            lines.append(f"- Place a rush order for {best['label']}: {fmt_number(qty['value'])} units, "
                         f"arrives {show_ts(arrives['value_ts'])}, saves {money(best['value'])}.")

    # 5.4 line 3: a shelf to count, else an unconfirmed message to check, else the festival ahead.
    #     Left out if it would break the word limit (it is in the tables anyway)
    third, third_ids = None, []
    phantom = find("phantom_stock_flag")
    unconfirmed = [f for f in facts if f["section"] == "ops" and (f["note"] or "").startswith("unconfirmed")]
    days, uplift = find("days_to_event"), find("event_uplift", rank=1)
    if phantom:
        since = find("no_sales_since", label=phantom["label"], st=phantom["store_id"])
        where = f" at {phantom['store_id']}" if store == "ALL" else ""
        since_text = f", no sales since {show_ts(since['value_ts'])}" if since else ""
        third = f"- Count the shelf: {phantom['label']}{where} shows {fmt_number(phantom['value'])} in the system{since_text}."
        third_ids = [phantom["id"]] + ([since["id"]] if since else [])
    elif unconfirmed:
        third = f"- Unconfirmed, please check: {unconfirmed[0]['note'].split('message: ', 1)[1]}"
        third_ids = [unconfirmed[0]["id"]]
    elif days and uplift:
        third = (f"- {days['label']} in {fmt_number(days['value'])} day{'' if days['value'] == 1 else 's'}: "
                 f"last year {uplift['label']} sold {fmt_number(uplift['value'])}x a normal day.")
        third_ids = [days["id"], uplift["id"]]
    if third and word_count("\n".join(lines + [third])) <= MAX_WORDS:
        lines.append(third)
        used += third_ids
    return "\n".join(lines), sorted(set(used))


# =====================================================================
# 6. the email's tables: rows from SQL, formatted here, never computed here
# =====================================================================
def section(title, columns=None, rows=None, empty=None, note=None, highlight=None, bold=None, align=None):
    """One block of the email: a heading, an optional note line, and a table (column names + rows of text;
    at most 5 columns, to read on a phone). A table with no rows shows the 'empty' line instead.
    note: **text** in it is shown in bold. highlight: the row numbers to highlight (items to rush now).
    bold: the column numbers to show in bold. align: 'left' puts every cell on the left (a table that
    mixes text and numbers); otherwise numbers are right-aligned."""
    return dict(title=title, note=note, columns=columns or [], rows=rows or [], empty=empty,
                highlight=highlight or [], bold=bold or [], align=align)


def fact_value(facts, store, section_name, metric, fmt):
    """One store-level fact (rank 0), formatted for a table; '-' when it is missing."""
    for f in facts:
        if (f["store_id"], f["section"], f["metric"], f["rank"]) == (store, section_name, metric, 0):
            return fmt(f["value"]) if f["value"] is not None else "-"
    return "-"


def data_loaded(facts, store):
    """'18 of 18 open hours loaded', with DATA GAP in front when hours are missing."""
    f = next((f for f in facts if f["store_id"] == store and f["metric"] == "hours_loaded"), None)
    if f is None:
        return "-"
    total = int(f["note"].split()[1])                 # the note says "of 18 open hours"
    gap = "DATA GAP: " if f["value"] < total else ""
    return f"{gap}{fmt_number(f['value'])} {f['note']} loaded"


def runs_out(r, as_of):
    """'Out now' for an item already empty, else when it runs out and how many are left: 'Today 09:00 (1 left)'."""
    if r["on_hand"] == 0 and r["run_out_ts"] is not None and r["run_out_ts"] <= as_of:
        return "Out now"
    return f"{cap(when(r['run_out_ts'], as_of))} ({indian(r['on_hand'])} left)"


def rush_rows(rows):
    """The row numbers of items to rush now, to highlight them."""
    return [i for i, r in enumerate(rows) if r["on_rush_list"]]


def can_rush(r, rush_section):
    """For a risk item: yes (it is in the rush orders), not worth it, or no (its supplier cannot rush)."""
    if r["on_rush_list"]:
        return f"Yes, see section {rush_section}"
    if r["can_expedite"]:
        return "Not worth it (saves under Rs 500)"
    return "No"


def running_out_note(rows, rush_section):
    """The line above the top risk items: how many can be rushed, or that the list is for information."""
    if not rows:
        return None
    rushable = len(rush_rows(rows))
    if rushable == 0:
        return "For your information: no rush order is worth placing for these; they come back with the next delivery."
    return f"{rushable} of these can be rushed now (highlighted): see section {rush_section}."


def phantom_section(number, facts, stores, as_of, show_store):
    rows = []
    for f in [f for f in facts if f["metric"] == "phantom_stock_flag" and f["store_id"] in stores]:
        since = next((g for g in facts if g["metric"] == "no_sales_since"
                      and g["store_id"] == f["store_id"] and g["label"] == f["label"]), None)
        row = [f["label"], indian(f["value"]) if f["value"] is not None else "-",
               cap(when(since["value_ts"], as_of)) if since else "-", "Count; if empty, correct the stock"]
        rows.append(([f["store_id"]] if show_store else []) + row)
    columns = (["Store"] if show_store else []) + ["Item", "System shows", "No sales since", "Action"]
    return section(f"{number}. Count these shelves (phantom stock)", columns, rows, "None today.")


def messages_section(number, facts, stores, as_of, show_store):
    """Ops messages from the last 24 hours (AI 1): confirmed ones with item and units, unconfirmed ones in the sender's words."""
    rows = []
    for f in [f for f in facts if f["section"] == "ops" and f["store_id"] in stores + ["ALL"]]:
        note = f["note"] or ""
        if note.startswith("unconfirmed"):
            status = "Unconfirmed, please check: " + note.split("message: ", 1)[1]
        else:
            status = cap(note)
        what = cap(f["metric"].replace("_", " "))
        if f["store_id"] == "ALL" and show_store is False:
            what += " (all stores)"
        row = [what, f["label"] or "-", indian(f["value"]) if f["value"] is not None else "-", status]
        rows.append(([f["store_id"].replace("ALL", "All stores")] if show_store else []) + row)
    columns = (["Store"] if show_store else []) + ["Message", "Item", "Units", "Status"]
    return section(f"{number}. Messages to check (last 24 hours)", columns, rows, "None in the last 24 hours.")


def festival_section(number, facts):
    days = next((f for f in facts if f["metric"] == "days_to_event"), None)
    if days is None:
        return section(f"{number}. Festival ahead", empty="No festival or match day in the next 10 days.")
    n = int(days["value"])
    if n == 0:
        ahead = "today"
    elif n == 1:
        ahead = "tomorrow"
    else:
        ahead = f"in {n} days"
    title = f"{number}. Festival ahead: {days['label']} {ahead} ({days['value_ts'].day} {days['value_ts']:%b})"
    uplifts = sorted([f for f in facts if f["metric"] == "event_uplift"], key=lambda f: f["rank"])
    rows = [[cap(f["label"]), f"{fmt_number(f['value'])}x"] for f in uplifts]
    # the uplift is last year's busiest of the next 3 festival days (the fact's note), and the forecast
    # behind tonight's order uses it (sql/03)
    note = (f"Last year's {days['label']}: each category's sales on its busiest of the next 3 festival days, "
            f"against a normal day. Tonight's order already uses this uplift." if uplifts else None)
    return section(title, ["Category", "Sales vs a normal day"], rows, "No festival history from last year.", note=note)


def yesterday_title(number, as_of):
    yday = (as_of - timedelta(hours=1)).date() - timedelta(days=1)
    return f"{number}. Yesterday ({yday:%a} {yday.day} {yday:%b})"


def store_sections(store, as_of, facts, sheet):
    """The tables under a store manager's brief, in the order they act on them."""
    mine = [r for r in sheet if r["store_id"] == store]
    top = sorted([r for r in mine if r["risk_rank"] is not None and r["risk_rank"] <= 5], key=lambda r: r["risk_rank"])
    rush = sorted([r for r in mine if r["rush_rank"] is not None], key=lambda r: r["rush_rank"])
    out = []

    # 6.1 running out: the top 5 of the risk list, and whether each one can be rushed
    out.append(section(
        "1. Running out before the next delivery (top 5 by sales at risk)",
        ["Item", "Runs out", "Back in stock", "Sales at risk", "Can it be rushed?"],
        [[r["sku_name"], runs_out(r, as_of), cap(when(r["next_delivery"], as_of)),
          money(r["lost_sales_risk_inr"]), can_rush(r, 2)] for r in top],
        "No item runs out before tonight's order can arrive.",
        note=running_out_note(top, 2), highlight=rush_rows(top)))

    # 6.2 rush orders: every item where a rush order saves at least Rs 500, the most saved first (rush_rank)
    saves = fact_value(facts, store, "risk", "rush_saves_total_inr", money)
    at_risk = fact_value(facts, store, "risk", "lost_sales_risk_total_inr", money)
    out.append(section(
        "2. Rush orders to place now (most saved first)",
        ["Item", "Order now (units)", "Arrives", "Sales at risk", "Rush saves"],
        [[r["sku_name"], indian(r["rush_qty"]), cap(when(r["rush_arrival"], as_of)),
          money(r["lost_sales_risk_inr"]), money(r["rush_saves_inr"])] for r in rush],
        "No rush order worth placing today (none saves Rs 500 or more).",
        note=(f"Placing these now could save **{saves}** of the **{at_risk}** at risk across the store, "
              f"if delivered on time." if rush else None),
        bold=[4]))

    # 6.3 shelves to count and messages to check
    out.append(phantom_section(3, facts, [store], as_of, show_store=False))
    out.append(messages_section(4, facts, [store], as_of, show_store=False))

    # 6.4 tonight's order: the totals here; every line is in the CSV attachment
    lines = [r for r in mine if r["reorder_qty"] > 0]
    items = fact_value(facts, store, "risk", "reorder_items", indian)
    value = fact_value(facts, store, "risk", "reorder_value_inr", money)
    suppliers = len({r["supplier_name"] for r in lines})
    out.append(section(f"5. Tonight's order: place by {ORDER_CUTOFF}",
                       note=(f"{items} items from {suppliers} supplier{'' if suppliers == 1 else 's'}, {value} at cost. "
                             f"Every line, by supplier, is in the attached CSV." if lines else None),
                       empty=None if lines else "Nothing to order tonight."))

    # 6.5 festival ahead and yesterday
    out.append(festival_section(6, facts))
    event_note = next((f["note"] for f in facts if f["store_id"] == store and f["metric"] == "expected_orders"), None)
    out.append(section(
        yesterday_title(7, as_of), ["Measure", "Value"],
        [["Orders", f"{fact_value(facts, store, 'yesterday', 'orders', indian)} vs "
                    f"{fact_value(facts, store, 'yesterday', 'expected_orders', indian)} expected "
                    f"({fact_value(facts, store, 'yesterday', 'orders_vs_expected_pct', signed_pct)})"],
         ["Units vs forecast", fact_value(facts, store, "yesterday", "units_vs_forecast_pct", signed_pct)],
         ["Availability", fact_value(facts, store, "yesterday", "osa_pct", plain_pct)],
         ["Out-of-stock item hours", fact_value(facts, store, "yesterday", "oos_hours", indian)],
         ["Lost sales", "at least " + fact_value(facts, store, "yesterday", "lost_sales_inr", money)],
         ["Sales value", fact_value(facts, store, "yesterday", "gmv_inr", money)],
         ["Data", data_loaded(facts, store)]],
        "No data for yesterday.", note=cap(event_note) if event_note else None, align="left"))
    return out


def all_sections(as_of, facts, sheet):
    """The tables under the 3-store brief (category manager): the same sections, with a Store column."""
    out = []

    # 6.6 stores at a glance
    rows = []
    for s in STORES + ["ALL"]:
        rows.append(["All stores" if s == "ALL" else s,
                     fact_value(facts, s, "risk", "lost_sales_risk_total_inr", money),
                     fact_value(facts, s, "risk", "risk_high_items", indian),
                     fact_value(facts, s, "risk", "rush_saves_total_inr", money),
                     f"{fact_value(facts, s, 'risk', 'reorder_items', indian)} items, "
                     f"{fact_value(facts, s, 'risk', 'reorder_value_inr', money)}"])
    out.append(section("1. Stores at a glance",
                       ["Store", "Sales at risk", "High-risk items", "Rush saves", "Tonight's order"], rows))

    # 6.7 each store's top 3 risk items, and every rush order (the most saved first, across the stores)
    top = sorted([r for r in sheet if r["risk_rank"] is not None and r["risk_rank"] <= 3],
                 key=lambda r: (r["store_id"], r["risk_rank"]))
    out.append(section(
        "2. Running out before the next delivery: each store's top 3 by sales at risk",
        ["Store", "Item", "Runs out", "Sales at risk", "Can it be rushed?"],
        [[r["store_id"], r["sku_name"], runs_out(r, as_of), money(r["lost_sales_risk_inr"]), can_rush(r, 3)]
         for r in top],
        "No item runs out before tonight's order at any store.",
        note=running_out_note(top, 3), highlight=rush_rows(top)))
    rush = sorted([r for r in sheet if r["rush_rank"] is not None],
                  key=lambda r: (-r["rush_saves_inr"], r["store_id"], r["rush_rank"]))
    saves = fact_value(facts, "ALL", "risk", "rush_saves_total_inr", money)
    at_risk = fact_value(facts, "ALL", "risk", "lost_sales_risk_total_inr", money)
    out.append(section(
        "3. Rush orders to place now (most saved first)",
        ["Store", "Item", "Order now (arrives)", "Sales at risk", "Rush saves"],
        [[r["store_id"], r["sku_name"], f"{indian(r['rush_qty'])} ({when(r['rush_arrival'], as_of)})",
          money(r["lost_sales_risk_inr"]), money(r["rush_saves_inr"])] for r in rush],
        "No rush order worth placing today (none saves Rs 500 or more).",
        note=(f"Placing these now could save **{saves}** of the **{at_risk}** at risk across the 3 stores, "
              f"if delivered on time." if rush else None),
        bold=[4]))

    # 6.8 shelves to count and messages, all stores
    out.append(phantom_section(4, facts, STORES, as_of, show_store=True))
    out.append(messages_section(5, facts, STORES, as_of, show_store=True))

    # 6.9 tonight's order: the totals (each store's is in section 1); every line is in the CSV attachment
    lines = [r for r in sheet if r["reorder_qty"] > 0]
    items = fact_value(facts, "ALL", "risk", "reorder_items", indian)
    value = fact_value(facts, "ALL", "risk", "reorder_value_inr", money)
    out.append(section(f"6. Tonight's order: place by {ORDER_CUTOFF}",
                       note=(f"{items} items for the 3 stores, {value} at cost (each store's total is in section 1). "
                             f"Every line, by store and supplier, is in the attached CSV." if lines else None),
                       empty=None if lines else "Nothing to order tonight."))

    # 6.10 festival ahead and yesterday by store
    out.append(festival_section(7, facts))
    rows = []
    for s in STORES + ["ALL"]:
        rows.append(["All stores" if s == "ALL" else s,
                     f"{fact_value(facts, s, 'yesterday', 'orders', indian)} vs "
                     f"{fact_value(facts, s, 'yesterday', 'expected_orders', indian)} "
                     f"({fact_value(facts, s, 'yesterday', 'orders_vs_expected_pct', signed_pct)})",
                     fact_value(facts, s, "yesterday", "osa_pct", plain_pct),
                     "at least " + fact_value(facts, s, "yesterday", "lost_sales_inr", money),
                     data_loaded(facts, s)])
    event_note = next((f["note"] for f in facts if f["store_id"] == "ALL" and f["metric"] == "expected_orders"), None)
    out.append(section(yesterday_title(8, as_of),
                       ["Store", "Orders vs expected", "Availability", "Lost sales", "Data"], rows,
                       note=cap(event_note) if event_note else None, align="left"))
    return out


def sections_markdown(sections):
    """All the tables as markdown, for the .md copy of each morning's briefs."""
    out = []
    for s in sections:
        out += [f"#### {s['title']}", ""]
        if s["note"]:
            out += [s["note"], ""]
        if s["columns"] and s["rows"]:
            out.append("| " + " | ".join(s["columns"]) + " |")
            out.append("|" + "---|" * len(s["columns"]))
            out += ["| " + " | ".join(str(c).replace("|", "/") for c in row) + " |" for row in s["rows"]]
            out.append("")
        elif s["empty"]:
            out += [s["empty"], ""]
    return "\n".join(out).strip()


def order_csv(store, sheet):
    """Tonight's order for the CSV attachment, the only place the order lines are listed: one row per item to
    order (every store for ALL), by store, arrival and supplier, at-risk items first. The column names are
    what the store manager sees in Excel."""
    rows = [r for r in sheet if r["reorder_qty"] > 0 and (store == "ALL" or r["store_id"] == store)]
    rows.sort(key=lambda r: (r["store_id"], r["next_delivery"], r["supplier_name"],
                             r["risk"] != "high", r["risk_rank"] is None, r["risk_rank"] or 0, r["sku_name"]))
    return [{"Supplier": r["supplier_name"], "Arrives": f"{r['next_delivery']:%Y-%m-%d %H:%M}", "Item": r["sku_name"],
             "Order (units)": int(r["reorder_qty"]), "Cases": int(r["reorder_cases"]),
             "Units per case": int(r["case_pack"]), "Cost (Rs)": int(r["reorder_cost_inr"]),
             "Stock now": int(r["on_hand"]), "At risk": "yes" if r["risk"] == "high" else "no",
             "Rush now": "yes" if r["on_rush_list"] else "no", "Item code": r["sku_id"], "Store": r["store_id"]}
            for r in rows]


# =====================================================================
# 7. footer and checks
# =====================================================================
def make_footer(as_of, passed, checked, writer, approved_by="pending", edited=False):
    """The verification footer. The app calls it again after a human edits or approves."""
    source = "focus by AI" if writer == "ai" else "focus by template (AI draft failed checks or AI unavailable)"
    return (f"Data as of {as_of.day} {as_of:%b %Y %H:%M} | tables from SQL | {source}"
            f"{', edited by a human' if edited else ''}, numbers verified {passed}/{checked} | approved by: {approved_by}")


def check_brief(text, used, facts, as_of, item_names, categories):
    """All brief checks with this morning's allowed times (the order cutoff anywhere; now, 07:00, only in a
    sentence that names no item) and dates (today, yesterday). Used by the writer and again by the app
    when a human edits the text."""
    yday = (as_of - timedelta(hours=1)).date() - timedelta(days=1)
    return validate(text, used, facts, extra_times=[ORDER_CUTOFF], now_time=f"{as_of:%H:%M}",
                    extra_dates=[(as_of.day, as_of.month), (yday.day, yday.month)],
                    item_names=item_names, category_names=categories)


# =====================================================================
# 8. one morning: 4 briefs
# =====================================================================
def write_morning(as_of, template_only=False):
    all_facts = read_facts(as_of)
    sheet = read_order_sheet(as_of)
    item_names, categories = catalogue()
    run_id = f"brief-{as_of:%Y%m%d-%H%M}-{datetime.now():%H%M%S}"
    briefs = []
    for store in STORES + ["ALL"]:
        facts = facts_for(store, all_facts)

        def check(text, ids):
            problems, _, _ = check_brief(text, ids, facts, as_of, item_names, categories)
            return problems

        # 8.1 AI draft (with retries inside call_ai), else the template
        result = None if template_only else ai_draft(store, as_of, facts, check, run_id)
        if result is not None and result["ok"]:
            text, used, writer = result["data"]["brief"].strip(), result["data"]["facts_used"], "ai"
        else:
            text, used = template_brief(store, facts)
            writer = "template"

        # 8.2 final check on what will be sent (the template is checked too)
        problems, checked, passed = check_brief(text, used, facts, as_of, item_names, categories)
        footer = make_footer(as_of, passed, checked, writer)

        # 8.3 the tables (from SQL as it is) and the order lines for the CSV
        sections = all_sections(as_of, all_facts, sheet) if store == "ALL" else store_sections(store, as_of, all_facts, sheet)
        briefs.append(dict(
            as_of=f"{as_of:%Y-%m-%d %H:%M}", store_id=store, writer=writer, text=text,
            sections=sections, table=sections_markdown(sections), order_csv=order_csv(store, sheet),
            footer=footer, words=word_count(text),
            facts_used=used, numbers_checked=checked, numbers_passed=passed, final_problems=problems,
            ai_attempts=None if result is None else result["attempts"],
            ai_problems=None if result is None else result["problems"],
            call_id=None if result is None else result["call_id"],
            facts=[dict(f, value_ts=f["value_ts"].isoformat() if f["value_ts"] else None) for f in facts],
        ))
        print(f"  {store}: {writer}, {word_count(text)} words, numbers {passed}/{checked}"
              f"{', PROBLEMS: ' + '; '.join(problems) if problems else ''}")
    return briefs


def save(as_of, briefs):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = OUT_DIR / f"brief_{as_of:%Y%m%d-%H%M}"
    stem.with_suffix(".json").write_text(json.dumps(briefs, indent=1), encoding="utf-8")
    md = []
    for b in briefs:
        title = "All stores" if b["store_id"] == "ALL" else b["store_id"]
        md += [f"## ShelfWatch morning brief - {title} - {as_of:%a} {as_of.day} {as_of:%b %Y}, {as_of:%H:%M}", "",
               "#### Today's focus", "", b["text"], "", b["table"], "", f"_{b['footer']}_", ""]
    stem.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
    return stem


# =====================================================================
# 9. main
# =====================================================================
if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--as-of", help='e.g. "2026-11-05 07:00"')
    args.add_argument("--eval", action="store_true", help="the 10 test mornings")
    args.add_argument("--template-only", action="store_true", help="skip the AI (test the fallback)")
    args = args.parse_args()

    dates = EVAL_DATES if args.eval else [args.as_of]
    if dates == [None]:
        raise SystemExit('Give --as-of "yyyy-mm-dd hh:mm" or --eval')
    for d in dates:
        as_of = datetime.strptime(d, "%Y-%m-%d %H:%M")
        print(f"{d}")
        stem = save(as_of, write_morning(as_of, args.template_only))
        print(f"  -> {stem.relative_to(ROOT)}.md")
