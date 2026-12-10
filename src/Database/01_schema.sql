CREATE TABLE customers (
    customer_id text PRIMARY KEY,
    name        text NOT NULL,
    email       text NOT NULL UNIQUE
);
CREATE TABLE producers (
    producer_id text PRIMARY KEY,
    name        text NOT NULL,
    email       text NOT NULL
);
CREATE TABLE inventory (
    product_id       text PRIMARY KEY,
    producer_id      text NOT NULL REFERENCES producers,
    product_name     text NOT NULL,
    category         text NOT NULL,
    description      text NOT NULL DEFAULT '',
    unit_price       numeric(10,2) NOT NULL CHECK (unit_price >= 0),
    quantity_on_hand integer NOT NULL CHECK (quantity_on_hand >= 0),
    season_start     smallint NOT NULL DEFAULT 1  CHECK (season_start BETWEEN 1 AND 12),
    season_end       smallint NOT NULL DEFAULT 12 CHECK (season_end BETWEEN 1 AND 12)
);
CREATE TABLE baskets (
    basket_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id text NOT NULL REFERENCES customers,
    status      text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','CHECKED_OUT')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_active_basket ON baskets (customer_id) WHERE status = 'ACTIVE';
CREATE TABLE basket_items (
    basket_id  bigint NOT NULL REFERENCES baskets ON DELETE CASCADE,
    product_id text NOT NULL REFERENCES inventory,
    quantity   integer NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (basket_id, product_id)
);
CREATE SEQUENCE order_seq START 2001;
CREATE SEQUENCE reservation_seq START 6001;
CREATE TABLE orders (
    order_id          text PRIMARY KEY DEFAULT 'ORD-' || nextval('order_seq'),
    customer_id       text NOT NULL REFERENCES customers,
    status            text NOT NULL DEFAULT 'PROVISIONAL'
                      CHECK (status IN ('PROVISIONAL','CONFIRMED','READY','PARTIAL','CANCELLED')),
    order_total       numeric(10,2) NOT NULL DEFAULT 0,
    commission_total  numeric(10,2) NOT NULL DEFAULT 0,
    transaction_id    text UNIQUE,
    fulfilment_choice text CHECK (fulfilment_choice IN ('DELIVERY','COLLECTION')),
    delivery_address  text,
    card_last4        char(4),
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE order_items (
    order_id     text NOT NULL REFERENCES orders,
    product_id   text NOT NULL REFERENCES inventory,
    producer_id  text NOT NULL REFERENCES producers,
    product_name text NOT NULL,
    quantity     integer NOT NULL CHECK (quantity > 0),
    unit_price   numeric(10,2) NOT NULL,
    PRIMARY KEY (order_id, product_id)
);
CREATE TABLE producer_orders (
    order_id      text NOT NULL REFERENCES orders,
    producer_id   text NOT NULL REFERENCES producers,
    gross_amount  numeric(10,2) NOT NULL,
    commission    numeric(10,2) NOT NULL,
    payout_amount numeric(10,2) NOT NULL,
    PRIMARY KEY (order_id, producer_id)
);
CREATE TABLE stock_reservations (
    reservation_id text NOT NULL,
    order_id       text NOT NULL REFERENCES orders,
    product_id     text NOT NULL REFERENCES inventory,
    quantity       integer NOT NULL CHECK (quantity > 0),
    status         text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','CONSUMED','RELEASED')),
    expires_at     timestamptz NOT NULL DEFAULT now() + interval '10 minutes',
    PRIMARY KEY (reservation_id, product_id)
);
CREATE TABLE delivery_arrangements (
    order_id               text PRIMARY KEY REFERENCES orders,
    method                 text NOT NULL CHECK (method IN ('DELIVERY','COLLECTION')),
    confirmed_date         date NOT NULL,
    address                text,
    instructions           text,
    confirmation_reference text NOT NULL UNIQUE,
    CHECK (method = 'COLLECTION' OR address IS NOT NULL)
);
CREATE TABLE producer_fulfilments (
    order_id    text NOT NULL REFERENCES orders,
    producer_id text NOT NULL REFERENCES producers,
    status      text NOT NULL CHECK (status IN ('READY','UNABLE')),
    reason      text,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, producer_id),
    CHECK (status = 'READY' OR reason IS NOT NULL)
);
CREATE TABLE refunds (
    order_id         text PRIMARY KEY REFERENCES orders,
    amount           numeric(10,2) NOT NULL CHECK (amount > 0),
    refund_reference text NOT NULL UNIQUE,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE notifications (
    order_id text NOT NULL REFERENCES orders,
    outcome  text NOT NULL,
    message  text NOT NULL,
    sent_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, outcome)
);
