#!/bin/sh
set -eu

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
backup_dir=${1:-/var/backups/alwaystous}
umask 077
mkdir -p "$backup_dir"
archive="$backup_dir/alwaystous_$(date -u +%Y%m%dT%H%M%SZ).dump"
temporary=$(mktemp "$backup_dir/.alwaystous.XXXXXXXX")
trap 'if [ -f "$temporary" ]; then rm -f -- "$temporary"; fi' EXIT
trap 'exit 1' HUP INT TERM

docker compose --project-directory "$project_dir" exec -T postgres \
    pg_dump --format=custom --username=alwaystous alwaystous > "$temporary"
docker compose --project-directory "$project_dir" exec -T postgres \
    pg_restore --file=/dev/null < "$temporary"
mv -- "$temporary" "$archive"
find "$backup_dir" -type f -name 'alwaystous_*.dump' -mtime +14 -delete
