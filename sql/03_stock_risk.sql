-- 03_stock_risk.sql
-- stock risk at any moment: what runs out, when, the sales lost if nobody acts, what a rush order
-- would save, and what to order at tonight's 22:00 cutoff.
-- a table function: call it with a date and time, and it only uses what was known at that moment.
--   select * from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
-- covers regular items. festival-only items (diyas, rakhis) are excluded: no normal weeks to build a baseline from.


create or replace table function `shelfwatch-517011.shelfwatch.fn_stock_risk`(as_of datetime) as (

with
-- 1. stock on hand at as_of: the last recorded hour, plus deliveries received after it
last_hour as (
  select f.store_id, f.sku_id, f.available_end, f.expiring_48h, f.ts as last_ts
  from `shelfwatch-517011.shelfwatch.fact_sku_hourly` f
  join (select store_id, max(ts) as last_ts from `shelfwatch-517011.shelfwatch.fact_store_hourly` where ts < as_of group by 1) m
    on m.store_id = f.store_id and m.last_ts = f.ts
),
stock_now as (
  select l.store_id, l.sku_id, l.expiring_48h,
    l.available_end + coalesce(sum(p.qty_received), 0) as on_hand
  from last_hour l
  left join `shelfwatch-517011.shelfwatch.fact_inbound` p
    on p.store_id = l.store_id and p.sku_id = l.sku_id
   and p.received_ts > l.last_ts and p.received_ts <= as_of
  group by 1, 2, 3, l.available_end
),

-- 2. open orders: placed before as_of and not received by then. expected at the promised eta
--    (deliveries due while the store is closed, 01:00-06:59, can be sold from 07:00; overdue ones from now)
open_orders as (
  select p.store_id, p.sku_id, p.qty_ordered,
    greatest(as_of, case when extract(hour from p.eta_ts) between 1 and 6 then datetime(date(p.eta_ts), time '07:00:00') else p.eta_ts end) as available_ts
  from `shelfwatch-517011.shelfwatch.fact_inbound` p
  where p.ordered_ts < as_of
    and (p.received_ts is null or p.received_ts > as_of)
    and p.eta_ts >= datetime_sub(as_of, interval 1 day)   -- over a day overdue (cancelled): not coming
),

-- 3. tonight's order: placed at the 22:00 cutoff, sellable after the supplier's lead time (next_delivery).
--    the order after it comes 24 hours later (delivery_after), so tonight's order must last until then
order_timing as (
  select s.sku_id, s.sku_name, s.category, s.abc_class, s.case_pack, s.is_perishable, s.shelf_life_days, s.unit_cost_inr,
    sup.supplier_name, sup.can_expedite,
    datetime_add(case when time(as_of) < time '22:00:00' then datetime(date(as_of), time '22:00:00')
                      else datetime(date_add(date(as_of), interval 1 day), time '22:00:00') end,
                 interval sup.lead_time_hours hour) as raw_delivery,
    -- 3.1 rush order: placed 1 hour after as_of (time to read and approve the brief), sellable after
    --     the supplier's rush lead time. null when the supplier cannot rush
    case when sup.can_expedite = true then datetime_add(as_of, interval (1 + sup.expedite_lead_time_hours) hour) else null end as raw_rush
  from `shelfwatch-517011.shelfwatch.dim_sku` s
  join `shelfwatch-517011.shelfwatch.dim_supplier` sup
    on sup.supplier_id = s.supplier_id
  where s.is_event_only = false        -- festival-only items are excluded (no normal weeks)
),
timing as (
  select o.*,
    case when extract(hour from o.raw_delivery) between 1 and 6 then datetime(date(o.raw_delivery), time '07:00:00') else o.raw_delivery end as next_delivery,
    case when extract(hour from o.raw_rush) between 1 and 6 then datetime(date(o.raw_rush), time '07:00:00') else o.raw_rush end as rush_arrival
  from order_timing o
),

-- 4. forecast for the next 10 days, using only what was known at as_of.
--    each weekday-hour keeps the baseline of its first upcoming hour: that value only uses weeks before as_of
future as (
  select b.store_id, b.sku_id, b.category, b.ts, b.business_date, b.event_name, b.event_day_offset,
    first_value(b.baseline_units) over (partition by b.store_id, b.sku_id, b.dow, b.hour order by b.ts) as baseline_units
  from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` b
  where b.ts >= as_of and b.ts < datetime_add(as_of, interval 10 day)
),
forecast as (
  select f.store_id, f.sku_id, f.ts,
    f.baseline_units * (case when f.event_name is null then 1.0 when u.uplift is null then 1.0 else u.uplift end) as forecast_units
  from future f
  left join `shelfwatch-517011.shelfwatch.mart_event_uplift` u
    on u.event_name = f.event_name
   and u.event_year = extract(year from f.business_date) - 1
   and u.category = f.category
   and u.event_day_offset = f.event_day_offset
),

-- 5. hour by hour: projected stock = on hand + deliveries arrived so far - forecast demand so far
arrivals as (
  select store_id, sku_id, available_ts, sum(qty_ordered) as qty
  from open_orders
  group by 1, 2, 3
),
projection as (
  select fc.store_id, fc.sku_id, fc.ts, fc.forecast_units, coalesce(a.qty, 0) as arriving, sn.on_hand,
    sn.on_hand
      + sum(coalesce(a.qty, 0)) over (partition by fc.store_id, fc.sku_id order by fc.ts rows between unbounded preceding and current row)
      - sum(coalesce(fc.forecast_units, 0)) over (partition by fc.store_id, fc.sku_id order by fc.ts rows between unbounded preceding and current row)
      as projected_stock
  from forecast fc
  join stock_now sn
    on sn.store_id = fc.store_id and sn.sku_id = fc.sku_id
  left join arrivals a
    on a.store_id = fc.store_id and a.sku_id = fc.sku_id and a.available_ts = fc.ts
),

-- 6. how wrong the hourly forecast usually is (last 28 days, normal hours) -> safety stock
forecast_error as (
  select b.store_id, b.sku_id, stddev_samp(b.units_sold - b.baseline_units) as error_sd
  from `shelfwatch-517011.shelfwatch.mart_baseline_sku_hourly` b
  where b.ts < as_of and b.ts >= datetime_sub(as_of, interval 28 day)
    and b.is_normal_hour = true and b.baseline_units is not null
  group by 1, 2
),

-- 7. one row per store x item
summary as (
  select p.store_id, p.sku_id, t.sku_name, t.category, t.abc_class, t.supplier_name, t.can_expedite, t.case_pack,
    t.is_perishable, t.shelf_life_days, t.unit_cost_inr, t.next_delivery, t.rush_arrival,
    datetime_add(t.next_delivery, interval 24 hour) as delivery_after,
    any_value(p.on_hand) as on_hand,
    -- 7.1 run out = the first hour demand cannot be met (stock below 0).
    --     an item already empty at as_of runs out now, even if the forecast for that hour is 0
    min(case when p.projected_stock < 0 then p.ts
             when p.ts = as_of and p.projected_stock <= 0 then p.ts
             else null end) as run_out_ts,
    sum(case when p.ts < t.next_delivery then p.forecast_units else 0 end) as forecast_to_next_delivery,
    sum(case when p.ts < datetime_add(t.next_delivery, interval 24 hour) then p.forecast_units else 0 end) as forecast_to_delivery_after,
    sum(case when p.ts < datetime_add(t.next_delivery, interval 24 hour) then p.arriving else 0 end) as arriving_before_delivery_after,
    sum(case when p.ts < datetime_add(t.next_delivery, interval 24 hour) then 1 else 0 end) as protection_hours,
    sum(case when p.ts < datetime_add(as_of, interval 48 hour) then p.forecast_units else 0 end) as forecast_48h,
    sum(case when p.ts >= t.next_delivery and p.ts < datetime_add(t.next_delivery, interval t.shelf_life_days day) then p.forecast_units else 0 end) as forecast_shelf_life,
    -- 7.2 units lost before tonight's order lands = how far projected stock falls below 0 at its lowest point.
    --     a sale lost in an empty hour is not won back when stock arrives later, so the lowest point counts
    greatest(0, -coalesce(min(case when p.ts < t.next_delivery then p.projected_stock else null end), 0)) as lost_units_to_next_delivery,
    -- 7.3 the same, but only until a rush order would land (null when the supplier cannot rush)
    case when t.rush_arrival is null then null
         else greatest(0, -coalesce(min(case when p.ts < least(t.rush_arrival, t.next_delivery) then p.projected_stock else null end), 0))
    end as lost_units_before_rush
  from projection p
  join timing t
    on t.sku_id = p.sku_id
  group by 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13
)

-- 8. risk, safety stock, reorder quantity, wastage, and sales lost with and without a rush order
select
  s.store_id, s.sku_id, s.sku_name, s.category, s.abc_class, s.supplier_name,
  round(s.on_hand) as on_hand, s.run_out_ts,
  datetime_diff(coalesce(s.run_out_ts, datetime_add(as_of, interval 10 day)), as_of, hour) as hours_of_cover,
  s.next_delivery,
  -- 8.1 high: runs out before tonight's order can arrive (only a rush order or a transfer helps).
  --     medium: runs out within 6 hours of that delivery, so a late delivery means a stockout
  case when s.run_out_ts < s.next_delivery then 'high'
       when s.run_out_ts < datetime_add(s.next_delivery, interval 6 hour) then 'medium'
       else 'ok'
  end as risk,
  s.can_expedite,
  round(s.forecast_to_next_delivery, 1) as forecast_to_next_delivery,
  -- 8.2 safety stock = z x forecast error x sqrt(hours to cover). z = 1.65 for A items, 1.28 for B and C
  round((case when s.abc_class = 'A' then 1.65 else 1.28 end) * coalesce(e.error_sd, 0) * sqrt(s.protection_hours), 1) as safety_stock,
  -- 8.3 reorder = forecast until the delivery after - units lost before tonight's order lands + safety - on hand - already on order,
  --     capped for perishables at what sells within shelf life, rounded up to full cases.
  --     units lost while the shelf is empty are gone (customers do not wait), so tonight's order does not cover them
  cast(ceil(greatest(0,
         least(case when s.is_perishable = true then s.forecast_shelf_life else 1e9 end,
               s.forecast_to_delivery_after - s.lost_units_to_next_delivery
               + (case when s.abc_class = 'A' then 1.65 else 1.28 end) * coalesce(e.error_sd, 0) * sqrt(s.protection_hours)
               - s.on_hand - s.arriving_before_delivery_after))
       / s.case_pack) * s.case_pack as int64) as reorder_qty,
  -- 8.4 wastage risk: units expiring within 48h beyond what is forecast to sell in 48h, at cost
  greatest(0, sn.expiring_48h - round(s.forecast_48h)) as wastage_units,
  round(greatest(0, sn.expiring_48h - round(s.forecast_48h)) * s.unit_cost_inr) as wastage_risk_inr,
  -- 8.5 units lost before tonight's order lands: if nobody acts, and if a rush order is placed now
  least(s.rush_arrival, s.next_delivery) as rush_arrival,
  round(s.lost_units_to_next_delivery, 1) as lost_units_to_next_delivery,
  round(s.lost_units_before_rush, 1) as lost_units_before_rush,
  -- 8.6 rush quantity: the units that would be lost between the rush and tonight's order, in full cases
  cast(ceil((s.lost_units_to_next_delivery - s.lost_units_before_rush) / s.case_pack) * s.case_pack as int64) as rush_qty
from summary s
join stock_now sn
  on sn.store_id = s.store_id and sn.sku_id = s.sku_id
left join forecast_error e
  on e.store_id = s.store_id and e.sku_id = s.sku_id
);


## CHECKS
-- 1. demo morning (5 nov 2026, 07:00, three days before diwali): items by risk per store
select store_id, risk, count(*) as items, sum(reorder_qty) as reorder_units
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
group by 1, 2
order by 1, 2;
-- result: GGN-01 high 22, medium 16, ok 80. GGN-02 high 21, medium 16, ok 81. GGN-03 high 16, medium 7, ok 95.
--         (on a normal day, 17 jun 2026, all three stores together have only 10 high: see check 5)


-- 2. GGN-01 high-risk items on the demo morning
select sku_name, abc_class, on_hand, run_out_ts, hours_of_cover, next_delivery, can_expedite,
       forecast_to_next_delivery, safety_stock, reorder_qty
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
where store_id = 'GGN-01' and risk = 'high'
order by run_out_ts;
-- result: 22 items. mostly diwali lines: cashews and agarbatti already at 0, kaju katli (1 left, runs out 09:00,
--         next delivery 8 nov 15:00, reorder 48), almonds, soan papdi, rasgulla, chocolates, the gift hamper.
--         daily items too: potato, banana, toned milk 500ml run out tonight, hours before the 07:00 delivery.
--         reorders roughly halved once sales lost before the delivery stopped counting (2026-12-12):
--         almonds 120 -> 60, kaju katli 96 -> 48, cashews 80 -> 40, soan papdi 80 -> 40, milk chocolate 288 -> 192


-- 3. did it come true? items that really ran out before their next delivery
with r as (
  select * from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
),
actual as (
  select r.store_id, r.sku_id, r.risk,
         max(case when f.oos_flag = true then 1 else 0 end) as ran_out
  from r
  join `shelfwatch-517011.shelfwatch.fact_sku_hourly` f
    on f.store_id = r.store_id and f.sku_id = r.sku_id
   and f.ts >= '2026-11-05 07:00:00' and f.ts < r.next_delivery
  group by 1, 2, 3
)
select risk, count(*) as items, sum(ran_out) as really_ran_out,
       round(100 * sum(ran_out) / count(*), 1) as pct
from actual
group by 1
order by 1;
-- result: high 59 items, 57 really ran out (96.6%). medium 39, 10 ran out (25.6%). ok 256, 15 ran out (5.9%).
--         one morning only; not compared with a simple "stock below x" rule


-- 4. phantom stock blind spot: GGN-01 paneer 200g (planted phantom PH04, 4-5 nov)
select sku_name, on_hand, run_out_ts, risk, reorder_qty
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
where store_id = 'GGN-01' and sku_name = 'Paneer 200g';
-- result: on hand 93, risk medium. but the shelf is empty: the 93 are phantom (misplaced) units.
--         stock risk trusts the system count, so it cannot see this. step 4 (phantom check) catches it


-- 5. a normal day for comparison (17 jun 2026) and the day after diwali (9 nov 2026)
select '2026-06-17' as as_of, risk, count(*) as items, sum(wastage_risk_inr) as wastage_risk_inr
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-06-17 07:00:00')
group by 1, 2
union all
select '2026-11-09', risk, count(*), sum(wastage_risk_inr)
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-09 07:00:00')
group by 1, 2
order by 1, 2;
-- result: 17 jun: high 10, medium 39, ok 302. 9 nov: high 26, medium 2, ok 326.
--         wastage risk is rs 0 on 17 jun and rs 18 on 9 nov: the old planner keeps perishables near 1.3 days
--         of cover, so stock rarely exceeds 48 hours of forecast. real write-offs are small (1-8 units)
--         and come from random slow days that no forecast can see coming


-- 6. estimated loss vs what really happened: demo morning, from 07:00 until each item's next delivery.
--    old formula = (forecast to next delivery - on hand) x price, which ignored orders already on the way.
--    the data has no rush orders, so only the "nobody acts" number can be tested
with r as (
  select * from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00')
),
truth as (
  select r.store_id, r.sku_id, sum(l.lost_units) as true_lost_units
  from r
  join `shelfwatch-517011.shelfwatch_answer_key.answer_key_lost_demand` l
    on l.store_id = r.store_id and l.sku_id = r.sku_id
   and l.ts >= '2026-11-05 07:00:00' and l.ts < r.next_delivery
  group by 1, 2
)
select r.store_id, r.risk, count(*) as items,
  round(sum(greatest(0, r.forecast_to_next_delivery - r.on_hand) * s.unit_price_inr)) as old_formula_inr,
  round(sum(r.lost_units_to_next_delivery * s.unit_price_inr)) as est_loss_inr,
  round(sum(coalesce(t.true_lost_units, 0) * s.unit_price_inr)) as true_loss_inr
from r
left join truth t
  on t.store_id = r.store_id and t.sku_id = r.sku_id
join `shelfwatch-517011.shelfwatch.dim_sku` s
  on s.sku_id = r.sku_id
group by 1, 2
order by 1, 2;
-- result: high-risk items, all stores: new estimate rs 260,394 vs true loss rs 313,642 (83%). the old formula
--         said rs 570,708 (1.8x the truth) because it ignored orders already on the way.
--         by store, new / true: GGN-01 88,400 / 108,500, GGN-02 132,205 / 147,361, GGN-03 39,789 / 57,781.
--         medium and ok items: estimate 0 (on the forecast they last until the delivery), true loss rs 75,278
--         (forecast misses and phantom stock such as paneer); the old formula gave ok items rs 308,962.
--         so the new number is a fair floor: about two-thirds of all true loss (260,394 of 388,920)


-- 7. demo morning: items that run out before tonight's order and can be rushed, and what a rush saves
select r.store_id, r.sku_name, r.supplier_name, r.on_hand, r.run_out_ts, r.rush_arrival, r.next_delivery,
  r.lost_units_to_next_delivery, r.lost_units_before_rush, r.rush_qty,
  round((r.lost_units_to_next_delivery - r.lost_units_before_rush) * s.unit_price_inr) as saved_inr
from `shelfwatch-517011.shelfwatch.fn_stock_risk`('2026-11-05 07:00:00') r
join `shelfwatch-517011.shelfwatch.dim_sku` s
  on s.sku_id = r.sku_id
where r.risk = 'high'
  and r.can_expedite = true
order by r.store_id, saved_inr desc;
-- result: 25 high-risk items can be rushed (fmcg chocolates and gifts, dairy, fruit and veg): GGN-01 9, GGN-02 10,
--         GGN-03 6. rush orders placed at 08:00 would save rs 50,869 of the rs 260,394 at risk (about 20%); the rest
--         is sweets, dry fruits and pooja items, whose supplier cannot rush.
--         biggest: GGN-02 diwali gift hamper rs 11,389; GGN-01 milk chocolate rs 4,350 (110 units lost -> 23 if
--         96 arrive at 16:00). 2 items save nothing (GGN-03 dark chocolate and gift hamper: all their loss comes
--         before 16:00 and an order on the way covers the rest); potato, toned milk, banana and masala chaas save
--         under rs 200 each
