#!/bin/sh
set -eu

if [ "${RUN_MIGRATIONS:-false}" = "true" ]; then
    echo "[entrypoint] Menjalankan migrasi database Alembic (upgrade head)..."
    alembic upgrade head
fi

exec "$@"
