FROM alpine:3.20

# Alpine's busybox already provides `crond`; dcron would also provide it
# but misbehaves in docker (setpgid errors, exits, container restart loop).
# Stick with busybox crond.
RUN apk add --no-cache \
        bash \
        postgresql16-client \
        sqlite \
        tar \
        gzip \
        findutils \
        tzdata \
    && rm -rf /var/cache/apk/*

COPY backup.sh /usr/local/bin/backup.sh
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/backup.sh /usr/local/bin/entrypoint.sh

# Cron writes its schedule here; entrypoint regenerates it on each start
# so SCHEDULE can be overridden via env without rebuilding the image.
RUN mkdir -p /etc/crontabs /var/log /backups

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
