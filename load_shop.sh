#!/bin/sh
# Makes a fresh database with the demo shop and pg-signoff in it:  ./load_shop.sh 17 shop
set -e
export MSYS_NO_PATHCONV=1
name=signoff-pg${1:-17}; db=${2:-shop}
docker exec "$name" psql -qU postgres -c "drop database if exists $db with (force)" -c "create database $db" 2>/dev/null
docker exec "$name" psql -qU postgres -c "do \$\$ begin create role signoff_server login password 's'; create role signoff_agent login password 'a'; exception when duplicate_object then null; end \$\$"
cat demo/shop.sql src/pg_signoff/schema.sql demo/grants.sql | docker exec -i "$name" psql -v ON_ERROR_STOP=1 -qAtU postgres -d "$db" >/dev/null
