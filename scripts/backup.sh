#!/bin/sh
# Nightly database backup, kept for 14 days. Run from the repo folder, e.g. in cron:
#   15 3 * * * cd /path/to/active-home-assistant && mkdir -p backups && ./scripts/backup.sh >> backups/backup.log 2>&1
# To put one back, see "Back up" in README.md. Never into the database in use: that changes nothing.
set -eu
mkdir -p backups
umask 077  # backups contain your task list; keep them private
file="backups/assistant-$(date +%F).sql.gz"
trap 'rm -f "$file.dump" "$file.tmp"' EXIT
# Not straight into gzip: that would hide a dump that failed.
docker compose exec -T db pg_dump -U assistant assistant > "$file.dump"
if ! grep -q '^COPY public.tasks ' "$file.dump"; then
    echo "Not backed up: this database doesn't have the assistant's tables. Is it the right Docker project?" >&2
    exit 1
fi
gzip -c "$file.dump" > "$file.tmp"
mv "$file.tmp" "$file"
find backups -name 'assistant-*.sql.gz' -mtime +14 -delete
echo "$(date) wrote $file"
