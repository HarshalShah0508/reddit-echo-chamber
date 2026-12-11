#!/usr/bin/env bash
# Run on the server. Backs up what cannot be rebuilt: raw data, subreddit metadata and
# the collection state files. processed/ and parquet/ are regenerated from raw/.
#
# Nightly cron entry (crontab -e):
#   30 2 * * * /home/reddit/reddit-dashboard/deploy/backup.sh >> /home/reddit/backups/backup.log 2>&1
set -euo pipefail
umask 077

DATA_DIR="${REDDIT_DATA_DIR:-$HOME/reddit-data}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
KEEP=7

mkdir -p "$BACKUP_DIR"
out="$BACKUP_DIR/reddit-data-$(date +%F).tar.gz"

# The lock makes the backup wait for a running collection instead of copying half a file.
flock "$DATA_DIR/.pipeline.lock" \
    tar -czf "$out.tmp" -C "$DATA_DIR" raw subreddit_metadata collection_state.csv collection_log.csv
mv "$out.tmp" "$out"

ls -1t "$BACKUP_DIR"/reddit-data-*.tar.gz | tail -n +$((KEEP + 1)) | xargs -r rm --
echo "$(date -Is) wrote $out"
