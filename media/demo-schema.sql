-- Invented shop data for the set-up recording. Run as the superuser in database "shop".
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE customers (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email      text        NOT NULL,
    name       text        NOT NULL,
    city       text        NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE products (
    id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name  text          NOT NULL,
    price numeric(10,2) NOT NULL
);

CREATE TABLE orders (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint        NOT NULL REFERENCES customers (id),
    status      text          NOT NULL,
    total       numeric(10,2) NOT NULL,
    created_at  timestamptz   NOT NULL
);

CREATE TABLE order_items (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id   bigint        NOT NULL REFERENCES orders (id),
    product_id bigint        NOT NULL REFERENCES products (id),
    qty        int           NOT NULL,
    price      numeric(10,2) NOT NULL
);

INSERT INTO customers (email, name, city, created_at)
SELECT 'customer' || g || '@example.com',
       'Customer ' || g,
       (ARRAY['Riyadh', 'Jeddah', 'Dammam', 'Abha', 'Tabuk'])[1 + g % 5],
       now() - (g % 900) * interval '1 day'
FROM generate_series(1, 200000) AS g;

INSERT INTO products (name, price)
SELECT 'Product ' || g, round((5 + random() * 495)::numeric, 2)
FROM generate_series(1, 2000) AS g;

INSERT INTO orders (customer_id, status, total, created_at)
SELECT 1 + (random() * 199999)::int,
       (ARRAY['pending', 'paid', 'shipped', 'delivered', 'delivered', 'delivered'])[1 + g % 6],
       round((10 + random() * 990)::numeric, 2),
       now() - random() * interval '720 days'
FROM generate_series(1, 600000) AS g;

INSERT INTO order_items (order_id, product_id, qty, price)
SELECT 1 + (random() * 599999)::int,
       1 + (random() * 1999)::int,
       1 + (random() * 4)::int,
       round((5 + random() * 495)::numeric, 2)
FROM generate_series(1, 1500000) AS g;

CREATE INDEX order_items_order_id_idx ON order_items (order_id);
CREATE INDEX order_items_order_id_product_idx ON order_items (order_id, product_id);
CREATE INDEX orders_total_idx ON orders (total);

VACUUM ANALYZE;

CREATE ROLE shop_app LOGIN PASSWORD 'shop-app-demo';
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO shop_app;

-- The reader role, as docs/read-only.md gives it.
CREATE ROLE mirqab_reader LOGIN PASSWORD 'reader-demo';
GRANT CONNECT ON DATABASE "shop" TO mirqab_reader;
GRANT pg_read_all_stats TO mirqab_reader;
GRANT USAGE ON SCHEMA "public" TO mirqab_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA "public" TO mirqab_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA "public" GRANT SELECT ON TABLES TO mirqab_reader;
ALTER ROLE mirqab_reader SET default_transaction_read_only = on;

SELECT pg_stat_statements_reset();
