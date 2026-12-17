-- NovaMart retail demo schema for YugabyteDB (YSQL).
-- The schema is intentionally "realistic legacy": terse column names, status codes,
-- local currencies, header totals that include tax/shipping, failed payment attempts,
-- test accounts and inventory snapshots. These are exactly the places where an LLM
-- without business context writes plausible-but-wrong SQL.

DROP SCHEMA IF EXISTS novamart CASCADE;
CREATE SCHEMA novamart;
SET search_path TO novamart;

CREATE TABLE ref_region (
    region_id        INT PRIMARY KEY,
    region_nm        TEXT NOT NULL,
    country_cd       CHAR(2) NOT NULL,
    sales_territory  TEXT NOT NULL            -- NA | EMEA | APAC
);

CREATE TABLE ref_channel (
    channel_id    INT PRIMARY KEY,
    channel_cd    TEXT NOT NULL UNIQUE,      -- WEB | APP | STORE | MKTPL
    channel_desc  TEXT NOT NULL
);

CREATE TABLE fx_rate (
    currency_cd   CHAR(3) NOT NULL,
    rate_dt       DATE NOT NULL,
    usd_per_unit  NUMERIC(12,6) NOT NULL,
    PRIMARY KEY (currency_cd, rate_dt)
);

CREATE TABLE customer (
    cust_id        BIGINT PRIMARY KEY,
    cust_nm        TEXT NOT NULL,
    email          TEXT NOT NULL,
    segment_cd     TEXT NOT NULL,             -- B2C | B2B | VIP
    region_id      INT NOT NULL REFERENCES ref_region(region_id),
    signup_dt      DATE NOT NULL,
    cust_status    CHAR(1) NOT NULL,          -- A | I | C
    is_test_acct   BOOLEAN NOT NULL DEFAULT false,
    loyalty_tier   TEXT                       -- NULL | SILVER | GOLD | PLATINUM
);

CREATE TABLE product_category (
    cat_id         INT PRIMARY KEY,
    cat_nm         TEXT NOT NULL,
    parent_cat_id  INT REFERENCES product_category(cat_id)
);

CREATE TABLE product (
    prod_id           BIGINT PRIMARY KEY,
    sku               TEXT NOT NULL UNIQUE,
    prod_nm           TEXT NOT NULL,
    cat_id            INT NOT NULL REFERENCES product_category(cat_id),
    list_price_usd    NUMERIC(10,2) NOT NULL,
    std_cost_usd      NUMERIC(10,2) NOT NULL,
    launch_dt         DATE NOT NULL,
    discontinued_flg  CHAR(1) NOT NULL DEFAULT 'N'
);

CREATE TABLE promotion (
    promo_id    INT PRIMARY KEY,
    promo_cd    TEXT NOT NULL UNIQUE,
    promo_type  TEXT NOT NULL,                -- PCT_OFF | BOGO | FREE_SHIP
    disc_pct    NUMERIC(5,2),
    start_dt    DATE NOT NULL,
    end_dt      DATE NOT NULL
);

CREATE TABLE warehouse (
    warehouse_id  INT PRIMARY KEY,
    wh_cd         TEXT NOT NULL UNIQUE,
    wh_nm         TEXT NOT NULL,
    region_id     INT NOT NULL REFERENCES ref_region(region_id)
);

CREATE TABLE sales_order (
    order_id        BIGINT PRIMARY KEY,
    cust_id         BIGINT NOT NULL REFERENCES customer(cust_id),
    channel_id      INT NOT NULL REFERENCES ref_channel(channel_id),
    promo_id        INT REFERENCES promotion(promo_id),
    order_ts        TIMESTAMP NOT NULL,
    order_status    TEXT NOT NULL,            -- PENDING | PAID | SHIPPED | DELIVERED | CANCELLED | RETURNED
    currency_cd     CHAR(3) NOT NULL,
    ship_region_id  INT NOT NULL REFERENCES ref_region(region_id),
    total_amt       NUMERIC(12,2) NOT NULL,   -- local currency, includes tax_amt and shipping_fee
    tax_amt         NUMERIC(12,2) NOT NULL,
    shipping_fee    NUMERIC(12,2) NOT NULL
);

CREATE TABLE sales_order_line (
    line_id         BIGINT PRIMARY KEY,
    order_id        BIGINT NOT NULL REFERENCES sales_order(order_id),
    prod_id         BIGINT NOT NULL REFERENCES product(prod_id),
    qty             INT NOT NULL,
    unit_price_lcl  NUMERIC(10,2) NOT NULL,
    line_disc_lcl   NUMERIC(10,2) NOT NULL DEFAULT 0
);

CREATE TABLE payment (
    payment_id   BIGINT PRIMARY KEY,
    order_id     BIGINT NOT NULL REFERENCES sales_order(order_id),
    pay_method   TEXT NOT NULL,               -- CARD | PAYPAL | WIRE | GIFTCARD
    pay_amt_lcl  NUMERIC(12,2) NOT NULL,
    pay_status   TEXT NOT NULL,               -- CAPTURED | FAILED | VOIDED
    pay_ts       TIMESTAMP NOT NULL
);

CREATE TABLE refund (
    refund_id       BIGINT PRIMARY KEY,
    order_id        BIGINT NOT NULL REFERENCES sales_order(order_id),
    line_id         BIGINT REFERENCES sales_order_line(line_id),
    refund_amt_lcl  NUMERIC(12,2) NOT NULL,
    refund_ts       TIMESTAMP NOT NULL,
    reason_cd       TEXT NOT NULL             -- DAMAGED | WRONG_ITEM | NOT_NEEDED | LATE
);

CREATE TABLE shipment (
    shipment_id     BIGINT PRIMARY KEY,
    order_id        BIGINT NOT NULL REFERENCES sales_order(order_id),
    warehouse_id    INT NOT NULL REFERENCES warehouse(warehouse_id),
    carrier_cd      TEXT NOT NULL,
    shipped_ts      TIMESTAMP NOT NULL,
    delivered_ts    TIMESTAMP,
    ship_cost_usd   NUMERIC(10,2) NOT NULL
);

CREATE TABLE inventory_snapshot (
    snapshot_dt   DATE NOT NULL,
    warehouse_id  INT NOT NULL REFERENCES warehouse(warehouse_id),
    prod_id       BIGINT NOT NULL REFERENCES product(prod_id),
    on_hand_qty   INT NOT NULL,
    reserved_qty  INT NOT NULL,
    PRIMARY KEY (snapshot_dt, warehouse_id, prod_id)
);

CREATE TABLE product_review (
    review_id             BIGINT PRIMARY KEY,
    prod_id               BIGINT NOT NULL REFERENCES product(prod_id),
    cust_id               BIGINT NOT NULL REFERENCES customer(cust_id),
    rating                SMALLINT NOT NULL,
    review_ts             TIMESTAMP NOT NULL,
    is_verified_purchase  BOOLEAN NOT NULL
);

CREATE TABLE support_ticket (
    ticket_id      BIGINT PRIMARY KEY,
    cust_id        BIGINT NOT NULL REFERENCES customer(cust_id),
    order_id       BIGINT REFERENCES sales_order(order_id),
    opened_ts      TIMESTAMP NOT NULL,
    resolved_ts    TIMESTAMP,
    priority_cd    TEXT NOT NULL,             -- P1 | P2 | P3
    ticket_status  TEXT NOT NULL,             -- OPEN | PENDING | RESOLVED | CLOSED_NO_ACTION
    csat_score     SMALLINT                   -- 1..5, only collected after resolution
);

CREATE INDEX ix_order_cust   ON sales_order (cust_id);
CREATE INDEX ix_order_ts     ON sales_order (order_ts);
CREATE INDEX ix_line_order   ON sales_order_line (order_id);
CREATE INDEX ix_line_prod    ON sales_order_line (prod_id);
CREATE INDEX ix_pay_order    ON payment (order_id);
CREATE INDEX ix_refund_order ON refund (order_id);
CREATE INDEX ix_ship_order   ON shipment (order_id);
CREATE INDEX ix_ticket_cust  ON support_ticket (cust_id);
CREATE INDEX ix_review_prod  ON product_review (prod_id);
