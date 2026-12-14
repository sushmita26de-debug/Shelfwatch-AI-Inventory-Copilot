-- 05_brief_facts.sql
-- what the morning email is built from, at any moment (as_of, normally 07:00). two table functions:
-- A. fn_order_sheet: one row per store x item: stock risk in rupees, the risk and rush lists, tonight's order.
--    the email's tables show its columns as they are: no number is computed outside SQL.
--      select * from `shelfwatch-517011.shelfwatch.fn_order_sheet`('2026-11-05 07:00:00') order by store_id, supplier_name, sku_name
-- B. fn_brief_facts: the facts the AI writes "today's focus" from, one row per fact, tagged with its metric name
--    from docs/data_dictionary.md. the AI may only use numbers and times that appear in these rows (checked by code).
--      select * from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-11-05 07:00:00') order by store_id, section, rank, metric
-- create A first: B reads it.


-- A. order sheet
create or replace table function `shelfwatch-517011.shelfwatch.fn_order_sheet`(as_of datetime) as (

with
-- A1. stock risk (03_stock_risk.sql) in rupees at selling price: sales lost before tonight's order lands
--     if nobody acts, if a rush order is placed now, and what the rush saves. tonight's order in cases and at cost
items as (
  select r.store_id, r.supplier_name, r.sku_id, r.sku_name, r.category, r.risk, r.on_hand, r.run_out_ts,
    r.next_delivery, r.can_expedite, r.rush_arrival, r.rush_qty, r.reorder_qty, s.case_pack,
    round(r.lost_units_to_next_delivery * s.unit_price_inr) as lost_sales_risk_inr,
    round(r.lost_units_before_rush * s.unit_price_inr) as lost_sales_if_rushed_inr,
    round((r.lost_units_to_next_delivery - r.lost_units_before_rush) * s.unit_price_inr) as rush_saves_inr,
    div(r.reorder_qty, s.case_pack) as reorder_cases,
    round(r.reorder_qty * s.unit_cost_inr) as reorder_cost_inr
  from `shelfwatch-517011.shelfwatch.fn_stock_risk`(as_of) r
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = r.sku_id
),

-- A2. which list an item goes on.
--     risk list: runs out before tonight's order and loses sales. rush list: a rush order saves at least rs 500
--     (a rush that saves less is probably not worth its cost)
flagged as (
  select i.*,
    case when i.risk = 'high' and i.lost_sales_risk_inr > 0 then true else false end as on_risk_list,
    case when i.risk = 'high' and i.rush_saves_inr >= 500 then true else false end as on_rush_list
  from items i
)

-- A3. rank within each list (most sales at risk / most saved first), and each supplier's part of tonight's order
select f.*,
  case when f.on_risk_list = true then row_number() over (partition by f.store_id, f.on_risk_list order by f.lost_sales_risk_inr desc, f.sku_id)
       else null end as risk_rank,
  case when f.on_rush_list = true then row_number() over (partition by f.store_id, f.on_rush_list order by f.rush_saves_inr desc, f.sku_id)
       else null end as rush_rank,
  sum(case when f.reorder_qty > 0 then 1 else 0 end) over (partition by f.store_id, f.supplier_name) as supplier_items,
  sum(f.reorder_cost_inr) over (partition by f.store_id, f.supplier_name) as supplier_cost_inr
from flagged f
);


-- B. brief facts
create or replace table function `shelfwatch-517011.shelfwatch.fn_brief_facts`(as_of datetime) as (

with
-- 1. yesterday = the business day before the one as_of falls in.
--    the 00:00 hour belongs to the day before, so step back 1 hour before taking the date
yday as (
  select date_sub(date(datetime_sub(as_of, interval 1 hour)), interval 1 day) as business_date
),

-- 2. yesterday per store: orders vs expected, gmv, hours loaded. rollup adds the 3-store total (store_id null)
store_day as (
  select h.store_id,
    sum(case when h.store_open_flag = true then h.orders else 0 end) as orders,
    sum(case when h.store_open_flag = true then b.baseline_orders else 0 end) as expected_orders,
    sum(case when h.store_open_flag = true then h.gmv_inr else 0 end) as gmv_inr,
    count(*) as hours_loaded,                                   -- 18 open hours (07:00-00:00) when the feed is complete
    max(h.event_name) as event_name, max(h.event_day_offset) as event_day_offset
  from `shelfwatch-517011.shelfwatch.v_store_hourly` h
  join `shelfwatch-517011.shelfwatch.mart_baseline_store_hourly` b
    on b.store_id = h.store_id and b.ts = h.ts
  where h.business_date = (select business_date from yday)
    and h.feed_loaded_ts <= as_of                               -- only data that had arrived by as_of
  group by rollup (h.store_id)
),

-- 3. yesterday per store, item level: units vs forecast, availability, lost sales (regular items, open hours)
item_day as (
  select f.store_id,
    sum(f.units_sold) as units_sold, sum(f.forecast_units) as forecast_units,
    sum(case when f.oos_flag = false then f.forecast_units else 0 end) as in_stock_forecast,
    sum(case when f.oos_flag = true then 1 else 0 end) as oos_hours,
    sum(case when f.oos_flag = true then f.forecast_units * s.unit_price_inr else 0 end) as lost_sales_inr
  from `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly` f
  join `shelfwatch-517011.shelfwatch.v_store_hourly` h
    on h.store_id = f.store_id and h.ts = f.ts
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = f.sku_id
  where f.business_date = (select business_date from yday)
    and h.store_open_flag = true and h.feed_loaded_ts <= as_of
    and f.forecast_units is not null                            -- festival-only items have no forecast
  group by rollup (f.store_id)
),

-- 4. stock risk now, from fn_order_sheet (A above): counts, the risk list and the rush list
risk as (
  select o.*
  from `shelfwatch-517011.shelfwatch.fn_order_sheet`(as_of) o
),
risk_counts as (
  select r.store_id,
    sum(case when r.risk = 'high' then 1 else 0 end) as risk_high_items,
    sum(case when r.risk = 'medium' then 1 else 0 end) as risk_medium_items,
    sum(r.lost_sales_risk_inr) as lost_sales_risk_total_inr,
    sum(case when r.on_rush_list = true then 1 else 0 end) as rush_items,
    sum(case when r.on_rush_list = true then r.rush_saves_inr else 0 end) as rush_saves_total_inr,
    sum(case when r.reorder_qty > 0 then 1 else 0 end) as reorder_items,
    sum(r.reorder_cost_inr) as reorder_value_inr
  from risk r
  group by rollup (r.store_id)
),
risk_top as (
  -- 4.1 the top 5 of the risk list: most sales at risk
  select r.*, r.risk_rank as rank
  from risk r
  where r.risk_rank <= 5
),
rush_more as (
  -- 4.2 the rest of the rush list (items worth rushing outside the top 5), most saved first
  select r.*,
    row_number() over (partition by r.store_id order by r.rush_rank) as rank
  from risk r
  where r.on_rush_list = true
    and r.risk_rank > 5
),

-- 5. phantom stock still open: flagged by as_of and still no sales in the store's last open hour
last_open as (
  select store_id, max(ts) as last_ts
  from `shelfwatch-517011.shelfwatch.fact_store_hourly`
  where ts < as_of and store_open_flag = true and feed_loaded_ts <= as_of
  group by 1
),
phantom as (
  select p.store_id, p.sku_name, p.flagged_ts, p.first_zero_ts, r.on_hand,
    row_number() over (partition by p.store_id order by p.flagged_ts, p.sku_id) as rank
  from `shelfwatch-517011.shelfwatch.mart_phantom_flags` p
  join last_open l
    on l.store_id = p.store_id
  left join risk r
    on r.store_id = p.store_id and r.sku_id = p.sku_id
  where p.flagged_ts <= as_of and p.last_zero_ts >= l.last_ts
),

-- 6. next festival or match day within 10 days, and last year's biggest category uplifts for the next 3 days
next_event as (
  select c.event_name, c.date as event_date
  from `shelfwatch-517011.shelfwatch.dim_calendar` c
  where c.event_day_offset = 0
    and c.date between date(as_of) and date_add(date(as_of), interval 10 day)
  order by c.date
  limit 1
),
event_uplift as (
  select u.category, max(u.uplift) as uplift,
    row_number() over (order by max(u.uplift) desc) as rank
  from `shelfwatch-517011.shelfwatch.mart_event_uplift` u
  join next_event e
    on e.event_name = u.event_name and u.event_year = extract(year from e.event_date) - 1
  where u.event_day_offset between date_diff(date(as_of), e.event_date, day) and date_diff(date(as_of), e.event_date, day) + 2
  group by 1
),

-- 7. ops messages parsed in the last 24 hours (AI 1), repeats left out.
--    confirmed (passed every parser check): one row per event, with the item, units and arrival time.
--    unconfirmed (awaiting review): one row per message with the sender's own words only,
--    because the parser's item and quantity guesses are not checked yet (e.g. "45% short" is not 45 units)
recent as (
  select o.*
  from `shelfwatch-517011.shelfwatch.ops_events` o
  where o.received_ts >= datetime_sub(as_of, interval 24 hour) and o.received_ts < as_of
    and o.event_type != 'none' and o.duplicate_of_msg_id is null
),
ops as (
  select r.store_id, r.received_ts, r.event_type, s.sku_name as label, r.qty_units, r.eta_ts,
    concat('confirmed by checks', case when r.eta_window is not null then concat(', arriving ', r.eta_window) else '' end) as note
  from recent r
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = r.sku_id
  where r.status = 'auto_accepted'
  union all
  select r.store_id, r.received_ts, r.event_type, cast(null as string), cast(null as float64), cast(null as datetime),
    concat('unconfirmed, awaiting review. message: "', m.raw_text, '"')
  from recent r
  join `shelfwatch-517011.shelfwatch.ops_messages` m
    on m.msg_id = r.msg_id
  where r.status = 'needs_review' and r.event_no = 1           -- one row per message
),
ops_ranked as (
  select o.*,
    row_number() over (partition by o.store_id order by o.received_ts, o.event_type) as rank
  from ops o
)

-- 8. one row per fact: store_id, section, rank, metric, label, value (number), value_ts (time), note
-- 8.1 yesterday, store totals and the 3-store total ('ALL')
select coalesce(d.store_id, 'ALL') as store_id, 'yesterday' as section, 0 as rank, m.metric,
  cast(null as string) as label, m.value, cast(null as datetime) as value_ts,
  case when m.metric = 'hours_loaded' then concat('of ', cast(18 * (case when d.store_id is null then 3 else 1 end) as string), ' open hours')
       when m.metric = 'lost_sales_inr' then 'estimate and a floor: forecast x price in out-of-stock hours only (true loss was about 2x in checks)'
       when d.event_name is not null and m.metric in ('expected_orders', 'orders_vs_expected_pct')
       then concat(d.event_name, ' day ', cast(d.event_day_offset as string), ': expected orders have no festival uplift')
       else null end as note
from store_day d
left join item_day i
  on coalesce(i.store_id, 'ALL') = coalesce(d.store_id, 'ALL')
cross join unnest([
  -- turn the wide row into one row per metric
  struct('orders' as metric, cast(d.orders as float64) as value),
  struct('expected_orders', round(d.expected_orders)),
  struct('orders_vs_expected_pct', round(100 * (d.orders / d.expected_orders - 1), 1)),
  struct('gmv_inr', round(d.gmv_inr)),
  struct('units_vs_forecast_pct', round(100 * (i.units_sold / i.forecast_units - 1), 1)),
  struct('osa_pct', round(100 * i.in_stock_forecast / i.forecast_units, 1)),
  struct('oos_hours', cast(i.oos_hours as float64)),
  struct('lost_sales_inr', round(i.lost_sales_inr)),
  struct('hours_loaded', cast(d.hours_loaded as float64))
]) m

-- 8.2 risk counts, sales at risk, what rush orders save, and tonight's reorder, per store and 'ALL'
union all
select coalesce(c.store_id, 'ALL'), 'risk', 0, m.metric, cast(null as string), m.value, cast(null as datetime),
  case when m.metric = 'lost_sales_risk_total_inr' then 'estimate: sales lost before the next delivery if nobody acts'
       when m.metric = 'rush_saves_total_inr' then 'estimate: if the rush orders go out this morning and arrive on time'
       when m.metric = 'reorder_value_inr' then 'at cost'
       else null end
from risk_counts c
cross join unnest([
  struct('risk_high_items' as metric, cast(c.risk_high_items as float64) as value),
  struct('risk_medium_items', cast(c.risk_medium_items as float64)),
  struct('lost_sales_risk_total_inr', cast(c.lost_sales_risk_total_inr as float64)),
  struct('rush_items', cast(c.rush_items as float64)),
  struct('rush_saves_total_inr', cast(c.rush_saves_total_inr as float64)),
  struct('reorder_items', cast(c.reorder_items as float64)),
  struct('reorder_value_inr', cast(c.reorder_value_inr as float64))
]) m

-- 8.3 the top 5 of the risk list per store (one row per number or time).
--     the rush rows only for items on the rush list
union all
select t.store_id, 'risk', t.rank, m.metric, t.sku_name, m.value, m.value_ts,
  case when m.metric = 'can_expedite' then case when t.on_rush_list = true then 'rush order possible'
                                                when t.can_expedite = true then 'rush order saves under rs 500'
                                                else 'no rush order' end
       else null end
from risk_top t
cross join unnest([
  struct('lost_sales_risk_inr' as metric, cast(t.lost_sales_risk_inr as float64) as value, cast(null as datetime) as value_ts),
  struct('on_hand', cast(t.on_hand as float64), cast(null as datetime)),
  struct('run_out_ts', cast(null as float64), t.run_out_ts),
  struct('next_delivery', cast(null as float64), t.next_delivery),
  struct('reorder_qty', cast(t.reorder_qty as float64), cast(null as datetime)),
  struct('can_expedite', case when t.can_expedite = true then 1.0 else 0.0 end, cast(null as datetime)),
  struct('rush_arrival', cast(null as float64), case when t.on_rush_list = true then t.rush_arrival else null end),
  struct('rush_qty', case when t.on_rush_list = true then cast(t.rush_qty as float64) else null end, cast(null as datetime)),
  struct('lost_sales_if_rushed_inr', case when t.on_rush_list = true then cast(t.lost_sales_if_rushed_inr as float64) else null end,
         cast(null as datetime)),
  struct('rush_saves_inr', case when t.on_rush_list = true then cast(t.rush_saves_inr as float64) else null end, cast(null as datetime))
]) m
where m.value is not null or m.value_ts is not null

-- 8.4 the rest of the rush list: items worth a rush order outside the top 5
union all
select t.store_id, 'rush', t.rank, m.metric, t.sku_name, m.value, m.value_ts,
  case when m.metric = 'can_expedite' then 'rush order possible' else null end
from rush_more t
cross join unnest([
  struct('run_out_ts' as metric, cast(null as float64) as value, t.run_out_ts as value_ts),
  struct('rush_arrival', cast(null as float64), t.rush_arrival),
  struct('rush_qty', cast(t.rush_qty as float64), cast(null as datetime)),
  struct('lost_sales_risk_inr', cast(t.lost_sales_risk_inr as float64), cast(null as datetime)),
  struct('lost_sales_if_rushed_inr', cast(t.lost_sales_if_rushed_inr as float64), cast(null as datetime)),
  struct('rush_saves_inr', cast(t.rush_saves_inr as float64), cast(null as datetime)),
  struct('can_expedite', 1.0, cast(null as datetime))
]) m

-- 8.5 phantom stock: the system shows on_hand, but nothing has sold since no_sales_since (flagged at flagged_ts)
union all
select p.store_id, 'phantom', p.rank, m.metric, p.sku_name, m.value, m.value_ts, m.note
from phantom p
cross join unnest([
  struct('phantom_stock_flag' as metric, cast(p.on_hand as float64) as value, p.flagged_ts as value_ts,
         'system shows stock, no sales: count the shelf' as note),
  struct('no_sales_since', cast(null as float64), p.first_zero_ts, cast(null as string))
]) m

-- 8.6 festival ahead (all stores)
union all
select 'ALL', 'festival', 0, 'days_to_event', e.event_name, cast(date_diff(e.event_date, date(as_of), day) as float64),
  cast(e.event_date as datetime), cast(null as string)
from next_event e
union all
select 'ALL', 'festival', u.rank, 'event_uplift', u.category, round(u.uplift, 1), cast(null as datetime),
  'last year, peak of the next 3 festival days'
from event_uplift u
where u.rank <= 3

-- 8.7 ops messages from the last 24 hours
union all
select o.store_id, 'ops', o.rank, o.event_type, o.label, o.qty_units, o.eta_ts, o.note
from ops_ranked o
);


## CHECKS
-- create both functions first (everything above, A then B), then run each check on its own.

-- 1. the brief's input on the demo morning: 5 nov 2026, 07:00, for GGN-01 and the 3-store total
select *
from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-11-05 07:00:00')
where store_id in ('GGN-01', 'ALL')
order by store_id, section, rank, metric;
-- result: 110 rows. yesterday (4 nov, diwali day -4): GGN-01 1,306 orders vs 1,150 expected (+13.5%),
--         osa 97.6%, 139 out-of-stock item hours, lost sales at least rs 13,335, all 18 hours loaded.
--         risk: 22 high, 16 medium; rs 88,402 of sales at risk before the next deliveries; 105 items to reorder
--         tonight (rs 335,017 at cost). top 5 by sales at risk: kaju katli (1 left, out at 09:00, rs 20,064), almonds
--         (2 left, out at 10:00), cashews (0), soan papdi, gulab jamun tin; none can be rushed, next delivery 8 nov 15:00.
--         rush list: 6 items would save rs 13,438, led by milk chocolate (1 left, out now; 96 by 16:00 saves rs 4,350).
--         phantom: paneer 200g, system shows 93, no sales since 4 nov 09:00 (flagged 11:00).
--         festival: diwali in 3 days; last year's peak uplift over the next 3 days: sweets 3.2x, chocolates 2.8x, pooja 2.1x.
--         no ops messages in the last 24 hours at GGN-01


-- 2. the 3-store total ('ALL') must equal the sum of the stores for every count and amount
select f.metric,
  sum(case when f.store_id = 'ALL' then f.value else 0 end) as all_row,
  sum(case when f.store_id != 'ALL' then f.value else 0 end) as sum_of_stores
from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-11-05 07:00:00') f
where f.rank = 0
  and f.metric in ('orders', 'expected_orders', 'gmv_inr', 'oos_hours', 'lost_sales_inr', 'hours_loaded',
                   'risk_high_items', 'risk_medium_items', 'lost_sales_risk_total_inr', 'rush_items', 'rush_saves_total_inr',
                   'reorder_items', 'reorder_value_inr')
group by 1
order by 1;
-- result: every metric matches, the new ones too (e.g. orders 3,863 = 3,863; rush_items 17 = 17;
--         reorder_value_inr 907,101 = 907,101). rollup adds up


-- 3. data gap: 9 sep 2026 had GGN-02 rows missing 10:00-12:00, so the 10 sep brief must see it
select store_id, value as hours_loaded, note
from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-09-10 07:00:00')
where metric = 'hours_loaded'
order by 1;
-- result: GGN-02 15 of 18 open hours (the 3-hour gap), the others 18 of 18. the brief can flag "data gap"


-- 4. lost sales is an estimate (forecast x price in out-of-stock hours). compare it with the
--    true lost demand the generator kept (answer key), for 4 nov 2026 (the demo's yesterday)
with est as (
  select store_id, value as estimate_inr
  from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-11-05 07:00:00')
  where metric = 'lost_sales_inr'
),
truth as (
  select l.store_id, round(sum(l.lost_units * s.unit_price_inr)) as true_inr
  from `shelfwatch-517011.shelfwatch_answer_key.answer_key_lost_demand` l
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = l.sku_id
  join `shelfwatch-517011.shelfwatch.v_store_hourly` h
    on h.store_id = l.store_id and h.ts = l.ts
  where h.business_date = '2026-11-04' and h.store_open_flag = true and s.is_event_only = false
  group by rollup (l.store_id)
)
select coalesce(t.store_id, 'ALL') as store_id, e.estimate_inr, t.true_inr,
  round(100 * (e.estimate_inr / t.true_inr - 1), 1) as estimate_error_pct
from truth t
join est e
  on e.store_id = coalesce(t.store_id, 'ALL')
order by 1;
-- result: the estimate is about half the true loss: all stores rs 29,428 vs rs 52,350 (-44%); an ordinary day
--         (16 jun 2026) gives -50%. it misses stockouts inside an hour that was refilled (rs 12k on 4 nov), phantom
--         stock (paneer, rs 5.8k), and in diwali stockout hours the forecast was below real demand (173 vs 285 units).
--         kept simple and labelled as a floor ("at least rs ...")


-- 5. ops on 7 nov 2026, 07:00: the supplier's dairy broadcast is unconfirmed, so only its words go to the brief
select store_id, rank, metric, label, value, note
from `shelfwatch-517011.shelfwatch.fn_brief_facts`('2026-11-07 07:00:00')
where section = 'ops'
order by 1, 2;
-- result: 3 rows. ALL: the supplier's "milk, curd and paneer ... 45% short" broadcast, unconfirmed, words only
--         (the parser's guesses of items and "45 units" are kept out). GGN-01: diwali mela tonight, unconfirmed.
--         GGN-02: floor cleaner 1l short 11 units, confirmed by the parser's checks


-- 6. tonight's order for GGN-01 by supplier, as the email lists it.
--    the supplier columns (supplier_items, supplier_cost_inr) must match a plain count and sum
select o.supplier_name, any_value(o.next_delivery) as arrives, count(*) as items, sum(o.reorder_qty) as units,
  sum(o.reorder_cost_inr) as cost_inr, sum(case when o.risk = 'high' then 1 else 0 end) as at_risk_items,
  count(*) = any_value(o.supplier_items) and sum(o.reorder_cost_inr) = any_value(o.supplier_cost_inr) as columns_match
from `shelfwatch-517011.shelfwatch.fn_order_sheet`('2026-11-05 07:00:00') o
where o.store_id = 'GGN-01'
  and o.reorder_qty > 0
group by 1
order by 2, 1;
-- result: 8 suppliers, 105 items, rs 335,017 at cost (= the brief's reorder facts); columns_match is true for all.
--         by arrival: bakery 9, dairy 15, fruit and veg 12 (6 nov 07:00); frozen 5 (6 nov 15:00); baby care 4,
--         fmcg 39, staples 10 (7 nov 15:00); sweets and festive 11 (8 nov 15:00, 10 of them at risk).
--         all 22 high-risk items are on the order


-- 7. demo morning: the email's two action lists per store, the top 5 of the risk list and the rush list
select o.store_id, o.risk_rank, o.rush_rank, o.sku_name, o.on_hand, o.run_out_ts, o.next_delivery, o.rush_arrival,
  o.lost_sales_risk_inr, o.lost_sales_if_rushed_inr, o.rush_saves_inr, o.rush_qty
from `shelfwatch-517011.shelfwatch.fn_order_sheet`('2026-11-05 07:00:00') o
where o.risk_rank <= 5 or o.on_rush_list = true
order by o.store_id, o.risk_rank;
-- result: the top 5 changed with the new estimate. GGN-01: kaju katli rs 20,064, almonds 16,576, cashews 9,248,
--         soan papdi 6,315, gulab jamun tin 5,830 (all sweets and festive, no rush). milk chocolate (rs 5,510) drops
--         to 6th but leads the rush list. rush list (saves at least rs 500): GGN-01 6 items rs 13,438, GGN-02 9 items
--         rs 33,671 (its gift hamper, rs 11,389, is also in its top 5), GGN-03 2 items rs 3,035; 17 items, rs 50,144.
--         left out under rs 500: potato, toned milk, banana, masala chaas and 4 GGN-03 chocolate lines
