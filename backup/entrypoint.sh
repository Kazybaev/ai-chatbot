#!/bin/bash
set -euo pipefail

# Default schedule: every day at 03:00 (container local time = $TZ).
SCHEDULE="${BACKUP_SCHEDULE:-0 3 * * *}"

# Render crontab. Cron in Alpine's dcron reads /etc/crontabs/root.
# We `export` env into the cron child via a small wrapper because cron
# strips the environment otherwise.
cat > /usr/local/bin/run-backup-wrapper.sh <<'WRAPPER'
#!/bin/bash
set -e
# Load env from /env-snapshot.sh, written at container start so cron jobs
# see the same variables the parent process saw.
[ -f /env-snapshot.sh ] && . /env-snapshot.sh
exec /usr/local/bin/backup.sh
WRAPPER
chmod +x /usr/local/bin/run-backup-wrapper.sh

# Snapshot env vars the backup script needs.
{
    echo "export TZ='${TZ:-UTC}'"
    echo "export RETENTION_DAYS='${RETENTION_DAYS:-14}'"
    echo "export CHATWOOT_POSTGRES_HOST='${CHATWOOT_POSTGRES_HOST:-chatwoot-postgres}'"
    echo "export CHATWOOT_POSTGRES_USER='${CHATWOOT_POSTGRES_USER:-chatwoot}'"
    echo "export CHATWOOT_POSTGRES_DB='${CHATWOOT_POSTGRES_DB:-chatwoot}'"
    echo "export CHATWOOT_POSTGRES_PASSWORD='${CHATWOOT_POSTGRES_PASSWORD:-}'"
    echo "export EVOLUTION_POSTGRES_HOST='${EVOLUTION_POSTGRES_HOST:-evolution-postgres}'"
    echo "export EVOLUTION_POSTGRES_USER='${EVOLUTION_POSTGRES_USER:-evolution}'"
    echo "export EVOLUTION_POSTGRES_DB='${EVOLUTION_POSTGRES_DB:-evolution}'"
    echo "export EVOLUTION_POSTGRES_PASSWORD='${EVOLUTION_POSTGRES_PASSWORD:-}'"
} > /env-snapshot.sh
chmod 600 /env-snapshot.sh

# Cron jobs go straight to PID 1's stdout/stderr so `docker logs` sees them
# without a separate tail process (which would race PID-1 signal handling).
echo "${SCHEDULE} /usr/local/bin/run-backup-wrapper.sh > /proc/1/fd/1 2> /proc/1/fd/2" > /etc/crontabs/root

echo "[entrypoint] schedule: ${SCHEDULE}  TZ=${TZ:-UTC}  retention=${RETENTION_DAYS:-14}d"

# Optional immediate run (useful for first install / manual `docker compose run`).
if [ "${RUN_ON_START:-0}" = "1" ]; then
    echo "[entrypoint] RUN_ON_START=1 — running backup now"
    /usr/local/bin/run-backup-wrapper.sh || echo "[entrypoint] initial backup FAILED (continuing to cron loop)"
fi

# busybox crond -f: foreground, -l 8: verbose, -L -: log to stderr.
# (busybox is in the alpine base image; dcron is not installed precisely
# because it crashes here.)
exec /usr/sbin/crond -f -l 8 -L -
