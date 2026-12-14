# Shelf Watch (SQL + Gemini)

Two AI copilots for the inventory analyst of a quick-commerce dark store in India, built on BigQuery. One reads messy ops messages ("toned milk short 10 crates, truck after 4pm") into structured events. The other writes the top of each store's 7am email, above tables built in SQL. SQL computes every number, code checks every AI output, every failure has a fallback, and a person approves every email before it is sent.

All data is synthetic: 3 dark stores in Gurugram, 131 items, hourly from January 2025 to November 2026. A generator builds a messy relational dataset (11 linked tables with a feed gap, late-loaded hours, phantom stock, duplicate and typo-filled messages, item aliases) and plants known events with an answer key, so every result can be scored.

![The ShelfWatch app: store GGN-01 on 5 Nov 2026, three days before Diwali](docs/screenshots/01_morning_brief.png)

## The problem

In quick commerce an out-of-stock item is a lost order, and over-ordering fresh items turns into wastage. Every morning an analyst works out by hand which items will run out, what to reorder and what to tell each store. Four things make it harder:

1. Festivals move every year (Diwali: 20 Oct 2025, 8 Nov 2026), so "same date last year" compares the wrong days.
2. Supplier shortfalls and delays arrive as chat messages and never reach the data.
3. The system can show stock on an empty shelf (phantom stock), so nobody reorders it.
4. One wrong number in a message to a store manager costs trust in every later email.

## Results

| What | Baseline | Result |
|---|---|---|
| Accuracy of parsed events accepted with no human | Regex-only parser | 100% on 766 labelled and 26 hand-written messy messages (regex: 100% and 62.5%) |
| Messages handled with no human | Regex-only parser | 87.7% vs 40.1% (labelled), 57.7% vs 30.8% (messy) |
| Unverified numbers sent to stores | - | 0: all 272 numbers in 40 test briefs traced to a SQL fact |
| Briefs written by the AI that passed every check | Template | 35 of 40; the other 5 fell back to the template, on time |
| Planted errors caught by the brief checks | - | 238 of 238 (8 kinds) |
| Festival forecast error (WAPE, 2026) | No festival adjustment | Diwali 7.0% vs 14.1%, Holi 9.0% vs 11.2%, Raksha Bandhan 7.1% vs 7.3% |
| Stockout warning, 5 Nov 2026 | - | 57 of 59 high-risk items really ran out before their next delivery |
| Phantom stock (anomaly detection), 699 days | - | All 4 planted cases caught within 2 hours; 41 false alarms |
| AI cost at list price | - | $0.33 per 1,000 messages, $2.03 per 1,000 briefs |

The effects are planted, so these numbers show that the method works, not how accurate it would be on real data.

## How it works

```
generator (Python) -> BigQuery: base views (00) -> baseline (01) -> festival uplift and forecast (02)
   -> stock risk (03) + phantom stock flags (04) -> order sheet + brief facts (05)
ops messages -> AI 1 parser -> code checks -> auto-accepted, or sent to a person -> ops_events
brief facts -> AI 2 writes "today's focus" -> code checks -> retry, or a template from the same facts
email tables (SQL, no AI) -> analyst approves in the app -> email with tonight's order CSV
```

- Festivals are aligned by day, not date: Diwali 2025 day -2 is compared with Diwali 2026 day -2. The forecast is this year's baseline times last year's uplift curve.
- Stock risk: for each store and item, when it runs out, sales at risk before the next delivery, what a rush order would save, and tonight's order in full cases.
- Phantom stock is flagged automatically when a run of zero sales while the system shows stock is too unlikely to be chance (below 1 in 100,000).
- Every SQL file ends with checks against the answer key, with the result written under each one.
- [docs/data_dictionary.md](docs/data_dictionary.md) defines every source column and every derived metric. `scripts/data_dictionary.py` checks that each one exists in its SQL file. The AI never defines a metric.

## The morning email

Each morning there are 4 emails: one per store manager, and an "All stores" brief for the category manager. The AI writes only the 3 lines of "today's focus"; the rest is SQL tables: items running out, rush orders with what each saves, shelves to count, messages to check, tonight's order (every line in a CSV), the festival ahead, and yesterday's results.

<img src="docs/screenshots/02_email.png" width="640" alt="The GGN-01 morning email on 5 Nov 2026: today's focus, then the SQL tables">

## How the AI is kept honest

- Prompts: each copilot has one prompt in `prompts/`. A draft that fails the checks is retried with the list of problems, up to 3 tries.
- Structured output: AI 1 returns fields (event type, item, quantity, store and time words copied from the message). Code does what must be exact: matching the item, turning crates into units, resolving "after lunch" into a time window, catching repeats.
- Context: AI 2 gets only numbered facts that SQL computed for that store and morning, and must cite the ones it used.
- Checks: 12 rules in code. Every number and time must come from a cited fact; every item, festival and store must be in the facts; no causes, prices or discounts; warnings such as "unconfirmed" and "at least" must be kept.
- Fallbacks: if Gemini fails, a regex parser reads the messages and the same checks run. If the brief fails 3 times, a template built from the same facts goes out on time.
- Failure analysis: every mistake found while building is logged in [eval/failure_log.md](eval/failure_log.md) (46 entries) by type: AI reading, check gap, code bug, baseline, API error, ambiguous input.

A made-up number typed into the brief (Rs 9,500 instead of Rs 4,350) fails the checks, and "Approve and send" stays disabled:

![An edited brief failing the checks](docs/screenshots/03_check_fails.png)

On the same morning the AI's draft for the category manager failed the checks 3 times, so the template went out instead, still checked:

![The template fallback on the All stores brief](docs/screenshots/04_template_fallback.png)

## Human approval

- No email is sent until a named person approves it in the app. An edited brief goes through the same checks, and one that fails cannot be sent.
- Parsed messages that fail a check, and every recall, rival or closure message, go to a person. The email quotes them as "unconfirmed".
- ShelfWatch places no orders, and a person counts every flagged shelf.

## Evaluation and logs

- Test sets with known answers: 766 labelled messages, 26 hand-written messy ones, 10 test mornings (40 briefs), and 238 planted brief errors. Scorers and scores are in `eval/`.
- Logs: every AI call (tokens, latency, retries, cost), every daily run, every human decision (the AI's text next to the text sent), and every email sent.

## Repository layout

| Folder | What is in it |
|---|---|
| `sql/` | Numbered SQL files 00-05, each ending with its checks and results |
| `scripts/` | Generator, loader, BigQuery and Gemini helpers, the two copilots, brief checks, email, daily run |
| `prompts/` | The two AI prompts |
| `app/`, `.streamlit/` | The Streamlit app and its theme |
| `eval/` | Test sets, scorers, scores and the failure log |
| `docs/` | Data dictionary and screenshots |

## Limitations

- Synthetic data with planted effects: the results show the method, not real-world accuracy.
- Sales at risk is an estimate (83% of the true loss on the demo day), and yesterday's lost sales is a floor.
- Rush savings assume the order arrives on time; the Rs 500 floor for the rush list is a judgement call.
- The daily run is started by hand. In production, a scheduled query would rebuild the tables at 05:30 and a scheduler would run the daily script at 06:30.

## Built with

Python (numpy, pandas), BigQuery, the Gemini API, Streamlit and Gmail SMTP. Only synthetic data is sent to Gemini. The code was written with Claude Code, an AI coding assistant.
