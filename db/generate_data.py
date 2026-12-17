"""Create the NovaMart schema in YugabyteDB and load deterministic synthetic data.

Usage:  .venv/bin/python db/generate_data.py [--scale 1.0]

Volumes at scale 1.0 (approx): 8k customers, 600 products, 80k orders,
200k order lines, 90k payments, 86k inventory snapshot rows, 20k reviews,
10k support tickets, 4k fx rates.
"""
from __future__ import annotations

import argparse
import math
import os
import random
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

START = date(2025, 1, 1)
END = date(2026, 12, 15)
DAYS = (END - START).days + 1

REGIONS = [  # id, name, country, territory, currency
    (1, "US East", "US", "NA", "USD"),
    (2, "US West", "US", "NA", "USD"),
    (3, "Canada", "CA", "NA", "CAD"),
    (4, "United Kingdom", "GB", "EMEA", "GBP"),
    (5, "Germany", "DE", "EMEA", "EUR"),
    (6, "France", "FR", "EMEA", "EUR"),
    (7, "Japan", "JP", "APAC", "JPY"),
    (8, "Australia", "AU", "APAC", "AUD"),
    (9, "India", "IN", "APAC", "INR"),
    (10, "Singapore", "SG", "APAC", "SGD"),
]
REGION_WEIGHTS = [22, 18, 7, 10, 9, 6, 9, 6, 8, 5]
FX_BASE = {"USD": 1.0, "CAD": 0.73, "GBP": 1.27, "EUR": 1.09, "JPY": 0.0067,
           "AUD": 0.66, "INR": 0.012, "SGD": 0.74}

CHANNELS = [(1, "WEB", "Website"), (2, "APP", "Mobile app"),
            (3, "STORE", "Retail store POS"), (4, "MKTPL", "Third-party marketplace")]

CATEGORY_TREE = {
    "Electronics": ["Laptops", "Phones", "Audio", "Wearables", "Accessories"],
    "Home & Kitchen": ["Cookware", "Small Appliances", "Furniture", "Decor"],
    "Apparel": ["Men", "Women", "Kids", "Footwear"],
    "Sports & Outdoors": ["Fitness", "Camping", "Cycling"],
    "Beauty": ["Skincare", "Haircare", "Fragrance"],
}
PRICE_BANDS = {"Laptops": (600, 2400), "Phones": (300, 1300), "Audio": (30, 450),
               "Wearables": (80, 600), "Accessories": (8, 90), "Cookware": (20, 300),
               "Small Appliances": (40, 500), "Furniture": (120, 1500), "Decor": (10, 150),
               "Men": (15, 180), "Women": (15, 220), "Kids": (8, 80), "Footwear": (40, 250),
               "Fitness": (15, 900), "Camping": (20, 600), "Cycling": (30, 2500),
               "Skincare": (8, 120), "Haircare": (6, 80), "Fragrance": (25, 180)}
ADJ = ["Pro", "Ultra", "Lite", "Classic", "Eco", "Max", "Mini", "Prime", "Air", "Flex", "Nova", "Zen"]
FIRST = ["Ava", "Liam", "Mia", "Noah", "Zoe", "Ethan", "Aria", "Lucas", "Isla", "Mateo", "Yuki",
         "Hiro", "Priya", "Arjun", "Chloe", "Oliver", "Emma", "Leon", "Sofia", "Ravi", "Mei", "Jack"]
LAST = ["Smith", "Garcia", "Chen", "Kumar", "Tanaka", "Muller", "Martin", "Brown", "Singh", "Lee",
        "Wilson", "Dubois", "Sato", "Patel", "Nguyen", "Taylor", "Schmidt", "Rossi", "Kim", "Lopez"]
CARRIERS = ["UPS", "FEDEX", "DHL", "USPS", "ROYALMAIL", "YAMATO", "AUSPOST"]


def dt_between(rng: random.Random, d0: date, d1: date) -> datetime:
    span = max((d1 - d0).days, 0)
    d = d0 + timedelta(days=rng.randint(0, span))
    return datetime(d.year, d.month, d.day, rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))


def seasonal_day(rng: random.Random) -> date:
    """Pick an order date with growth over time and a Nov/Dec holiday bump."""
    while True:
        d = START + timedelta(days=rng.randrange(DAYS))
        w = 0.7 + 0.6 * ((d - START).days / DAYS)          # business growth
        if d.month == 11 and d.day >= 20 or d.month == 12:
            w *= 1.8                                         # holiday season
        if d.weekday() >= 5:
            w *= 1.15
        if rng.random() < w / 2.6:
            return d


def build(scale: float, seed: int = 42):
    rng = random.Random(seed)
    data: dict[str, list[tuple]] = {}

    data["ref_region"] = [(r[0], r[1], r[2], r[3]) for r in REGIONS]
    data["ref_channel"] = CHANNELS

    # fx: daily random walk around base
    fx, fx_lookup = [], {}
    for cur, base in FX_BASE.items():
        v = base
        for i in range(DAYS):
            d = START + timedelta(days=i)
            if cur != "USD":
                v = max(base * 0.85, min(base * 1.15, v * (1 + rng.gauss(0, 0.003))))
            fx.append((cur, d, round(v, 6)))
            fx_lookup[(cur, d)] = round(v, 6)
    data["fx_rate"] = fx

    # categories
    cats, cat_id, leaf_cats = [], 1, []
    for top, subs in CATEGORY_TREE.items():
        top_id = cat_id
        cats.append((top_id, top, None)); cat_id += 1
        for s in subs:
            cats.append((cat_id, s, top_id)); leaf_cats.append((cat_id, s)); cat_id += 1
    data["product_category"] = cats

    # products
    n_prod = int(600 * scale)
    products = []
    for pid in range(1, n_prod + 1):
        cid, cname = rng.choice(leaf_cats)
        lo, hi = PRICE_BANDS[cname]
        price = round(math.exp(rng.uniform(math.log(lo), math.log(hi))), 2)
        cost = round(price * rng.uniform(0.45, 0.78), 2)
        launch = START - timedelta(days=rng.randint(0, 900)) if rng.random() < 0.7 else dt_between(rng, START, END - timedelta(days=60)).date()
        disc = "Y" if rng.random() < 0.08 else "N"
        products.append((pid, f"NM-{cname[:3].upper()}-{pid:05d}", f"NovaMart {rng.choice(ADJ)} {cname[:-1] if cname.endswith('s') else cname} {pid}",
                         cid, price, cost, launch, disc))
    data["product"] = products
    prod_by_id = {p[0]: p for p in products}
    # popularity skew
    prod_weights = [1 / (i ** 0.8) for i in range(1, n_prod + 1)]
    prod_ids = [p[0] for p in products]
    rng.shuffle(prod_ids)

    # promotions
    promos = []
    for i in range(1, 41):
        s = dt_between(rng, START, END - timedelta(days=20)).date()
        ptype = rng.choice(["PCT_OFF", "PCT_OFF", "PCT_OFF", "BOGO", "FREE_SHIP"])
        promos.append((i, f"PROMO{i:03d}", ptype, rng.choice([5, 10, 15, 20, 25]) if ptype == "PCT_OFF" else None,
                       s, s + timedelta(days=rng.randint(5, 30))))
    data["promotion"] = promos

    data["warehouse"] = [(1, "WH-NJ", "Newark Fulfillment", 1), (2, "WH-NV", "Reno Fulfillment", 2),
                         (3, "WH-UK", "Coventry Hub", 4), (4, "WH-DE", "Leipzig Hub", 5),
                         (5, "WH-JP", "Chiba Hub", 7), (6, "WH-SG", "Tuas Hub", 10)]
    wh_for_territory = {"NA": [1, 2], "EMEA": [3, 4], "APAC": [5, 6]}

    # customers (incl. ~2% QA/test accounts)
    n_cust = int(8000 * scale)
    customers = []
    for cid in range(1, n_cust + 1):
        reg = rng.choices(REGIONS, REGION_WEIGHTS)[0]
        test = rng.random() < 0.02
        fn, ln = rng.choice(FIRST), rng.choice(LAST)
        email = f"qa+{cid}@novamart-test.io" if test else f"{fn.lower()}.{ln.lower()}{cid}@example.com"
        seg = rng.choices(["B2C", "B2B", "VIP"], [80, 15, 5])[0]
        signup = START - timedelta(days=rng.randint(0, 700)) if rng.random() < 0.45 else dt_between(rng, START, END).date()
        status = rng.choices(["A", "I", "C"], [70, 20, 10])[0]
        tier = rng.choices([None, "SILVER", "GOLD", "PLATINUM"], [55, 25, 14, 6])[0]
        customers.append((cid, f"{'QA ' if test else ''}{fn} {ln}", email, seg, reg[0], signup, status, test, tier))
    data["customer"] = customers
    region_cur = {r[0]: r[4] for r in REGIONS}
    region_terr = {r[0]: r[3] for r in REGIONS}
    cust_weights = [(8.0 if c[7] else (4.0 if c[3] == "B2B" else 2.5 if c[3] == "VIP" else 1.0)) for c in customers]

    # orders + lines + payments + refunds + shipments
    n_orders = int(80000 * scale)
    orders, lines, pays, refunds, ships = [], [], [], [], []
    line_id = pay_id = refund_id = ship_id = 1
    picked_custs = rng.choices(customers, cust_weights, k=n_orders)
    for oid in range(1, n_orders + 1):
        c = picked_custs[oid - 1]
        d = seasonal_day(rng)
        if d < c[5]:
            d = c[5] if c[5] <= END else END
        ots = datetime(d.year, d.month, d.day, rng.randint(6, 23), rng.randint(0, 59), rng.randint(0, 59))
        ship_reg = c[4] if rng.random() < 0.9 else rng.choices(REGIONS, REGION_WEIGHTS)[0][0]
        cur = region_cur[c[4]]          # billing currency follows customer's home region
        rate = fx_lookup[(cur, d)]
        channel = rng.choices([1, 2, 3, 4], [45, 30, 15, 10])[0]
        promo = None
        active = [p for p in promos if p[4] <= d <= p[5]]
        if active and rng.random() < 0.35:
            promo = rng.choice(active)
        age = (END - d).days
        if age < 2:
            status = rng.choices(["PENDING", "PAID"], [40, 60])[0]
        elif age < 6:
            status = rng.choices(["PAID", "SHIPPED", "CANCELLED"], [25, 70, 5])[0]
        else:
            status = rng.choices(["DELIVERED", "CANCELLED", "RETURNED", "SHIPPED"], [86, 6, 5, 3])[0]

        n_lines = rng.choices([1, 2, 3, 4, 5], [45, 28, 15, 8, 4])[0]
        if c[7]:
            n_lines += 3  # QA load-test baskets are big
        subtotal = 0.0
        my_lines = []
        for _ in range(n_lines):
            pid = rng.choices(prod_ids, prod_weights)[0]
            p = prod_by_id[pid]
            qty = rng.choices([1, 2, 3, 4, 10], [70, 18, 7, 3, 2])[0]
            if c[3] == "B2B":
                qty *= rng.choice([1, 2, 5])
            unit_lcl = round(float(p[4]) / rate * rng.uniform(0.95, 1.05), 2)
            disc = 0.0
            if promo and promo[2] == "PCT_OFF":
                disc = round(unit_lcl * qty * float(promo[3]) / 100, 2)
            elif promo and promo[2] == "BOGO" and qty >= 2:
                disc = round(unit_lcl * (qty // 2), 2)
            lines.append((line_id, oid, pid, qty, unit_lcl, disc))
            my_lines.append((line_id, qty * unit_lcl - disc))
            subtotal += qty * unit_lcl - disc
            line_id += 1
        tax = round(subtotal * rng.choice([0.0, 0.05, 0.07, 0.08, 0.1, 0.19, 0.2]), 2)
        shipfee = 0.0 if (promo and promo[2] == "FREE_SHIP") or subtotal * rate > 75 else round(7.99 / rate, 2)
        total = round(subtotal + tax + shipfee, 2)
        orders.append((oid, c[0], channel, promo[0] if promo else None, ots, status, cur, ship_reg,
                       total, tax, shipfee))

        # payments: failed attempts get retried; cancelled orders may have voided auths
        method = rng.choices(["CARD", "PAYPAL", "WIRE", "GIFTCARD"], [65, 20, 8 if c[3] == "B2B" else 2, 7])[0]
        if status != "PENDING":
            for _ in range(rng.choices([0, 1, 2], [85, 12, 3])[0]):
                pays.append((pay_id, oid, method, total, "FAILED", ots + timedelta(minutes=rng.randint(1, 30)))); pay_id += 1
            pays.append((pay_id, oid, method, total, "VOIDED" if status == "CANCELLED" else "CAPTURED",
                         ots + timedelta(minutes=rng.randint(31, 90)))); pay_id += 1

        # shipments
        if status in ("SHIPPED", "DELIVERED", "RETURNED"):
            wh = rng.choice(wh_for_territory[region_terr[ship_reg]])
            sts = ots + timedelta(hours=rng.randint(6, 96))
            lead = rng.choices([1, 2, 3, 4, 5, 7, 10, 14], [10, 25, 25, 15, 10, 8, 5, 2])[0]
            dts = sts + timedelta(days=lead, hours=rng.randint(0, 12)) if status != "SHIPPED" else None
            ships.append((ship_id, oid, wh, rng.choice(CARRIERS), sts, dts,
                          round(rng.uniform(4, 25) * (1 + n_lines * 0.3), 2))); ship_id += 1
            # refunds: full refunds for RETURNED, partial for some DELIVERED
            if status == "RETURNED":
                for lid, amt in my_lines:
                    refunds.append((refund_id, oid, lid, round(amt, 2), (dts or sts) + timedelta(days=rng.randint(3, 25)),
                                    rng.choice(["DAMAGED", "WRONG_ITEM", "NOT_NEEDED", "LATE"]))); refund_id += 1
            elif status == "DELIVERED" and rng.random() < 0.04:
                lid, amt = rng.choice(my_lines)
                refunds.append((refund_id, oid, lid, round(amt * rng.uniform(0.2, 1.0), 2), dts + timedelta(days=rng.randint(2, 20)),
                                rng.choice(["DAMAGED", "WRONG_ITEM", "LATE"]))); refund_id += 1

    data["sales_order"] = orders
    data["sales_order_line"] = lines
    data["payment"] = pays
    data["refund"] = [r for r in refunds if r[4] <= datetime(END.year, END.month, END.day, 23, 59)]
    data["shipment"] = ships

    # inventory snapshots: 1st of every month, ~ subset of products per warehouse
    inv = []
    snap = date(START.year, START.month, 1)
    stocked = {w[0]: rng.sample(prod_ids, k=int(len(prod_ids) * 0.6)) for w in data["warehouse"]}
    level = {(w, p): rng.randint(20, 400) for w, ps in stocked.items() for p in ps}
    while snap <= END:
        for (w, p), lv in level.items():
            lv = max(0, int(lv + rng.gauss(0, 40)))
            level[(w, p)] = lv
            inv.append((snap, w, p, lv, min(lv, rng.randint(0, 30))))
        snap = date(snap.year + (snap.month // 12), snap.month % 12 + 1, 1)
    data["inventory_snapshot"] = inv

    # reviews
    reviews = []
    for rid in range(1, int(20000 * scale) + 1):
        c = rng.choice(customers)
        pid = rng.choices(prod_ids, prod_weights)[0]
        verified = rng.random() < 0.7
        rating = rng.choices([1, 2, 3, 4, 5], [6, 7, 14, 33, 40] if verified else [20, 10, 10, 20, 40])[0]
        reviews.append((rid, pid, c[0], rating, dt_between(rng, START, END), verified))
    data["product_review"] = reviews

    # support tickets
    tickets = []
    for tid in range(1, int(10000 * scale) + 1):
        o = rng.choice(orders) if rng.random() < 0.8 else None
        cust = o[1] if o else rng.choice(customers)[0]
        opened = (o[4] + timedelta(days=rng.randint(1, 20))) if o else dt_between(rng, START, END)
        if opened > datetime(END.year, END.month, END.day, 23):
            opened = datetime(END.year, END.month, END.day, 9)
        pr = rng.choices(["P1", "P2", "P3"], [10, 35, 55])[0]
        st = rng.choices(["OPEN", "PENDING", "RESOLVED", "CLOSED_NO_ACTION"], [8, 7, 75, 10])[0]
        resolved = opened + timedelta(hours=rng.randint(1, 24 * {"P1": 2, "P2": 5, "P3": 12}[pr])) if st in ("RESOLVED", "CLOSED_NO_ACTION") else None
        csat = rng.choices([1, 2, 3, 4, 5], [8, 10, 17, 35, 30])[0] if st == "RESOLVED" and rng.random() < 0.6 else None
        tickets.append((tid, cust, o[0] if o else None, opened, resolved, pr, st, csat))
    data["support_ticket"] = tickets
    return data


LOAD_ORDER = ["ref_region", "ref_channel", "fx_rate", "product_category", "product", "promotion",
              "warehouse", "customer", "sales_order", "sales_order_line", "payment", "refund",
              "shipment", "inventory_snapshot", "product_review", "support_ticket"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", type=float, default=1.0)
    args = ap.parse_args()
    dsn = os.environ["YB_DSN"]

    t0 = time.time()
    data = build(args.scale)
    print(f"generated in {time.time() - t0:.1f}s")

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((ROOT / "db" / "schema.sql").read_text())
        for table in LOAD_ORDER:
            rows = data[table]
            t1 = time.time()
            cols = [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='novamart' AND table_name=%s ORDER BY ordinal_position",
                [table]).fetchall()]
            with conn.cursor() as cur:
                # chunk COPYs to keep YugabyteDB transactions modest
                for i in range(0, len(rows), 20000):
                    with cur.copy(f"COPY novamart.{table} ({', '.join(cols)}) FROM STDIN") as cp:
                        for r in rows[i:i + 20000]:
                            cp.write_row(r)
            print(f"  {table:<20} {len(rows):>8,} rows  {time.time() - t1:5.1f}s")
        conn.execute("ANALYZE")
    print(f"done in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
