"""
ShelfWatch - send an approved morning brief by email, and log every human decision.

Nothing is sent without a person clicking "Approve and send" in the app (app/app.py).
- Who gets it: the store manager gets their store's brief, the category manager gets the
  3-store summary (ALL), the analyst is copied. For the demo every "manager" is a Gmail
  plus-address of the sender's own account (name+ggn01@gmail.com), so all mail lands in one inbox.
- How: Python smtplib over Gmail with an App Password (needs 2-Step Verification on the account).
  GMAIL_ADDRESS and GMAIL_APP_PASSWORD come from .env, never from code.
- The email: "today's focus" (the approved text), then the tables the writer saved from SQL (running
  out, rush orders, shelves to count, messages, tonight's order totals, festival, yesterday), then the
  footer. An HTML part, a plain-text part, and every line of tonight's order as a CSV attachment.
  Python only lays the tables out; every value in them was saved by scripts/11_write_brief.py.
- Logs (one JSON line per event, kept as the audit trail):
    data/logs/send_log.jsonl      every send attempt: what was sent, to whom, numbers verified, ok or error
    data/logs/decision_log.jsonl  every human decision: approved, approved with edits, rejected (with reason)
                                  and the AI text next to the human text, so edits show what the AI got wrong

Test the email setup (sends one brief to your own address only):
  python scripts/send_brief.py --test
Build the email without sending (prints it and saves data/briefs/email_preview.html to open in a browser):
  python scripts/send_brief.py --dry-run
  python scripts/send_brief.py --dry-run --store ALL
"""

import argparse
import csv
import html
import io
import json
import os
import re
import smtplib
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "data" / "logs"
SEND_LOG = LOG_DIR / "send_log.jsonl"
DECISION_LOG = LOG_DIR / "decision_log.jsonl"
PLUS_TAG = {"GGN-01": "ggn01", "GGN-02": "ggn02", "GGN-03": "ggn03", "ALL": "category"}


# =====================================================================
# 1. recipients (plus-addresses of the sender's own Gmail)
# =====================================================================
def sender():
    address = os.getenv("GMAIL_ADDRESS")
    if not address:
        raise RuntimeError("GMAIL_ADDRESS is missing from .env")
    return address


def recipients(store_id):
    """{'to': store manager or category manager, 'cc': the analyst}"""
    name, domain = sender().split("@")
    return {"to": f"{name}+{PLUS_TAG[store_id]}@{domain}", "cc": sender()}


# =====================================================================
# 2. the email
# =====================================================================
def fact(brief, metric, store_id):
    """The value of one store-level fact in this brief, or None."""
    for f in brief["facts"]:
        if f["metric"] == metric and f["store_id"] == store_id and f["rank"] == 0:
            return f["value"]
    return None


def subject(brief):
    """The most urgent things first, e.g.
    '[GGN-01] Thu 5 Nov - 6 rush orders, 22 items at risk, Diwali in 3 days, 105 items to order tonight'"""
    as_of = datetime.strptime(brief["as_of"], "%Y-%m-%d %H:%M")
    store = brief["store_id"]
    parts = []
    rush = fact(brief, "rush_items", store)
    if rush:                                         # left out when there is no rush order worth placing
        parts.append(f"{int(rush)} rush order{'' if rush == 1 else 's'}")
    risk = fact(brief, "risk_high_items", store)
    if risk is not None:
        parts.append(f"{int(risk)} items at risk")
    for f in brief["facts"]:
        if f["metric"] == "days_to_event":
            parts.append(f"{f['label']} in {int(f['value'])} day{'' if f['value'] == 1 else 's'}")
    reorder = fact(brief, "reorder_items", store)
    if reorder is not None:
        parts.append(f"{int(reorder)} items to order tonight")
    gap = "DATA GAP - " if brief["text"].upper().startswith("DATA GAP") else ""
    return f"[{'All stores' if store == 'ALL' else store}] {gap}{as_of:%a} {as_of.day} {as_of:%b} - {', '.join(parts)}"


def title(brief):
    """'ShelfWatch morning brief - GGN-01 - Thu 5 Nov 2026, 07:00'"""
    as_of = datetime.strptime(brief["as_of"], "%Y-%m-%d %H:%M")
    store = "All stores" if brief["store_id"] == "ALL" else brief["store_id"]
    return f"ShelfWatch morning brief - {store} - {as_of:%a} {as_of.day} {as_of:%b %Y}, {as_of:%H:%M}"


def check_layout(brief):
    """Briefs saved before the table layout (December 2026) have no sections: they must be written again."""
    if "sections" not in brief:
        raise ValueError("This brief was saved before the new email layout: write this morning's briefs again.")


# 2.1 HTML: inline styles only, because email apps ignore style sheets. Every part sets its own text and
#     background colour, so the tables look the same in any app theme. Colours and font are the app's
#     (.streamlit/config.toml); an email app without the font uses Segoe UI or Arial
FONT = "font-family:'Source Sans','Source Sans Pro','Segoe UI',Arial,sans-serif"
TEXT = "#1f2933"                                     # the app's text colour
LINE = "#dfe4ea"                                     # the app's border colour
MUTED = "#52606d"                                    # notes and the footer
BLUE = "#1a73e8"                                     # the app's blue: the bars beside headings
DARK_BLUE = "#174ea6"                                # headings and table headers
LIGHT_BLUE = "#e8f0fe"                               # table headers and the "today's focus" box
GREEN = "#137333"                                    # money a rush order saves
CELL = f"border:1px solid {LINE};padding:6px 10px;vertical-align:top;color:{TEXT}"
HEAD = f"background:{LIGHT_BLUE};color:{DARK_BLUE};font-weight:bold"
ROW = "background:#ffffff"
RUSH_ROW = "background:#fff3cd"                      # light amber: an item to rush now


def is_number(cell):
    """'Rs 3,35,017', '1,306', '97.6%' -> right-aligned in the tables."""
    return re.fullmatch(r"(Rs )?-?[\d,]+(\.\d+)?%?", cell) is not None


def bold_html(note):
    """A note line as HTML: **Rs 59,038** -> <b>Rs 59,038</b>."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(note))


def table_html(s):
    # numbers on the right, unless the section puts every cell on the left; a column of numbers
    # gets its header on the right too
    right = [s.get("align") != "left" and all(is_number(row[i]) for row in s["rows"]) for i in range(len(s["columns"]))]
    head = "".join(f'<th style="{CELL};{HEAD};text-align:{"right" if right[i] else "left"}">{html.escape(c)}</th>'
                   for i, c in enumerate(s["columns"]))
    body = ""
    for row_no, row in enumerate(s["rows"]):
        cells = ""
        for i, c in enumerate(row):
            align = "right" if s.get("align") != "left" and is_number(c) else "left"
            weight = f";font-weight:bold;color:{GREEN}" if i in s.get("bold", []) else ""   # "Rush saves"
            cells += f'<td style="{CELL};text-align:{align}{weight}">{html.escape(c)}</td>'
        body += f'<tr style="{RUSH_ROW if row_no in s["highlight"] else ROW}">{cells}</tr>'
    return f'<table style="border-collapse:collapse;font-size:14px;margin:4px 0 10px"><tr>{head}</tr>{body}</table>'


def sections_html(sections):
    """The tables, as HTML (the email, and the app's preview of it), on a white background."""
    out = [f'<div style="background:#ffffff;color:{TEXT};{FONT};font-size:15px;padding:1px 12px 10px">']
    for s in sections:
        out.append(f'<h3 style="font-size:17px;color:{DARK_BLUE};margin:24px 0 6px;padding:2px 0 2px 10px;'
                   f'border-left:4px solid {BLUE}">{html.escape(s["title"])}</h3>')
        if s["note"]:
            out.append(f'<p style="margin:4px 0 8px;color:{MUTED}">{bold_html(s["note"])}</p>')
        if s["columns"] and s["rows"]:
            out.append(table_html(s))
        elif s["empty"]:
            out.append(f'<p style="margin:4px 0;color:{MUTED};font-style:italic">{html.escape(s["empty"])}</p>')
    out.append("</div>")
    return "\n".join(out)


def text_html(text):
    """Today's focus as HTML: lines starting with '- ' become a list, the rest paragraphs (DATA GAP in red)."""
    out, items = [], []
    for line in text.splitlines() + [""]:
        if line.startswith("- "):
            items.append(f"<li>{html.escape(line[2:])}</li>")
            continue
        if items:
            out.append('<ul style="margin:4px 0;padding-left:20px">' + "".join(items) + "</ul>")
            items = []
        if line.strip():
            color = "color:#b00020;font-weight:bold;" if line.upper().startswith("DATA GAP") else ""
            out.append(f'<p style="{color}margin:4px 0">{html.escape(line)}</p>')
    return "\n".join(out)


def email_html(brief, text, footer):
    return (f'<div style="{FONT};font-size:15px;color:{TEXT};max-width:680px">'
            f'<h2 style="font-size:20px;color:{DARK_BLUE};margin:0 0 12px">{html.escape(title(brief))}</h2>'
            f'<div style="background:{LIGHT_BLUE};border-left:4px solid {BLUE};border-radius:6px;padding:8px 14px">'
            f'<p style="font-weight:bold;margin:4px 0">Today\'s focus</p>{text_html(text)}</div>'
            f'{sections_html(brief["sections"])}'
            f'<p style="color:{MUTED};font-size:12px;margin-top:20px">{html.escape(footer)}</p></div>')


# 2.2 plain text (for email apps that do not show HTML): the same content, columns split by " | "
def email_text(brief, text, footer):
    lines = [title(brief), "", "TODAY'S FOCUS", text, ""]
    for s in brief["sections"]:
        lines.append(s["title"].upper())
        if s["note"]:
            lines.append(s["note"].replace("**", ""))       # no bold in plain text
        if s["columns"] and s["rows"]:
            lines.append(" | ".join(c or "-" for c in s["columns"]))
            lines += [" | ".join(row) + ("  <- rush now" if i in s["highlight"] else "") for i, row in enumerate(s["rows"])]
        elif s["empty"]:
            lines.append(s["empty"])
        lines.append("")
    return "\n".join(lines + [footer, ""])


# 2.3 tonight's order as a CSV attachment (opens in Excel or Google Sheets)
def order_csv_name(brief):
    """'order_GGN-01_20261105.csv' or 'order_all_stores_20261105.csv'"""
    store = "all_stores" if brief["store_id"] == "ALL" else brief["store_id"]
    return f"order_{store}_{brief['as_of'][:10].replace('-', '')}.csv"


def order_csv_text(brief):
    rows = brief["order_csv"]
    if not rows:
        return None
    out = io.StringIO()
    csv_writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    csv_writer.writeheader()
    csv_writer.writerows(rows)
    return out.getvalue()


def build_email(brief, text, footer):
    """brief: the saved brief (dict); text and footer: what the human approved."""
    check_layout(brief)
    to = recipients(brief["store_id"])
    msg = EmailMessage()
    msg["Subject"] = subject(dict(brief, text=text))
    msg["From"] = f"ShelfWatch <{sender()}>"
    msg["To"] = to["to"]
    msg["Cc"] = to["cc"]
    msg.set_content(email_text(brief, text, footer))
    msg.add_alternative(email_html(brief, text, footer), subtype="html")
    order = order_csv_text(brief)
    if order:
        msg.add_attachment(order.encode("utf-8"), maintype="text", subtype="csv", filename=order_csv_name(brief))
    return msg


# =====================================================================
# 3. send and log
# =====================================================================
def append_log(path, row):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def read_log(path):
    if path.exists() is False:
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def send(msg):
    password = os.getenv("GMAIL_APP_PASSWORD")
    if not password:
        raise RuntimeError("GMAIL_APP_PASSWORD is missing from .env")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(sender(), password)
        server.send_message(msg)


def approve_and_send(brief, text, footer, approver, numbers, problems):
    """Called by the app's "Approve and send" button. Returns (ok, message).
    numbers: (passed, checked) for the text being sent; problems: the check result (must be empty)."""
    if problems:                                     # the app disables the button, this is a second guard
        return False, "The brief fails its checks; it cannot be sent."
    edited = text.strip() != brief["text"].strip()
    msg = build_email(brief, text, footer)
    row = dict(ts=datetime.now().isoformat(timespec="seconds"), as_of=brief["as_of"], store_id=brief["store_id"],
               subject=msg["Subject"], to=msg["To"], cc=msg["Cc"], writer=brief["writer"], edited=edited,
               approver=approver, numbers_verified=f"{numbers[0]}/{numbers[1]}", order_lines=len(brief["order_csv"]))
    try:
        send(msg)
    except Exception as e:                           # wrong password, no network: logged, nothing marked sent
        append_log(SEND_LOG, dict(row, status="error", error=str(e)[:300]))
        return False, f"Not sent: {e}"
    append_log(SEND_LOG, dict(row, status="sent"))
    log_decision(brief, "approved_with_edits" if edited else "approved", approver, text)
    return True, f"Sent to {msg['To']} (cc {msg['Cc']})"


def log_decision(brief, decision, approver, final_text=None, reason=None):
    """decision: approved, approved_with_edits or rejected."""
    append_log(DECISION_LOG, dict(
        ts=datetime.now().isoformat(timespec="seconds"), component="brief", as_of=brief["as_of"],
        store_id=brief["store_id"], decision=decision, approver=approver, reason=reason, writer=brief["writer"],
        ai_text=brief["text"], final_text=final_text, call_id=brief.get("call_id")))


def sent_status(as_of, store_id):
    """The last successful send of this brief, or None."""
    sent = [r for r in read_log(SEND_LOG) if r["as_of"] == as_of and r["store_id"] == store_id and r["status"] == "sent"]
    return sent[-1] if sent else None


# =====================================================================
# 4. test from the command line (a 5 Nov brief, GGN-01 unless --store says otherwise)
# =====================================================================
if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--test", action="store_true", help="send one brief to your own address only")
    args.add_argument("--dry-run", action="store_true", help="build the email and print it, do not send")
    args.add_argument("--store", default="GGN-01", help="GGN-01, GGN-02, GGN-03 or ALL")
    args = args.parse_args()
    # exactly one of the two, so the script never sends by accident
    if args.test == args.dry_run:
        raise SystemExit("Choose one: --dry-run (build the email, send nothing) or --test (send it to your own address)")

    brief = [b for b in json.loads((ROOT / "data" / "briefs" / "brief_20261105-0700.json").read_text(encoding="utf-8"))
             if b["store_id"] == args.store][0]
    msg = build_email(brief, brief["text"], brief["footer"])
    if args.test:
        del msg["To"], msg["Cc"]
        msg["To"] = sender()
        send(msg)
        print("Test email sent to your own address:", msg["Subject"])
    elif args.dry_run:
        print(msg["Subject"])
        print(msg.get_body(preferencelist=("plain",)).get_content())
        print("Attachment:", order_csv_name(brief) if brief["order_csv"] else "none", f"({len(brief['order_csv'])} lines)")
        preview = ROOT / "data" / "briefs" / "email_preview.html"
        preview.write_text(email_html(brief, brief["text"], brief["footer"]), encoding="utf-8")
        print(f"HTML preview: {preview}")
