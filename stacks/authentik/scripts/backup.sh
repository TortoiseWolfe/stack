#!/bin/sh
# Once a day: the database and /data into /backups, kept BACKUP_KEEP_DAYS days.
# The SECRET_KEY is not in here. A restore needs it, so keep it off this server.
set -u
umask 077

dir=/backups
hour="${BACKUP_HOUR:-3}"
keep="${BACKUP_KEEP_DAYS:-14}"

take() {
  stamp=$(date +%F)
  # Write under a hidden name, so a half-written file never looks like a backup.
  pg_dump -Z 6 -f "$dir/.db" &&
    tar -czf "$dir/.data" -C /data --exclude=./backups . &&
    mv "$dir/.data" "$dir/authentik-$stamp.data.tar.gz" &&
    mv "$dir/.db" "$dir/authentik-$stamp.sql.gz" &&
    # Old files go only after a new one is safely written.
    find "$dir" -name 'authentik-*' -mtime "+$keep" -delete
}

report() {
  echo "backup ok: $(ls "$dir" | grep -c 'sql.gz$') kept, today $(stat -c %s "$dir/authentik-$(date +%F).sql.gz") bytes"
}

# "backup.sh now" takes one at once, over today's file, and exits.
if [ "${1:-}" = now ]; then
  take && report
  exit
fi

while :; do
  today="$dir/authentik-$(date +%F).sql.gz"
  if [ ! -s "$today" ]; then
    due=$([ "$(date +%-H)" -ge "$hour" ] && echo yes)
    none=$([ -z "$(find "$dir" -name 'authentik-*.sql.gz')" ] && echo yes)
    if [ -n "$due$none" ]; then
      if take; then
        report
        if [ -n "${BACKUP_PING_URL:-}" ]; then
          wget -q -T 20 -O /dev/null "$BACKUP_PING_URL" || echo "backup ping FAILED"
        fi
      else
        echo "backup FAILED"
        rm -f "$dir/.db" "$dir/.data"
      fi
    fi
  fi
  sleep 600
done
