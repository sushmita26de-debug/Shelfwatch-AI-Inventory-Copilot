-- 02_event_uplift.sql
-- festival effect (uplift) and the forecast for every hour.
-- uplift = how much a category sells on each festival day compared with its normal baseline,
-- lined up by festival day, not calendar date (diwali 2025 day -2 -> diwali 2026 day -2).
-- forecast = this year's baseline x last year's uplift. outside festival windows it is just the baseline.


-- 1. uplift per festival x year x category x festival day
create or replace table `shelfwatch-517011.shelfwatch.mart_event_uplift` as
select
  b.event_name, extract(year from b.business_date) as event_year, b.category, b.event_day_offset,
  sum(b.units_sold) as actual_units, round(sum(b.baseline_units), 1) as baseline_units, count(*) as item_hours,
  -- 1.1 actual / baseline over the whole category: 2.7 = sold 2.7x a normal day
  round(sum(b.units_sold) / sum(b.baseline_units), 3) as uplift
from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` b
join `shelfwatch-517011.shelfwatch.dim_sku` s
  on s.sku_id = b.sku_id
where b.event_name is not null
  and b.oos_flag = false              -- 1.2 in-stock hours only: stockout hours understate demand
  and b.baseline_units is not null    -- 1.3 items with a normal baseline only
  and s.is_event_only = false         --     festival-only items (diyas, rakhis) are excluded: no normal weeks
group by 1, 2, 3, 4;


-- 2. forecast for every store x item x hour
create or replace table `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly` as
with joined as (
  -- 2.1 attach last year's uplift for the same festival, category and festival day
  select
    b.store_id, b.sku_id, b.category, b.ts, b.business_date, b.dow, b.hour,
    b.event_name, b.event_day_offset, b.units_sold, b.oos_flag, b.is_normal_hour,
    b.baseline_units, b.baseline_weeks, s.is_event_only, s.launch_date,
    u.uplift as last_year_uplift,
    case when b.event_name is null then 1.0 when u.uplift is null then 1.0 else u.uplift end as uplift
  from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` b
  join `shelfwatch-517011.shelfwatch.dim_sku` s
    on s.sku_id = b.sku_id
  left join `shelfwatch-517011.shelfwatch.mart_event_uplift` u
    on u.event_name = b.event_name
   and u.event_year = extract(year from b.business_date) - 1
   and u.category = b.category
   and u.event_day_offset = b.event_day_offset
)

select
  j.store_id, j.sku_id, j.category, j.ts, j.business_date, j.dow, j.hour,
  j.event_name, j.event_day_offset, j.units_sold, j.oos_flag, j.is_normal_hour,
  j.baseline_units, j.baseline_weeks, j.uplift,
  -- 2.2 forecast = baseline x uplift. festival-only items have none (excluded: no normal weeks)
  case when j.is_event_only = true then null else j.baseline_units * j.uplift end as forecast_units,
  -- 2.3 how far to trust it (shown next to the number in the brief)
  case when j.is_event_only = true then 'festival-only item: not forecast'
       when j.baseline_units is null then 'no history'
       when j.event_name is not null and j.last_year_uplift is null then 'no festival history: flat'
       when j.event_name is not null and j.launch_date > date_sub(j.business_date, interval 1 year) then 'new item: category curve'
       when j.baseline_weeks < 4 then 'few weeks of history'
       else 'ok'
  end as forecast_note
from joined j;


## CHECKS
-- 1. table sizes and how much of the forecast is trusted
select forecast_note, count(*) as item_hours
from `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly`
group by 1
order by 2 desc;
-- result: 4,825,482 rows in total (same as the baseline). ok 3,934,278, festival-only item: not forecast 457,827,
--         no festival history: flat 248,400 (all 2025 festivals, christmas and new year's eve),
--         few weeks of history 136,235, no history 45,502, new item: category curve 3,240


-- 2. diwali day -2 uplift by category, 2025 vs 2026
select category,
       max(case when event_year = 2025 then uplift else null end) as uplift_2025,
       max(case when event_year = 2026 then uplift else null end) as uplift_2026
from `shelfwatch-517011.shelfwatch.mart_event_uplift`
where event_name = 'diwali' and event_day_offset = -2
group by 1
order by 2 desc;
-- result: chocolates and gift packs 2.77 / 2.80, sweets 2.71 / 2.86, pooja 1.74 / 1.63, dairy 1.28 / 1.33.
--         most other categories 0.9-1.0 (festive baskets push out routine shopping)
--         the two years agree, so last year's curve is a fair guide for this year


-- 3. diwali 2026 sweets: sales vs true demand vs forecast (true demand from the answer key)
select f.event_day_offset,
       sum(f.units_sold) as units_sold,
       sum(f.units_sold + coalesce(l.lost_units, 0)) as true_demand,
       round(sum(f.forecast_units)) as forecast_units,
       round(sum(f.baseline_units)) as baseline_units
from `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly` f
left join `shelfwatch-517011.shelfwatch_answer_key.answer_key_lost_demand` l
  on l.store_id = f.store_id and l.sku_id = f.sku_id and l.ts = f.ts
where f.event_name = 'diwali' and f.business_date >= '2026-01-01'
  and f.category = 'sweets and dry fruits' and f.forecast_units is not null
group by 1
order by 1;
-- result: day -2: sold 438, true demand 645, forecast 582, baseline 215
--         day -1: sold 242, true demand 722, forecast 736  <- shelves ran empty, forecast still finds the demand
--         day  0: sold 258, true demand 670, forecast 691
--         day +1: sold  74, true demand 133, forecast 121  <- the lull after diwali


-- 4. 2026 festival windows: forecast vs baseline-only, against true demand (store x category x day)
with daily as (
  select f.event_name, f.store_id, f.category, f.business_date,
         sum(f.units_sold + coalesce(l.lost_units, 0)) as true_demand,
         sum(f.forecast_units) as forecast_units, sum(f.baseline_units) as baseline_units
  from `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly` f
  left join `shelfwatch-517011.shelfwatch_answer_key.answer_key_lost_demand` l
    on l.store_id = f.store_id and l.sku_id = f.sku_id and l.ts = f.ts
  where f.event_name is not null and f.business_date >= '2026-01-01' and f.forecast_units is not null
  group by 1, 2, 3, 4
)
select event_name,
       round(100 * sum(abs(true_demand - forecast_units)) / sum(true_demand), 1) as wape_forecast_pct,
       round(100 * sum(abs(true_demand - baseline_units)) / sum(true_demand), 1) as wape_baseline_only_pct,
       round(sum(forecast_units) / sum(true_demand), 2) as bias
from daily
group by 1
order by 1;
-- result: diwali 7.0% vs 14.1%, holi 9.0% vs 11.2%, raksha bandhan 7.1% vs 7.3%, big match 5.7% vs 10.7%
--         bias 0.93-1.03. compared with the baseline only; same-date-last-year is not scored here
