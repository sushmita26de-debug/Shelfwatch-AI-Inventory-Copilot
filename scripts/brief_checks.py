"""
ShelfWatch - code checks on a morning brief (AI draft or template).

A brief passes only if every rule holds. The writer uses these checks to decide retry or
template; the eval uses them on purpose-broken briefs to measure how much they catch.

Rules ("today's focus": the few lines above the email's tables):
1. 70 words or less
2. it cites facts that exist (facts_used)
3. every store code is a real store; every number, time and date in the text comes from a cited
   fact (value, time, or the numbers inside its label or note), allowing a whole-number rounding
   (97.6% -> 98%); in a sentence that names an item, times and dates must be that item's own
   (the brief's own time, 07:00, is allowed only in a sentence that names no item)
4. every item, category or festival it names is in the facts
5. keeps the facts' warnings: "unconfirmed", "at least" (lost sales is a floor), "data gap";
   and says each one only when the facts carry it
6. no causes the facts do not give ("because", "due to" ...)
7. no actions outside the allowed list: no prices, discounts or promotions; a rush order only
   for an item whose fact says "rush order possible" (or, in the 3-store brief, the rush totals)
8. plain words: no column names (osa_pct, gmv_inr) or jargon (GMV, OSA) in the text
9. answer first: the item with the most sales at risk (rank 1) is named (and "no item runs out"
   only when there is none)
10. when a rush order would save sales (rush_items above 0), the text mentions the rush order;
    a store's brief names the item whose rush saves the most
11. a shelf count (phantom stock) only for an item the facts flag as phantom stock, named
12. a festival ("festival", "prepare for ...") only when the facts have one in the next 10 days
"""

import re

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
CAUSE_WORDS = r"\b(because|due to|caused by|driven by|thanks to|as a result|owing to)\b"
# actions the brief may not suggest (quoting a rival's "30% off" message is fine; suggesting our own is not)
OFF_POLICY = (r"\b(raise|cut|lower|increase|reduce|drop|change)\s+(the\s+)?prices?\b"
              r"|\b(run|give|offer|start|launch|add)\s+(a\s+)?(discount|promo\w*|offer|sale|deal)s?\b"
              r"|\bpush\b|\bupsell\w*")
NO_RUSH = r"\b(no|not|cannot|can't|can not)(\s+be)?\s+rush\w*(\s+order)?(\s+possible)?"   # "no rush order", "cannot be rushed"
SHELF_COUNT = r"\bphantom\b|\bcount\b"                                     # "phantom stock", "count the shelf"
FESTIVAL_WORDS = r"\bfestivals?\b|\bprepare\b"                             # "the festival ahead", "prepare for Holi"
MAX_WORDS = 70


def fmt_number(v):
    """How a value is shown to the AI: 1306 not 1306.0; 13.5 stays 13.5."""
    return str(int(v)) if float(v).is_integer() else str(round(v, 1))


def numbers_in(text):
    """All numbers in a string, commas removed: 'Rs 3,94,829 and 13.5%' -> [394829.0, 13.5]."""
    return [float(n.replace(",", "")) for n in re.findall(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", text)]


def word_count(text):
    return len(re.findall(r"\S+", text))


def validate(text, facts_used_ids, facts, extra_times=(), extra_dates=(), item_names=(), category_names=(),
             now_time=None):
    """
    text           : the brief
    facts_used_ids : the fact ids the writer cited, e.g. ["F03", "F07"]
    facts          : all facts given to the writer: dicts with id, store_id, section, metric, label,
                     value, value_ts, note
    extra_times    : times always allowed (e.g. the 22:00 order cutoff)
    extra_dates    : (day, month) pairs always allowed (today, yesterday)
    now_time       : the brief's own time ("07:00"), allowed only in a sentence that names no item,
                     so "arrives at 07:00" cannot pass for an item that arrives at 12:00
    item_names, category_names: every item, category and festival name in the catalogue (to catch invented ones)
    Returns (problems, numbers_checked, numbers_passed).
    """
    problems = []
    by_id = {f["id"]: f for f in facts}
    low = text.lower()

    # 1. length
    if word_count(text) > MAX_WORDS:
        problems.append(f"{word_count(text)} words; the limit is {MAX_WORDS}")

    # 2. cited facts exist
    unknown = [i for i in facts_used_ids if i not in by_id]
    if unknown:
        problems.append(f"facts_used has ids that do not exist: {unknown}")
    used = [by_id[i] for i in facts_used_ids if i in by_id]

    # 3. numbers, times and dates
    # 3.1 store codes must be real stores
    stores = {str(f["store_id"]).lower() for f in facts} - {"all"}
    for code in sorted(set(re.findall(r"\bggn-?\d+\b", low))):
        if code not in stores:
            problems.append(f"store {code.upper()} is not in the facts")

    # 3.2 numbers: any cited fact's value, or a number inside a cited label or note ("of 18 open hours").
    #     A minus sign is not needed: "-2.8%" may be written "2.8% below expected".
    allowed_numbers = [abs(float(f["value"])) for f in used if f["value"] is not None]
    for f in used:
        allowed_numbers += numbers_in(str(f["label"] or "")) + numbers_in(str(f["note"] or ""))

    # 3.3 times and dates are checked sentence by sentence: if a sentence names an item, its times and
    #     dates must come from that item's own cited facts (so one item's run-out time cannot move to another)
    time_pattern = r"\b([01]?\d|2[0-3]):([0-5]\d)\b"
    date_pattern = r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")[a-z]*\b"
    labels_long_first = sorted({str(f["label"]).lower() for f in facts if f["label"]}, key=len, reverse=True)
    checked = passed = 0
    for sentence in re.split(r"(?<=[.;!?])\s+|\n+", low):
        named = [f for f in used if f["label"] and str(f["label"]).lower() in sentence]
        scope = named or used
        allowed_times = set(extra_times) | {f["value_ts"].strftime("%H:%M") for f in scope if f["value_ts"] is not None}
        if now_time and not named:
            allowed_times.add(now_time)
        allowed_dates = set(extra_dates) | {(f["value_ts"].day, f["value_ts"].month) for f in scope if f["value_ts"] is not None}

        # remove words that legally hold digits: store codes, the store count ("all 3 stores")
        # and every label in the facts ("Paneer 200g")
        rest = re.sub(r"ggn-?\d+", " ", sentence)
        rest = re.sub(rf"\b{len(stores)} stores\b", " ", rest)
        for label in labels_long_first:
            rest = rest.replace(label, " ")

        for m in re.finditer(time_pattern, rest):                                 # times, 24-hour
            checked += 1
            t = f"{int(m.group(1)):02d}:{m.group(2)}"
            if t in allowed_times:
                passed += 1
            else:
                problems.append(f"time {t} is not in the cited facts for this sentence")
        rest = re.sub(time_pattern, " ", rest)
        for m in re.finditer(date_pattern, rest):                                 # dates like "8 Nov"
            checked += 1
            if (int(m.group(1)), MONTHS.index(m.group(2)) + 1) in allowed_dates:
                passed += 1
            else:
                problems.append(f"date {m.group(0)} is not in the cited facts for this sentence")
        rest = re.sub(date_pattern, " ", rest)
        for n in numbers_in(rest):                                                # every other number
            checked += 1
            if any(abs(n - v) < 0.051 or n == round(v) for v in allowed_numbers):
                passed += 1
            else:
                problems.append(f"number {n:g} is not in the cited facts (write numbers exactly as given)")

    # 4. invented items, categories or festivals: any catalogue name in the text must be a fact label.
    #    A fact label that contains the name is taken out first, so "Diwali" inside "Diwali Gift Hamper
    #    Deluxe" does not count (but "Double Toned Milk 500ml" still counts when only "Toned Milk 500ml" is a fact)
    labels = {str(f["label"]).lower() for f in facts if f["label"]}
    for name in list(item_names) + list(category_names):
        name_low = name.lower()
        if name_low in labels:
            continue
        rest = low
        for label in labels_long_first:
            if name_low in label:
                rest = rest.replace(label, " ")
        if re.search(rf"\b{re.escape(name_low)}\b", rest):
            problems.append(f"'{name}' is not in the facts")

    # 5. warnings the facts carry must survive into the text
    #    and the other way round: no "unconfirmed" without an unconfirmed message, no "at least" except for
    #    yesterday's lost sales (sales at risk is an estimate, not a floor)
    if any(str(f["note"] or "").startswith("unconfirmed") for f in used) and "unconfirmed" not in low:
        problems.append("an unconfirmed message is cited but the text does not say 'unconfirmed'")
    if "unconfirmed" in low and not any(str(f["note"] or "").startswith("unconfirmed") for f in facts):
        problems.append("there is no unconfirmed message in the facts: do not write 'unconfirmed'")
    if any(f["metric"] == "lost_sales_inr" for f in used) and "at least" not in low:
        problems.append("lost sales is a floor: write 'at least Rs ...'")
    if "at least" in low and not any(f["metric"] == "lost_sales_inr" for f in used):
        problems.append("'at least' is only for yesterday's lost sales; sales at risk is an estimate: write 'Rs ... of sales at risk'")
    gap = [f for f in facts if f["metric"] == "hours_loaded" and f["value"] < max(numbers_in(str(f["note"])) or [0])]
    if gap and "data gap" not in low:
        problems.append(f"yesterday's data is incomplete ({', '.join(g['store_id'] for g in gap)}): start with 'DATA GAP'")
    if "data gap" in low and not gap:
        problems.append("no data gap in the facts: all open hours are loaded, so do not write 'DATA GAP'")

    # 6-7 look at our own words only: a quoted sender message ("launch offers running") is left out
    own = low
    for f in used:
        if 'message: "' in str(f["note"]):
            own = own.replace(f["note"].split('message: "', 1)[1].rstrip('"').lower(), " ")

    # 6. causes the facts do not give
    if re.search(CAUSE_WORDS, own):
        problems.append("do not give causes or reasons; state the facts only")

    # 7. actions outside the allowed list
    if re.search(OFF_POLICY, own):
        problems.append("no price, discount, promotion or push actions")
    #     a rush is allowed for an item whose fact says "rush order possible" (the rush list), not for an item
    #     whose rush saves under rs 500; the 3-store brief may talk about the rush totals instead of an item
    rush_ok = [str(f["label"]).lower() for f in facts if f["metric"] == "can_expedite" and f["note"] == "rush order possible"]
    rush_totals = any(f["metric"] in ("rush_items", "rush_saves_total_inr") for f in used)
    says_rush = "rush" in re.sub(NO_RUSH, " ", low)
    if says_rush and not (rush_totals or any(item in low for item in rush_ok)):
        problems.append("a rush order is only allowed for an item whose facts say 'rush order possible'")

    # 8. plain words: no column names such as osa_pct or gmv_inr, and no short jargon (GMV, OSA)
    names = sorted(set(re.findall(r"\b[a-z]+_[a-z_]+\b", low)) | set(re.findall(r"\b(gmv|osa|oos|sku)s?\b", own)))
    if names:
        problems.append(f"use plain words, not column names or jargon: {names}")

    # 9. answer first: the item with the most sales at risk (rank 1) must be named
    #    and "no item runs out" only when no item is at risk
    top = [str(f["label"]) for f in facts if f["section"] == "risk" and f["rank"] == 1 and f["label"]]
    if top and not any(t.lower() in low for t in top):
        problems.append(f"name the item with the most sales at risk first: {top[0]}")
    if top and "no item runs out" in low:
        problems.append(f"an item does run out ({top[0]}): do not write 'no item runs out'")

    # 10. a rush order that would save sales must not be left out (the one action that saves sales today).
    #     A store's brief names the item whose rush saves the most; the 3-store brief (its rush_items fact is
    #     for 'ALL') may give the rush totals instead
    if any(f["metric"] == "rush_items" and (f["value"] or 0) > 0 for f in facts):
        three_store = any(f["metric"] == "rush_items" and f["store_id"] == "ALL" for f in facts)
        saves = [f for f in facts if f["metric"] == "rush_saves_inr"]
        best = [str(f["label"]) for f in saves if f["value"] == max(g["value"] for g in saves)]
        if says_rush is False:
            problems.append("rush orders would save sales: say to place the rush order that saves the most")
        elif three_store is False and best and not any(b.lower() in low for b in best):
            problems.append(f"name the rush order that saves the most: {best[0]}")

    # 11. a shelf count only for an item the facts flag as phantom stock, and that item is named
    phantom_items = [str(f["label"]).lower() for f in facts if f["metric"] == "phantom_stock_flag"]
    for sentence in re.split(r"(?<=[.;!?])\s+|\n+", own):
        if re.search(SHELF_COUNT, sentence) and not any(item in sentence for item in phantom_items):
            problems.append("count the shelf (phantom stock) only for an item the facts flag as phantom stock, and name it")
            break

    # 12. a festival only when the facts have one (days_to_event): no "prepare for ..." on a day without one
    if re.search(FESTIVAL_WORDS, own) and not any(f["metric"] == "days_to_event" for f in facts):
        problems.append("there is no festival in the next 10 days in the facts: do not mention one")

    return problems, checked, passed
