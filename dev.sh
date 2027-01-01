#!/bin/sh
# Starts a throwaway PostgreSQL with the demo shop in it:  ./dev.sh 17
set -e
export MSYS_NO_PATHCONV=1
v=${1:-17}; name=signoff-pg$v
docker network inspect signoff-net >/dev/null 2>&1 || docker network create signoff-net >/dev/null
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --rm --name "$name" --network signoff-net -e POSTGRES_PASSWORD=dev --tmpfs /var/lib/postgresql postgres:$v-alpine \
    -c fsync=off -c full_page_writes=off -c max_connections=300 -c max_prepared_transactions=10 >/dev/null
until docker exec "$name" psql -qAtU postgres -h 127.0.0.1 -c "select 1" >/dev/null 2>&1; do sleep 0.2; done
