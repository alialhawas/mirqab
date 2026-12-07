#!/usr/bin/env bash
# Starts a throwaway PostgreSQL 16 for the set-up recording, loads invented shop data and runs a workload.
# Usage: media/demo-db.sh up | down
set -euo pipefail

NAME=mirqab-demo-pg
PORT=55432
HERE="$(cd "$(dirname "$0")" && pwd)"

case "${1:-up}" in
up)
    docker run -d --name "$NAME" -p "127.0.0.1:$PORT:5432" \
        -e POSTGRES_PASSWORD=demo-admin \
        -v "$HERE:/demo:ro" \
        postgres:16 \
        -c shared_preload_libraries=pg_stat_statements -c track_io_timing=on >/dev/null
    until docker exec "$NAME" pg_isready -U postgres -q; do sleep 1; done
    sleep 2
    until docker exec "$NAME" pg_isready -U postgres -q; do sleep 1; done
    docker exec "$NAME" createdb -U postgres shop
    docker exec "$NAME" psql -U postgres -d shop -v ON_ERROR_STOP=1 -q -f /demo/demo-schema.sql >/dev/null
    run() { docker exec "$NAME" pgbench -U shop_app -n -c 4 -t "$2" -f "/demo/workload/$1.sql" shop >/dev/null; }
    run orders_by_customer 600
    run pending_today 300
    run customer_by_email 400
    run order_items 1500
    run ship_order 1000
    run customer_by_id 2500
    echo "ready: postgresql://mirqab_reader:reader-demo@localhost:$PORT/shop"
    ;;
down)
    docker rm -f -v "$NAME" >/dev/null
    ;;
esac
