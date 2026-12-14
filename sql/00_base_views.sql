-- 00_base_views.sql
-- base views over store and item hourly fact tables. every later file reads these views,
-- so business_date, weekday, festival info and the normal-hour flag are defined once.


-- 1. store x hour
create or replace view `shelfwatch-517011.shelfwatch.v_store_hourly` as
with base as (
  select
    h.*,
    -- 1.1 business day: stores open 07:00 to 01:00, so the 00:00 hour belongs to the day before
    case when extract(hour from h.ts) = 0 then date_sub(date(h.ts), interval 1 day) else date(h.ts) end as business_date,
    extract(hour from h.ts) as hour
  from `shelfwatch-517011.shelfwatch.fact_store_hourly` h
)
select
  b.*,
  -- 1.2 calendar info for the business day
  c.dow,
  c.is_weekend,
  c.is_salary_window,
  c.event_name,             -- null on days outside any festival or match window
  c.event_type,
  c.event_day_offset,       -- -2 = two days before the festival day
  c.rain_mm,
  c.max_temp_c,
  -- 1.3 normal hour: store open and no festival or match that day.
  --     planted shock hours (heavy rain, rider strike, rival outage) are not removed: a known limitation
  case when b.store_open_flag = true and c.event_name is null then true else false end as is_normal_hour
from base b
join `shelfwatch-517011.shelfwatch.dim_calendar` c
  on c.date = b.business_date;


-- 2. store x item x hour
create or replace view `shelfwatch-517011.shelfwatch.v_sku_hourly` as
select
  f.*,
  s.category,
  -- 2.1 time and calendar columns come from the store view, so the logic is not repeated
  h.business_date,
  h.hour,
  h.dow,
  h.is_weekend,
  h.is_salary_window,
  h.event_name,
  h.event_type,
  h.event_day_offset,
  h.store_open_flag,
  -- 2.2 normal hour for an item: a normal store hour and the item was in stock.
  --     out-of-stock hours show zero sales, not zero demand, so they never feed the baseline
  case when h.is_normal_hour = true and f.oos_flag = false then true else false end as is_normal_hour
from `shelfwatch-517011.shelfwatch.fact_sku_hourly` f
join `shelfwatch-517011.shelfwatch.v_store_hourly` h
  on h.store_id = f.store_id
 and h.ts = f.ts
join `shelfwatch-517011.shelfwatch.dim_sku` s
  on s.sku_id = f.sku_id;


## CHECKS
-- 1. no rows lost or added by the joins
select 'store' as view_name, count(*) as row_count, count(distinct business_date) as business_days
from `shelfwatch-517011.shelfwatch.v_store_hourly`
union all
select 'sku', count(*), count(distinct business_date)
from `shelfwatch-517011.shelfwatch.v_sku_hourly`;
-- result: store 37,743 rows, sku 4,825,482 rows (same as the fact tables), 699 business days each


-- 2. the midnight hour belongs to the day before (diwali 2025)
select ts, business_date, dow, event_name, event_day_offset
from `shelfwatch-517011.shelfwatch.v_store_hourly`
where store_id = 'GGN-01'
  and ts in ('2025-10-20 23:00:00', '2025-10-21 00:00:00', '2025-10-21 07:00:00')
order by ts;
-- result: 20 Oct 23:00 and 21 Oct 00:00 -> business_date 20 Oct, Mon, diwali day 0
--         21 Oct 07:00 -> business_date 21 Oct, Tue, diwali day +1


-- 3. how much history counts as normal
select
  sum(case when is_normal_hour = true then 1 else 0 end) as normal_hours,
  sum(case when oos_flag = true then 1 else 0 end) as oos_hours,
  sum(case when event_name is not null then 1 else 0 end) as event_hours,
  round(100 * sum(case when is_normal_hour = true then 1 else 0 end) / count(*), 1) as normal_pct
from `shelfwatch-517011.shelfwatch.v_sku_hourly`;
-- result: 3,934,648 normal (81.5%), 432,007 out of stock, 504,630 in festival or match windows


-- 4. why so many out-of-stock hours: festival-only items
select s.is_event_only, round(100 * sum(case when v.oos_flag = true then 1 else 0 end) / count(*), 1) as oos_pct
from `shelfwatch-517011.shelfwatch.v_sku_hourly` v
join `shelfwatch-517011.shelfwatch.dim_sku` s
  on s.sku_id = v.sku_id
group by 1;
-- result: festival-only items (diyas, rakhis, gulal) 75.8%: no stock outside their season
--         regular items 1.9%: the real out-of-stock rate
