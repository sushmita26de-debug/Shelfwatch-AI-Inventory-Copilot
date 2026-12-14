# ShelfWatch - data dictionary

Part 1 lists the tables the ops team keeps. Part 2 is a log of every column we derived from them in SQL: when it was added, which file builds it, and how it is computed. Add a Part 2 entry whenever a new SQL file is saved.

Every metric name in the brief facts (`sql/05_brief_facts.sql`) comes from this file. The AI copilots never define a metric: the brief writer only gets facts that SQL has already computed. `scripts/data_dictionary.py` checks that every derived column below really appears in its file.

Conventions:
- Times are India local time, with no time zone.
- Stores open 07:00 to 01:00.
- Money is in INR.
- Quantities are selling units (one pack), not crates.
- All data is synthetic.

## Part 1 - Source tables

### `dim_store` - one row per store
| column | meaning |
|---|---|
| store_id | Store code (GGN-01, GGN-02, GGN-03) |
| area, city | Where the store is (all in Gurugram) |
| open_hour, close_hour | Opening hours: 7 to 1 (01:00 next day) |
| max_orders_per_hour | Most orders the pickers can pack in an hour |
| rival_store_ids | Nearby rival stores (fictional Rival A, Rival B) |

### `dim_sku` - one row per item
| column | meaning |
|---|---|
| sku_id, sku_name, brand | Item code, name and brand (brands are fictional) |
| category, sub_category | Item group, e.g. dairy / milk |
| unit_price_inr, unit_cost_inr | Selling price and cost per unit |
| pack_size_value, pack_size_unit | Size of one unit, e.g. 500 ml |
| case_pack, pack_unit | Units in one supplier pack and its name, e.g. 24 per crate |
| shelf_life_days, is_perishable | How long the item stays sellable |
| is_veg | Vegetarian item |
| abc_class | A = top sellers, then B and C |
| is_event_only, event_name | Sold only around one festival (diyas, rakhis, gulal) |
| is_restricted | Never substituted automatically (baby food, medicines) |
| substitute_group | Items that can stand in for each other |
| supplier_id | Who supplies it |
| launch_date | First day on sale |

### `sku_alias` - one row per alternative name
| column | meaning |
|---|---|
| alias_text, sku_id | Another name staff use for an item, e.g. "TM 500" for Toned Milk 500ml |
| added_by, added_ts | Who added the alias and when |

### `dim_supplier` - one row per supplier
| column | meaning |
|---|---|
| supplier_id, supplier_name | Supplier |
| order_cutoff | Daily order deadline (22:00) |
| lead_time_hours | Hours from the cutoff to delivery |
| delivery_slots | Usual delivery times |
| can_expedite, expedite_lead_time_hours | Whether a rush order is possible, and how fast |

### `dim_calendar` - one row per date
| column | meaning |
|---|---|
| date, dow, is_weekend | Date and weekday |
| is_salary_window | 1st to 5th of the month (people have just been paid) |
| event_name, event_type | Festival or big match in effect that day; empty on normal days |
| event_day_offset | Days from the event day: -2 = two days before, 0 = the day itself |
| rain_mm, max_temp_c | Weather |

### `dim_rider_plan` - one row per store x hour of day
| column | meaning |
|---|---|
| store_id, hour, planned_riders | Riders planned for that hour |

### `fact_store_hourly` - one row per store x hour
| column | meaning |
|---|---|
| store_id, ts | Store and the start of the hour |
| store_open_flag | Store was open |
| sessions | App sessions that saw this store |
| orders, gmv_inr | Orders placed and their value |
| new_customers | Orders from first-time customers |
| riders_on_shift, avg_delivery_min | Riders working and average delivery time |
| checkout_fail_pct | Share of checkout attempts that failed |
| feed_loaded_ts | When this hour's data landed (late = stale data) |

### `fact_sku_hourly` - one row per store x item x hour
| column | meaning |
|---|---|
| store_id, sku_id, ts | Store, item and the start of the hour |
| units_sold | Units sold. Sales, not demand: 0 when out of stock even if people wanted it |
| available_end | Units the system shows in stock at the end of the hour |
| expiring_48h | Of those, units that expire within 48 hours |
| oos_flag | Out of stock in that hour |
| oos_views | Product views while out of stock (unmet interest) |

### `fact_inbound` - one row per purchase order line
| column | meaning |
|---|---|
| po_id, store_id, sku_id, supplier_id | Order, store, item and supplier |
| ordered_ts, qty_ordered | When it was ordered and how much |
| eta_ts | Promised delivery time |
| received_ts, qty_received | When it arrived and how much; empty if it has not arrived |
| status | received / short / late / cancelled / open |

### `fact_writeoff` - one row per write-off
| column | meaning |
|---|---|
| store_id, sku_id, ts, units | What was written off and when |
| reason | expired / recall / count_adjustment |

### `ops_messages` - one row per message from the field
| column | meaning |
|---|---|
| msg_id, received_ts, store_id | Message and when it came in |
| sender_role | store manager / supplier / rider lead / city ops |
| raw_text | The message as typed |

The answer key tables (planted truth for scoring) live in a separate dataset, `shelfwatch_answer_key`. They are not listed here because the copilots must never see them.

## Part 2 - Derived columns (log)

### `v_store_hourly` (sql/00_base_views.sql, 2026-12-07) - fact_store_hourly + dim_calendar
| column | how it is computed |
|---|---|
| business_date | Date of the hour; the 00:00 hour belongs to the day before |
| hour | Hour of ts (0-23) |
| is_normal_hour | Store open and no event that day |

### `v_sku_hourly` (sql/00_base_views.sql, 2026-12-07) - fact_sku_hourly + v_store_hourly + dim_sku
| column | how it is computed |
|---|---|
| category | From dim_sku |
| is_normal_hour | Normal store hour and the item in stock |

### `mart_baseline_sku_hourly` (sql/01_baseline.sql, 2026-12-07) - one row per store x item x hour
| column | how it is computed |
|---|---|
| baseline_units | Average units sold in the same store, item, weekday and hour over the last 4 normal weeks before this day |
| baseline_weeks | How many normal weeks fed the baseline (1 to 4; below 4 = less trust) |

### `mart_baseline_store_hourly` (sql/01_baseline.sql, 2026-12-07) - one row per store x hour
| column | how it is computed |
|---|---|
| baseline_orders | Same as baseline_units, for orders |
| baseline_sessions | Same as baseline_units, for sessions |
| baseline_weeks | How many normal weeks fed the baseline |

### `mart_event_uplift` (sql/02_event_uplift.sql, 2026-12-07) - one row per event x year x category x event day
| column | how it is computed |
|---|---|
| event_year | Year of the event |
| actual_units | Units sold, in-stock hours of regular items only (festival-only items left out) |
| baseline_units | Sum of baseline_units over the same hours |
| item_hours | Number of item hours counted |
| uplift | actual_units / baseline_units. 2.7 = sold 2.7 times a normal day |

### `mart_forecast_sku_hourly` (sql/02_event_uplift.sql, 2026-12-07) - one row per store x item x hour
| column | how it is computed |
|---|---|
| uplift | Last year's uplift for the same event, category and event day; 1.0 outside events or with no history |
| forecast_units | baseline_units x uplift. Empty for festival-only items |
| forecast_note | How far to trust it: ok / few weeks of history / new item: category curve / no festival history: flat / no history / festival-only item: not forecast |

### `fn_stock_risk(as_of)` (sql/03_stock_risk.sql, 2026-12-07, rush and lost units added 2026-12-12) - one row per store x regular item, using only data known at as_of
| column | how it is computed |
|---|---|
| on_hand | Last recorded stock + deliveries received since |
| run_out_ts | First hour when on hand + open orders - forecast drops below 0 (10 days ahead); as_of itself if the item is already empty. Orders over a day past eta count as not coming |
| hours_of_cover | Hours from as_of to run_out_ts (240 if it lasts 10 days) |
| next_delivery | Tonight's 22:00 cutoff + supplier lead time; arrivals 01:00-06:59 count from 07:00 |
| risk | high = runs out before next_delivery; medium = within 6 hours after it; else ok |
| forecast_to_next_delivery | Forecast units from as_of to next_delivery |
| safety_stock | z x standard deviation of hourly forecast error (last 28 days, normal hours) x square root of hours until the delivery after next. z = 1.65 for A items, 1.28 for B and C |
| reorder_qty | Forecast to the delivery after next + safety_stock - on_hand - open orders - lost_units_to_next_delivery (demand lost while the shelf is empty is not carried into tonight's order; until 2026-12-12 it was, which over-ordered). Perishables capped at shelf-life demand; rounded up to full cases |
| wastage_units | expiring_48h minus the 48-hour forecast, if positive |
| wastage_risk_inr | wastage_units x unit_cost_inr |
| lost_units_to_next_delivery | Units of demand lost before next_delivery if nobody acts: the lowest point of projected stock (on hand + open orders - forecast, hour by hour) before it, as a positive number; 0 if stock never goes below 0 |
| rush_arrival | When a rush order placed 1 hour after as_of would arrive: + the supplier's expedite_lead_time_hours, arrivals 01:00-06:59 count from 07:00, never later than next_delivery. Empty if the supplier cannot rush |
| lost_units_before_rush | Same as lost_units_to_next_delivery, but only up to rush_arrival: what is still lost if the rush order goes out. Empty if no rush is possible |
| rush_qty | lost_units_to_next_delivery - lost_units_before_rush, rounded up to full cases: what the rush order must bring |

### `mart_phantom_flags` (sql/04_phantom_stock.sql, 2026-12-08) - one row per flagged zero-sales stretch
| column | how it is computed |
|---|---|
| first_zero_ts, last_zero_ts, zero_hours | A run of open hours with 0 sales while the system shows stock |
| expected_units | Forecast units over that run |
| flagged_ts | First hour when expected units >= 11.5 and the run is >= 3 hours (chance of 0 sales by luck below 1 in 100,000) |

### `fn_order_sheet(as_of)` (sql/05_brief_facts.sql, 2026-12-12) - one row per store x regular item: the rows behind the email's tables
| column | how it is computed |
|---|---|
| lost_sales_risk_inr | lost_units_to_next_delivery x unit_price_inr: sales lost before tonight's order lands if nobody acts. An estimate (83% of the true loss for high-risk items in checks) |
| lost_sales_if_rushed_inr | lost_units_before_rush x unit_price_inr: sales still lost if a rush order goes out now |
| rush_saves_inr | (lost_units_to_next_delivery - lost_units_before_rush) x unit_price_inr: what the rush order saves |
| reorder_cases | reorder_qty / case_pack (reorder_qty is always whole cases) |
| reorder_cost_inr | reorder_qty x unit_cost_inr |
| on_risk_list | risk = high and lost_sales_risk_inr > 0 |
| on_rush_list | risk = high and rush_saves_inr >= 500 (a rush that saves less is probably not worth its cost) |
| risk_rank | 1, 2, 3 ... within the store's risk list, most sales at risk first |
| rush_rank | 1, 2, 3 ... within the store's rush list, most saved first |
| supplier_items, supplier_cost_inr | Items to order tonight and their cost, per store and supplier |

### `fn_brief_facts(as_of)` (sql/05_brief_facts.sql, 2026-12-08, rush facts added 2026-12-12) - one row per fact for the morning brief; store_id 'ALL' = 3-store total
| column | how it is computed |
|---|---|
| section | yesterday / risk / rush / phantom / festival / ops |
| rank | 0 for totals; 1-5 for the top of the risk list, ops messages and categories; the rush list's own rank for rush items outside the top 5 |
| metric | The metric name (below, or a column from fn_stock_risk / fn_order_sheet / ops_events) |
| label | Item, category or festival the row is about |
| value, value_ts | The number, or the time, the brief may quote |
| note | Context the brief must keep, e.g. "unconfirmed", "estimate and a floor", "of 18 open hours" |
| expected_orders | Sum of baseline_orders over yesterday's open hours (no festival uplift; the note says so on event days) |
| orders_vs_expected_pct | (orders / expected_orders - 1) x 100 |
| units_vs_forecast_pct | (units sold / forecast units - 1) x 100, regular items, open hours |
| osa_pct | On-shelf availability: forecast units in in-stock hours / all forecast units x 100 |
| oos_hours | Open item hours with oos_flag = true (regular items) |
| lost_sales_inr | Forecast units in out-of-stock hours x price. A floor: about half the true loss in checks |
| hours_loaded | Hours of yesterday's feed that had arrived by as_of (18 when complete) |
| risk_high_items, risk_medium_items | Count of items by risk level from fn_stock_risk |
| reorder_items, reorder_value_inr | Items with reorder_qty > 0 and their value at cost (sum of reorder_cost_inr) |
| lost_sales_risk_total_inr | Sum of lost_sales_risk_inr over the store's risk list (or all 3 stores) |
| rush_items, rush_saves_total_inr | Items on the rush list and the sum of their rush_saves_inr |
| can_expedite | 1 if the supplier can rush the item; the note says "rush order possible" only for items on the rush list |
| phantom_stock_flag | On hand for an item flagged in mart_phantom_flags by as_of (the system shows stock but nothing sells); value_ts = flagged_ts |
| no_sales_since | first_zero_ts of that flag: the last hour the item sold |
| days_to_event | Days from as_of to the next festival or match day (within 10 days) |
| event_uplift | Last year's peak uplift for a category over the next 3 festival days |

### `ops_events` (scripts/10_parse_messages.py, 2026-12-08) - one row per event found in ops_messages (AI 1 output)
| column | how it is computed |
|---|---|
| event_no | Event number within the message (a message can hold several) |
| event_type | Read by the AI (regex if the AI failed): supplier_shortfall, delivery_delay, stock_mismatch, recall, rival_outage, rival_sale, rival_opening, store_closure, payment_issue, rider_shortage, weather, demand_spike, local_event, or none |
| item_text | Item words copied exactly from the message |
| sku_id, match_score, runner_up_sku_id | Item matched by code: exact alias = 1.0; all words in a name = 0.80 + share of the name covered; anything else capped below 0.80 |
| qty, unit | Quantity and pack word as written (crate, case, box, tray, bag, or units) |
| qty_units | qty x case_pack for pack words, else qty |
| eta_ts, eta_window | New arrival time: an exact time resolved to the next time the clock shows it, or a vague window |
| llm_confidence | The AI's own confidence; never used alone to accept |
| parse_path | llm, regex_fallback or regex |
| status, review_reason | auto_accepted only for shortfalls and delays that pass every check; else needs_review with the reasons |
| duplicate_of_msg_id | Same event, store and item reported within 6 hours: count it once |
