-- Kestrel Home OLTP source schema.
-- Business timestamps (ordered_at, shipped_at, ...) use the simulator's clock.
-- updated_at is set by a trigger from the DB's real clock: it is the change-tracking
-- column the extractor uses for incremental loads, exactly like a real app database.

CREATE SCHEMA IF NOT EXISTS shop;
CREATE SCHEMA IF NOT EXISTS sim;   -- simulator internals, never extracted

CREATE OR REPLACE FUNCTION shop.set_updated_at() RETURNS trigger AS $$
BEGIN
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TABLE shop.customers (
  customer_id         BIGSERIAL PRIMARY KEY,
  email               TEXT NOT NULL UNIQUE,
  first_name          TEXT NOT NULL,
  last_name           TEXT NOT NULL,
  region              TEXT NOT NULL,          -- changes over time (SCD2 candidate)
  loyalty_tier        TEXT NOT NULL,          -- changes over time (SCD2 candidate)
  acquisition_channel TEXT NOT NULL,
  created_at          TIMESTAMPTZ NOT NULL,
  updated_at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  deleted_at          TIMESTAMPTZ             -- soft delete
);

CREATE TABLE shop.products (
  product_id  SERIAL PRIMARY KEY,
  sku         TEXT NOT NULL UNIQUE,
  name        TEXT NOT NULL,
  category    TEXT NOT NULL,
  unit_price  NUMERIC(10,2) NOT NULL,         -- changes over time (SCD2 candidate)
  is_active   BOOLEAN NOT NULL DEFAULT TRUE,
  created_at  TIMESTAMPTZ NOT NULL,
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE shop.subscriptions (
  subscription_id BIGSERIAL PRIMARY KEY,
  customer_id     BIGINT NOT NULL REFERENCES shop.customers(customer_id),
  plan            TEXT NOT NULL,              -- refill_basic | refill_plus | refill_premium
  monthly_price   NUMERIC(10,2) NOT NULL,
  status          TEXT NOT NULL,              -- active | cancelled
  started_at      TIMESTAMPTZ NOT NULL,
  cancelled_at    TIMESTAMPTZ,
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE shop.orders (
  order_id        BIGSERIAL PRIMARY KEY,
  customer_id     BIGINT NOT NULL REFERENCES shop.customers(customer_id),
  subscription_id BIGINT REFERENCES shop.subscriptions(subscription_id),
  order_status    TEXT NOT NULL,              -- placed | paid | shipped | delivered | cancelled
  currency        CHAR(3) NOT NULL DEFAULT 'USD',
  ordered_at      TIMESTAMPTZ NOT NULL,
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  deleted_at      TIMESTAMPTZ
);

CREATE TABLE shop.order_lines (
  order_line_id   BIGSERIAL PRIMARY KEY,
  order_id        BIGINT NOT NULL REFERENCES shop.orders(order_id),
  product_id      INT NOT NULL REFERENCES shop.products(product_id),
  quantity        INT NOT NULL CHECK (quantity > 0),
  unit_price      NUMERIC(10,2) NOT NULL,     -- price at time of order
  discount_amount NUMERIC(10,2) NOT NULL DEFAULT 0,
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE shop.shipments (
  shipment_id            BIGSERIAL PRIMARY KEY,
  order_id               BIGINT NOT NULL UNIQUE REFERENCES shop.orders(order_id),
  carrier                TEXT NOT NULL,
  status                 TEXT NOT NULL,       -- in_transit | delivered
  promised_delivery_date DATE NOT NULL,
  shipped_at             TIMESTAMPTZ NOT NULL,
  delivered_at           TIMESTAMPTZ,
  updated_at             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

-- Keep updated_at honest on every UPDATE.
DO $$
DECLARE t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY['customers','products','subscriptions','orders','order_lines','shipments'] LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%1$s_updated_at BEFORE UPDATE ON shop.%1$s
         FOR EACH ROW EXECUTE FUNCTION shop.set_updated_at()', t);
    -- Incremental extraction filters on updated_at, so index it.
    EXECUTE format('CREATE INDEX idx_%1$s_updated_at ON shop.%1$s (updated_at)', t);
  END LOOP;
END $$;

CREATE INDEX idx_orders_status ON shop.orders (order_status);
CREATE INDEX idx_order_lines_order ON shop.order_lines (order_id);

-- Simulator internals ---------------------------------------------------------
-- The simulated clock lets us generate 18 months of history quickly, then keep
-- running in real time once it catches up.
CREATE TABLE sim.clock (
  id      SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  sim_now TIMESTAMPTZ NOT NULL
);

-- When each in-transit shipment will actually arrive. Hidden from the shop
-- schema so the real delivery date is only known once it happens.
CREATE TABLE sim.shipment_plan (
  shipment_id BIGINT PRIMARY KEY REFERENCES shop.shipments(shipment_id),
  deliver_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_shipment_plan_deliver_at ON sim.shipment_plan (deliver_at);

-- Whether each customer's first delivery was more than 3 days late. Drives the
-- planted churn signal without rescanning every shipment on each tick.
CREATE TABLE sim.first_delivery (
  customer_id BIGINT PRIMARY KEY,
  was_late    BOOLEAN NOT NULL
);

-- Read-only role for the extractor (least privilege).
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'extractor') THEN
    CREATE ROLE extractor LOGIN PASSWORD 'extractor_dev_only';
  END IF;
END $$;
GRANT USAGE ON SCHEMA shop TO extractor;
GRANT SELECT ON ALL TABLES IN SCHEMA shop TO extractor;
