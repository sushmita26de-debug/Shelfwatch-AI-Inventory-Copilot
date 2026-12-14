"""
ShelfWatch - Streamlit app: the Morning brief page.

Pick a morning and a store, read "today's focus" the AI (or the template) wrote, edit it if needed,
and approve and send it by email. Every edit is checked again by the same code checks as the AI
draft; a brief that fails a check cannot be sent. Every decision is logged.
The email card shows the email as it will arrive: To, Subject, today's focus, then the tables as the
same HTML that will be sent, and tonight's order as a CSV to download.
The look (light, with the email's blue) is set in .streamlit/config.toml, so the app matches the email;
STYLE in section 2 adds the colours Streamlit has no setting for (the cards).

Run:  streamlit run app/app.py
"""

import importlib.util
import json
import sys
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import send_brief  # noqa: E402

# the writer's file name starts with a digit, so it is loaded by path
spec = importlib.util.spec_from_file_location("write_brief", ROOT / "scripts" / "11_write_brief.py")
writer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(writer)

STORE_NAMES = {"GGN-01": "GGN-01", "GGN-02": "GGN-02", "GGN-03": "GGN-03", "ALL": "All stores"}


# =====================================================================
# 1. data
# =====================================================================
@st.cache_data
def catalogue():
    """Item and category names (BigQuery, once per session), to catch invented names in edits."""
    return writer.catalogue()


def saved_mornings():
    """Mornings that have saved briefs, newest first: {'2026-11-05 07:00': path}"""
    files = sorted(writer.OUT_DIR.glob("brief_*.json"), reverse=True)
    return {f"{datetime.strptime(f.stem[6:], '%Y%m%d-%H%M'):%Y-%m-%d %H:%M}": f for f in files}


def load_briefs(path):
    briefs = json.loads(path.read_text(encoding="utf-8"))
    for b in briefs:     # times back to datetime, as the checks expect
        b["facts"] = [dict(f, value_ts=datetime.fromisoformat(f["value_ts"]) if f["value_ts"] else None) for f in b["facts"]]
    return {b["store_id"]: b for b in briefs}


def fact_label(f):
    """'F06  orders: 1306' for the fact picker."""
    value = writer.fmt_number(f["value"]) if f["value"] is not None else writer.show_ts(f["value_ts"])
    return f"{f['id']}  {f['label'] + ' - ' if f['label'] else ''}{f['metric']}: {value}"


def shown(value, fmt):
    """A fact formatted for a card ('Rs 13,438', '22'), or '-' when it is missing."""
    return "-" if value is None else fmt(value)


def summary_cards(brief):
    """Four cards with the numbers of the email's subject line: rush orders, items at risk, tonight's order,
    festival ahead. Each one is a fact SQL already gave this brief; nothing is computed here."""
    def fact(metric):
        return send_brief.fact(brief, metric, brief["store_id"])
    rush = fact("rush_items")
    event = next((f for f in brief["facts"] if f["metric"] == "days_to_event"), None)
    cards = [
        ("Rush orders", shown(rush, writer.indian),
         f"could save {shown(fact('rush_saves_total_inr'), writer.money)}" if rush else "none worth placing"),
        ("Items at risk", shown(fact("risk_high_items"), writer.indian),
         f"{shown(fact('lost_sales_risk_total_inr'), writer.money)} of sales at risk"),
        ("Tonight's order", f"{shown(fact('reorder_items'), writer.indian)} items",
         f"{shown(fact('reorder_value_inr'), writer.money)} at cost, by {writer.ORDER_CUTOFF}"),
        ("Festival ahead", event["label"] if event else "None",
         f"in {int(event['value'])} day{'' if event['value'] == 1 else 's'}" if event else "in the next 10 days"),
    ]
    # each card has its own colour (STYLE below); the second line is a plain caption, not a rise or fall
    keys = ["card_rush", "card_risk", "card_order", "card_festival"]
    for column, key, (label, value, note) in zip(st.columns(4), keys, cards):
        with column.container(key=key):
            st.metric(label, value)
            st.caption(note)


# =====================================================================
# 2. page
# =====================================================================
st.set_page_config(page_title="ShelfWatch", page_icon=":material/inventory_2:", layout="wide")

# Colours Streamlit has no setting for. A container's key becomes a CSS class (key="email" ->
# .st-key-email), so these rules reach only the containers named here:
# a colour per summary card, and white cards on the blue-grey page
STYLE = """<style>
.st-key-card_rush, .st-key-card_risk, .st-key-card_order, .st-key-card_festival {
    border-radius: 12px; padding: 14px 18px; border-left: 5px solid; gap: 0; }
.st-key-card_rush     { background: #e8f0fe; border-color: #1a73e8; }   /* blue: rush orders */
.st-key-card_risk     { background: #fce8e6; border-color: #d93025; }   /* red: sales at risk */
.st-key-card_order    { background: #e6f4ea; border-color: #188038; }   /* green: tonight's order */
.st-key-card_festival { background: #fef7e0; border-color: #f9ab00; }   /* amber: festival ahead */
.st-key-email, .st-key-approve, .st-key-behind {
    background: #ffffff; border: 1px solid #dfe4ea; border-radius: 12px; padding: 18px 20px;
    box-shadow: 0 1px 3px rgba(16, 24, 40, 0.08); }
.st-key-approve { border-top: 4px solid #1a73e8; }
</style>"""
st.html(STYLE)

# 2.1 top bar: the name, and writing briefs for another morning (BigQuery + Gemini, about 1 minute)
head, action = st.columns([5, 1], vertical_alignment="bottom")
head.title("ShelfWatch - Morning brief")
head.caption("Dark-store inventory copilot for 3 Gurugram stores. Synthetic data. SQL computes every number; "
             "AI writes; code checks; a human approves.")
with action.popover("Write another morning", icon=":material/edit_calendar:", width="stretch"):
    new_day = st.date_input("Morning", value=date(2026, 11, 5), min_value=date(2025, 1, 1), max_value=date(2026, 12, 31))
    new_time = st.time_input("Time", value=time(7, 0), step=3600)
    template_only = st.checkbox("Template only (skip the AI)")
    if st.button("Write briefs", type="primary", help="Runs BigQuery and the AI, about 1 minute"):
        as_of_new = datetime.combine(new_day, new_time)
        with st.spinner(f"Writing 4 briefs for {as_of_new:%d %b %Y %H:%M} ..."):
            writer.save(as_of_new, writer.write_morning(as_of_new, template_only))
        st.session_state["morning"] = f"{as_of_new:%Y-%m-%d %H:%M}"
        st.rerun()

mornings = saved_mornings()
if not mornings:
    st.info("No saved briefs yet. Write one with the button above, or run: python scripts/11_write_brief.py --eval")
    st.stop()

# 2.2 which morning, and which of its 4 briefs
c1, c2 = st.columns([1, 2], vertical_alignment="bottom")
morning = c1.selectbox("Morning", list(mornings), key="morning",
                       format_func=lambda m: f"{datetime.strptime(m, '%Y-%m-%d %H:%M'):%a %d %b %Y, %H:%M}")
store = c2.segmented_control("Brief", list(STORE_NAMES), format_func=STORE_NAMES.get, default="GGN-01",
                             required=True, key="store", help="All stores: the category manager's 3-store summary")
as_of = datetime.strptime(morning, "%Y-%m-%d %H:%M")
brief = load_briefs(mornings[morning])[store]
facts = brief["facts"]
by_id = {f["id"]: f for f in facts}

# 2.3 the numbers in the email's subject line, as cards
summary_cards(brief)

left, right = st.columns([3, 1.2], gap="medium")

# 2.4 the email as it will arrive: who gets it, the subject, today's focus (editable), the tables
with left.container(key="email"):
    key = f"text|{morning}|{store}"
    if key not in st.session_state:
        st.session_state[key] = brief["text"]
    text = st.session_state[key]        # the text box's current value; the box itself is drawn below
    try:
        to = send_brief.recipients(store)
        st.markdown(f"**To** {to['to']} &nbsp;&nbsp; **Cc** {to['cc']}  \n"
                    f"**Subject** {send_brief.subject(dict(brief, text=text))}")
    except RuntimeError as e:          # no GMAIL_ADDRESS in .env
        to = None
        st.error(str(e))

    # where the text came from
    if brief["writer"] == "ai":
        st.badge(f"AI draft, passed every check (try {brief['ai_attempts']} of 3)",
                 icon=":material/auto_awesome:", color="green")
    elif brief["ai_attempts"]:
        st.badge(f"Template: the AI draft failed checks {brief['ai_attempts']} times, so code wrote this from "
                 f"the same facts", icon=":material/rule:", color="orange")
    else:
        st.badge("Template: the AI was not used or not available", icon=":material/rule:", color="orange")

    # the text, checked again on every change
    text = st.text_area("Today's focus (you can edit it)", key=key, height=150)
    edited = text.strip() != brief["text"].strip()
    used = brief["facts_used"]
    if edited:
        used = st.multiselect("Facts your text uses (add one if you add its number)", list(by_id),
                              default=brief["facts_used"], format_func=lambda i: fact_label(by_id[i]),
                              key=f"used|{morning}|{store}")
        if st.button("Undo my edits", icon=":material/undo:"):
            del st.session_state[key]
            st.rerun()
    item_names, categories = catalogue()
    problems, checked, passed = writer.check_brief(text, used, facts, as_of, item_names, categories)
    if problems:
        st.error("Fails the checks, so it cannot be sent:\n\n" + "\n".join(f"- {p}" for p in problems))
    else:
        st.badge(f"All checks pass: {passed}/{checked} numbers, times and dates verified against the facts; "
                 f"{writer.word_count(text)} words", icon=":material/check_circle:", color="green")

    # the email's tables, as the same HTML that will be sent (saved from SQL by the writer)
    new_layout = "sections" in brief
    if new_layout:
        with st.container(height=560, border=False):     # scrolls inside the card, no second frame
            st.html(send_brief.sections_html(brief["sections"]))
        order = send_brief.order_csv_text(brief)
        if order:
            st.download_button("Download tonight's order (CSV)", order, file_name=send_brief.order_csv_name(brief),
                               mime="text/csv", icon=":material/download:")
    else:
        st.warning("These briefs were saved before the new email layout. Write this morning again "
                   "(\"Write another morning\" above) to see and send the tables.")
    approver_name = st.session_state.get(f"approver|{morning}|{store}", "").strip()
    footer = writer.make_footer(as_of, passed, checked, brief["writer"], approver_name or "pending", edited)
    st.caption(footer)

# 2.5 approve and send, or reject
with right.container(key="approve"):
    st.markdown("**Approve**")
    sent = send_brief.sent_status(morning, store)
    if sent:
        st.badge(f"Sent {datetime.fromisoformat(sent['ts']):%d %b, %H:%M}", icon=":material/mark_email_read:",
                 color="green")
        st.caption(f"To {sent['to']} by {sent['approver']} ({'edited' if sent['edited'] else 'as written'}, "
                   f"numbers {sent['numbers_verified']})")
    else:
        st.badge("Not sent yet", icon=":material/schedule_send:", color="gray")
    approver = st.text_input("Your name (approved by)", key=f"approver|{morning}|{store}")
    label = "Send again" if sent else "Approve and send"
    if st.button(label, type="primary", icon=":material/send:", width="stretch",
                 disabled=bool(problems) or not approver.strip() or to is None or not new_layout):
        with st.spinner("Sending ..."):
            final_footer = writer.make_footer(as_of, passed, checked, brief["writer"],
                                              f"{approver.strip()} at {datetime.now():%H:%M}", edited)
            ok, message = send_brief.approve_and_send(brief, text, final_footer, approver.strip(),
                                                      (passed, checked), problems)
        # redraw at once after a send: the "Sent ..." badge appears and the button becomes "Send again",
        # so a second click is a deliberate resend, not an accident
        if ok:
            st.rerun()
        st.error(message)
    if problems:
        st.caption("Fix the text (or undo your edits) to send.")
    elif not approver.strip():
        st.caption("Type your name to approve.")

    with st.popover("Reject (do not send)", icon=":material/block:", width="stretch"):
        reason = st.text_input("Why?", key=f"reason|{morning}|{store}")
        if st.button("Reject", disabled=not (reason.strip() and approver.strip())):
            send_brief.log_decision(brief, "rejected", approver.strip(), final_text=text, reason=reason.strip())
            st.success("Logged. Nothing was sent.")

# 2.6 behind this brief: the facts, the AI's rejected tries, the SQL
with st.container(key="behind"):
    st.markdown("**Behind this brief**")
    tab_facts, tab_ai, tab_sql = st.tabs(["Facts from SQL", "AI's rejected tries", "SQL"])
    with tab_facts:
        # empty cells as blanks, not "None" (store-level facts have no item; time facts have no value)
        table = pd.DataFrame([dict(id=f["id"], cited="yes" if f["id"] in used else "", store=f["store_id"],
                                   section=f["section"], rank=f["rank"], item=f["label"] or "", metric=f["metric"],
                                   value=writer.fmt_number(f["value"]) if f["value"] is not None else "",
                                   time=writer.show_ts(f["value_ts"]) if f["value_ts"] else "",
                                   note=f["note"] or "") for f in facts])
        st.dataframe(table, hide_index=True, width="stretch")
    with tab_ai:
        if brief["ai_problems"]:
            st.write(brief["ai_problems"])
        elif brief["ai_attempts"] is None:
            st.caption("The AI was not used for this brief.")
        else:
            st.caption("None: the AI's first try passed every check.")
    with tab_sql:
        st.code(f"-- the facts (today's focus and the totals)\n"
                f"select *\nfrom `shelfwatch.fn_brief_facts`(datetime '{as_of:%Y-%m-%d %H:%M:%S}');\n\n"
                f"-- the tables' item rows (running out, rush orders, tonight's order)\n"
                f"select *\nfrom `shelfwatch.fn_order_sheet`(datetime '{as_of:%Y-%m-%d %H:%M:%S}');\n"
                f"-- full logic: sql/05_brief_facts.sql", language="sql")
