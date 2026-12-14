# ShelfWatch - failure log

Every mistake found while building the copilots: what went wrong, how it was caught, and the fix. Mistakes are grouped by type, so the README can show a failure taxonomy instead of a happy-path demo. Raw evidence: `data/parsed/errors_<run>.csv` and the call log (`data/logs/`).

Types:
- AI reading: the model misread or reshaped the message
- API: the model was unavailable
- Ambiguous input: the message itself does not say enough
- Check gap: a code check was missing, too strict or too loose
- Baseline: the regex parser's own weaknesses (it is the comparison, but it is also the fallback)
- Code bug: a plain bug in code written for the project (written with an AI coding assistant and caught in review or testing)

## AI 1 - message parser (2026-12-08)

| # | Type | Example | How it was caught | Fix | Effect |
|---|---|---|---|---|---|
| 1 | AI reading | "Short: water 1l x 24 pkts" -> item "water 1l x 24 pkts", no quantity | Item match weak + "no quantity" -> review (no wrong data accepted) | Prompt example (item name only, never the quantity) + a code check that retries when the item words hold a quantity | No longer seen in the final run |
| 2 | AI reading | "coriander + green chilli delayed" -> one event with no item | Messy test set: "event missed" | Prompt: one event per named item (the old rule merged items, written for a supplier broadcast) | Messy set: both delays found |
| 3 | AI reading | Store code copied from the chat label ("chat of GGN-02") into store_text, though the message never says it | Code check "store words not in the message" -> automatic retry; 18 of 41 calls needed a retry | Prompt: store words only from the message text; null means the chat's store | Final run: 0 of 41 calls failed a check (8 retries, all 503s) |
| 4 | API | "503 high demand" from the Gemini API on 9 of 39 calls in one run; one batch failed all 3 attempts and fell back to regex for 20 messages | Call log (attempt_log) | Retry only passing errors (429, 5xx, timeout) with 5 s and 20 s waits; a failed batch gets one more try after 60 s; 404 or a bad key stop at once | Final run: 8 of 41 calls hit a 503, two batches needed the 60 s try, 0 messages fell back to regex |
| 5 | Ambiguous input | "toned milk" (500ml or 1L?), "whole wheat atta" (5kg or 10kg?), "potato" (Potato 1kg or Masala Potato Chips?) | Item margin check: the top two items are too close -> review | By design. The reviewer's choice is saved to `sku_alias`, so the same words match next time | Most of the remaining reviews |
| 6 | Ambiguous input | "chocolate ice cream tub delayed, will come in 2 hrs" (relative time) | Messy test set: delay auto-accepted with no arrival time | New check: time words the AI could not turn into a clock time or window -> review | Messy set: sent to review |
| 7 | Check gap | Exact name flagged unclear: "baby diapers l 20pc" vs "baby diapers m 20pc" (one letter apart) | Review reasons in the first 40-message test | Item score: exact name = 1.0; all words in the name = 0.80 + coverage; anything else (typo, other size) capped below the bar | Fewer needless reviews |
| 8 | Check gap | Typo "tonned milk 500" auto-accepted: the purchase-order bonus (+0.03) lifted a capped 0.79 over the 0.80 bar | Messy test set review | Bonus only applies to proper matches (score >= 0.80) | Typos always reviewed |
| 9 | Check gap | Event-word check too narrow: "3 trays less", "will come after lunch", "shrt", "breakdown ... by 2.30 pm" sent correct reads to review | Messy test set review reasons | Wider word lists for shortfall and delay | Messy set: messages needing no human 34.6% -> 53.8% |
| 10 | Baseline | Regex read "chocolate" as a delay (choco-"late") | Silent errors in the regex run | Whole-word match for "late" | - |
| 11 | Baseline | Regex read "came short by 24 pcs" as a delay at "24:00" and crashed | Crash in the regex run | Removed "by + number" from the delay words; impossible hours are ignored | - |
| 12 | Baseline | "egg tray short 1 crate and dahi 400 will come after lunch" -> regex recorded "curd short 20 units" and auto-accepted it; missed both real events | Messy test set: silent wrong accept | None (this is the baseline's limit and why the AI is used) | Shown in the demo |
| 13 | Code bug | Messages with no chat store became the text "nan" instead of ALL (pandas 3 turns None into NaN) | Scores: 12 wrong stores | `chat_store()` tests for a real string | 0 wrong stores |
| 14 | AI reading | "30 eggs for GGN-01 after lunch" -> quantity 30 of "eggs" (the item is Eggs 30pc, the event is a delay with no quantity); same for "6 egg pack" | Item unclear -> review | Prompt already says a number inside an item name is not a quantity; still happens on a few short names. Left to review | Never auto-accepted |
| 15 | AI reading | "Rival A sec 49 store shut since 12pm" -> store_closure (our store) instead of rival_outage | Non-routine types always go to a human | None needed: the reviewer fixes the type | Never auto-accepted |
| 16 | AI reading | Supplier broadcast "milk, curd and paneer will be around 45% short for all 3 stores" -> three events, "45" read as a quantity | Item unclear and quantity over 3x a usual order -> review | None needed: a percentage shortfall across stores is a human call | Never auto-accepted |
| 17 | Check gap | "cola short 8 for DLF4 today", "balance in next trip": the AI copied "today" / "next trip" as an arrival time, and the "time not understood" check sent correct shortfalls to review (13 events) | Review reasons in the full run | The time check only applies to delays | Messages needing no human: 86.6% -> 87.7% (generated), 53.8% -> 57.7% (messy) |
| 18 | Check gap | Widening the event-word check (row 9) also widened the regex parser's reading, because both used one word list; regex auto-accept accuracy fell from 98% to 90% | Score table moved for a run that had no AI change | Two lists: KEYWORDS for regex reading (unchanged), EVENT_WORDS for the check | Regex auto-accept accuracy back to 100% |

### Final scores (2026-12-08, `eval/parser_scores.csv`)

| | AI, generated (766) | Regex, generated | AI, messy (26) | Regex, messy |
|---|---|---|---|---|
| Auto-accepted rows fully right | 100% (686) | 100% (316) | 100% (19) | 62.5% (8) |
| Real events silently missed | 0 | 0 | 0 | 2 |
| Messages needing no human | 87.7% | 40.1% | 57.7% | 30.8% |
| Events fully right (before review) | 95.6% | 51.5% | 96.3% | 48.1% |
| Repeat reports caught | 49 / 51 | 20 / 51 | 1 / 1 | 1 / 1 |

Cost and speed (AI, generated set): 41 calls of 20 messages, median 7 s per call, about 1,900 tokens in and 2,300 out per call, $0.33 per 1,000 messages at list price.

## AI 2 - morning brief writer (2026-12-08)

Test: 10 mornings (Diwali build, data-gap day, recall day, match day, ordinary days) x 4 briefs (3 stores + ALL) = 40 briefs. Every brief is checked by `scripts/brief_checks.py`; a failed draft is retried up to 2 times with the problem list, then replaced by a template built from the same facts.

| # | Type | Example | How it was caught | Fix | Effect |
|---|---|---|---|---|---|
| 1 | AI reading | Drafts of 121-174 words | Word-count check -> retry | Prompt: aim for about 90 words, two risk items are enough (the table lists the rest) | Word-limit failures: many -> 0; median 85 -> 75 words |
| 2 | AI reading | A run-out time ("09:00") or delivery date used without citing the fact it came from | Number/time check -> retry | Prompt: cite every fact whose number, time or date is in the text | Still the most common retry (5 attempts in both runs); the retry fixes it |
| 3 | AI reading | Column names and jargon in the text: "osa_pct", "gmv_inr", then "GMV", "OSA" | Rule 8 (column names), widened to GMV/OSA/OOS/SKU | Prompt maps each column to plain words and bans the short forms | Rare; caught when it happens |
| 4 | AI reading | GGN-03 on 10 Sep opened with "DATA GAP" although all 18 of 18 hours were loaded | Not caught at first: found when reading the checker-test misses | New rule: "DATA GAP" only when a store's hours are below its total | Caught and retried in the final run |
| 5 | AI reading | GGN-01 on 5 Nov led with Cashews and Milk Chocolate and skipped Almonds 250g, the item with the most sales at risk | Not caught at first: found reading the demo brief | New rule: the rank 1 risk item must be named; prompt says so | The 5 Nov brief now opens with Almonds 250g; the 2 template fallbacks in the final run are AI drafts that kept skipping it |
| 6 | AI reading | Correct "place a rush order" rejected because the AI did not cite the can_expedite fact | Writer test | The rush rule looks at every fact's label, not only cited ones | - |
| 7 | API | 503 and 429 from the Gemini API (21 attempts in the first run) | Call log | Same retry policy as the parser | Final run: 5 API errors, 0 briefs lost to them |
| 8 | Check gap | Template for ALL failed its own check on "-2.8%" written as "orders -2.8% vs expected": the number reader drops the minus sign | Final check on what would be sent | Allowed numbers are compared without the sign | 0 problems in sent briefs |
| 9 | Check gap | "across all 3 stores" rejected as "number 3 not in the facts" (3 ALL drafts fell back to template) | Call log failure counts | The store count is allowed in "N stores" only | ALL briefs: 3 templates -> 0 |
| 10 | Check gap | Planted wrong times not caught when they matched another item's real time (times were checked against all cited facts) | Checker test (wrong time 87%) | Times and dates in a sentence that names an item must be that item's own | Wrong time caught 87% -> 92% |
| 11 | Check gap | A fake store code "GGN-9" was not flagged (store codes were removed before number checks) | Checker test | Store codes must be real stores | - |
| 12 | Code bug | Template for GGN-01 on 7 Nov was 128 words (two long unconfirmed messages quoted in full); "Diwali in 1 days" | Final check on what would be sent | Template drops the festival line, then the second item, when over 120 words (messages are never dropped); singular "day" | Max 107 words |
| 13 | Code bug | The checker test changed digits inside store codes and removed "at least" from sales-at-risk numbers that do not need it, so 6 "misses" were the test's fault | Reading each miss | Test skips store codes; drops only warnings the cited facts require | - |
| 14 | Check gap (open) | A planted wrong time still passes when it equals a time the same item really has (run-out 12:00 -> 15:00, the item's next delivery hour) or the always-allowed 22:00 order cutoff: 3 of 38 | Checker test | Not fixed: would need date and time checked as one pair. The approver reads the table, which shows both times | Known limit |
| 15 | Code bug (SQL) | The brief table showed items with 0 on hand as "runs out 08:00" or "13:00" (Kaju Katli and the gift hamper at GGN-01 on 7 Nov). Stock risk set run-out at the first hour stock went below 0, and a slow item's forecast for the first hours is 0, so an empty shelf stayed at exactly 0 | Reading the Morning Brief tab while testing the app (2026-12-11) | `sql/03_stock_risk.sql` 7.1: an item already empty at as_of runs out now. A first try (`<= 0` everywhere) also flagged items that land on exactly 0 at closing time with a delivery at opening (Onion 1kg, high risk with Rs 0 at risk), so it was narrowed to the as_of hour | 32 empty items on 7 Nov now run out at 07:00; 4 of 10 test mornings changed, re-written and re-scored; 03 checks unchanged |

### Final scores (`eval/brief_scores.csv`, `eval/brief_checker_test.csv`)

| | First run | Final run (2026-12-08) | After the run-out fix (2026-12-11) | Email redesign, first run (2026-12-12) | Email redesign, final (2026-12-12) |
|---|---|---|---|---|---|
| Briefs written by the AI and passed every check | 24 of 40 (60%) | 38 of 40 (95%) | 38 of 40 (95%) | 33 of 40 (82%) | 35 of 40 (88%) |
| Passed on the first try | 11 | 24 | 26 | 20 | 25 |
| Template fallback | 16 | 2 | 2 | 7 | 5 |
| Numbers verified in what would be sent | 673 / 681 | 547 / 547 | 552 / 552 | 252 / 252 | 272 / 272 |
| Sent briefs with a problem left | 4 | 0 | 0 | 0 | 0 |
| Words (median / max) | 85 / 128 | 75 / 107 | 76 / 106 | 43 / 62 | 46 / 63 |
| Planted errors caught by the checker | 95.0% (134 / 141) | 98.6% (214 / 217) | 98.6% (214 / 217) | 99.6% (228 / 229) | 100% (238 / 238) |

The redesign columns are not a like-for-like comparison with the earlier ones: the AI part shrank from a 120-word paragraph to 3 lines and 70 words, the checks gained six rules (rows 18-23), and the checker test gained two kinds of planted error (a shelf count for an unflagged item, a festival that is not coming). The 5 fallbacks in the final run: 3 drafts kept giving an item a time that is not its own (mostly 09:00, one also with a rate limit), 1 kept writing a number it did not cite ("1"), and 1 kept rushing an item other than the one that saves the most (a new rule). Each fallback is still a checked template, sent on time.

Checker catch rate by error type (latest, 8 kinds): wrong number, wrong time, invented item, made-up cause, dropped warning, discount suggestion, invented shelf count and invented festival all 100%. The wrong time that equals another real time of the same item (row 14) is still possible; it did not come up in this run.

Most common retry (latest): a time not in the cited facts for its sentence (12 tries, mostly "09:00" given to the wrong item); the retry fixes it.

Cost and speed (latest): $2.03 per 1,000 briefs at list price, median 3.1 s per brief.

## Morning email redesign (2026-12-12)

The email became a set of action tables built from SQL (act now, rush orders, shelves to count, messages, tonight's order by supplier with a CSV, festival, yesterday). The AI now writes only "today's focus": at most 3 lines and 70 words. New stock-risk columns were built for it (`sql/03`, `sql/05`), and reading the first drafts found these mistakes.

| # | Type | Example | How it was caught | Fix | Effect |
|---|---|---|---|---|---|
| 16 | Code bug (SQL) | Sales at risk ignored stock arriving on open orders: (forecast to next delivery - on hand) x price | Explaining the 5 Nov facts line by line | Sales at risk = the lowest point of projected stock (on hand + open orders - forecast) before the next delivery, x price | High-risk items on 5 Nov: 1.8x the true loss before, 83% of it after (`sql/03` check 6); the top 5 re-ranked |
| 17 | Code bug (SQL) | Tonight's order also covered demand lost while the shelf is empty, which is never sold later (Kaju Katli 250g at GGN-01: 96 units) | Building the rush columns | reorder_qty subtracts the lost units | Orders for high-risk items roughly halved (Kaju Katli 96 -> 48, Almonds 120 -> 60) |
| 18 | Check gap | "Place a rush order for Toned Milk 1L arriving at 07:00 today": it arrives at 12:00, but 07:00 (the brief's own time) was allowed in any sentence | Reading the test drafts | The brief's own time is allowed only in a sentence that names no item | Caught and retried |
| 19 | AI reading | GGN-02 on 5 Nov rushed Dark Chocolate (saves Rs 3,612) instead of the gift hamper (saves Rs 11,389) | Reading the test drafts | Rule 10: a store's brief names the item whose rush saves the most | Caught and retried |
| 20 | AI reading | "Check the shelf for phantom stock of Kaju Katli 250g" and "Count shelf for phantom stock" on 10 Sep, a day with no phantom flag | Reading the test drafts | Rule 11: a shelf count only for a flagged item, named | Caught and retried |
| 21 | AI reading | "Prepare for Onam", "Prepare for Deepavali", "Prepare for the festival ahead" on 10 Sep, with no festival in the next 10 days (Onam and Deepavali are not even in the calendar) | Reading the test drafts | Rule 12: festival words only when a festival fact exists; calendar festival names count as names that must be in the facts | Caught and retried |
| 22 | AI reading | "Check unconfirmed messages" with no unconfirmed message; "at least Rs 21,216 of sales at risk" (only yesterday's lost sales is a floor) | Reading the test drafts | Rule 5 works both ways: each warning word only when the facts carry it | Caught and retried |
| 23 | AI reading | Named Kaju Katli as at risk, then wrote "No item runs out before tonight's order can arrive" (a line copied from the prompt) | Reading the test drafts | Rule 9: "no item runs out" only when no item is at risk | Caught and retried |
| 24 | AI reading | "Kaju Katli 250g is its rank 1 item": the prompt's word "rank" copied into the text, rejected as "number 1 not in the facts" every time, so the 3-store brief fell back to the template | Call log | Prompt: name the item, never write "rank" | No longer seen |
| 25 | Code bug | The shelf-count table showed "No sales since: Today 09:00" for 4 Nov 09:00 (the date was compared with the flag time, not the brief time) | Reading the test email | Compared with the brief time; "yesterday" added | Shows "Yesterday 09:00" |
| 26 | AI reading | On quiet days the AI padded a third line with an action the facts did not give: "Count the shelf for Kaju Katli 250g" (and Eggless Fruit Cake, Garbage Bags), "Prepare for Onam on 22 Aug", "No item runs out" after naming an at-risk item | Rules 9, 11 and 12 in the first full eval run of the redesign: 9 failed tries on shelf counts alone, and 4 of the 7 template fallbacks | Prompt: line 3 only if the facts have one; 1 or 2 lines is the right answer on a quiet day | Second run: 0 shelf-count failures; AI briefs 33 -> 35 of 40 |
| 27 | Check gap | Rule 4 change (row 21) missed an invented "Double Toned Milk 500ml" when "Toned Milk 500ml" was a fact: every fact label was taken out of the text before looking for names, which left only "double" | Checker test: invented item 32 of 33 | Only a fact label that contains the name is taken out ("Diwali" inside "Diwali Gift Hamper Deluxe") | Invented item 100% |
| 28 | Code bug | The email's table headers could not be read in the app: they had a light grey background but no text colour of their own, so the app's dark theme turned the text white (the amber rush rows and the grey notes had the same problem) | Testing the app in the browser before a test send | Every table cell, note and heading sets its own colour, on a white background | The tables look the same in the app's dark theme and in the email |

