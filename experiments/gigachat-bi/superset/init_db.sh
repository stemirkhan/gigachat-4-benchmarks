#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -v meta="$META_PASSWORD" -v reader="$READER_PASSWORD" <<'SQL'
CREATE USER superset_meta PASSWORD :'meta';
CREATE DATABASE superset OWNER superset_meta;
CREATE USER bi_reader PASSWORD :'reader';
CREATE DATABASE analytics;
REVOKE CONNECT ON DATABASE superset FROM PUBLIC;
GRANT CONNECT ON DATABASE superset TO superset_meta;
SQL
psql -v ON_ERROR_STOP=1 -U postgres -d analytics -f /fixture/seed.sql
psql -v ON_ERROR_STOP=1 -U postgres -d analytics <<'SQL'
REVOKE ALL ON DATABASE analytics FROM PUBLIC;
GRANT CONNECT ON DATABASE analytics TO bi_reader;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO bi_reader;
GRANT SELECT ON public.orders, public.payments TO bi_reader;
ALTER ROLE bi_reader SET statement_timeout = '15s';
ALTER ROLE bi_reader SET default_transaction_read_only = on;
SQL
