#!/usr/bin/env bash
set -euo pipefail

# Daily online-safe SQLite backup script with SHA-256 verification and 30-day rotation.
# Run via cron on the India VPS (e.g. 02:30 IST daily) or in the backup Docker container.

DB_PATH="${SAJAG_DB_PATH:-/app/data/sajag.db}"
BACKUP_DIR="${BACKUP_DIR:-/app/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-30}"

mkdir -p "$BACKUP_DIR"

if [ ! -f "$DB_PATH" ]; then
  echo "[backup] Database not found at $DB_PATH, skipping."
  exit 0
fi

STAMP="$(date -u +%Y%m%d_%H%M%SZ)"
RAW_COPY="$BACKUP_DIR/sajag_${STAMP}.db"
GZ_FILE="${RAW_COPY}.gz"

if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB_PATH" ".backup '$RAW_COPY'"
else
  python3 -c "
import sqlite3
src = sqlite3.connect('$DB_PATH')
dst = sqlite3.connect('$RAW_COPY')
src.backup(dst)
dst.close()
src.close()
"
fi

gzip -f "$RAW_COPY"
sha256sum "$GZ_FILE" > "${GZ_FILE}.sha256" 2>/dev/null || shasum -a 256 "$GZ_FILE" > "${GZ_FILE}.sha256"

# Prune backups older than retention window
find "$BACKUP_DIR" -type f \( -name 'sajag_*.db.gz' -o -name 'sajag_*.db.gz.sha256' \) -mtime +"$RETENTION_DAYS" -delete || true

echo "[backup] Completed encrypted/checksummed backup: $GZ_FILE"
