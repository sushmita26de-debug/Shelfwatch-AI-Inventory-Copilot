-- 04_phantom_stock.sql
-- phantom stock: the system shows stock, but the item has sold nothing for hours when it normally sells.
-- the shelf is probably empty (misplaced, damaged or stolen), so someone should count it.
-- test: if the forecast expects 11.5 units over the zero-sales stretch, the chance of selling 0 by luck
-- is exp(-11.5), below 1 in 100,000 (poisson). a stretch must also last at least 3 open hours.


-- 1. every stretch of zero sales while the system shows stock, with how many units were expected
create or replace table `shelfwatch-517011.shelfwatch.mart_phantom_flags` as
with hours as (
  -- 1.1 mark each open hour where the system shows stock but nothing sold
  select f.store_id, f.sku_id, f.ts, f.units_sold, f.forecast_units,
    case when f.units_sold = 0 and f.oos_flag = false and h.store_open_flag = true and f.forecast_units is not null
         then 1 else 0 end as zero_in_stock
  from `shelfwatch-517011.shelfwatch.mart_forecast_sku_hourly` f
  join `shelfwatch-517011.shelfwatch.v_store_hourly` h
    on h.store_id = f.store_id and h.ts = f.ts
),
stretches as (
  -- 1.2 number the stretches: the count of "normal" hours so far stays the same through a zero stretch
  select x.*,
    sum(case when x.zero_in_stock = 1 then 0 else 1 end) over (partition by x.store_id, x.sku_id order by x.ts
      rows between unbounded preceding and current row) as stretch_id
  from hours x
),
running as (
  -- 1.3 inside each stretch: hours so far and expected units so far
  select s.*,
    count(*) over (partition by s.store_id, s.sku_id, s.stretch_id order by s.ts
      rows between unbounded preceding and current row) as hours_so_far,
    sum(s.forecast_units) over (partition by s.store_id, s.sku_id, s.stretch_id order by s.ts
      rows between unbounded preceding and current row) as expected_so_far
  from stretches s
  where s.zero_in_stock = 1
)

-- 1.4 one row per flagged stretch: flagged at the first hour both tests pass
select r.store_id, r.sku_id, sk.sku_name,
  min(r.ts) as first_zero_ts, max(r.ts) as last_zero_ts, count(*) as zero_hours,
  round(sum(r.forecast_units), 1) as expected_units,
  min(case when r.expected_so_far >= 11.5 and r.hours_so_far >= 3 then r.ts else null end) as flagged_ts
from running r
join `shelfwatch-517011.shelfwatch.dim_sku` sk
  on sk.sku_id = r.sku_id
group by r.store_id, r.sku_id, sk.sku_name, r.stretch_id
having sum(r.forecast_units) >= 11.5 and count(*) >= 3;


## CHECKS
-- 1. all flags, split by what the answer key says they were
select
  case when exists(select 1 from `shelfwatch-517011.shelfwatch_answer_key.answer_key` k
                   where k.key_type = 'phantom_stock' and k.store_id = p.store_id and k.sku_id = p.sku_id
                     and p.first_zero_ts < k.end_ts and p.last_zero_ts >= k.start_ts) then 'planted phantom'
       when exists(select 1 from `shelfwatch-517011.shelfwatch_answer_key.answer_key` k
                   where k.key_type = 'recall' and k.sku_id = p.sku_id
                     and p.first_zero_ts < k.end_ts and p.last_zero_ts >= k.start_ts) then 'recall (stock blocked)'
       else 'false alarm'
  end as what_it_was,
  count(*) as flags
from `shelfwatch-517011.shelfwatch.mart_phantom_flags` p
group by 1
order by 2;
-- result: 48 flags over 699 days. planted phantom 4 (all 4 caught), recall 3 (mango drink, one per store:
--         stock the system shows but cannot be sold), false alarm 41 (about one every 17 days across 3 stores)


-- 2. how fast each planted phantom was caught
select k.key_id, k.store_id, p.sku_name, k.start_ts, p.flagged_ts,
       datetime_diff(p.flagged_ts, k.start_ts, hour) as hours_to_flag, p.zero_hours, p.expected_units
from `shelfwatch-517011.shelfwatch_answer_key.answer_key` k
left join `shelfwatch-517011.shelfwatch.mart_phantom_flags` p
  on p.store_id = k.store_id and p.sku_id = k.sku_id
 and p.first_zero_ts < k.end_ts and p.last_zero_ts >= k.start_ts
where k.key_type = 'phantom_stock'
order by 1;
-- result: every one flagged 2 hours after it started (the 3-hour minimum: hours 0, 1, 2).
--         PH01 brown bread, PH02 toned milk 1l, PH03 curd 400g, PH04 paneer 200g.
--         left alone, they ran 29-48 hours with 150-233 units of sales lost


-- 3. what the morning brief sees on 5 nov 2026, 07:00: flags raised before then and still going
--    (still going = the stretch reaches the last recorded hour before 07:00, the 00:00 hour)
select store_id, sku_name, first_zero_ts, flagged_ts, expected_units
from `shelfwatch-517011.shelfwatch.mart_phantom_flags`
where flagged_ts < '2026-11-05 07:00:00'
  and last_zero_ts >= '2026-11-05 00:00:00';
-- result: 1 row. GGN-01 paneer 200g, zero sales since 4 nov 09:00, flagged 4 nov 11:00.
--         the brief says "count paneer 200g": the system shows 93 but the shelf is empty
