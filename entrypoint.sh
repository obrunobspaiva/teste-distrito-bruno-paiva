#!/bin/sh
set -e

# docker-compose waits for the database healthcheck before starting this
# container, so the database is reachable by the time we get here.
echo "==> Applying database migrations"
alembic upgrade head

echo "==> Starting API"
exec "$@"
