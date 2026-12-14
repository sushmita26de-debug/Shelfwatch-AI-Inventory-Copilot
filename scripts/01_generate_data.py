"""
ShelfWatch - step 1 of the data pipeline: generate the synthetic data.

All data here is synthetic, and the README says so. No public dark-store data exists.

What it builds:
- 3 Gurugram dark stores, about 130 SKUs, hourly, 2025-01-01 to 2026-11-30 (store open 07:00-01:00)
- dimension tables: stores, rider plan, suppliers, SKUs, SKU aliases, calendar
- fact tables: store x hour, store x SKU x hour, PO lines (inbound), write-offs
- ops messages (free text) for the AI parser
- answer key tables (planted truth). Used only for scoring, never shown to the AI.

How it works, in one line:
expected demand per store x SKU x hour -> random demand -> stock simulation
(orders, deliveries, expiry, stockouts) -> what was actually sold.

Run:     python scripts/01_generate_data.py      (about 1-2 minutes)
Output:  one parquet file per table in data/. Load them with scripts/02_load_bigquery.py.
Same SEED -> exactly the same data on every run.
"""

import re
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

# =====================================================================
# 0. settings
# =====================================================================
SEED = 42
rng = np.random.default_rng(SEED)

FIRST_DAY = pd.Timestamp("2025-01-01")
LAST_DAY = pd.Timestamp("2026-11-30")
OPEN_HOURS = list(range(7, 24)) + [0]       # 07:00 ... 23:00, then 00:00 (last hour of the night)
HOURS_PER_DAY = len(OPEN_HOURS)             # 18 open hours per business day
OUT_DIR = Path(__file__).resolve().parents[1] / "data"

UNITS_PER_ORDER = 3.0        # average units in one order
BASE_CONVERSION = 0.22       # normal orders / sessions
ORDERS_PER_RIDER_HOUR = 3    # one rider delivers about 3 orders an hour
GROWTH_PER_YEAR = 0.15       # stores grow 15% a year
K_BINS = 16                  # stock age buckets: 0-14 = days left before expiry, 15 = does not expire
SAFETY_DAYS_PERISHABLE = 0.3 # planner keeps this many extra days of stock (perishables)
SAFETY_DAYS_OTHER = 1.0      # and this many for everything else

# =====================================================================
# 1. stores, suppliers, categories and SKUs
# =====================================================================
# store_id, area, size_factor (hidden: scales demand), rival_store_ids
STORES = [
    ("GGN-01", "Sector 49",   1.00, "RIVAL-A-S49,RIVAL-B-S49"),
    ("GGN-02", "DLF Phase 4", 1.25, "RIVAL-A-DLF4"),
    ("GGN-03", "Sohna Road",  0.80, "RIVAL-B-SOHNA"),
]
STORE_IDS = [s[0] for s in STORES]
STORE_SIZE = np.array([s[2] for s in STORES])
S = len(STORES)

# supplier_id, supplier_name, lead_days, delivery_hour, can_expedite, expedite_lead_time_hours
# Every supplier takes orders until 22:00 and delivers lead_days later at delivery_hour.
SUPPLIERS = [
    ("SUP-DAIRY",   "Dairy distributor",      1,  6, True,  4),
    ("SUP-BAKERY",  "Bakery and eggs",        1,  6, True,  4),
    ("SUP-FNV",     "Fruit and veg mandi",    1,  6, True,  3),
    ("SUP-STAPLES", "Staples wholesaler",     2, 15, False, None),
    ("SUP-FMCG",    "FMCG distributor",       2, 15, True,  8),
    ("SUP-FROZEN",  "Frozen distributor",     1, 15, False, None),
    ("SUP-FESTIVE", "Sweets and festive",     3, 15, False, None),
    ("SUP-BABY",    "Baby care distributor",  2, 15, False, None),
]
SUPPLIER_INFO = {s[0]: s for s in SUPPLIERS}

# category: (supplier_id, cost as share of price, hour profile)
CATEGORIES = {
    "dairy":                     ("SUP-DAIRY",   0.82, "morning"),
    "bread and eggs":            ("SUP-BAKERY",  0.80, "morning"),
    "atta-rice-dal":             ("SUP-STAPLES", 0.85, "morning"),
    "fruits and vegetables":     ("SUP-FNV",     0.70, "morning"),
    "snacks and namkeen":        ("SUP-FMCG",    0.75, "evening"),
    "beverages and water":       ("SUP-FMCG",    0.72, "evening"),
    "ice cream":                 ("SUP-FROZEN",  0.70, "evening"),
    "chocolates and gift packs": ("SUP-FMCG",    0.72, "evening"),
    "sweets and dry fruits":     ("SUP-FESTIVE", 0.75, "evening"),
    "pooja and festive":         ("SUP-FESTIVE", 0.60, "morning"),
    "household cleaning":        ("SUP-FMCG",    0.78, "evening"),
    "personal care":             ("SUP-FMCG",    0.75, "evening"),
    "baby care":                 ("SUP-BABY",    0.85, "evening"),
    "party supplies":            ("SUP-FMCG",    0.65, "evening"),
}
HEAT_CATEGORIES = {"beverages and water", "ice cream"}   # plus ice cubes (sub_category "ice")

# Share of a day's demand in each open hour (order = OPEN_HOURS: 7, 8, ... 23, 0)
HOUR_PROFILE = {
    "morning": [1.3, 1.6, 1.5, 1.2, 1.0, 0.9, 0.8, 0.7, 0.7, 0.8, 1.0, 1.2, 1.3, 1.2, 1.0, 0.7, 0.4, 0.2],
    "evening": [0.4, 0.6, 0.7, 0.8, 0.9, 1.0, 1.0, 0.9, 0.9, 1.0, 1.2, 1.4, 1.6, 1.8, 1.8, 1.5, 1.1, 0.6],
}

# Brands are fictional. base_daily = units a day in a normal store (size 1.0) in early 2025.
# For event-only items, base_daily = units on the festival day itself.
# flags: nonveg | restricted | event:<event_name> | launch:<yyyy-mm-dd>   (separated by ;)
SKUS = [
    # category, sub_category, brand, sku_name, price, pack_value, pack_unit, case_pack, case_unit, shelf_life_days, base_daily, flags
    ("dairy", "milk", "FreshMoo", "Toned Milk 500ml", 29, 500, "ml", 24, "crate", 2, 170, ""),
    ("dairy", "milk", "FreshMoo", "Toned Milk 1L", 56, 1, "l", 12, "crate", 2, 110, ""),
    ("dairy", "milk", "FreshMoo", "Full Cream Milk 500ml", 35, 500, "ml", 24, "crate", 2, 90, ""),
    ("dairy", "milk", "FreshMoo", "Full Cream Milk 1L", 68, 1, "l", 12, "crate", 2, 60, ""),
    ("dairy", "milk", "DoodhGhar", "Double Toned Milk 500ml", 27, 500, "ml", 24, "crate", 2, 40, ""),
    ("dairy", "milk", "DoodhGhar", "Cow Milk 500ml", 32, 500, "ml", 24, "crate", 2, 35, ""),
    ("dairy", "curd", "FreshMoo", "Curd 400g", 45, 400, "g", 20, "crate", 7, 70, ""),
    ("dairy", "curd", "FreshMoo", "Curd 1kg", 95, 1, "kg", 10, "crate", 7, 25, ""),
    ("dairy", "paneer", "FreshMoo", "Paneer 200g", 90, 200, "g", 20, "box", 5, 60, ""),
    ("dairy", "paneer", "FreshMoo", "Paneer 500g", 210, 500, "g", 10, "box", 5, 20, ""),
    ("dairy", "butter", "DoodhGhar", "Salted Butter 100g", 58, 100, "g", 40, "box", 120, 30, ""),
    ("dairy", "ghee", "DoodhGhar", "Cow Ghee 1L", 650, 1, "l", 12, "box", 270, 6, ""),
    ("dairy", "flavoured_milk", "FreshMoo", "Kesar Flavoured Milk 180ml", 30, 180, "ml", 30, "crate", 90, 25, ""),
    ("dairy", "flavoured_milk", "FreshMoo", "Protein Lassi 200ml", 45, 200, "ml", 30, "crate", 30, 15, "launch:2026-04-01"),
    ("dairy", "buttermilk", "FreshMoo", "Masala Chaas 500ml", 30, 500, "ml", 24, "crate", 4, 25, ""),

    ("bread and eggs", "bread", "BakeHouse", "White Bread 400g", 40, 400, "g", 12, "tray", 4, 80, ""),
    ("bread and eggs", "bread", "BakeHouse", "Brown Bread 400g", 50, 400, "g", 12, "tray", 4, 45, ""),
    ("bread and eggs", "bread", "BakeHouse", "Multigrain Bread 400g", 60, 400, "g", 12, "tray", 4, 25, ""),
    ("bread and eggs", "pav_buns", "BakeHouse", "Pav 6pc", 35, 6, "pcs", 12, "tray", 3, 30, ""),
    ("bread and eggs", "pav_buns", "BakeHouse", "Burger Buns 4pc", 40, 4, "pcs", 12, "tray", 3, 12, ""),
    ("bread and eggs", "eggs", "HenHouse", "Eggs 6pc", 48, 6, "pcs", 20, "crate", 14, 60, "nonveg"),
    ("bread and eggs", "eggs", "HenHouse", "Eggs 12pc", 92, 12, "pcs", 10, "crate", 14, 40, "nonveg"),
    ("bread and eggs", "eggs", "HenHouse", "Brown Eggs 6pc", 60, 6, "pcs", 20, "crate", 14, 15, "nonveg"),
    ("bread and eggs", "eggs", "HenHouse", "Eggs 30pc", 210, 30, "pcs", 5, "crate", 14, 10, "nonveg"),

    ("atta-rice-dal", "atta", "GehuGold", "Whole Wheat Atta 5kg", 260, 5, "kg", 4, "bag", 180, 30, ""),
    ("atta-rice-dal", "atta", "GehuGold", "Whole Wheat Atta 10kg", 500, 10, "kg", 2, "bag", 180, 10, ""),
    ("atta-rice-dal", "rice", "KhetBasket", "Basmati Rice 1kg", 140, 1, "kg", 10, "bag", 365, 20, ""),
    ("atta-rice-dal", "rice", "KhetBasket", "Sona Masoori Rice 5kg", 380, 5, "kg", 4, "bag", 365, 8, ""),
    ("atta-rice-dal", "dal", "KhetBasket", "Toor Dal 1kg", 165, 1, "kg", 10, "bag", 270, 18, ""),
    ("atta-rice-dal", "dal", "KhetBasket", "Moong Dal 500g", 85, 500, "g", 20, "bag", 270, 15, ""),
    ("atta-rice-dal", "dal", "KhetBasket", "Chana Dal 1kg", 110, 1, "kg", 10, "bag", 270, 10, ""),
    ("atta-rice-dal", "flour", "GehuGold", "Besan 500g", 60, 500, "g", 20, "bag", 180, 12, ""),
    ("atta-rice-dal", "sugar_salt", "KhetBasket", "Sugar 1kg", 48, 1, "kg", 20, "bag", 365, 30, ""),
    ("atta-rice-dal", "sugar_salt", "KhetBasket", "Iodised Salt 1kg", 28, 1, "kg", 20, "bag", 730, 12, ""),

    ("fruits and vegetables", "onion_potato", "FarmFresh", "Onion 1kg", 45, 1, "kg", 10, "crate", 10, 90, ""),
    ("fruits and vegetables", "onion_potato", "FarmFresh", "Potato 1kg", 35, 1, "kg", 10, "crate", 10, 80, ""),
    ("fruits and vegetables", "vegetables", "FarmFresh", "Tomato 500g", 30, 500, "g", 20, "crate", 4, 70, ""),
    ("fruits and vegetables", "vegetables", "FarmFresh", "Cucumber 500g", 30, 500, "g", 20, "crate", 4, 25, ""),
    ("fruits and vegetables", "leafy", "FarmFresh", "Spinach 250g", 25, 250, "g", 20, "crate", 2, 20, ""),
    ("fruits and vegetables", "herbs", "FarmFresh", "Coriander 100g", 15, 100, "g", 20, "crate", 2, 50, ""),
    ("fruits and vegetables", "herbs", "FarmFresh", "Green Chilli 100g", 12, 100, "g", 20, "crate", 4, 35, ""),
    ("fruits and vegetables", "herbs", "FarmFresh", "Lemon 4pc", 25, 4, "pcs", 20, "crate", 7, 35, ""),
    ("fruits and vegetables", "herbs", "FarmFresh", "Ginger 100g", 20, 100, "g", 20, "crate", 10, 25, ""),
    ("fruits and vegetables", "fruits", "FarmFresh", "Banana 6pc", 40, 6, "pcs", 10, "crate", 4, 45, ""),
    ("fruits and vegetables", "fruits", "FarmFresh", "Shimla Apple 4pc", 120, 4, "pcs", 10, "crate", 10, 25, ""),
    ("fruits and vegetables", "fruits", "FarmFresh", "Pomegranate 2pc", 110, 2, "pcs", 10, "crate", 10, 12, ""),

    ("snacks and namkeen", "chips", "CrunchCo", "Salted Potato Chips 52g", 20, 52, "g", 48, "case", 120, 70, ""),
    ("snacks and namkeen", "chips", "CrunchCo", "Masala Potato Chips 52g", 20, 52, "g", 48, "case", 120, 70, ""),
    ("snacks and namkeen", "chips", "CrunchCo", "Cheese Nachos 150g", 60, 150, "g", 24, "case", 150, 20, ""),
    ("snacks and namkeen", "popcorn", "CrunchCo", "Butter Popcorn 60g", 30, 60, "g", 40, "case", 120, 15, ""),
    ("snacks and namkeen", "namkeen", "DesiCrunch", "Aloo Bhujia 200g", 55, 200, "g", 30, "case", 150, 35, ""),
    ("snacks and namkeen", "namkeen", "DesiCrunch", "Navratan Mixture 400g", 99, 400, "g", 20, "case", 150, 20, ""),
    ("snacks and namkeen", "namkeen", "DesiCrunch", "Masala Peanuts 150g", 40, 150, "g", 30, "case", 150, 15, ""),
    ("snacks and namkeen", "biscuits", "BiscoBite", "Cream Biscuits 120g", 30, 120, "g", 48, "case", 180, 45, ""),
    ("snacks and namkeen", "biscuits", "BiscoBite", "Glucose Biscuits 250g", 30, 250, "g", 48, "case", 180, 40, ""),
    ("snacks and namkeen", "biscuits", "BiscoBite", "Millet Cookies 150g", 55, 150, "g", 24, "case", 180, 12, "launch:2026-06-01"),

    ("beverages and water", "water", "AquaPure", "Mineral Water 1L", 20, 1, "l", 12, "case", 365, 120, ""),
    ("beverages and water", "water", "AquaPure", "Mineral Water 500ml", 10, 500, "ml", 24, "case", 365, 60, ""),
    ("beverages and water", "soft_drinks", "FizzUp", "Cola 750ml", 40, 750, "ml", 24, "case", 180, 55, ""),
    ("beverages and water", "soft_drinks", "FizzUp", "Cola 2.25L", 95, 2.25, "l", 9, "case", 180, 25, ""),
    ("beverages and water", "soft_drinks", "FizzUp", "Lemon Soda 750ml", 40, 750, "ml", 24, "case", 180, 30, ""),
    ("beverages and water", "juice", "FruitJoy", "Mango Drink 600ml", 35, 600, "ml", 24, "case", 180, 35, ""),
    ("beverages and water", "juice", "FruitJoy", "Orange Juice 1L", 110, 1, "l", 12, "case", 120, 15, ""),
    ("beverages and water", "energy", "VoltX", "Energy Drink 250ml", 110, 250, "ml", 24, "case", 270, 15, ""),
    ("beverages and water", "cold_coffee", "BrewChill", "Cold Coffee 200ml", 50, 200, "ml", 24, "case", 120, 18, ""),

    ("ice cream", "tubs", "ChillScoop", "Vanilla Ice Cream Tub 700ml", 180, 700, "ml", 6, "box", 180, 12, ""),
    ("ice cream", "tubs", "ChillScoop", "Chocolate Ice Cream Tub 700ml", 200, 700, "ml", 6, "box", 180, 10, ""),
    ("ice cream", "tubs", "ChillScoop", "Kesar Pista Family Pack 1L", 260, 1, "l", 4, "box", 180, 6, ""),
    ("ice cream", "sticks", "ChillScoop", "Kulfi Stick 60ml", 30, 60, "ml", 24, "box", 180, 20, ""),
    ("ice cream", "sticks", "ChillScoop", "Mango Bar 50ml", 25, 50, "ml", 24, "box", 180, 15, ""),
    ("ice cream", "cones", "ChillScoop", "Butterscotch Cone 110ml", 50, 110, "ml", 24, "box", 180, 18, ""),

    ("chocolates and gift packs", "bars", "CocoaJoy", "Milk Chocolate 50g", 50, 50, "g", 48, "box", 270, 35, ""),
    ("chocolates and gift packs", "bars", "CocoaJoy", "Dark Chocolate 100g", 120, 100, "g", 24, "box", 270, 10, ""),
    ("chocolates and gift packs", "bars", "CocoaJoy", "Chocolate Wafer 40g", 30, 40, "g", 48, "box", 270, 25, ""),
    ("chocolates and gift packs", "gift_packs", "CocoaJoy", "Assorted Chocolate Pack 200g", 199, 200, "g", 12, "box", 270, 6, ""),
    ("chocolates and gift packs", "gift_packs", "CocoaJoy", "Chocolate Gift Box 250g", 349, 250, "g", 12, "box", 270, 3, ""),
    ("chocolates and gift packs", "gift_packs", "CocoaJoy", "Premium Chocolate Gift Box 500g", 699, 500, "g", 6, "box", 270, 2, ""),
    ("chocolates and gift packs", "gift_packs", "CocoaJoy", "Diwali Gift Hamper Deluxe", 999, 1, "pcs", 4, "box", 180, 1.5, "launch:2026-09-15"),
    ("chocolates and gift packs", "gift_packs", "CocoaJoy", "Rakhi Chocolate Combo", 299, 1, "pcs", 12, "box", 180, 25, "event:raksha_bandhan"),

    ("sweets and dry fruits", "sweets", "MithaiMahal", "Kaju Katli 250g", 320, 250, "g", 12, "box", 15, 8, ""),
    ("sweets and dry fruits", "sweets", "MithaiMahal", "Soan Papdi 500g", 150, 500, "g", 20, "box", 120, 8, ""),
    ("sweets and dry fruits", "sweets", "MithaiMahal", "Gulab Jamun Tin 1kg", 220, 1, "kg", 12, "case", 270, 5, ""),
    ("sweets and dry fruits", "sweets", "MithaiMahal", "Rasgulla Tin 1kg", 210, 1, "kg", 12, "case", 270, 4, ""),
    ("sweets and dry fruits", "sweets", "MithaiMahal", "Besan Laddoo 400g", 220, 400, "g", 12, "box", 10, 5, ""),
    ("sweets and dry fruits", "sweets", "MithaiMahal", "Gujiya 250g", 180, 250, "g", 12, "box", 10, 25, "event:holi"),
    ("sweets and dry fruits", "dry_fruits", "NutriNuts", "Almonds 250g", 280, 250, "g", 20, "box", 270, 10, ""),
    ("sweets and dry fruits", "dry_fruits", "NutriNuts", "Cashews 250g", 320, 250, "g", 20, "box", 270, 8, ""),
    ("sweets and dry fruits", "dry_fruits", "NutriNuts", "Raisins 200g", 110, 200, "g", 20, "box", 270, 6, ""),
    ("sweets and dry fruits", "dry_fruits", "NutriNuts", "Dry Fruit Gift Box 500g", 799, 500, "g", 10, "box", 180, 1, ""),

    ("pooja and festive", "diyas", "DeepKala", "Clay Diyas 12pc", 99, 12, "pcs", 20, "box", 730, 60, "event:diwali"),
    ("pooja and festive", "diyas", "DeepKala", "Designer Diya Set 4pc", 299, 4, "pcs", 10, "box", 730, 20, "event:diwali"),
    ("pooja and festive", "diyas", "DeepKala", "Eco Clay Diya Set 6pc", 199, 6, "pcs", 10, "box", 730, 12, "event:diwali;launch:2026-09-01"),
    ("pooja and festive", "decor", "DeepKala", "Rangoli Colours 5 Pack", 149, 5, "pcs", 20, "box", 365, 25, "event:diwali"),
    ("pooja and festive", "decor", "DeepKala", "Decorative Candles 10pc", 120, 10, "pcs", 20, "box", 730, 30, "event:diwali"),
    ("pooja and festive", "rakhi", "RakhiRang", "Rakhi Set 2pc", 149, 2, "pcs", 24, "box", 365, 60, "event:raksha_bandhan"),
    ("pooja and festive", "rakhi", "RakhiRang", "Premium Rakhi with Roli Chawal", 299, 1, "pcs", 24, "box", 365, 25, "event:raksha_bandhan"),
    ("pooja and festive", "holi_colours", "RangUtsav", "Gulal 5 Colours 500g", 199, 500, "g", 20, "box", 365, 60, "event:holi"),
    ("pooja and festive", "holi_colours", "RangUtsav", "Herbal Gulal 250g", 149, 250, "g", 20, "box", 365, 35, "event:holi"),
    ("pooja and festive", "holi_colours", "RangUtsav", "Pichkari Water Gun", 249, 1, "pcs", 12, "box", 730, 20, "event:holi"),
    ("pooja and festive", "pooja_daily", "DeepKala", "Agarbatti 100 sticks", 60, 100, "pcs", 40, "box", 730, 12, ""),
    ("pooja and festive", "pooja_daily", "DeepKala", "Camphor Tablets 50g", 70, 50, "g", 40, "box", 730, 8, ""),

    ("household cleaning", "floor_surface", "SafaiPro", "Floor Cleaner 1L", 199, 1, "l", 12, "case", 730, 10, ""),
    ("household cleaning", "floor_surface", "SafaiPro", "Toilet Cleaner 500ml", 99, 500, "ml", 24, "case", 730, 10, ""),
    ("household cleaning", "floor_surface", "SafaiPro", "Glass Cleaner 500ml", 110, 500, "ml", 24, "case", 730, 6, ""),
    ("household cleaning", "dishwash", "SafaiPro", "Dishwash Liquid 500ml", 110, 500, "ml", 24, "case", 730, 14, ""),
    ("household cleaning", "dishwash", "SafaiPro", "Dishwash Bar 300g", 40, 300, "g", 48, "case", 730, 15, ""),
    ("household cleaning", "dishwash", "SafaiPro", "Scrub Pads 3pc", 50, 3, "pcs", 48, "case", 730, 8, ""),
    ("household cleaning", "laundry", "WashWell", "Detergent Powder 1kg", 120, 1, "kg", 20, "case", 730, 12, ""),
    ("household cleaning", "laundry", "WashWell", "Detergent Liquid 1L", 230, 1, "l", 12, "case", 730, 8, ""),
    ("household cleaning", "bags", "SafaiPro", "Garbage Bags 30pc", 99, 30, "pcs", 40, "case", 730, 10, ""),

    ("personal care", "soap", "GlowCare", "Bath Soap 4x100g", 160, 400, "g", 24, "case", 730, 15, ""),
    ("personal care", "hair", "GlowCare", "Shampoo 180ml", 180, 180, "ml", 24, "case", 730, 8, ""),
    ("personal care", "oral", "SmileOn", "Toothpaste 150g", 100, 150, "g", 36, "case", 730, 15, ""),
    ("personal care", "oral", "SmileOn", "Toothbrush 2pc", 80, 2, "pcs", 48, "case", 730, 8, ""),
    ("personal care", "hand_face", "GlowCare", "Hand Wash 200ml", 99, 200, "ml", 24, "case", 730, 8, ""),
    ("personal care", "hand_face", "GlowCare", "Face Wash 100ml", 150, 100, "ml", 24, "case", 730, 6, ""),
    ("personal care", "feminine", "GlowCare", "Sanitary Pads 8pc", 99, 8, "pcs", 36, "case", 730, 10, ""),

    ("baby care", "diapers", "LittleNest", "Baby Diapers M 20pc", 399, 20, "pcs", 8, "case", 730, 6, "restricted"),
    ("baby care", "diapers", "LittleNest", "Baby Diapers L 20pc", 449, 20, "pcs", 8, "case", 730, 5, "restricted"),
    ("baby care", "wipes", "LittleNest", "Baby Wipes 72pc", 149, 72, "pcs", 24, "case", 730, 8, "restricted"),
    ("baby care", "infant_food", "LittleNest", "Infant Formula Stage 1 400g", 450, 400, "g", 12, "case", 365, 3, "restricted"),
    ("baby care", "infant_food", "LittleNest", "Baby Rice Cereal 300g", 250, 300, "g", 12, "case", 365, 3, "restricted"),
    ("baby care", "baby_skin", "LittleNest", "Baby Lotion 200ml", 220, 200, "ml", 24, "case", 730, 3, "restricted"),

    ("party supplies", "ice", "ChillScoop", "Ice Cubes 1kg", 40, 1, "kg", 10, "bag", 180, 15, ""),
    ("party supplies", "disposables", "PartyPal", "Paper Cups 50pc", 60, 50, "pcs", 40, "case", 730, 8, ""),
    ("party supplies", "disposables", "PartyPal", "Paper Plates 25pc", 70, 25, "pcs", 40, "case", 730, 7, ""),
    ("party supplies", "decor", "PartyPal", "Balloons 25pc", 99, 25, "pcs", 40, "case", 730, 5, ""),
    ("party supplies", "decor", "PartyPal", "Birthday Candles 10pc", 40, 10, "pcs", 40, "case", 730, 4, ""),
    ("party supplies", "decor", "PartyPal", "Party Poppers 2pc", 120, 2, "pcs", 24, "case", 730, 8, "event:new_year_eve"),
    ("party supplies", "cakes", "BakeHouse", "Plum Cake 300g", 250, 300, "g", 12, "box", 60, 3, "nonveg"),
    ("party supplies", "cakes", "BakeHouse", "Eggless Fruit Cake 300g", 240, 300, "g", 12, "box", 60, 3, ""),
]

# Short names people use in messages. The first one of each list is also seeded into sku_alias.
CUSTOM_ALIASES = {
    "Toned Milk 500ml": ["tm 500", "toned milk half litre", "toned 500", "milk 500"],
    "Toned Milk 1L": ["tm 1l", "toned milk 1 litre", "toned 1 ltr"],
    "Full Cream Milk 500ml": ["fcm 500", "full cream half litre"],
    "Full Cream Milk 1L": ["fcm 1l", "full cream 1 ltr"],
    "Curd 400g": ["dahi 400", "curd small"],
    "Paneer 200g": ["paneer 200", "paneer small"],
    "Paneer 500g": ["paneer 500", "paneer big"],
    "White Bread 400g": ["white bread", "bread white"],
    "Brown Bread 400g": ["brown bread small", "brown bread"],
    "Eggs 6pc": ["eggs 6", "6 egg pack"],
    "Eggs 30pc": ["egg tray", "30 eggs"],
    "Onion 1kg": ["pyaz 1kg", "onion"],
    "Coriander 100g": ["dhaniya", "coriander"],
    "Mineral Water 1L": ["water 1l", "water bottle 1 ltr"],
    "Cold Coffee 200ml": ["cold coffee", "cold coffee 200"],
    "Clay Diyas 12pc": ["diya 12", "diyas"],
    "Kaju Katli 250g": ["kaju katli", "katli 250"],
    "Ice Cubes 1kg": ["ice packet", "ice"],
}

# ---- build dim_sku ----
sku = pd.DataFrame(SKUS, columns=[
    "category", "sub_category", "brand", "sku_name", "unit_price_inr", "pack_size_value", "pack_size_unit",
    "case_pack", "pack_unit", "shelf_life_days", "base_daily_units", "flags"])
sku.insert(0, "sku_id", [f"SKU{i:03d}" for i in range(1, len(sku) + 1)])
sku["supplier_id"] = sku["category"].map(lambda c: CATEGORIES[c][0])
sku["unit_cost_inr"] = (sku["unit_price_inr"] * sku["category"].map(lambda c: CATEGORIES[c][1])).round(2)
sku["hour_profile"] = sku["category"].map(lambda c: CATEGORIES[c][2])
sku["is_perishable"] = sku["shelf_life_days"] <= 15
sku["is_veg"] = ~sku["flags"].str.contains("nonveg")
sku["is_restricted"] = sku["flags"].str.contains("restricted")
sku["event_name"] = sku["flags"].str.extract(r"event:(\w+)")[0]
sku["is_event_only"] = sku["event_name"].notna()
sku["launch_date"] = pd.to_datetime(sku["flags"].str.extract(r"launch:([\d-]+)")[0].fillna("2024-06-01"))
sku["substitute_group"] = sku["sub_category"]
sku["heat_sensitive"] = sku["category"].isin(HEAT_CATEGORIES) | (sku["sub_category"] == "ice")

# ABC class by yearly revenue: A = top 70% of revenue, B = next 20%, C = the rest
yearly_units = np.where(sku["is_event_only"], sku["base_daily_units"] * 8, sku["base_daily_units"] * 365)
revenue = yearly_units * sku["unit_price_inr"].to_numpy()
rank = np.argsort(-revenue)
cum_share = np.cumsum(revenue[rank]) / revenue.sum()
abc = np.empty(len(sku), dtype=object)
abc[rank] = np.where(cum_share <= 0.70, "A", np.where(cum_share <= 0.90, "B", "C"))
sku["abc_class"] = abc

N = len(sku)
SKU_IDS = sku["sku_id"].tolist()
SKU_NAMES = sku["sku_name"].tolist()
SKU_POS = {name: i for i, name in enumerate(SKU_NAMES)}   # sku_name -> position 0..N-1

# per-SKU arrays used by the simulation
base = sku["base_daily_units"].to_numpy(dtype=float)
price = sku["unit_price_inr"].to_numpy(dtype=float)
case_pack = sku["case_pack"].to_numpy()
shelf_life = sku["shelf_life_days"].to_numpy()
perish = sku["is_perishable"].to_numpy()
event_only = sku["is_event_only"].to_numpy()
sku_supplier = sku["supplier_id"].tolist()
lead_days = np.array([SUPPLIER_INFO[s][2] for s in sku_supplier])
delivery_hour = np.array([SUPPLIER_INFO[s][3] for s in sku_supplier])

# =====================================================================
# 2. calendar: dates, weather, festivals, match nights
# =====================================================================
dates = pd.date_range(FIRST_DAY, LAST_DAY, freq="D")
n_days = len(dates)
DAY_INDEX = {d: i for i, d in enumerate(dates)}

# Festival dates checked on 2026-12-07 against the gazetted holiday lists. Diwali = Lakshmi Puja day.
MATCH_NIGHTS = ["2025-03-23", "2025-04-06", "2025-05-18", "2025-06-03", "2025-09-14", "2025-11-16",
                "2026-02-15", "2026-03-29", "2026-04-19", "2026-05-31", "2026-10-04"]
EVENT_DATES = [
    # event_name, event_type, date, window from (days before), window to (days after)
    ("holi", "festival", "2025-03-14", -5, 1),
    ("holi", "festival", "2026-03-04", -5, 1),
    ("raksha_bandhan", "festival", "2025-08-09", -7, 0),
    ("raksha_bandhan", "festival", "2026-08-28", -7, 0),
    ("diwali", "festival", "2025-10-20", -10, 2),     # Dhanteras = day -2
    ("diwali", "festival", "2026-11-08", -10, 2),
    ("christmas", "festival", "2025-12-25", -2, 0),
    ("new_year_eve", "festival", "2025-12-31", -2, 0),
] + [("big_match", "sports", d, 0, 0) for d in MATCH_NIGHTS]

# How each event changes demand. target = category or sub_category ("*" = every regular item).
# Event-only items (diyas, rakhis, gulal) follow their own curve instead (section 4).
EVENT_RULES = [
    # event, target, from day, to day, multiplier, hours (None = whole day)
    ("holi", "sweets and dry fruits", -2, 0, 1.7, None),
    ("holi", "beverages and water", -2, 0, 1.4, None),
    ("holi", "snacks and namkeen", -2, 0, 1.4, None),
    ("holi", "*", 0, 0, 0.6, [12, 13, 14, 15, 16]),          # afternoon lull on Holi day
    ("raksha_bandhan", "chocolates and gift packs", -7, -3, 1.4, None),
    ("raksha_bandhan", "chocolates and gift packs", -2, 0, 2.2, None),
    ("raksha_bandhan", "sweets and dry fruits", -2, 0, 1.8, None),
    ("diwali", "household cleaning", -10, -5, 1.9, None),    # Diwali cleaning
    ("diwali", "sweets and dry fruits", -6, -3, 1.6, None),
    ("diwali", "sweets and dry fruits", -2, 0, 3.0, None),
    ("diwali", "chocolates and gift packs", -6, -3, 1.6, None),
    ("diwali", "chocolates and gift packs", -2, 0, 2.8, None),
    ("diwali", "pooja and festive", -4, 0, 2.0, None),
    ("diwali", "dairy", -3, 0, 1.3, None),
    ("diwali", "paneer", -3, 0, 1.5, None),                  # on top of the dairy lift
    ("diwali", "*", 1, 1, 0.7, None),                        # quiet day after Diwali
    ("christmas", "cakes", -2, 0, 3.0, None),
    ("christmas", "party supplies", -2, 0, 1.8, None),
    ("christmas", "beverages and water", -1, 0, 1.3, None),
    ("new_year_eve", "party supplies", -1, 0, 2.5, None),
    ("new_year_eve", "beverages and water", -1, 0, 1.6, None),
    ("new_year_eve", "snacks and namkeen", -1, 0, 1.5, None),
    ("new_year_eve", "ice", 0, 0, 2.0, None),
    ("big_match", "snacks and namkeen", 0, 0, 1.8, [19, 20, 21, 22, 23]),
    ("big_match", "beverages and water", 0, 0, 1.6, [19, 20, 21, 22, 23]),
    ("big_match", "ice cream", 0, 0, 1.3, [19, 20, 21, 22, 23]),
]

cal = pd.DataFrame({"date": dates})
cal["dow"] = dates.day_name().str[:3]
cal["is_weekend"] = dates.day_of_week >= 5
cal["is_salary_window"] = dates.day <= 5

# weather: average daily max temperature by month + noise; rain mostly in Jul-Sep
MONTH_MAX_TEMP = {1: 20, 2: 24, 3: 30, 4: 36, 5: 41, 6: 40, 7: 35, 8: 34, 9: 34, 10: 32, 11: 27, 12: 22}
cal["max_temp_c"] = (dates.month.map(MONTH_MAX_TEMP).to_numpy() + rng.normal(0, 2.2, n_days)).round(1)
is_monsoon = dates.month.isin([7, 8, 9])
rain_day = rng.random(n_days) < np.where(is_monsoon, 0.45, 0.04)
cal["rain_mm"] = np.where(rain_day, np.minimum(rng.gamma(1.3, 6.0, n_days), 18), 0).round(1)  # heavy rain is planted below

# event columns: name, type and day offset (-2 = two days before the event day)
cal["event_name"] = None
cal["event_type"] = None
cal["event_day_offset"] = pd.array([pd.NA] * n_days, dtype="Int64")
for name, etype, edate, wfrom, wto in EVENT_DATES:
    d0 = DAY_INDEX[pd.Timestamp(edate)]
    for off in range(wfrom, wto + 1):
        if 0 <= d0 + off < n_days:
            cal.loc[d0 + off, ["event_name", "event_type", "event_day_offset"]] = [name, etype, off]

# =====================================================================
# 3. planted shocks, phantom stock, recall, supplier shortfall (the answer key)
# =====================================================================
# start / end = first and last affected hour. store_id "ALL" = every store.
# demand = multiplier on item demand; sessions / riders / delivery = extra multipliers.
SHOCKS = [
    dict(shock_id="SH01", store_id="GGN-01", start="2025-05-10 14:00", end="2025-05-10 21:00", direction="surge",
         cause="external_rival_outage", demand=1.55, new_share=0.25, notes="Rival A Sector 49 store down"),
    dict(shock_id="SH02", store_id="GGN-01", start="2025-09-20 12:00", end="2025-09-20 19:00", direction="surge",
         cause="external_rival_outage", demand=1.50, new_share=0.25, notes="Rival A Sector 49 store down"),
    dict(shock_id="SH03", store_id="GGN-01", start="2026-10-17 15:00", end="2026-10-17 22:00", direction="surge",
         cause="external_rival_outage", demand=1.60, new_share=0.25, notes="Rival A Sector 49 store down (held out for testing)"),
    dict(shock_id="SH04", store_id="ALL", start="2026-02-11 19:00", end="2026-02-11 20:00", direction="drop",
         cause="conversion_payment", checkout_fail=45, notes="Our payment gateway failing"),
    dict(shock_id="SH05", store_id="GGN-02", start="2025-11-25 07:00", end="2025-11-26 00:00", direction="drop",
         cause="supply_capacity", riders=0.4, delivery=2.0, notes="Rider strike day"),
    dict(shock_id="SH06", store_id="GGN-03", start="2026-05-27 15:00", end="2026-05-27 16:00", direction="drop",
         cause="supply_store_closed", closed=True, sessions=0.3, notes="Power cut, store offline"),
    dict(shock_id="SH07", store_id="GGN-02", start="2026-09-09 10:00", end="2026-09-09 12:00", direction="drop",
         cause="data_issue", notes="Data feed gap: rows missing, real sales happened"),
    dict(shock_id="SH08", store_id="ALL", start="2026-04-24 07:00", end="2026-04-26 00:00", direction="drop",
         cause="external_rival_sale", demand=0.80, notes="Rival B 2-day sale"),
    dict(shock_id="SH09", store_id="GGN-03", start="2026-08-01 07:00", end="2026-12-01 00:00", direction="drop",
         cause="external_rival_opening", demand=0.85, structural=True, notes="Rival B opens near Sohna Road"),
    dict(shock_id="SH10", store_id="GGN-02", start="2026-06-20 12:00", end="2026-06-22 11:00", direction="surge",
         cause="demand_viral_item", sku="Cold Coffee 200ml", demand=4.0, notes="Viral social media reel"),
]

# Heavy rain evenings: 8 days a year in Jul-Sep, away from festivals and other shocks
busy_days = set()
for name, etype, edate, wfrom, wto in EVENT_DATES:
    busy_days.update(pd.date_range(pd.Timestamp(edate) + pd.Timedelta(days=wfrom - 1),
                                   pd.Timestamp(edate) + pd.Timedelta(days=wto + 1)))
for sh in SHOCKS:
    if not sh.get("structural"):
        busy_days.update(pd.date_range(pd.Timestamp(sh["start"]).normalize(), pd.Timestamp(sh["end"]).normalize()))
rain_days = []
for year in (2025, 2026):
    candidates = [d for d in dates if d.year == year and d.month in (7, 8, 9) and d not in busy_days]
    rain_days += sorted(rng.choice(candidates, size=8, replace=False))
for i, day in enumerate(rain_days):
    day = pd.Timestamp(day)
    SHOCKS.append(dict(shock_id=f"SH{11 + i:02d}", store_id="ALL", start=f"{day:%Y-%m-%d} 17:00",
                       end=f"{day:%Y-%m-%d} 22:00", direction="surge", cause="weather", demand=1.35,
                       riders=0.65, delivery=1.6, new_share=0.08, notes="Heavy rain evening"))
    cal.loc[DAY_INDEX[day], "rain_mm"] = round(rng.uniform(25, 70), 1)

# Phantom stock: the system shows stock, but the shelf is empty (lost or misplaced). No sales.
PHANTOMS = [
    ("PH01", "GGN-02", "Brown Bread 400g", "2025-06-10 08:00", "2025-06-12 20:00"),
    ("PH02", "GGN-02", "Toned Milk 1L", "2025-12-02 08:00", "2025-12-03 19:00"),
    ("PH03", "GGN-03", "Curd 400g", "2026-03-15 09:00", "2026-03-17 18:00"),
    ("PH04", "GGN-01", "Paneer 200g", "2026-11-04 09:00", "2026-11-05 21:00"),   # live on the demo date
]
# Product recall: stock written off at every store, item blocked from sale for a week
RECALL = dict(key_id="RC01", sku="Mango Drink 600ml", start="2026-07-14 11:00", end="2026-07-21 07:00",
              batch="MD-2611")
# Dairy supplier delivers only 55% of every dairy PO line due on the morning before Diwali 2026
PLANTED_SHORTFALL = dict(key_id="SF01", supplier_id="SUP-DAIRY", eta_date=pd.Timestamp("2026-11-07"), fill_rate=0.55)

# =====================================================================
# 4. expected demand (lambda) per day x hour x store x SKU
# =====================================================================
HOUR_OFFSETS = np.array(list(range(7, 24)) + [24])   # hours after midnight; 24 = 00:00 next day
ts_grid = dates.to_numpy()[:, None] + pd.to_timedelta(HOUR_OFFSETS, unit="h").to_numpy()[None, :]   # (days, 18)

# 4.1 day-level multipliers (days x SKUs)
dow_mult = np.array([0.95, 0.93, 0.95, 0.97, 1.03, 1.12, 1.10])[dates.day_of_week.to_numpy()]   # Mon..Sun
salary_mult = np.where(dates.day.to_numpy() <= 5, 1.06, 1.0)
growth = 1 + GROWTH_PER_YEAR * np.arange(n_days) / 365
hot_degrees = np.clip(cal["max_temp_c"].to_numpy() - 42, 0, None)
heat_mult = 1 + 0.10 * hot_degrees[:, None] * sku["heat_sensitive"].to_numpy()[None, :]
launch_mask = dates.to_numpy()[:, None] >= sku["launch_date"].to_numpy()[None, :]

# 4.2 festival and match effects. Each year's effect varies a little (+/-15%) so backtests are not perfect.
event_mult = np.ones((n_days, N))
hour_rules = []   # effects that apply only in some hours: (day, hours, sku mask, multiplier)
regular = ~event_only
for name, etype, edate, wfrom, wto in EVENT_DATES:
    d0 = DAY_INDEX[pd.Timestamp(edate)]
    for ev, target, off_from, off_to, mult, hours in EVENT_RULES:
        if ev != name:
            continue
        hit = regular & ((sku["category"] == target) | (sku["sub_category"] == target) | (target == "*")).to_numpy()
        m = 1 + (mult - 1) * rng.uniform(0.85, 1.15)
        for off in range(off_from, off_to + 1):
            d = d0 + off
            if not 0 <= d < n_days:
                continue
            if hours is None:
                event_mult[d, hit] *= m
            else:
                hour_rules.append((d, hours, hit, m))

# 4.3 event-only items: tiny trickle all year, small pre-season sales, then a ramp up to the event day
for n in np.nonzero(event_only)[0]:
    curve = np.full(n_days, 0.004)
    for name, etype, edate, wfrom, wto in EVENT_DATES:
        if name != sku.loc[n, "event_name"]:
            continue
        d0 = DAY_INDEX[pd.Timestamp(edate)]
        for off in range(wfrom - 14, 2):
            d = d0 + off
            if not 0 <= d < n_days:
                continue
            if off < wfrom:
                curve[d] = 0.03                                            # two weeks before the window
            elif off <= 0:
                curve[d] = 0.15 + 0.85 * ((off - wfrom) / -wfrom) ** 2     # ramp up to 1.0 on the day
            else:
                curve[d] = 0.10                                            # the day after
    event_mult[:, n] = curve

day_level = base[None, :] * dow_mult[:, None] * salary_mult[:, None] * growth[:, None] * heat_mult * event_mult * launch_mask

# 4.4 spread each day over its 18 open hours, then scale by store size -> lam (days, 18, stores, SKUs)
profiles = {k: np.array(v) / np.sum(v) for k, v in HOUR_PROFILE.items()}
hour_share = np.stack([profiles[p] for p in sku["hour_profile"]], axis=1)      # (18, SKUs)
lam = day_level[:, None, None, :] * hour_share[None, :, None, :] * STORE_SIZE[None, None, :, None]
for d, hours, hit, m in hour_rules:
    for h in hours:
        j = OPEN_HOURS.index(h)
        lam[d, j][:, hit] *= m

# 4.5 store-hour conditions, changed by the planted shocks
shape = (n_days, HOURS_PER_DAY, S)
demand_mult = np.ones(shape)
sessions_mult = np.ones(shape)
rider_mult = np.ones(shape)
delivery_mult = np.ones(shape)
open_flag = np.ones(shape, dtype=int)
new_share = np.full(shape, 0.06)                  # normal share of first-time customers
fail_pct = rng.uniform(0.8, 2.5, shape)           # normal checkout failure %
data_gap = np.zeros(shape, dtype=bool)

for sh in SHOCKS:
    window = (ts_grid >= pd.Timestamp(sh["start"]).to_datetime64()) & (ts_grid <= pd.Timestamp(sh["end"]).to_datetime64())
    stores = range(S) if sh["store_id"] == "ALL" else [STORE_IDS.index(sh["store_id"])]
    for s in stores:
        if "sku" in sh:                                   # item-level shock (viral item)
            lam[:, :, s, SKU_POS[sh["sku"]]][window] *= sh["demand"]
            continue
        demand_mult[:, :, s][window] *= sh.get("demand", 1.0)
        sessions_mult[:, :, s][window] *= sh.get("sessions", 1.0)
        rider_mult[:, :, s][window] *= sh.get("riders", 1.0)
        delivery_mult[:, :, s][window] *= sh.get("delivery", 1.0)
        if "checkout_fail" in sh:
            fail_pct[:, :, s][window] = sh["checkout_fail"] + rng.normal(0, 3, window.sum())
        if sh.get("closed"):
            open_flag[:, :, s][window] = 0
        if "new_share" in sh:
            new_share[:, :, s][window] = sh["new_share"]
        if sh["cause"] == "data_issue":
            data_gap[:, :, s][window] = True

lam *= demand_mult[..., None]

# recalled item: nothing sells while it is blocked
recall_window = (ts_grid >= pd.Timestamp(RECALL["start"]).to_datetime64()) & (ts_grid <= pd.Timestamp(RECALL["end"]).to_datetime64())
lam[:, :, :, SKU_POS[RECALL["sku"]]][recall_window] = 0

# 4.6 rider plan and store capacity
# planned riders per hour = expected orders (at the mid-2026 level) x 1.25 / orders per rider
exp_units_slot = (hour_share * (base * regular)[None, :]).sum(axis=1)                       # (18,)
exp_orders = STORE_SIZE[:, None] * exp_units_slot[None, :] * 1.25 * 1.03 / UNITS_PER_ORDER  # (stores, 18)
planned_riders = np.ceil(exp_orders * 1.25 / ORDERS_PER_RIDER_HOUR).astype(int)
max_orders = (np.round(exp_orders.max(axis=1) * 1.4 / 10) * 10).astype(int)                # picker limit
riders = np.round(planned_riders.T[None, :, :] * rng.uniform(0.9, 1.05, shape) * rider_mult).astype(int)
capacity = np.minimum(max_orders[None, None, :], riders * ORDERS_PER_RIDER_HOUR)

# =====================================================================
# 5. stock simulation, hour by hour
# =====================================================================
# The "old way" planner: orders every night at 22:00 up to a target of normal demand x cover days.
# It knows store growth but NOT festivals, shocks or the new rival. That is why festival
# stockouts and post-festival wastage show up: the problem ShelfWatch is built to fix.
H = n_days * HOURS_PER_DAY
lam_flat = lam.reshape(H, S, N)
cap_flat = capacity.reshape(H, S)
fail_flat = fail_pct.reshape(H, S)
open_flat = open_flag.reshape(H, S)
ts_flat = pd.DatetimeIndex(ts_grid.reshape(-1))
TS_INDEX = {t: h for h, t in enumerate(ts_flat)}
DATA_END = ts_flat[-1]

arrival_bin = np.where(perish, np.clip(shelf_life - 1, 0, K_BINS - 2), K_BINS - 1)
cover_days = np.where(perish, lead_days + SAFETY_DAYS_PERISHABLE, lead_days + SAFETY_DAYS_OTHER)
plan_base = base * regular                                                     # event-only items get event buys instead
plan_mask = (dates + pd.Timedelta(days=4)).to_numpy()[:, None] >= sku["launch_date"].to_numpy()[None, :]
blocked = np.zeros((n_days, N), dtype=bool)                                    # no orders while recalled
blocked[recall_window.any(axis=1), SKU_POS[RECALL["sku"]]] = True

# event buys for event-only items: one PO per store, placed before the window opens.
# Quantity = expected window demand x a random 0.7-1.5 (so some festivals sell out, some leave dead stock)
lam_day = lam.sum(axis=1)                                                      # (days, stores, SKUs)
event_buys = defaultdict(list)
for n in np.nonzero(event_only)[0]:
    for name, etype, edate, wfrom, wto in EVENT_DATES:
        if name != sku.loc[n, "event_name"]:
            continue
        d0 = DAY_INDEX[pd.Timestamp(edate)]
        d_from, d_to = max(d0 + wfrom, 0), min(d0 + 1, n_days - 1)
        if dates[d_from] < sku.loc[n, "launch_date"]:
            continue
        order_day = d_from - lead_days[n] - 2
        if order_day < 0:
            continue
        for s in range(S):
            expected = lam_day[d_from:d_to + 1, s, n].sum()
            qty = int(np.ceil(expected * rng.uniform(0.7, 1.5) / case_pack[n]) * case_pack[n])
            event_buys[order_day].append((s, n, qty))

phantom_actions = defaultdict(list)
for key_id, store_id, sku_name, start, end in PHANTOMS:
    s, n = STORE_IDS.index(store_id), SKU_POS[sku_name]
    phantom_actions[TS_INDEX[pd.Timestamp(start)]].append(("start", s, n))
    phantom_actions[TS_INDEX[pd.Timestamp(end)]].append(("end", s, n))
recall_hour = TS_INDEX[pd.Timestamp(RECALL["start"])]

# simulation state
bins = np.zeros((S, N, K_BINS), dtype=np.int64)   # physical stock by days left before expiry
phantom = np.zeros((S, N), dtype=np.int64)        # units the system shows but the shelf does not have
in_phantom = set()                                # (store, sku) pairs with phantom stock right now
on_order = np.zeros((S, N), dtype=np.int64)       # ordered, not yet arrived
arrivals = defaultdict(list)                      # hour index -> [(store, sku, received, ordered)]
po_rows, writeoff_rows, phantom_counted = [], [], {}

# outputs
sold_arr = np.zeros((H, S, N), dtype=np.int32)
demand_arr = np.zeros((H, S, N), dtype=np.int32)
avail_arr = np.zeros((H, S, N), dtype=np.int32)
exp48_arr = np.zeros((H, S, N), dtype=np.int32)
views_arr = np.zeros((H, S, N), dtype=np.int32)


def arrival_slot(t):
    """First open hour in which goods that arrive at time t can be sold."""
    t = t.ceil("h")
    if 1 <= t.hour <= 6:                         # store closed 01:00-07:00
        t = t.normalize() + pd.Timedelta(hours=7)
    return TS_INDEX.get(t)


def create_po(d, s, n, qty):
    """Write one PO line ordered at 22:00 on day d and schedule its arrival."""
    supplier = sku_supplier[n]
    eta = dates[d] + pd.Timedelta(days=int(lead_days[n]), hours=int(delivery_hour[n]))
    received, status = qty, "received"
    received_ts = eta + pd.Timedelta(minutes=int(rng.integers(0, 45)))
    r = rng.random()
    if supplier == PLANTED_SHORTFALL["supplier_id"] and eta.normalize() == PLANTED_SHORTFALL["eta_date"]:
        received, status = int(qty * PLANTED_SHORTFALL["fill_rate"]), "short"
    elif r < 0.005:
        received, status, received_ts = 0, "cancelled", pd.NaT
    elif r < 0.075:
        received, status = int(qty * rng.uniform(0.5, 0.9)), "short"
    elif r < 0.135:
        received_ts += pd.Timedelta(hours=int(rng.integers(3, 11)))
        status = "late"
    arrive_ts = eta if status == "cancelled" else received_ts
    if arrive_ts > DATA_END:                     # still on its way when the data ends
        status, received, received_ts = "open", None, pd.NaT
    else:
        slot = arrival_slot(arrive_ts)
        if slot is not None:
            arrivals[slot].append((s, n, received, qty))
    on_order[s, n] += qty
    po_rows.append(dict(po_id=f"PO-{STORE_IDS[s]}-{supplier}-{dates[d]:%Y%m%d}", store_id=STORE_IDS[s],
                        sku_id=SKU_IDS[n], supplier_id=supplier, ordered_ts=dates[d] + pd.Timedelta(hours=22),
                        qty_ordered=int(qty), qty_received=received, eta_ts=eta, received_ts=received_ts,
                        status=status))


# opening stock on day 1: the planner's target
start_target = np.ceil(plan_base[None, :] * STORE_SIZE[:, None] * plan_mask[0][None, :] * cover_days[None, :])
bins[:, np.arange(N), arrival_bin] = start_target.astype(np.int64)

print("Simulating stock hour by hour ...")
for d in range(n_days):
    # 5.1 every morning: perishables age by one day; anything at 0 days left is thrown away
    if d > 0:
        expired = np.where(perish[None, :], bins[:, :, 0], 0)
        for s, n in zip(*np.nonzero(expired)):
            writeoff_rows.append((STORE_IDS[s], SKU_IDS[n], dates[d] + pd.Timedelta(hours=7), int(expired[s, n]), "expired"))
        bins[:, perish, :-1] = bins[:, perish, 1:]
        bins[:, perish, -1] = 0

    for j in range(HOURS_PER_DAY):
        h = d * HOURS_PER_DAY + j

        # 5.2 deliveries that arrived since the last hour
        # (during phantom stock, new deliveries also go missing: put away in the wrong place)
        for s, n, received, ordered in arrivals.pop(h, []):
            if (s, n) in in_phantom:
                phantom[s, n] += received
            else:
                bins[s, n, arrival_bin[n]] += received
            on_order[s, n] -= ordered

        # 5.3 planted phantom stock and recall
        for action, s, n in phantom_actions.get(h, []):
            if action == "start":                 # shelf stock goes missing, the system still counts it
                phantom[s, n] = bins[s, n].sum()
                bins[s, n] = 0
                in_phantom.add((s, n))
            else:                                 # a count finds it: the system is corrected
                phantom_counted[(s, n)] = int(phantom[s, n])
                writeoff_rows.append((STORE_IDS[s], SKU_IDS[n], ts_flat[h], int(phantom[s, n]), "count_adjustment"))
                phantom[s, n] = 0
                in_phantom.discard((s, n))
        if h == recall_hour:
            n = SKU_POS[RECALL["sku"]]
            for s in range(S):
                writeoff_rows.append((STORE_IDS[s], SKU_IDS[n], ts_flat[h], int(bins[s, n].sum()), "recall"))
                bins[s, n] = 0

        # 5.4 demand -> what the store could serve (riders, payment, open) -> what was on the shelf
        lam_h = lam_flat[h]
        demand = rng.poisson(lam_h)
        wanted_orders = demand.sum(axis=1) / UNITS_PER_ORDER
        serve_share = np.minimum(1.0, cap_flat[h] / np.maximum(wanted_orders, 1e-9))
        serve_share = serve_share * (1 - fail_flat[h] / 100) * open_flat[h]
        served = rng.binomial(demand, serve_share[:, None])
        sold = np.minimum(served, bins.sum(axis=2))

        # 5.5 take sold units from the oldest stock first
        left = sold.copy()
        for b in range(K_BINS):
            take = np.minimum(bins[:, :, b], left)
            bins[:, :, b] -= take
            left -= take
            if not left.any():
                break

        # 5.6 record the hour
        system_stock = bins.sum(axis=2) + phantom
        sold_arr[h] = sold
        demand_arr[h] = demand
        avail_arr[h] = system_stock
        exp48_arr[h] = bins[:, :, 0] + bins[:, :, 1]
        views_arr[h] = rng.poisson(lam_h * 1.3) * (system_stock == 0) * open_flat[h][:, None]

        # 5.7 at 22:00 the planner orders up to target (rounded up to full cases)
        if OPEN_HOURS[j] == 22:
            target = plan_base[None, :] * STORE_SIZE[:, None] * growth[d] * plan_mask[d][None, :] * cover_days[None, :]
            gap = target - system_stock - on_order
            qty = np.where(gap > 0, np.ceil(gap / case_pack[None, :]) * case_pack[None, :], 0).astype(int)
            qty[:, blocked[d]] = 0
            for s, n in zip(*np.nonzero(qty)):
                create_po(d, s, n, int(qty[s, n]))
            for s, n, q in event_buys.get(d, []):
                create_po(d, s, n, q)

# =====================================================================
# 6. build the tables
# =====================================================================
print("Building tables ...")

# 6.1 dimension tables
dim_store = pd.DataFrame({
    "store_id": STORE_IDS,
    "area": [s[1] for s in STORES],
    "city": "Gurugram",
    "open_hour": 7,
    "close_hour": 1,
    "max_orders_per_hour": max_orders,
    "rival_store_ids": [s[3] for s in STORES],
})
dim_rider_plan = pd.DataFrame([(STORE_IDS[s], OPEN_HOURS[j], int(planned_riders[s, j]))
                               for s in range(S) for j in range(HOURS_PER_DAY)],
                              columns=["store_id", "hour", "planned_riders"])
dim_supplier = pd.DataFrame([dict(
    supplier_id=sid, supplier_name=name, lead_time_hours=ld * 24 + dh - 22, order_cutoff="22:00",
    delivery_slots=f"{dh:02d}:00", can_expedite=exp, expedite_lead_time_hours=exp_h)
    for sid, name, ld, dh, exp, exp_h in SUPPLIERS])
dim_supplier["expedite_lead_time_hours"] = dim_supplier["expedite_lead_time_hours"].astype("Int64")
dim_sku = sku[["sku_id", "sku_name", "brand", "category", "sub_category", "unit_price_inr", "unit_cost_inr",
               "pack_size_value", "pack_size_unit", "case_pack", "pack_unit", "shelf_life_days", "is_perishable",
               "is_veg", "abc_class", "is_event_only", "event_name", "is_restricted", "substitute_group",
               "supplier_id", "launch_date"]].copy()
dim_sku["pack_size_value"] = dim_sku["pack_size_value"].astype(float)
dim_sku["unit_price_inr"] = dim_sku["unit_price_inr"].astype(float)

alias_rows = []
for n, name in enumerate(SKU_NAMES):
    aliases = {name.lower(), f"{sku.loc[n, 'brand']} {name}".lower()}
    if name in CUSTOM_ALIASES:
        aliases.add(CUSTOM_ALIASES[name][0])
    for a in sorted(aliases):
        alias_rows.append((a, SKU_IDS[n], "seed", pd.Timestamp("2025-01-01")))
sku_alias = pd.DataFrame(alias_rows, columns=["alias_text", "sku_id", "added_by", "added_ts"])

dim_calendar = cal.copy()

# 6.2 fact_sku_hourly: store x SKU x hour. No rows before a SKU's launch or in the data gap.
keep = (np.broadcast_to(launch_mask[:, None, None, :], (n_days, HOURS_PER_DAY, S, N))
        & ~np.broadcast_to(data_gap[:, :, :, None], (n_days, HOURS_PER_DAY, S, N))).reshape(-1)
store_codes = np.tile(np.repeat(np.arange(S), N), H)
sku_codes = np.tile(np.arange(N), H * S)
avail_flat = avail_arr.reshape(-1)
fact_sku_hourly = pd.DataFrame({
    "store_id": pd.Categorical.from_codes(store_codes[keep], STORE_IDS),
    "sku_id": pd.Categorical.from_codes(sku_codes[keep], SKU_IDS),
    "ts": np.repeat(ts_flat.to_numpy(), S * N)[keep],
    "units_sold": sold_arr.reshape(-1)[keep],
    "available_end": avail_flat[keep],
    "expiring_48h": exp48_arr.reshape(-1)[keep],
    "oos_flag": (avail_flat == 0)[keep],
    "oos_views": views_arr.reshape(-1)[keep],
})

# 6.3 fact_store_hourly: store x hour
sess_flat = sessions_mult.reshape(H, S)
demand_units = demand_arr.sum(axis=2)
sold_units = sold_arr.sum(axis=2)
sessions = rng.poisson(demand_units / UNITS_PER_ORDER / BASE_CONVERSION * sess_flat)
orders = np.minimum(rng.poisson(sold_units / UNITS_PER_ORDER), cap_flat)
gmv = (sold_arr * price[None, None, :]).sum(axis=2).round(0)
new_customers = rng.binomial(orders, new_share.reshape(H, S))
util = orders / np.maximum(cap_flat, 1)
avg_delivery = (11 + 25 * np.clip(util - 0.7, 0, None)) * delivery_mult.reshape(H, S) + rng.normal(0, 0.8, (H, S))
avg_delivery = np.where(open_flat == 1, avg_delivery.round(1), np.nan)
feed_delay_min = rng.integers(3, 13, (H, S))
feed_loaded = ts_flat.to_numpy()[:, None] + pd.to_timedelta(60 + feed_delay_min.reshape(-1), unit="min").to_numpy().reshape(H, S)
gap_flat = data_gap.reshape(H, S)
# the two hours after the feed gap at GGN-02 were loaded late (stale feed)
late_load = (ts_flat >= pd.Timestamp("2026-09-09 13:00")) & (ts_flat <= pd.Timestamp("2026-09-09 14:00"))
feed_loaded[late_load, STORE_IDS.index("GGN-02")] = np.datetime64("2026-09-09T16:40")

fact_store_hourly = pd.DataFrame({
    "store_id": np.tile(STORE_IDS, H),
    "ts": np.repeat(ts_flat.to_numpy(), S),
    "store_open_flag": open_flat.reshape(-1).astype(bool),
    "sessions": sessions.reshape(-1),
    "orders": orders.reshape(-1),
    "gmv_inr": gmv.reshape(-1),
    "new_customers": new_customers.reshape(-1),
    "riders_on_shift": riders.reshape(H, S).reshape(-1),
    "avg_delivery_min": avg_delivery.reshape(-1),
    "checkout_fail_pct": fail_flat.reshape(-1).round(1),
    "feed_loaded_ts": feed_loaded.reshape(-1),
})
fact_store_hourly = fact_store_hourly[~gap_flat.reshape(-1)].reset_index(drop=True)

# 6.4 inbound PO lines and write-offs
fact_inbound = pd.DataFrame(po_rows)
fact_inbound["qty_received"] = fact_inbound["qty_received"].astype("Int64")
fact_writeoff = pd.DataFrame(writeoff_rows, columns=["store_id", "sku_id", "ts", "units", "reason"])
fact_writeoff = fact_writeoff[fact_writeoff["units"] > 0].reset_index(drop=True)

# =====================================================================
# 7. ops messages (free text) and their true labels
# =====================================================================
print("Writing ops messages ...")
STORE_WORDS = {
    "GGN-01": ["sec 49", "Sector 49", "GGN-01", "S49 store"],
    "GGN-02": ["DLF Ph 4", "DLF Phase 4", "GGN-02", "DLF4"],
    "GGN-03": ["Sohna Rd", "Sohna Road", "GGN-03"],
}
PLACES = ["Golf Course Ext Rd", "Rajiv Chowk", "Hero Honda Chowk", "Sohna Rd flyover", "IFFCO Chowk"]
SUPPLIER_SHORT = [
    "{item} short {qty} for {store} today",
    "{store} - {item} will come {qty} short, balance in next trip",
    "sorry sir {item} short {qty} in {store} supply today",
    "Short: {item} x {qty} ({store})",
]
STORE_SHORT = [
    "{item} short {qty} in today's delivery",
    "received {item} {qty} less than PO",
    "{item} came short by {qty}, pls check with vendor",
    "today {item} short {qty}",
]
DELAY = [
    "{item} delivery for {store} delayed, coming {eta}",
    "{store}: {item} truck running late, will reach {eta}",
    "vehicle stuck near {place}, {item} for {store} {eta}",
]
NOISE = [
    "Good morning team", "ok noted", "Thanks", "will check and revert", "Cold room temperature fine today",
    "Pls update Sunday roster", "Pest control on Saturday 8am", "Staff meeting at 4pm",
    "Who has the key for the back store?", "CCTV camera 3 not working", "New picker joined today",
    "Reminder: food safety audit next week", "AC in packing area fixed", "Printer out of labels, raised request",
    "empty milk crates returned to vendor", "paneer quality looks fine today, no complaints",
    "bread rack shifted near billing counter",
]

msgs, labels = [], []


def label(event_type, **fields):
    """One true label row for a message (a message can carry more than one event)."""
    row = dict(event_type=event_type, store_id=None, sku_id=None, qty=None, unit=None, qty_units=None,
               eta_ts=None, eta_window=None, linked_key_id=None, po_id=None, notes=None)
    row.update(fields)
    return row


def add_message(ts, store_id, role, text, events, duplicate_of=None):
    tmp_id = len(msgs)
    msgs.append(dict(tmp_id=tmp_id, received_ts=pd.Timestamp(ts).floor("min"), store_id=store_id,
                     sender_role=role, raw_text=text))
    for ev in events:
        labels.append(dict(tmp_id=tmp_id, duplicate_of_tmp=duplicate_of, **ev))
    return tmp_id


def short_name(name):
    return re.sub(r"\s+\d.*$", "", name)   # "Toned Milk 500ml" -> "Toned Milk"


def item_text(n):
    name = SKU_NAMES[n]
    return str(rng.choice([name.lower(), short_name(name).lower()] + CUSTOM_ALIASES.get(name, [])))


def store_text(store_id):
    return str(rng.choice(STORE_WORDS[store_id]))


def plural(word, count):
    if count == 1:
        return word
    return word + "es" if word.endswith("x") else word + "s"


def qty_text(units, n):
    """Say a quantity the way people do: in cases/crates/boxes or in units. Returns text, qty, unit, qty_units."""
    cp, cu = int(case_pack[n]), str(sku.loc[n, "pack_unit"])
    if units >= cp and rng.random() < 0.5:
        cases = max(1, round(units / cp))
        return f"{cases} {plural(cu, cases)}", cases, cu, cases * cp
    text = str(rng.choice([f"{units}", f"{units} pcs", f"{units} pkts"]))
    return text, units, "units", units


def eta_phrase(t):
    """Exact time half the time, otherwise a vague window. Returns text, eta_ts, eta_window."""
    if rng.random() < 0.5:
        t30 = t.round("30min")
        if rng.random() < 0.5:
            return f"by {t30:%H:%M}", t30, None
        return "by " + t30.strftime("%I:%M%p").lstrip("0").lower().replace(":00", ""), t30, None
    hr = t.hour
    if 12 <= hr < 16:
        return "after lunch", None, "13:00-16:00"
    if 16 <= hr < 20:
        return "by evening", None, "16:00-20:00"
    if hr >= 20 or hr <= 2:
        return "tonight", None, "20:00-23:59"
    return "later this morning", None, "09:00-12:00"


minutes = lambda a, b: pd.Timedelta(minutes=int(rng.integers(a, b)))

# 7.1 supplier shortfalls (a sample of short PO lines), some reported twice
short_lines = fact_inbound[(fact_inbound["status"] == "short")
                           & (fact_inbound["eta_ts"].dt.normalize() != PLANTED_SHORTFALL["eta_date"])]
for row in short_lines[rng.random(len(short_lines)) < 0.025].itertuples():
    n = SKU_IDS.index(row.sku_id)
    text_qty, q, unit, q_units = qty_text(int(row.qty_ordered - row.qty_received), n)
    ev = label("supplier_shortfall", store_id=row.store_id, sku_id=row.sku_id, qty=q, unit=unit,
               qty_units=q_units, po_id=row.po_id)
    supplier_first = rng.random() < 0.6
    if supplier_first:
        ts = row.received_ts - minutes(30, 150)
        text = str(rng.choice(SUPPLIER_SHORT)).format(item=item_text(n), qty=text_qty, store=store_text(row.store_id))
        first = add_message(ts, row.store_id, "supplier", text, [ev])
    else:
        ts = row.received_ts + minutes(20, 120)
        text = str(rng.choice(STORE_SHORT)).format(item=item_text(n), qty=text_qty)
        first = add_message(ts, row.store_id, "store manager", text, [ev])
    if rng.random() < 0.15:   # the other side reports the same shortfall later (duplicate)
        text_qty2, *_ = qty_text(int(row.qty_ordered - row.qty_received), n)
        if supplier_first:
            text2 = str(rng.choice(STORE_SHORT)).format(item=item_text(n), qty=text_qty2)
            add_message(ts + minutes(60, 240), row.store_id, "store manager", text2, [ev], duplicate_of=first)
        else:
            text2 = str(rng.choice(SUPPLIER_SHORT)).format(item=item_text(n), qty=text_qty2, store=store_text(row.store_id))
            add_message(ts + minutes(30, 180), row.store_id, "supplier", text2, [ev], duplicate_of=first)

# 7.2 late deliveries
late_lines = fact_inbound[fact_inbound["status"] == "late"]
for row in late_lines[rng.random(len(late_lines)) < 0.02].itertuples():
    n = SKU_IDS.index(row.sku_id)
    eta_text, eta_ts, eta_window = eta_phrase(row.received_ts)
    text = str(rng.choice(DELAY)).format(item=item_text(n), store=store_text(row.store_id), eta=eta_text,
                                         place=rng.choice(PLACES))
    ev = label("delivery_delay", store_id=row.store_id, sku_id=row.sku_id, eta_ts=eta_ts, eta_window=eta_window,
               po_id=row.po_id)
    add_message(row.eta_ts - minutes(15, 90), row.store_id, str(rng.choice(["supplier", "rider lead"])), text, [ev])

# 7.3 two events in one message: a shortfall and a delay at the same store on the same day
shorts_by_day = {(r.store_id, r.eta_ts.normalize()): r for r in short_lines.itertuples()}
combo_count = 0
for row in late_lines.sample(frac=1, random_state=SEED).itertuples():
    other = shorts_by_day.get((row.store_id, row.eta_ts.normalize()))
    if other is None or other.sku_id == row.sku_id:
        continue
    n1, n2 = SKU_IDS.index(other.sku_id), SKU_IDS.index(row.sku_id)
    text_qty, q, unit, q_units = qty_text(int(other.qty_ordered - other.qty_received), n1)
    eta_text, eta_ts, eta_window = eta_phrase(row.received_ts)
    text = f"{item_text(n1)} short {text_qty}, {item_text(n2)} delayed {eta_text}"
    add_message(row.eta_ts - minutes(10, 60), row.store_id, "store manager", text, [
        label("supplier_shortfall", store_id=row.store_id, sku_id=other.sku_id, qty=q, unit=unit,
              qty_units=q_units, po_id=other.po_id),
        label("delivery_delay", store_id=row.store_id, sku_id=row.sku_id, eta_ts=eta_ts, eta_window=eta_window,
              po_id=row.po_id)])
    combo_count += 1
    if combo_count == 12:
        break

# 7.4 messages about the planted events
for sid, when in [("SH01", "2025-05-10 14:35"), ("SH02", "2025-09-20 12:50"), ("SH03", "2026-10-17 15:40")]:
    text = str(rng.choice(["Rival A sec 49 store shut since {h}, customers asking us",
                           "Rival A app showing unavailable in Sector 49 area since {h}",
                           "heard Rival A sec 49 dark store is down from {h}"])).format(
        h=pd.Timestamp(when).floor("h").strftime("%I%p").lstrip("0").lower())
    add_message(when, "GGN-01", "store manager", text, [label("rival_outage", store_id="GGN-01", linked_key_id=sid)])
add_message("2026-02-11 19:20", None, "city ops", "Customers saying UPI payment failing at checkout, pls check urgently",
            [label("payment_issue", store_id="ALL", linked_key_id="SH04")])
add_message("2025-11-25 07:40", "GGN-02", "rider lead", "Riders protesting payout change, only 40% logged in at DLF Ph 4",
            [label("rider_shortage", store_id="GGN-02", linked_key_id="SH05")])
add_message("2026-05-27 15:20", "GGN-03", "store manager", "Power cut at Sohna Rd store since 3pm, inverter not working, store offline",
            [label("store_closure", store_id="GGN-03", linked_key_id="SH06")])
add_message("2026-04-24 09:05", None, "city ops", "Rival B running flat 30% off on everything till Saturday",
            [label("rival_sale", store_id="ALL", linked_key_id="SH08")])
add_message("2026-08-01 11:10", "GGN-03", "store manager", "Rival B opened a new dark store 1 km from Sohna Road, launch offers running",
            [label("rival_opening", store_id="GGN-03", linked_key_id="SH09")])
add_message("2026-06-20 15:05", "GGN-02", "store manager", "cold coffee 200 selling crazy since noon, some insta reel going around",
            [label("demand_spike", store_id="GGN-02", sku_id=SKU_IDS[SKU_POS["Cold Coffee 200ml"]], linked_key_id="SH10")])
for sh in [x for x in SHOCKS if x["cause"] == "weather"][::2]:   # every second heavy-rain evening gets a message
    add_message(pd.Timestamp(sh["start"]) + minutes(20, 50), None, "city ops",
                f"Heavy rain, waterlogging near {rng.choice(PLACES)}, riders moving slow",
                [label("weather", store_id="ALL", linked_key_id=sh["shock_id"])])
add_message("2026-07-14 10:50", None, "city ops",
            f"URGENT recall: FruitJoy Mango Drink 600ml batch {RECALL['batch']} - remove from shelves at all stores now",
            [label("recall", store_id="ALL", sku_id=SKU_IDS[SKU_POS[RECALL["sku"]]], linked_key_id=RECALL["key_id"])])
for key_id, store_id, sku_name, start, end in PHANTOMS[:3]:   # the live one (PH04) has no message yet
    s, n = STORE_IDS.index(store_id), SKU_POS[sku_name]
    add_message(end, store_id, "store manager",
                f"{item_text(n)} showing {phantom_counted[(s, n)]} in system but shelf is empty, did a count",
                [label("stock_mismatch", store_id=store_id, sku_id=SKU_IDS[n], qty=phantom_counted[(s, n)],
                       unit="units", qty_units=phantom_counted[(s, n)], linked_key_id=key_id)])
# planted dairy shortfall before Diwali 2026: one supplier broadcast, then a store manager repeats part of it
first = add_message("2026-11-06 20:30", None, "supplier",
                    "Plant breakdown at our end - tomorrow morning milk, curd and paneer will be around 45% short for all 3 stores",
                    [label("supplier_shortfall", store_id="ALL", linked_key_id="SF01", notes="dairy: milk, curd, paneer")])
tm = fact_inbound[(fact_inbound["store_id"] == "GGN-01") & (fact_inbound["sku_id"] == SKU_IDS[SKU_POS["Toned Milk 500ml"]])
                  & (fact_inbound["eta_ts"].dt.normalize() == PLANTED_SHORTFALL["eta_date"])]
if len(tm):
    tm_short = int(tm["qty_ordered"].iloc[0] - tm["qty_received"].iloc[0])
    cases = max(1, round(tm_short / 24))
    add_message("2026-11-07 07:40", "GGN-01", "store manager", f"toned milk 500 short {cases} crates today",
                [label("supplier_shortfall", store_id="GGN-01", sku_id=SKU_IDS[SKU_POS["Toned Milk 500ml"]], qty=cases,
                       unit="crate", qty_units=cases * 24, linked_key_id="SF01", po_id=tm["po_id"].iloc[0])],
                duplicate_of=first)
add_message("2026-11-06 16:10", "GGN-01", "store manager", "Big Diwali mela in Sector 49 society park tonight, expect crowd",
            [label("local_event", store_id="GGN-01", notes="no planted demand effect")])

# 7.5 noise: chat that carries no event
for _ in range(120):
    d = int(rng.integers(0, n_days))
    ts = dates[d] + pd.Timedelta(hours=int(rng.integers(8, 22)), minutes=int(rng.integers(0, 60)))
    store_id = str(rng.choice(STORE_IDS))
    add_message(ts, store_id, str(rng.choice(["store manager", "city ops", "rider lead"])), str(rng.choice(NOISE)),
                [label("none", store_id=store_id)])

# 7.6 number the messages in time order
ops_messages = pd.DataFrame(msgs).sort_values(["received_ts", "tmp_id"]).reset_index(drop=True)
ops_messages["msg_id"] = [f"M{i:05d}" for i in range(1, len(ops_messages) + 1)]
tmp_to_msg = dict(zip(ops_messages["tmp_id"], ops_messages["msg_id"]))
answer_key_messages = pd.DataFrame(labels)
answer_key_messages.insert(0, "msg_id", answer_key_messages["tmp_id"].map(tmp_to_msg))
answer_key_messages["duplicate_of_msg_id"] = answer_key_messages["duplicate_of_tmp"].map(tmp_to_msg)
answer_key_messages = answer_key_messages.drop(columns=["tmp_id", "duplicate_of_tmp"]).sort_values("msg_id").reset_index(drop=True)
for col in ["qty", "qty_units"]:
    answer_key_messages[col] = pd.array(answer_key_messages[col].tolist(), dtype="Int64")
answer_key_messages["eta_ts"] = pd.to_datetime(answer_key_messages["eta_ts"])
ops_messages = ops_messages[["msg_id", "received_ts", "store_id", "sender_role", "raw_text"]]

# =====================================================================
# 8. answer key (planted truth, for scoring only)
# =====================================================================
key_rows = []
for sh in SHOCKS:
    key_rows.append(dict(key_id=sh["shock_id"], key_type="shock", store_id=sh["store_id"],
                         sku_id=SKU_IDS[SKU_POS[sh["sku"]]] if "sku" in sh else None,
                         start_ts=pd.Timestamp(sh["start"]), end_ts=pd.Timestamp(sh["end"]),
                         direction=sh["direction"], cause=sh["cause"], scope="sku" if "sku" in sh else "store",
                         factor=sh.get("demand"), is_structural=sh.get("structural", False), notes=sh["notes"]))
for key_id, store_id, sku_name, start, end in PHANTOMS:
    key_rows.append(dict(key_id=key_id, key_type="phantom_stock", store_id=store_id, sku_id=SKU_IDS[SKU_POS[sku_name]],
                         start_ts=pd.Timestamp(start), end_ts=pd.Timestamp(end), scope="sku",
                         notes="system shows stock, shelf empty"))
key_rows.append(dict(key_id=RECALL["key_id"], key_type="recall", store_id="ALL", sku_id=SKU_IDS[SKU_POS[RECALL["sku"]]],
                     start_ts=pd.Timestamp(RECALL["start"]), end_ts=pd.Timestamp(RECALL["end"]), scope="sku",
                     notes=f"batch {RECALL['batch']}; stock written off, item blocked"))
key_rows.append(dict(key_id=PLANTED_SHORTFALL["key_id"], key_type="supplier_shortfall", store_id="ALL",
                     start_ts=PLANTED_SHORTFALL["eta_date"] + pd.Timedelta(hours=6),
                     end_ts=PLANTED_SHORTFALL["eta_date"] + pd.Timedelta(hours=6), scope="category",
                     factor=PLANTED_SHORTFALL["fill_rate"], notes="all SUP-DAIRY lines delivered at 55%"))
for i, row in enumerate(sku[sku["launch_date"] > FIRST_DAY].itertuples(), start=1):
    key_rows.append(dict(key_id=f"NS{i:02d}", key_type="new_sku", store_id="ALL", sku_id=row.sku_id,
                         start_ts=row.launch_date, scope="sku", notes="launched in 2026, no festival history"))
for i, (name, etype, edate, wfrom, wto) in enumerate(EVENT_DATES, start=1):
    key_rows.append(dict(key_id=f"EV{i:02d}", key_type="calendar_event", store_id="ALL",
                         start_ts=pd.Timestamp(edate) + pd.Timedelta(days=wfrom),
                         end_ts=pd.Timestamp(edate) + pd.Timedelta(days=wto), scope="store",
                         notes=f"{name} ({etype}), event day {edate}"))
answer_key = pd.DataFrame(key_rows)
answer_key["is_structural"] = answer_key["is_structural"].fillna(False).astype(bool)

# true demand where some of it was lost (stockout, capacity, payment or closed store)
lost = (demand_arr - sold_arr).reshape(-1)
idx = np.nonzero(lost > 0)[0]
answer_key_lost_demand = pd.DataFrame({
    "store_id": pd.Categorical.from_codes(store_codes[idx], STORE_IDS),
    "sku_id": pd.Categorical.from_codes(sku_codes[idx], SKU_IDS),
    "ts": np.repeat(ts_flat.to_numpy(), S * N)[idx],
    "true_demand": demand_arr.reshape(-1)[idx],
    "units_sold": sold_arr.reshape(-1)[idx],
    "lost_units": lost[idx],
})

# =====================================================================
# 9. save and print a summary
# =====================================================================
OUT_DIR.mkdir(exist_ok=True)
tables = {
    "dim_store": dim_store, "dim_rider_plan": dim_rider_plan, "dim_supplier": dim_supplier, "dim_sku": dim_sku,
    "sku_alias": sku_alias, "dim_calendar": dim_calendar, "fact_store_hourly": fact_store_hourly,
    "fact_sku_hourly": fact_sku_hourly, "fact_inbound": fact_inbound, "fact_writeoff": fact_writeoff,
    "ops_messages": ops_messages, "answer_key": answer_key, "answer_key_messages": answer_key_messages,
    "answer_key_lost_demand": answer_key_lost_demand,
}
print("\nSaved to", OUT_DIR)
for name, df in tables.items():
    df.to_parquet(OUT_DIR / f"{name}.parquet", index=False)
    print(f"  {name:<24} {len(df):>10,} rows")

print("\nQuick checks")
fsh = fact_store_hourly.assign(year=fact_store_hourly["ts"].dt.year)
print("  avg orders per day by store and year:")
print((fsh.groupby(["store_id", "year"])["orders"].sum() / fsh.groupby(["store_id", "year"])["ts"].nunique() * 18).round(0).to_string())
regular_ids = set(sku.loc[regular, "sku_id"])
reg = fact_sku_hourly[fact_sku_hourly["sku_id"].isin(regular_ids)]
print(f"  out-of-stock share of open hours (regular items): {reg['oos_flag'].mean():.1%}")
print(f"  units lost to stockouts and capacity: {answer_key_lost_demand['lost_units'].sum():,} "
      f"of {int(demand_arr.sum()):,} demanded")
print("  PO line status:", fact_inbound["status"].value_counts().to_dict())
print("  write-offs by reason (units):", fact_writeoff.groupby("reason")["units"].sum().to_dict())
print("  messages by event type:", answer_key_messages["event_type"].value_counts().to_dict())
print("  phantom SKUs ABC class:", {p[2]: sku.loc[SKU_POS[p[2]], "abc_class"] for p in PHANTOMS})
print("  ABC counts:", sku["abc_class"].value_counts().to_dict(), "| SKUs:", N)
