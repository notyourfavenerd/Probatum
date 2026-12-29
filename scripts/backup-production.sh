#!/usr/bin/env sh
set -eu

BACKUP_DIR="${PROBATUM_BACKUP_DIR:-./backups}"
DRAIN_SECONDS="${PROBATUM_WORKER_DRAIN_SECONDS:-7200}"
mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DB_FILE="probatum-db-${STAMP}.dump"
was_stopped=0
restart_services() {
  if [ "$was_stopped" -eq 1 ]; then
    docker compose -f compose.production.yaml start worker api >/dev/null || true
  fi
}
trap restart_services EXIT INT TERM

# Mark services for restart before the first stop command so the EXIT trap also
# restores availability if API or worker shutdown fails part-way through.
was_stopped=1
# Stop API intake first, then let the worker finish its active job. The shared
# PostgreSQL queue retains all work not yet claimed by a worker.
docker compose -f compose.production.yaml stop api
docker compose -f compose.production.yaml stop --timeout "$DRAIN_SECONDS" worker

# Use pg_dump from the matching PostgreSQL 16 image; the application image does
# not need database administration binaries or credentials in command args.
docker compose -f compose.production.yaml exec -T postgres \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl' \
  > "$BACKUP_DIR/$DB_FILE"

# Snapshot local/S3 object data while API writes and workers are quiesced.
docker compose -f compose.production.yaml run --rm --no-deps api \
  python -m probatum.ops.backup --skip-database --output-dir /backups --include-object-store

DB_SHA256="$(sha256sum "$BACKUP_DIR/$DB_FILE" | awk '{print $1}')"
python - "$BACKUP_DIR" "$DB_FILE" "$DB_SHA256" "$STAMP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
db_file, db_sha, stamp = sys.argv[2:]
object_manifests = sorted(root.glob("probatum-backup-*.json"), key=lambda p: p.stat().st_mtime)
object_manifest = object_manifests[-1].name if object_manifests else None
record = {"created_at_utc": stamp, "database": {"file": db_file, "sha256": db_sha},
          "object_store_manifest": object_manifest,
          "consistency": "API intake stopped and active worker drained before database/object snapshot"}
out = root / f"probatum-backup-set-{stamp}.json"
out.write_text(json.dumps(record, indent=2), encoding="utf-8")
out.chmod(0o600)
print(out)
PY
printf '%s\n' 'Backup set created. Copy the database dump, object-store directory, and both manifests off-host.'
