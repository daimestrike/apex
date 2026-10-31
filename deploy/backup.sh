#!/bin/sh
# Резервная копия базы и загруженных фото. Запуск по cron раз в сутки из папки проекта:
#   0 3 * * * cd /opt/apex && sh deploy/backup.sh >> backups/backup.log 2>&1
# Хранит 14 последних копий. Копии стоит дополнительно увозить с сервера (S3, другой диск).
set -eu
DIR="${BACKUP_DIR:-backups}"
KEEP="${BACKUP_KEEP:-14}"
STAMP=$(date +%Y%m%d-%H%M)
mkdir -p "$DIR"

docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$DIR/db-$STAMP.dump"
docker compose run --rm --no-deps -T web tar -C /app -czf - media > "$DIR/media-$STAMP.tar.gz"

ls -1t "$DIR"/db-*.dump | tail -n +$((KEEP + 1)) | xargs -r rm --
ls -1t "$DIR"/media-*.tar.gz | tail -n +$((KEEP + 1)) | xargs -r rm --
echo "$(date '+%F %T') backup ok: db-$STAMP.dump media-$STAMP.tar.gz"
