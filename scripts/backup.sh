#!/bin/sh
# Nightly database backup, kept for 14 days. Run from the repo folder, e.g. in cron:
#   15 3 * * * cd /path/to/active-home-assistant && ./scripts/backup.sh >> backups/backup.log 2>&1
# Restore: gunzip -c backups/assistant-YYYY-MM-DD.sql.gz | docker compose exec -T db psql -U assistant assistant
set -eu
mkdir -p backups
umask 077  # backups contain your task list; keep them private
file="backups/assistant-$(date +%F).sql.gz"
docker compose exec -T db pg_dump -U assistant assistant | gzip > "$file.tmp"
mv "$file.tmp" "$file"
find backups -name 'assistant-*.sql.gz' -mtime +14 -delete
echo "$(date -Is) wrote $file"
