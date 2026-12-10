#!/bin/bash
set -euo pipefail

TS="$(date +"%Y%m%d_%H%M")"
/usr/bin/podman run \
  --name "pgsql_bk_${TS}" \
  --network=host \
  --env-file /etc/default/backup.env \
  -e "BACKUP_FILENAME=pgsql-backup-${TS}.sql" \
  --rm \
  "{{ BACKUP_RESTORE_IMG }}" \
  python backup.py
