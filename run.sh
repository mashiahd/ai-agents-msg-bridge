#!/usr/bin/env bash
# Start in dev mode. ./run.sh -lan makes it reachable from the network.
set -euo pipefail
cd "$(dirname "$0")"

[ -f .env ] || { echo "no .env — copy .env.example and fill it"; exit 1; }
[ -f config.toml ] || { echo "no config.toml — copy config.toml.example"; exit 1; }
set -a; . ./.env; set +a

: "${HOST:?missing HOST in .env}"
: "${PORT:?missing PORT in .env}"

.venv/bin/alembic upgrade head
echo "dev on $HOST:$PORT"
exec .venv/bin/python app.py -dev "$@"
