#!/bin/bash
# Snapshot Chatwoot + Evolution Postgres dumps and tar of volume contents
# into /backups/<timestamp>/, then prune snapshots older than RETENTION_DAYS.
#
# Run by cron via run-backup-wrapper.sh; also runnable directly for ad-hoc
# backups: `docker compose run --rm backup /usr/local/bin/backup.sh`.

set -uo pipefail

TS=$(date +%Y%m%d_%H%M%S)
BACKUP_ROOT="/backups"
DEST="${BACKUP_ROOT}/${TS}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

log() { echo "[$(date -Iseconds)] $*"; }
fail() { log "ERROR: $*"; ERRORS=$((ERRORS+1)); }

ERRORS=0
mkdir -p "$DEST"
log "=== Starting backup → $DEST ==="

# --- Chatwoot Postgres ---------------------------------------------------
if [ -n "${CHATWOOT_POSTGRES_PASSWORD:-}" ]; then
    log "Dumping chatwoot postgres (${CHATWOOT_POSTGRES_HOST}/${CHATWOOT_POSTGRES_DB})..."
    if PGPASSWORD="$CHATWOOT_POSTGRES_PASSWORD" pg_dump \
            -h "$CHATWOOT_POSTGRES_HOST" \
            -U "$CHATWOOT_POSTGRES_USER" \
            -d "$CHATWOOT_POSTGRES_DB" \
            --format=custom --compress=9 \
            -f "$DEST/chatwoot-postgres.dump"; then
        log "  ok  $(du -h "$DEST/chatwoot-postgres.dump" | cut -f1)"
    else
        fail "chatwoot pg_dump failed"
    fi
else
    fail "CHATWOOT_POSTGRES_PASSWORD not set — skipping chatwoot dump"
fi

# --- Evolution Postgres --------------------------------------------------
if [ -n "${EVOLUTION_POSTGRES_PASSWORD:-}" ]; then
    log "Dumping evolution postgres (${EVOLUTION_POSTGRES_HOST}/${EVOLUTION_POSTGRES_DB})..."
    if PGPASSWORD="$EVOLUTION_POSTGRES_PASSWORD" pg_dump \
            -h "$EVOLUTION_POSTGRES_HOST" \
            -U "$EVOLUTION_POSTGRES_USER" \
            -d "$EVOLUTION_POSTGRES_DB" \
            --format=custom --compress=9 \
            -f "$DEST/evolution-postgres.dump"; then
        log "  ok  $(du -h "$DEST/evolution-postgres.dump" | cut -f1)"
    else
        fail "evolution pg_dump failed"
    fi
else
    fail "EVOLUTION_POSTGRES_PASSWORD not set — skipping evolution dump"
fi

# --- FastAPI SQLite (consistent snapshot, not a raw file copy) -----------
# state.sqlite runs in WAL mode and is written by the live connector;
# tar-ing it mid-write can capture a torn (unrestorable) copy. sqlite3's
# `.backup` uses the online-backup API and produces a consistent single-
# file snapshot. Requires the volume mounted read-WRITE: a WAL reader
# needs to touch the -shm file next to the DB.
FASTAPI_DB="/volumes/fastapi_data/state.sqlite"
if [ -f "$FASTAPI_DB" ]; then
    log "Snapshotting fastapi sqlite..."
    if sqlite3 "$FASTAPI_DB" ".backup '$DEST/fastapi-state.sqlite'"; then
        gzip -9 "$DEST/fastapi-state.sqlite"
        log "  ok  $(du -h "$DEST/fastapi-state.sqlite.gz" | cut -f1)"
    else
        fail "sqlite3 .backup of fastapi state failed"
    fi
fi

# --- Volumes (read-only mounts under /volumes/<name>) -------------------
# Each volume is mounted by docker-compose. Missing mount = silently skip;
# this lets you disable a volume backup by removing the mount.
# fastapi_data is skipped here — its only payload is state.sqlite, already
# snapshotted consistently above; a raw tar of the live WAL files would
# just be a second, possibly-torn copy that confuses restores.
for vol_path in /volumes/*/; do
    [ -d "$vol_path" ] || continue
    name=$(basename "$vol_path")
    [ "$name" = "fastapi_data" ] && continue
    log "Archiving volume $name..."
    if tar -czf "$DEST/${name}.tar.gz" -C "$vol_path" . 2>/dev/null; then
        log "  ok  $(du -h "$DEST/${name}.tar.gz" | cut -f1)"
    else
        fail "tar of $name failed"
    fi
done

# --- Manifest -----------------------------------------------------------
{
    echo "timestamp: $TS"
    echo "errors: $ERRORS"
    echo ""
    echo "files:"
    cd "$DEST" && ls -lh | tail -n +2
} > "$DEST/MANIFEST.txt"

# --- Rotation -----------------------------------------------------------
log "Pruning backups older than ${RETENTION_DAYS} days..."
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime "+${RETENTION_DAYS}" \
    -exec rm -rf {} + 2>/dev/null || true

REMAINING=$(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d | wc -l)
TOTAL_SIZE=$(du -sh "$BACKUP_ROOT" 2>/dev/null | cut -f1)
log "=== Done: ${ERRORS} error(s), ${REMAINING} snapshot(s), total ${TOTAL_SIZE} ==="

exit "$ERRORS"
