#!/bin/sh
set -eu

# API and workers share /data, so only one process updates the shared ClamAV
# database at a time. A failed update never disables fail-closed upload policy:
# if no usable database exists, clamscan reports an error and ingestion quarantines.
if [ "${PROBATUM_REQUIRE_MALWARE_SCAN:-0}" = "1" ]; then
  mkdir -p /data/clamav-db
  if command -v freshclam >/dev/null 2>&1 && command -v flock >/dev/null 2>&1; then
    if ! flock -w 300 /data/.clamav-update.lock freshclam --config-file=/etc/clamav/freshclam.conf --stdout; then
      echo "WARNING: ClamAV database update failed; uploads remain fail-closed until a usable database is available." >&2
    fi
  fi
  if [ ! -s /data/clamav-db/main.cvd ] && [ ! -s /data/clamav-db/main.cld ]; then
    echo "WARNING: no ClamAV main database is present; upload extraction will remain quarantined." >&2
  fi
fi

exec "$@"
