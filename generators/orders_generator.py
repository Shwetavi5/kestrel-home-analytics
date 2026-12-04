"""Kestrel Home orders simulator.

Writes realistic, changing data into the Postgres source database:
new customers, subscriptions and orders; the order lifecycle
(placed -> paid -> shipped -> delivered); and the slowly changing attributes
(plan, loyalty tier, region, product price) that later feed SCD Type 2 dimensions.

It runs on a simulated clock. On first start it generates history from
`history_start` up to now as fast as it can, then keeps running in real time.

Planted signal: customers whose first delivery is more than 3 days late churn
`late_first_delivery_churn_multiplier` times more often. The analytics layer
should rediscover this without being told.
"""

from __future__ import annotations

import logging
import math
import os
import random
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import yaml
from faker import Faker

log = logging.getLogger("orders_generator")

PLANS = {"refill_basic": 19.00, "refill_plus": 29.00, "refill_premium": 49.00}
REGIONS = ["US-West", "US-Mountain", "US-Central", "US-East", "US-South"]
TIERS = ["bronze", "silver", "gold", "platinum"]
CHANNELS = ["paid_search", "organic", "social", "referral", "email", "affiliate"]
CATEGORIES = {
    "kitchen": (8, 120),
    "bath": (5, 60),
    "cleaning": (4, 35),
    "bedding": (25, 220),
    "decor": (10, 150),
}
SEED_CUSTOMERS = 40_000
SEED_SUBSCRIPTIONS = 8_000
SEED_PRODUCTS = 200
CATCH_UP_STEP = timedelta(hours=1)  # simulated time per tick while backfilling
LIVE_TICK_SECONDS = float(os.getenv("LIVE_TICK_SECONDS", "10"))


def load_config(path: Path) -> dict[str, Any]:
    with path.open() as f:
        return yaml.safe_load(f)["orders_db"]


def per_period(daily_rate: float, days: float) -> float:
    """Probability that an event with a given daily rate happens within `days`."""
    return 1 - (1 - daily_rate) ** days


def poisson(lam: float, rng: random.Random) -> int:
    """Number of arrivals in a period with mean `lam` (stdlib only)."""
    if lam <= 0:
        return 0
    if lam > 50:  # normal approximation is accurate and much faster here
        return max(0, round(rng.gauss(lam, math.sqrt(lam))))
    threshold, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= threshold:
            return k
        k += 1


class Simulator:
    def __init__(self, conn: psycopg.Connection, cfg: dict[str, Any], seed: int | None) -> None:
        self.conn = conn
        self.cfg = cfg
        self.rng = random.Random(seed)
        self.fake = Faker()
        if seed is not None:
            Faker.seed(seed)
        self.customers: list[int] = []  # active (not soft-deleted) customer ids
        self.active_subs: dict[int, int] = {}  # customer_id -> subscription_id
        self.prices: dict[int, float] = {}  # product_id -> current unit price

    # ------------------------------------------------------------------ setup
    def bootstrap(self) -> datetime:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("SELECT sim_now FROM sim.clock")
            row = cur.fetchone()
            if row is None:
                start = datetime.fromisoformat(self.cfg["history_start"]).replace(tzinfo=UTC)
                cur.execute("INSERT INTO sim.clock (sim_now) VALUES (%s)", (start,))
                self._seed_reference_data(cur, start)
                sim_now = start
            else:
                sim_now = row[0]
        self._load_state()
        log.info("simulated clock at %s, %d active customers", sim_now, len(self.customers))
        return sim_now

    def _seed_reference_data(self, cur: psycopg.Cursor, start: datetime) -> None:
        log.info("seeding products, customers and subscriptions")
        with cur.copy("COPY shop.products (sku, name, category, unit_price, created_at) FROM STDIN") as cp:
            for i in range(SEED_PRODUCTS):
                category = self.rng.choice(list(CATEGORIES))
                low, high = CATEGORIES[category]
                name = f"{self.fake.color_name()} {category.title()} {self.fake.word().title()}"
                price = round(self.rng.uniform(low, high), 2)
                cp.write_row((f"KH-{i:05d}", name, category, price, start - timedelta(days=730)))

        ids = self._next_ids(cur, "shop.customers_customer_id_seq", SEED_CUSTOMERS)
        with cur.copy(
            "COPY shop.customers (customer_id, email, first_name, last_name, region,"
            " loyalty_tier, acquisition_channel, created_at) FROM STDIN"
        ) as cp:
            for cid in ids:
                created = start - timedelta(seconds=self.rng.uniform(0, 730 * 86400))
                cp.write_row(self._customer_row(cid, created))

        sub_customers = self.rng.sample(ids, SEED_SUBSCRIPTIONS)
        with cur.copy(
            "COPY shop.subscriptions (customer_id, plan, monthly_price, status, started_at) FROM STDIN"
        ) as cp:
            for cid in sub_customers:
                plan = self.rng.choice(list(PLANS))
                started = start - timedelta(seconds=self.rng.uniform(0, 365 * 86400))
                cp.write_row((cid, plan, PLANS[plan], "active", started))

    def _load_state(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT customer_id FROM shop.customers WHERE deleted_at IS NULL")
            self.customers = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT customer_id, subscription_id FROM shop.subscriptions WHERE status = 'active'")
            self.active_subs = dict(cur.fetchall())
            cur.execute("SELECT product_id, unit_price FROM shop.products WHERE is_active")
            self.prices = {pid: float(price) for pid, price in cur.fetchall()}

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _next_ids(cur: psycopg.Cursor, sequence: str, n: int) -> list[int]:
        if n == 0:
            return []
        cur.execute("SELECT nextval(%s::regclass) FROM generate_series(1, %s)", (sequence, n))
        return [r[0] for r in cur.fetchall()]

    def _customer_row(self, cid: int, created: datetime) -> tuple:
        first, last = self.fake.first_name(), self.fake.last_name()
        email = f"{first}.{last}.{self.rng.getrandbits(32):08x}@example.com".lower()
        return (
            cid,
            email,
            first,
            last,
            self.rng.choice(REGIONS),
            self.rng.choices(TIERS, weights=[60, 25, 12, 3])[0],
            self.rng.choice(CHANNELS),
            created,
        )

    def _random_time(self, start: datetime, end: datetime) -> datetime:
        return start + timedelta(seconds=self.rng.uniform(0, (end - start).total_seconds()))

    # ------------------------------------------------------------------ one tick
    def step(self, sim_from: datetime, sim_to: datetime) -> None:
        """Advance the world from sim_from to sim_to in one transaction."""
        days = (sim_to - sim_from).total_seconds() / 86400
        with self.conn.transaction(), self.conn.cursor() as cur:
            self._new_customers(cur, days, sim_from, sim_to)
            self._new_subscriptions(cur, days, sim_from, sim_to)
            self._new_orders(cur, days, sim_from, sim_to)
            self._advance_lifecycle(cur, sim_to)
            self._slowly_changing_attributes(cur, days, sim_to)
            self._churn(cur, days, sim_to)
            cur.execute("UPDATE sim.clock SET sim_now = %s", (sim_to,))

    def _new_customers(self, cur, days, sim_from, sim_to) -> None:
        ids = self._next_ids(
            cur, "shop.customers_customer_id_seq", poisson(self.cfg["new_customers_per_day"] * days, self.rng)
        )
        if not ids:
            return
        with cur.copy(
            "COPY shop.customers (customer_id, email, first_name, last_name, region,"
            " loyalty_tier, acquisition_channel, created_at) FROM STDIN"
        ) as cp:
            for cid in ids:
                cp.write_row(self._customer_row(cid, self._random_time(sim_from, sim_to)))
        self.customers.extend(ids)

    def _new_subscriptions(self, cur, days, sim_from, sim_to) -> None:
        n = poisson(self.cfg["new_subscriptions_per_day"] * days, self.rng)
        candidates = [
            c
            for c in self.rng.sample(self.customers, min(len(self.customers), n * 5))
            if c not in self.active_subs
        ][:n]
        for cid in candidates:
            plan = self.rng.choice(list(PLANS))
            cur.execute(
                "INSERT INTO shop.subscriptions (customer_id, plan, monthly_price, status, started_at)"
                " VALUES (%s, %s, %s, 'active', %s) RETURNING subscription_id",
                (cid, plan, PLANS[plan], self._random_time(sim_from, sim_to)),
            )
            self.active_subs[cid] = cur.fetchone()[0]

    def _new_orders(self, cur, days, sim_from, sim_to) -> None:
        order_ids = self._next_ids(
            cur, "shop.orders_order_id_seq", poisson(self.cfg["orders_per_day"] * days, self.rng)
        )
        if not order_ids:
            return
        product_ids = list(self.prices)
        orders, lines = [], []
        for oid in order_ids:
            cid = self.rng.choice(self.customers)
            sub_id = self.active_subs.get(cid) if self.rng.random() < 0.6 else None
            orders.append((oid, cid, sub_id, "placed", self._random_time(sim_from, sim_to)))
            for pid in self.rng.sample(product_ids, self.rng.choices([1, 2, 3, 4], [50, 30, 15, 5])[0]):
                qty = self.rng.choices([1, 2, 3], [75, 20, 5])[0]
                price = self.prices[pid]
                discount = round(price * qty * 0.1, 2) if sub_id else 0.0  # subscribers get 10% off
                lines.append((oid, pid, qty, price, discount))
        with cur.copy(
            "COPY shop.orders (order_id, customer_id, subscription_id, order_status, ordered_at) FROM STDIN"
        ) as cp:
            for row in orders:
                cp.write_row(row)
        with cur.copy(
            "COPY shop.order_lines (order_id, product_id, quantity, unit_price, discount_amount) FROM STDIN"
        ) as cp:
            for row in lines:
                cp.write_row(row)

    def _advance_lifecycle(self, cur, sim_now) -> None:
        # placed -> paid (or cancelled) after 15 simulated minutes
        cur.execute(
            "UPDATE shop.orders SET order_status ="
            " CASE WHEN random() < %s THEN 'cancelled' ELSE 'paid' END"
            " WHERE order_status = 'placed' AND ordered_at <= %s - interval '15 minutes'",
            (self.cfg["order_cancel_rate"], sim_now),
        )

        # paid -> shipped one simulated day after ordering
        cur.execute(
            "SELECT order_id, ordered_at FROM shop.orders"
            " WHERE order_status = 'paid' AND ordered_at <= %s - interval '1 day'",
            (sim_now,),
        )
        to_ship = cur.fetchall()
        if to_ship:
            carriers = self.cfg["carriers"]
            ship_ids = self._next_ids(cur, "shop.shipments_shipment_id_seq", len(to_ship))
            shipments, plans = [], []
            for sid, (oid, ordered_at) in zip(ship_ids, to_ship, strict=True):
                carrier = self.rng.choice(list(carriers))
                c = carriers[carrier]
                shipped_at = ordered_at + timedelta(days=1)
                promised = (shipped_at + timedelta(days=c["base_transit_days"] + 1)).date()
                transit = timedelta(days=c["base_transit_days"], hours=self.rng.uniform(0, 12))
                if self.rng.random() < c["late_rate"]:
                    transit += timedelta(days=self.rng.randint(2, 6))
                shipments.append((sid, oid, carrier, "in_transit", promised, shipped_at))
                plans.append((sid, shipped_at + transit))
            with cur.copy(
                "COPY shop.shipments (shipment_id, order_id, carrier, status,"
                " promised_delivery_date, shipped_at) FROM STDIN"
            ) as cp:
                for row in shipments:
                    cp.write_row(row)
            with cur.copy("COPY sim.shipment_plan (shipment_id, deliver_at) FROM STDIN") as cp:
                for row in plans:
                    cp.write_row(row)
            cur.execute(
                "UPDATE shop.orders SET order_status = 'shipped' WHERE order_id = ANY(%s)",
                ([oid for oid, _ in to_ship],),
            )

        # shipped -> delivered once the hidden delivery time has passed
        cur.execute(
            """
            WITH due AS (
              DELETE FROM sim.shipment_plan WHERE deliver_at <= %(now)s
              RETURNING shipment_id, deliver_at
            ), delivered AS (
              UPDATE shop.shipments s
                 SET status = 'delivered', delivered_at = due.deliver_at
                FROM due WHERE s.shipment_id = due.shipment_id
              RETURNING s.order_id, s.delivered_at, s.promised_delivery_date
            ), orders_done AS (
              UPDATE shop.orders o SET order_status = 'delivered'
                FROM delivered d WHERE o.order_id = d.order_id
              RETURNING o.customer_id, d.delivered_at, d.promised_delivery_date
            )
            INSERT INTO sim.first_delivery (customer_id, was_late)
            SELECT DISTINCT ON (customer_id)
                   customer_id, (delivered_at::date - promised_delivery_date) > 3
              FROM orders_done
             ORDER BY customer_id, delivered_at
            ON CONFLICT (customer_id) DO NOTHING
            """,
            {"now": sim_now},
        )

    def _slowly_changing_attributes(self, cur, days, sim_now) -> None:
        c = self.cfg

        # Subscription plan changes (upgrade/downgrade)
        cur.execute(
            "SELECT subscription_id, plan FROM shop.subscriptions WHERE status = 'active' AND random() < %s",
            (per_period(c["plan_change_daily_rate"], days),),
        )
        for sub_id, plan in cur.fetchall():
            new_plan = self.rng.choice([p for p in PLANS if p != plan])
            cur.execute(
                "UPDATE shop.subscriptions SET plan = %s, monthly_price = %s WHERE subscription_id = %s",
                (new_plan, PLANS[new_plan], sub_id),
            )

        # Loyalty tier and region changes: these overwrite in place, which is exactly
        # the problem SCD Type 2 snapshots solve downstream.
        for column, values, rate in (
            ("loyalty_tier", TIERS, c["loyalty_change_daily_rate"]),
            ("region", REGIONS, c["region_change_daily_rate"]),
        ):
            cur.execute(
                f"SELECT customer_id, {column} FROM shop.customers"  # noqa: S608 (fixed column names)
                " WHERE deleted_at IS NULL AND random() < %s",
                (per_period(rate, days),),
            )
            for cid, current in cur.fetchall():
                cur.execute(
                    f"UPDATE shop.customers SET {column} = %s WHERE customer_id = %s",  # noqa: S608
                    (self.rng.choice([v for v in values if v != current]), cid),
                )

        # Soft deletes (GDPR-style account closure): cancel their subscription too
        cur.execute(
            "UPDATE shop.customers SET deleted_at = %s"
            " WHERE deleted_at IS NULL AND random() < %s RETURNING customer_id",
            (sim_now, per_period(c["soft_delete_daily_rate"], days)),
        )
        deleted = {r[0] for r in cur.fetchall()}
        if deleted:
            self.customers = [x for x in self.customers if x not in deleted]
            self._cancel(cur, [self.active_subs[x] for x in deleted if x in self.active_subs], sim_now)

        # Product repricing
        cur.execute(
            "UPDATE shop.products SET unit_price = round(unit_price * (0.9 + random() * 0.25)::numeric, 2)"
            " WHERE is_active AND random() < %s RETURNING product_id, unit_price",
            (per_period(c["price_change_daily_rate"], days),),
        )
        for pid, price in cur.fetchall():
            self.prices[pid] = float(price)

    def _churn(self, cur, days, sim_now) -> None:
        cur.execute(
            """
            SELECT s.subscription_id
              FROM shop.subscriptions s
              LEFT JOIN sim.first_delivery fd USING (customer_id)
             WHERE s.status = 'active'
               AND random() < %(p)s * CASE WHEN fd.was_late THEN %(mult)s ELSE 1 END
            """,
            {
                "p": per_period(self.cfg["base_churn_daily_rate"], days),
                "mult": self.cfg["late_first_delivery_churn_multiplier"],
            },
        )
        self._cancel(cur, [r[0] for r in cur.fetchall()], sim_now)

    def _cancel(self, cur, subscription_ids: list[int], sim_now: datetime) -> None:
        if not subscription_ids:
            return
        cur.execute(
            "UPDATE shop.subscriptions SET status = 'cancelled', cancelled_at = %s"
            " WHERE subscription_id = ANY(%s) RETURNING customer_id",
            (sim_now, subscription_ids),
        )
        for (cid,) in cur.fetchall():
            self.active_subs.pop(cid, None)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = load_config(Path(os.getenv("CHAOS_CONFIG", "/config/chaos.yaml")))
    seed = int(os.environ["RANDOM_SEED"]) if os.getenv("RANDOM_SEED") else None

    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True
        log.info("shutdown requested, finishing current tick")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    # autocommit=True matters: without it, psycopg silently opens a transaction for the first
    # statement and keeps it open, so every later `conn.transaction()` becomes a savepoint
    # inside one giant uncommitted transaction (invisible to readers, slower every tick).
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        sim = Simulator(conn, cfg, seed)
        sim_now = sim.bootstrap()
        last_logged_day = sim_now.date()
        while not stopping:
            real_now = datetime.now(UTC)
            if real_now - sim_now > CATCH_UP_STEP:
                sim_to = sim_now + CATCH_UP_STEP  # backfilling history
            else:
                time.sleep(LIVE_TICK_SECONDS)  # caught up: run in real time
                sim_to = datetime.now(UTC)
            sim.step(sim_now, sim_to)
            sim_now = sim_to
            if sim_now.date() != last_logged_day:
                last_logged_day = sim_now.date()
                log.info(
                    "simulated through %s (customers=%d, active subs=%d)",
                    last_logged_day,
                    len(sim.customers),
                    len(sim.active_subs),
                )


if __name__ == "__main__":
    main()
