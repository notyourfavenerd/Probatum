#!/usr/bin/env sh
set -eu
# The database dump is read by this shell, so give its path on THIS machine
# (for example ./backups/probatum-db-20260101T000000Z.dump). The object backup is
# read inside the api container, so give its path there (/backups/...).
: "${PROBATUM_DB_BACKUP_FILE:?Set PROBATUM_DB_BACKUP_FILE to the database dump path on this machine, e.g. ./backups/<file>.dump}"
: "${PROBATUM_OBJECTS_BACKUP_DIR:?Set PROBATUM_OBJECTS_BACKUP_DIR to the object backup directory inside the container, e.g. /backups/<dir>}"
# Fail before stopping anything if the dump is not there.
if [ ! -s "$PROBATUM_DB_BACKUP_FILE" ]; then
  printf 'Database dump not found or empty: %s\n' "$PROBATUM_DB_BACKUP_FILE" >&2
  exit 1
fi

was_stopped=0
half_restored=0
restart_services() {
  if [ "$half_restored" -eq 1 ]; then
    printf '%s\n' 'RESTORE INCOMPLETE: the database was restored but the object store was not.' \
      'api and worker are left stopped. Fix the object backup and run this script again.' >&2
  elif [ "$was_stopped" -eq 1 ]; then
    docker compose -f compose.production.yaml start worker api >/dev/null || true
  fi
}
trap restart_services EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

was_stopped=1
docker compose -f compose.production.yaml stop api
docker compose -f compose.production.yaml stop --timeout "${PROBATUM_WORKER_DRAIN_SECONDS:-7200}" worker

# One transaction: a failed database restore leaves the current data unchanged.
docker compose -f compose.production.yaml exec -T postgres \
  sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-acl --single-transaction --exit-on-error' \
  < "$PROBATUM_DB_BACKUP_FILE"

half_restored=1
docker compose -f compose.production.yaml run --rm --no-deps api \
  python -m probatum.ops.restore --objects-backup "$PROBATUM_OBJECTS_BACKUP_DIR" \
  --object-store-root /data/probatum-objects --force
half_restored=0
printf '%s\n' 'Database and local object store restored. Services will now restart.'
