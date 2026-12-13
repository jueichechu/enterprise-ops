-- Apply once in a dedicated PostgreSQL database as its owner.
BEGIN;
CREATE TABLE demo_control (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  enabled boolean NOT NULL DEFAULT false,
  minute timestamptz NOT NULL DEFAULT date_trunc('minute', now()),
  requests integer NOT NULL DEFAULT 0,
  minute_limit integer NOT NULL DEFAULT 120 CHECK (minute_limit BETWEEN 0 AND 1000),
  day date NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')::date,
  actions integer NOT NULL DEFAULT 0,
  daily_limit integer NOT NULL DEFAULT 500 CHECK (daily_limit BETWEEN 0 AND 10000)
);
INSERT INTO demo_control DEFAULT VALUES;
CREATE TABLE demo_visits (
  digest text PRIMARY KEY,
  expires timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
  minute timestamptz NOT NULL DEFAULT date_trunc('minute', now()),
  requests integer NOT NULL DEFAULT 1,
  snapshot jsonb NOT NULL
);
CREATE INDEX demo_expiration ON demo_visits (expires);
COMMIT;

-- Grant only these rights to a separate application login.
CREATE ROLE enterpriseops_visitor NOLOGIN;
GRANT SELECT, INSERT, UPDATE, DELETE ON demo_visits TO enterpriseops_visitor;
GRANT SELECT, UPDATE (requests, actions, minute, day) ON demo_control TO enterpriseops_visitor;
