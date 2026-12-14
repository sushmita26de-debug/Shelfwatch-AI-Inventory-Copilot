-- 01_baseline.sql
-- normal demand (baseline) for every hour of history:
-- the average of the same store, item, weekday and hour over the last 4 normal weeks.
-- normal = store open, no festival or match that day, item in stock (see 00_base_views.sql).
-- shock hours (heavy rain, rider strike, rival outage) are not excluded: a known limitation.


-- 1. item level: store x item x hour
create or replace table `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` as
with normal_avg as (
  -- 1.1 on each normal hour: average units over this week and the 3 normal weeks before it.
  --     is_normal_hour is in the partition, so "3 preceding" counts normal weeks only
  select
    v.store_id, v.sku_id, v.category, v.ts, v.business_date, v.dow, v.hour,
    v.event_name, v.event_day_offset, v.units_sold, v.oos_flag, v.is_normal_hour,
    case when v.is_normal_hour = true then avg(v.units_sold) over (partition by v.store_id, v.sku_id, v.dow, v.hour, v.is_normal_hour order by v.business_date
                rows between 3 preceding and current row) else null end as avg_4_weeks,
    case when v.is_normal_hour = true then count(*) over (partition by v.store_id, v.sku_id, v.dow, v.hour, v.is_normal_hour order by v.business_date
                rows between 3 preceding and current row) else null end as weeks_used
  from `shelfwatch-517011.shelfwatch.v_sku_hourly` v
)

select
  n.store_id, n.sku_id, n.category, n.ts, n.business_date, n.dow, n.hour,
  n.event_name, n.event_day_offset, n.units_sold, n.oos_flag, n.is_normal_hour,
  -- 1.2 baseline for any hour: the latest 4-week average from an earlier day.
  --     "1 preceding" keeps this hour's own sales out (no peeking at the answer).
  --     festival and out-of-stock hours carry forward the last normal value
  last_value(n.avg_4_weeks ignore nulls) over (partition by n.store_id, n.sku_id, n.dow, n.hour order by n.business_date
    rows between unbounded preceding and 1 preceding) as baseline_units,
  -- 1.3 how many normal weeks fed it (below 4 = less history, less trust)
  last_value(n.weeks_used ignore nulls) over (partition by n.store_id, n.sku_id, n.dow, n.hour order by n.business_date
    rows between unbounded preceding and 1 preceding) as baseline_weeks
from normal_avg n;


-- 2. store level: store x hour, for sessions and orders (same logic)
create or replace table `shelfwatch-517011.shelfwatch.mart_baseline_store_hourly` as
with normal_avg as (
  select
    v.store_id, v.ts, v.business_date, v.dow, v.hour, v.event_name, v.event_day_offset,
    v.store_open_flag, v.is_normal_hour, v.sessions, v.orders,
    case when v.is_normal_hour = true then avg(v.sessions) over (partition by v.store_id, v.dow, v.hour, v.is_normal_hour order by v.business_date
        rows between 3 preceding and current row) else null end as sessions_avg_4_weeks,
    case when v.is_normal_hour = true then avg(v.orders) over (partition by v.store_id, v.dow, v.hour, v.is_normal_hour order by v.business_date
        rows between 3 preceding and current row) else null end as orders_avg_4_weeks,
    case when v.is_normal_hour = true then count(*) over (partition by v.store_id, v.dow, v.hour, v.is_normal_hour order by v.business_date
        rows between 3 preceding and current row) else null end as weeks_used
  from `shelfwatch-517011.shelfwatch.v_store_hourly` v
)
select
  n.store_id, n.ts, n.business_date, n.dow, n.hour, n.event_name, n.event_day_offset,
  n.store_open_flag, n.is_normal_hour, n.sessions, n.orders,
  last_value(n.sessions_avg_4_weeks ignore nulls) over (partition by n.store_id, n.dow, n.hour order by n.business_date
    rows between unbounded preceding and 1 preceding) as baseline_sessions,
  last_value(n.orders_avg_4_weeks ignore nulls) over (partition by n.store_id, n.dow, n.hour order by n.business_date
    rows between unbounded preceding and 1 preceding) as baseline_orders,
  last_value(n.weeks_used ignore nulls) over (partition by n.store_id, n.dow, n.hour order by n.business_date
    rows between unbounded preceding and 1 preceding) as baseline_weeks
from normal_avg n;


## CHECKS
-- 1. row counts and missing baselines
select count(*) as row_count,
       sum(case when baseline_units is null then 1 else 0 end) as no_baseline,
       sum(case when baseline_weeks = 4 then 1 else 0 end) as full_4_weeks
from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly`;
-- result: 4,825,482 rows, 288,961 with no baseline, 4,329,870 using a full 4 weeks
--         no baseline: 243,459 festival-only items (excluded: no normal history)
--         and 45,502 regular items (first week of history, first week after the 2026 launches)


-- 2. one item over time: toned milk 1l, GGN-01, thursdays 18:00
select ts, units_sold, is_normal_hour, baseline_units, baseline_weeks
from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly`
where store_id = 'GGN-01' and sku_id = 'SKU002' and dow = 'Thu' and hour = 18
  and business_date between '2026-09-01' and '2026-11-30'
order by ts;
-- result: baseline moves slowly between 7 and 9.5 as normal weeks roll in.
--         29 oct and 5 nov (diwali window) are not normal, so the baseline holds at 8.0.
--         5 nov actual = 19 vs baseline 8: that gap is the festival uplift step 2 measures


-- 3. accuracy on normal days: store x category x day, regular items, from march 2025
--    (jan-feb 2025 skipped: the baseline is still filling its first 4 weeks)
with daily as (
  select b.store_id, b.category, b.business_date,
         sum(b.units_sold) as actual_units,
         sum(b.baseline_units) as baseline_units
  from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` b
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = b.sku_id
  where b.is_normal_hour = true
    and s.is_event_only = false
    and b.business_date >= '2025-03-01'
    and b.baseline_units is not null
  group by 1, 2, 3
)
select category,
       round(100 * sum(abs(actual_units - baseline_units)) / sum(actual_units), 1) as wape_pct,
       round(sum(baseline_units) / sum(actual_units), 3) as bias
from daily
group by 1
order by 2;
-- result: overall wape 5.8%, bias 0.994. best dairy 3.9%, fruits and vegetables 4.4%;
--         worst baby care 15.4%, pooja and festive 19.0% (small, lumpy sellers)


-- 4. store level: orders accuracy on normal days
with daily as (
  select store_id, business_date,
         sum(orders) as actual_orders,
         sum(baseline_orders) as baseline_orders
  from `shelfwatch-517011.shelfwatch.mart_baseline_store_hourly`
  where is_normal_hour = true
    and business_date >= '2025-03-01'
  group by 1, 2
)
select store_id,
       round(100 * sum(abs(actual_orders - baseline_orders)) / sum(actual_orders), 1) as wape_pct,
       round(sum(baseline_orders) / sum(actual_orders), 3) as bias
from daily
group by 1
order by 1;
-- result: GGN-01 3.6%, GGN-02 3.6%, GGN-03 4.3%; bias 0.993-0.998
