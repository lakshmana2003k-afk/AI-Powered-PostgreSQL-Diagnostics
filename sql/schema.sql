-- Demo data for incident simulation.
CREATE TABLE IF NOT EXISTS products (
    id        serial PRIMARY KEY,
    sku       text UNIQUE NOT NULL,
    name      text NOT NULL,
    category  text NOT NULL,
    price     numeric(10, 2) NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory (
    product_id  integer NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    warehouse   text NOT NULL,
    quantity    integer NOT NULL DEFAULT 0,
    PRIMARY KEY (product_id, warehouse)
);

-- Audit trail of every cancel/terminate attempt (the API also creates this on startup).
CREATE TABLE IF NOT EXISTS diag_audit_log (
    id              bigserial PRIMARY KEY,
    at              timestamptz NOT NULL DEFAULT now(),
    operator        text        NOT NULL,
    client_ip       text,
    action          text        NOT NULL,
    dry_run         boolean     NOT NULL,
    target_pid      integer     NOT NULL,
    target_user     text,
    target_database text,
    target_app      text,
    target_query    text,
    reason          text        NOT NULL,
    outcome         text        NOT NULL,
    violations      jsonb       NOT NULL DEFAULT '[]'::jsonb,
    warnings        jsonb       NOT NULL DEFAULT '[]'::jsonb
);
