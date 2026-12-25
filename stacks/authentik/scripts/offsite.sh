#!/bin/sh
# Every hour: copy the backups to an S3 bucket, encrypted here first (rclone crypt).
# It only adds files. Set the bucket's own expiry rule to drop old ones.
set -u

: "${OFFSITE_PASSPHRASE:?OFFSITE_PASSPHRASE not set}" "${OFFSITE_BUCKET_PATH:?OFFSITE_BUCKET_PATH not set}"
export RCLONE_CONFIG_SEALED_TYPE=crypt
export RCLONE_CONFIG_SEALED_REMOTE="store:$OFFSITE_BUCKET_PATH"
RCLONE_CONFIG_SEALED_PASSWORD=$(rclone obscure "$OFFSITE_PASSPHRASE") || exit 1
export RCLONE_CONFIG_SEALED_PASSWORD

while :; do
  if rclone copy /backups sealed: --include 'authentik-*'; then
    echo "offsite ok: $(rclone lsf sealed: | wc -l) files there"
  else
    echo "offsite FAILED"
  fi
  sleep 3600
done
