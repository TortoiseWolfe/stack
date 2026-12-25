#!/bin/sh
# Provisioning for a Nextcloud stack deploy. Runs as www-data so nothing it
# writes is unreadable by the server that has to serve it.
set -eu

log() { printf '[init] %s\n' "$*"; }
die() { printf '[init] %s\n' "$*" >&2; exit 1; }

cd /var/www/html
occ() { php occ "$@"; }

# `occ config:app:set --lazy` asks "Confirm this action by typing 'yes'" and, with
# no answer, prints "Aborted." and exits non-zero -- which under `set -e` kills the
# deploy. --no-interaction does NOT help: it returns the question's default, which
# is no. So the confirmation has to be answered explicitly.
#
# Then verify, because this is a setting whose whole failure mode is looking
# applied while not being read: a lazy key written non-lazily is silently invisible
# to a reader that asks for it lazily. See the long note at the STT timeouts below.
occ_set_lazy() { # app key value
  printf 'yes\n' | occ config:app:set "$1" "$2" --value="$3" --lazy >/dev/null 2>&1 || true
  # Assert the FLAG, not the presence of the key. `config:app:get` succeeds just
  # as happily on the non-lazy row this function exists to prevent, so checking
  # that the key exists would pass in exactly the broken case. --details is the
  # only output that carries the flag. Its JSON also carries the value, so it is
  # matched against, never printed.
  occ config:app:get "$1" "$2" --details --output=json 2>/dev/null \
    | grep -q '"lazy":true' \
    || die "$1/$2 is still stored non-lazy; the app reads it lazily and will ignore it"
}

TALK_ENABLED="${TALK_ENABLED:-true}"
SMTP_HOST="${SMTP_HOST:-smtp.resend.com}"
SMTP_PORT="${SMTP_PORT:-587}"
SMTP_USER="${SMTP_USER:-resend}"
MAIL_FROM="${MAIL_FROM:-no-reply}"
TURN_PORT="${TURN_PORT:-3478}"
ADMIN_ACCOUNTS="${ADMIN_ACCOUNTS:-}"
MEMBER_ACCOUNTS="${MEMBER_ACCOUNTS:-}"
EXTRA_APPS="${EXTRA_APPS:-}"
case "$TALK_ENABLED" in true|false) ;; *) die "TALK_ENABLED must be true or false" ;; esac

# Nextcloud builds the sender as <from>@<domain>, so a full address here yields
# no-reply@x@x and every message is silently dropped.
case "$MAIL_FROM" in *@*) die "MAIL_FROM is the local part only, got '$MAIL_FROM'" ;; esac

[ "$ADMIN_USER" != admin ] || die "ADMIN_USER must not be the built-in 'admin'"

if [ "$TALK_ENABLED" = true ]; then
  printf '%s' "$TURN_HOST" | grep -Eq '^[A-Za-z0-9.-]+$' || die "TURN_HOST must be a hostname, got '$TURN_HOST'"
  printf '%s' "$TURN_SECRET" | grep -Eq '^[A-Za-z0-9]+$' || die "TURN_SECRET must be alphanumeric"
fi

# Object storage is optional; a partial set is not. Nextcloud reads
# OBJECTSTORE_S3_* only at first install, so whatever it picks is permanent for
# the instance and an incomplete set installs to a local volume without error.
S3_BUCKET="${S3_BUCKET:-}"
if [ -n "$S3_BUCKET" ]; then
  [ -n "${S3_HOST:-}" ]   || die "S3_BUCKET is set but S3_HOST is not"
  [ -n "${S3_KEY:-}" ]    || die "S3_BUCKET is set but S3_KEY is not"
  [ -n "${S3_SECRET:-}" ] || die "S3_BUCKET is set but S3_SECRET is not"
fi

# Swarm ignores depends_on, so the app container may still be installing.
log "waiting for Nextcloud to finish installing"
i=0
until occ status 2>/dev/null | grep -q "installed: true"; do
  i=$((i + 1))
  [ "$i" -le 90 ] || die "Nextcloud never reported installed after 15 minutes"
  sleep 10
done

# Report what the install actually chose, not what was asked for. Passing the
# variables is not proof they took, and this is the last moment the difference is
# cheap to fix.
if occ config:system:get objectstore >/dev/null 2>&1; then
  if [ -z "$S3_BUCKET" ]; then
    die "instance installed on object storage but S3_BUCKET is unset; the environment does not match the instance"
  fi
  # Which bucket, not just whether there is one. This cluster hosts both
  # `nextcloud` and `nextcloud-cd`; a presence check calls the wrong one healthy.
  got="$(occ config:system:get objectstore arguments bucket 2>/dev/null || true)"
  [ "$got" = "$S3_BUCKET" ] || die "S3_BUCKET=$S3_BUCKET was requested but the instance installed against bucket '${got:-unknown}'"
  log "primary storage: object store, bucket $S3_BUCKET"
elif [ -n "$S3_BUCKET" ]; then
  die "S3_BUCKET=$S3_BUCKET was requested but the instance installed on a local volume; rebuild from empty volumes"
else
  log "primary storage: local volume. Set S3_BUCKET/S3_HOST/S3_KEY/S3_SECRET to use object storage; honoured at first install only, so changing it later is a data migration."
fi

# The discovery prime below goes through the public hostname, so this waits on
# Traefik, DNS and the certificate as much as on Collabora.
log "waiting for Collabora discovery via https://$DOMAIN"
i=0
until [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$DOMAIN/hosting/discovery")" = 200 ]; do
  i=$((i + 1))
  [ "$i" -le 60 ] || die "/hosting/discovery never answered; Office would 500 on every document open"
  sleep 10
done

log "configuring mail: $SMTP_USER@$SMTP_HOST:$SMTP_PORT, from $MAIL_FROM@$MAIL_DOMAIN"
occ config:system:set mail_smtpmode --value=smtp >/dev/null
occ config:system:set mail_smtphost --value="$SMTP_HOST" >/dev/null
occ config:system:set mail_smtpport --value="$SMTP_PORT" --type=integer >/dev/null
occ config:system:set mail_smtpsecure --value=tls >/dev/null
occ config:system:set mail_smtpauth --value=true --type=boolean >/dev/null
occ config:system:set mail_smtpname --value="$SMTP_USER" >/dev/null
occ config:system:set mail_smtppassword --value="$SMTP_PASSWORD" >/dev/null
occ config:system:set mail_from_address --value="$MAIL_FROM" >/dev/null
occ config:system:set mail_domain --value="$MAIL_DOMAIN" >/dev/null

# Audit logging that actually records something.
#
# `admin_audit` was enabled on production from 2026-08-20 and its log file was ZERO BYTES
# on 2026-09-01, having never been written to. Enabling the app is not enough, and the
# combination that makes it silent is not obvious:
#
#   Actions/Action.php calls $logger->info(). Log.php falls back to
#   getValue('loglevel', ILogger::WARN), and INFO (1) is below WARN (2), so every audit
#   entry is discarded before it reaches the file.
#
# So the app reports enabled, the file exists, and nothing is ever recorded. That is worse
# than having no audit log, because it reads as coverage. It cost us the answer to "who
# created these accounts" on 2026-09-01, which had to be reconstructed from git history.
#
# `log.condition.matches` lowers the threshold for ONE app rather than globally: Action.php
# passes ['app' => 'admin_audit'] as context and Log.php matches on exactly that key, so
# the rest of the instance stays at WARN and nextcloud.log does not fill with INFO noise.
#
# Rotation needs no setting: admin_audit's own Rotate job defaults log_rotate_size to 100MB.
occ config:system:set log_type_audit --value=file >/dev/null
occ config:system:set logfile_audit --value=/var/www/html/data/audit.log >/dev/null
occ config:system:set log.condition matches 0 apps 0 --value=admin_audit >/dev/null
occ config:system:set log.condition matches 0 loglevel --value=1 --type=integer >/dev/null

# Heavy daily jobs (previews, file scans, cleanups) otherwise run whenever cron
# happens to fire, including the middle of a workday. Nextcloud takes a START
# HOUR IN UTC and works forward four hours from it.
#
# 8 UTC is 4am Eastern, and it is chosen to sit AFTER the 3am-Eastern (07:00 UTC)
# off-site backup rather than on top of it -- both are I/O-heavy and prod is a
# single node whose object store shares a block volume with the database.
occ config:system:set maintenance_window_start --value="${MAINTENANCE_WINDOW_START:-8}" --type=integer >/dev/null

# Indices ship with app updates but are never added automatically, because on a
# large table the ALTER can take minutes. Ours are small and this is idempotent:
# it adds only what is missing and is a no-op once they exist. Running it here,
# during a deploy, is the whole point -- it happens in the window we already
# accept downtime in rather than being a surprise later.
# Production: no index change in the card 113 release. Adding indices is a database change and goes to Jonathan first.

# TRUSTED_PROXIES IS SPACE-SEPARATED, AND COMMAS FAIL SILENTLY. The official
# image builds the array itself:
#
#   $CONFIG['trusted_proxies'] = array_filter(array_map('trim', explode(' ', $tp)));
#
# so "10.0.0.0/8,172.16.0.0/12" is ONE element matching no proxy. Proxy trust is
# then simply off: REMOTE_ADDR is Traefik for every request, and rate limiting,
# brute-force protection and every logged client IP are wrong. Measured on
# production 2026-09-08 as three CIDRs in a single 39-character entry.
#
# THERE IS DELIBERATELY NO CHECK HERE, and the reason is worth writing down.
# reverse-proxy.config.php is a STATIC file in the image that calls
# getenv('TRUSTED_PROXIES') at runtime, so the effective value depends on which
# container is asking. The app service has the variable; this one does not. A
# check here therefore reads a different, staler value than the web server uses
# -- it crash-looped staging on 2026-09-08 while the app's own value was already
# correct. The assertion has to run against the app container, not here.

# Nextcloud seeds every NEW account with a sample contact on first login, so Contacts is
# not an empty screen that reads as broken. The stock card is "Leon Green, Manager at
# Company" -- a plausible-looking fake PERSON, which in a co-op member's address book reads
# like somebody they are supposed to know. The give-aways (123 Street Street,
# leon@example.com, +999999999999) only show once the card is opened.
#
# So the sample stays ON, but the card is ours: an obviously-not-a-person contact for the
# co-op itself, which teaches the same thing and is actually useful to have.
occ config:app:set dav createExampleContact --value=yes >/dev/null

# The sample EVENT stays off: there is no replacement designed for it, and the stock one has
# the same fake-data problem with nothing better to put in its place.
occ config:app:set dav createExampleEvent --value=no >/dev/null

# --lazy IS LOAD-BEARING ON EVERY LINE THAT HAS IT. A key written non-lazily but
# READ with `lazy: true` is not found, and the reader silently gets its default.
# Nothing errors. `occ config:app:get` prints the value you set, the database
# holds it, and the app never sees it -- so the setting reads as applied from
# every angle except the only one that matters.
#
# `occ config:app:set` writes non-lazy unless told otherwise; integration_openai's
# admin panel writes lazy. So a value set here and a value set in the UI are not
# the same row, and only the UI's version is ever read.
#
# Measured on production 2026-09-08, after an ops meeting was lost:
#
#   key                    stored   read     effect
#   url                    non-lazy non-lazy OK, which is why requests DID reach stt-proxy
#   stt_url                non-lazy LAZY     ignored -> sttOverrideEnabled() false
#   request_timeout        non-lazy LAZY     ignored -> 240 s (OPENAI_DEFAULT_REQUEST_TIMEOUT)
#   default_stt_model_id   non-lazy LAZY     ignored -> upstream's default model
#
# Because stt_url was invisible, the STT branch was never taken, so the correctly
# stored stt_request_timeout was never consulted either. Every transcription died
# at exactly 240 s with "0 bytes received" while stt-proxy was still working.
# An earlier comment here blamed the wrong setting; the setting was fine and the
# write was wrong.
#
# The rule: match --lazy to how the app reads the key. Check before adding one:
#   grep -r "APP_ID, 'the_key'" custom_apps/<app>/lib/ | grep 'lazy: true'
#
# whisper-base on CPU took 7 minutes for a 1-hour recording. Two hours is the
# planning ceiling, so 4 hours of headroom is deliberate rather than arbitrary.
occ_set_lazy integration_openai stt_request_timeout "${STT_REQUEST_TIMEOUT:-14400}"
occ_set_lazy integration_openai request_timeout "${STT_REQUEST_TIMEOUT:-14400}"

# The card itself lives in appdata (dav/defaultContact/defaultContact.vcf) with
# `hasCustomDefaultContact` in appconfig, so it survives ordinary redeploys. It is NOT
# re-applied here: doing so needs an authenticated HTTP PUT, and on a cold rebuild the
# public URL may not have a certificate yet, which would make this step fail for a reason
# unrelated to what it is doing. A rebuild from empty volumes therefore falls back to Leon
# Green, which is wrong but not broken. Re-apply with:
#
#   curl -u "$ADMIN_USER:$ADMIN_PASSWORD" -X PUT \
#     "https://$DOMAIN/apps/dav/api/defaultcontact/contact" \
#     -H 'Content-Type: application/json' \
#     --data "{\"contactData\": \"$(sed -z 's/\n/\\n/g' files/defaultContact.vcf)\"}"
#
# That file is stacks/nextcloud/files/defaultContact.vcf in this repo. It is the
# card's content and nothing applies it automatically, for the reason above --
# so it is an input to the command here, not dead weight.
#
# Verify by creating an account, logging in once (the address book is created on FIRST
# LOGIN, not at creation -- checking straight after `user:add` shows no addressbooks and
# proves nothing), then exporting:
#   /remote.php/dav/addressbooks/users/<uid>/contacts/?export

apps="richdocuments whiteboard deck calendar contacts mail quota_warning admin_audit suspicious_login admincockpit firstrunwizard twofactor_totp twofactor_backupcodes $EXTRA_APPS"
if [ "$TALK_ENABLED" = true ]; then apps="spreed $apps"; fi
for app in $apps; do
  occ app:install "$app" >/dev/null 2>&1 || true
  occ app:enable "$app" >/dev/null || die "could not enable $app"
done
log "enabled: $apps"

# Preliminary upstream, so admins only.
occ app:enable admincockpit --groups admin >/dev/null

# Runs Collabora as PHP inside this container, which the collabora service
# replaces. Leaving both enabled costs memory and serves nothing.
occ app:disable richdocumentscode >/dev/null 2>&1 || true

occ config:app:set richdocuments wopi_url --value="https://$DOMAIN" >/dev/null
occ config:app:set richdocuments public_wopi_url --value="https://$DOMAIN" >/dev/null
occ config:app:set richdocuments disable_certificate_verification --value="" >/dev/null

# Without this the cache is only filled by a background job and every document
# open returns 500 until it runs.
php -r '
require_once "/var/www/html/lib/base.php";
OC_App::loadApp("richdocuments");
$s = OC::$server->get(OCA\Richdocuments\Service\DiscoveryService::class);
$s->resetCache();
$r = $s->fetch();
if (!simplexml_load_string($r)) { fwrite(STDERR, "discovery did not parse\n"); exit(1); }
fwrite(STDERR, sprintf("[init] discovery primed, %d bytes\n", strlen($r)));
'

occ config:app:set whiteboard collabBackendUrl --value="https://$DOMAIN/whiteboard" >/dev/null
occ config:app:set whiteboard jwt_secret_key --value="$JWT_SECRET" >/dev/null

if [ "$TALK_ENABLED" = true ]; then
  occ config:app:set spreed stun_servers --value "[\"$TURN_HOST:$TURN_PORT\"]" >/dev/null
  occ config:app:set spreed turn_servers --value \
    "[{\"schemes\":\"turn\",\"server\":\"$TURN_HOST:$TURN_PORT\",\"secret\":\"$TURN_SECRET\",\"protocols\":\"udp,tcp\"}]" >/dev/null
  occ config:app:set spreed signaling_servers --value \
    "{\"servers\":[{\"server\":\"https://$TALK_HOST\",\"verify\":true}],\"secret\":\"$SIGNALING_SECRET\"}" >/dev/null
  log "talk: relay $TURN_HOST:$TURN_PORT, signaling https://$TALK_HOST"

  # Call recording, and the transcript that is the point of it.
  #
  # Talk turns a finished recording into a transcript BY ITSELF once any
  # transcription provider is registered -- see RecordingService, which reads
  # call_recording_transcription === 'yes'. So there is no transcription logic
  # here: make the two backends reachable, register the provider, set the flag.
  #
  # isRecordingEnabled() also wants signaling mode != internal, which the block
  # above has just satisfied.
  if [ "${RECORDING_ENABLED:-true}" = true ] && [ -n "$RECORDING_SECRET" ]; then
    occ config:app:set spreed recording_servers --value \
      "{\"servers\":[{\"server\":\"${RECORDING_URL:-http://talk-recording:1234}\",\"verify\":false}],\"secret\":\"$RECORDING_SECRET\"}" >/dev/null
    occ config:app:set spreed call_recording --value yes >/dev/null
    occ config:app:set spreed call_recording_transcription --value yes >/dev/null
    log "talk: recording ${RECORDING_URL:-http://talk-recording:1234}, auto-transcribe on"

    # The speech-to-text provider, registered through a manual-install daemon.
    # NOT docker-install: that hands a container the Docker socket on a host that
    # is not ours, and AppAPI's own help calls it deprecated and scheduled for
    # removal in Nextcloud 35.
    #
    # Any docker-install daemon here is debris -- one was registered by hand on
    # production 2026-08-29 pointing at a container that never existed, which
    # logged an error on every admin visit to /settings/apps and would have made
    # this registration fail for an unrelated reason.
    # OUTSIDE the STT_SECRET guard on purpose. Nested inside it, this never ran
    # once stt_whisper2 defaulted to 0 replicas, so the stale daemon survived a
    # deploy that was supposed to remove it (measured on production 2026-08-30).
    for d in $(occ app_api:daemon:list 2>/dev/null | awk -F'|' '$5 ~ /docker-install/ {gsub(/ /,"",$3); print $3}'); do
      occ app_api:daemon:unregister "$d" >/dev/null 2>&1 \
        && log "removed stale docker-install daemon '$d'" || true
    done

    if [ -n "$STT_SECRET" ]; then
      if ! occ app_api:daemon:list 2>/dev/null | grep -q manual_install; then
        occ app_api:daemon:register manual_install "Manual Install" manual-install \
          http "${STT_HOST:-stt-whisper2}:${STT_PORT:-9030}" "https://$DOMAIN" >/dev/null \
          && log "registered manual_install deploy daemon"
      fi
      if occ app_api:app:list 2>/dev/null | grep -q stt_whisper2; then
        log "stt_whisper2 already registered"
      else
        # Not unregister-then-register: that would drop the downloaded models.
        occ app_api:app:register stt_whisper2 manual_install --json-info \
          "{\"id\":\"stt_whisper2\",\"name\":\"Local Whisper Speech To Text\",\"daemon_config_name\":\"manual_install\",\"version\":\"${STT_VERSION:-2.5.0}\",\"secret\":\"$STT_SECRET\",\"host\":\"${STT_HOST:-stt-whisper2}\",\"port\":${STT_PORT:-9030},\"scopes\":[\"AI_PROVIDERS\"],\"system\":true}" \
          --wait-finish >/dev/null 2>&1 \
          && log "registered stt_whisper2 speech-to-text provider" \
          || log "WARN stt_whisper2 registration failed -- is it up on ${STT_HOST:-stt-whisper2}:${STT_PORT:-9030}?"
      fi
      occ app:enable stt_whisper2 >/dev/null 2>&1 || true
    fi

    # LocalAI (whisper.cpp) as the transcription provider, reached through
    # integration_openai. Measured on staging 2026-08-29 against one 8.33s
    # sample, same node, same 2-core cap:
    #
    #   stt_whisper2 large-v3        460.8s  55x real time  OOM-killed at 5G
    #   stt_whisper2 large-v3-turbo  233.9s  28x
    #   LocalAI small-en-q5_1        261.3s  31x
    #   LocalAI base-en-q5_1          64.3s  7.7x
    #
    # At MATCHED accuracy the two engines are within ~10% of each other, so this
    # is not a speed win. It is a footprint win: 0.3 GB image and ~0.2 GB idle,
    # against 16.3 GB of CUDA libraries and a 3.87 GB peak on a host with no GPU.
    # Both stay registered; the preference below is one config value, so swapping
    # engines is a config change rather than a redeploy.
    if [ "${LOCALAI_ENABLED:-true}" = true ]; then
      # `|| true` is load-bearing under `set -eu`: app:install is NOT idempotent
      # and errors when the app is already present, which aborted the whole
      # script on production 2026-08-30 -- silently, because the failure was
      # redirected to /dev/null. Same guard the app loop above uses.
      occ app:install integration_openai >/dev/null 2>&1 || true
      occ app:enable integration_openai >/dev/null 2>&1 || true
      # Speaker-labelled transcripts need a patch to integration_openai. It is
      # keyed to one exact upstream file; any other version stays unpatched and
      # transcripts come out as plain text.
      _app=custom_apps/integration_openai
      if grep -q formatSpeakerTurns "$_app/lib/Service/OpenAiAPIService.php"; then
        log "speaker patch already applied"
      elif [ "$(sha256sum "$_app/lib/Service/OpenAiAPIService.php" | cut -d' ' -f1)" = 27616b5967dceee63411249fb94e4044370c0dac2c301bb89b2110d237aaac59 ]; then
        patch -p1 -d "$_app" --fuzz=0 --no-backup-if-mismatch < /speaker-turns.patch >/dev/null || die "speaker patch failed to apply"
        occ app:disable integration_openai >/dev/null
        occ app:enable integration_openai >/dev/null
        log "speaker patch applied"
      else
        log "WARN integration_openai is not the version the speaker patch targets; transcripts will have no speaker labels"
      fi
      # A patched app never matches the release signature, so Nextcloud's check
      # for it can only fail. Check a copy with the patch taken back out instead.
      # Only a clean copy sets the signature aside (which stops Nextcloud's check
      # for this app and clears the old warning); anything else keeps the
      # signature in place so Nextcloud goes on flagging the app.
      if grep -q formatSpeakerTurns "$_app/lib/Service/OpenAiAPIService.php"; then
        _sig="$_app/appinfo/signature.json"
        _released="$_app/appinfo/signature.released.json"
        _copy=$(mktemp -d)
        cp -a "$_app/." "$_copy/"
        if { [ -f "$_copy/appinfo/signature.json" ] \
              || mv "$_copy/appinfo/signature.released.json" "$_copy/appinfo/signature.json"; } \
          && rm -f "$_copy/appinfo/signature.released.json" \
          && patch -R -p1 -d "$_copy" --fuzz=0 --no-backup-if-mismatch < /speaker-turns.patch >/dev/null \
          && occ integrity:check-app integration_openai --path="$_copy"; then
          [ ! -f "$_sig" ] || mv "$_sig" "$_released"
          log "patched app verified: the signed release plus our speaker patch, nothing else"
        else
          [ -f "$_sig" ] || [ ! -f "$_released" ] || mv "$_released" "$_sig"
          occ integrity:check-app integration_openai >/dev/null || true
          log "WARN integration_openai is not the signed release plus our speaker patch; check it by hand"
        fi
        rm -rf "$_copy"
      fi
      occ config:app:set integration_openai url --value="${LOCALAI_URL:-http://localai:8080/v1}" >/dev/null
      # Point STT at the prompt-injecting proxy, not LocalAI directly. Without
      # the prompt, base-en garbled the co-op's own name on three runs of four.
      occ_set_lazy integration_openai stt_url "${LOCALAI_STT_URL:-http://stt-proxy:9040/v1}"
      occ_set_lazy integration_openai default_stt_model_id "${LOCALAI_STT_MODEL:-whisper-base-en-q5_1}"
      occ config:app:set integration_openai stt_provider_enabled --value=1 >/dev/null
      occ_set_lazy integration_openai service_name "LocalAI (self-hosted)"
      log "transcription provider: LocalAI ${LOCALAI_STT_MODEL:-whisper-base-en-q5_1} at ${LOCALAI_URL:-http://localai:8080/v1}"

      # integration_openai 6 builds one provider per service and model, and the
      # model it uses is the service's stt_models entry, not default_stt_model_id.
      # The provider id carries both, so the preference follows the same value.
      _svcs=$(occ config:app:get integration_openai services --default-value='[]')
      _new=$(printf '%s' "$_svcs" | M="${LOCALAI_STT_MODEL:-whisper-base-en-q5_1}" K="${LOCALAI_API_KEY:-}" php -r '
        $s = json_decode(stream_get_contents(STDIN), true);
        require_once "/var/www/html/lib/base.php";
        foreach ($s as &$x) {
          if (!empty($x["stt_enabled"])) {
            $x["stt_models"] = [getenv("M")];
            // LocalAI in its own stack requires a key; the proxy forwards the one Nextcloud sends.
            // integration_openai reads api_key through ICrypto, so a plain value fails to decrypt
            // and Nextcloud then sends no key at all (the proxy answers 401).
            if (getenv("K") !== "") {
              $x["api_key"] = OC::$server->get(OCP\Security\ICrypto::class)->encrypt(getenv("K"));
            }
          }
        }
        echo json_encode($s);')
      occ config:app:set integration_openai services --value="$_new" >/dev/null
      _sid=$(printf '%s' "$_new" | php -r '
        foreach (json_decode(stream_get_contents(STDIN), true) as $x) { if (!empty($x["stt_enabled"])) { echo $x["id"]; break; } }')
      _pref="integration_openai-${_sid}-${LOCALAI_STT_MODEL:-whisper-base-en-q5_1}-audio2text"
      [ -n "$_sid" ] || die "integration_openai has no speech-to-text service; add one in its admin settings, then redeploy"
      # Without an explicit preference Nextcloud picks the first registered
      # provider, which was stt_whisper2's LARGEST model AND its "enhanced"
      # variant -- the slowest possible pairing, and the enhanced one 412s on
      # every run because it wants a text-generation provider we do not run.
      occ config:app:set core ai.taskprocessing_provider_preferences \
        --value="{\"core:audio2text\":\"$_pref\"}" >/dev/null
      log "audio2text preference pinned to $_pref"

      # Install the model INTO LocalAI. Without this Nextcloud is pointed at a
      # model that does not exist, which looks configured and fails on first
      # use. Idempotent: LocalAI no-ops if it is already present.
      _lm=${LOCALAI_STT_MODEL:-whisper-base-en-q5_1}
      _lb=$(printf '%s' "${LOCALAI_URL:-http://localai:8080/v1}" | sed 's#/v1$##')
      if [ -n "${LOCALAI_API_KEY:-}" ]; then
        log "LocalAI runs in its own stack; it installs $_lm itself"
      elif curl -sf -m 20 "$_lb/v1/models" 2>/dev/null | grep -q "$_lm"; then
        log "LocalAI model $_lm already installed"
      elif curl -sf -m 30 -X POST "$_lb/models/apply" \
             -H 'Content-Type: application/json' -d "{\"id\":\"$_lm\"}" >/dev/null 2>&1; then
        log "LocalAI model $_lm install requested (downloads in the background)"
      else
        log "WARN could not reach LocalAI at $_lb to install $_lm"
      fi
    fi
  fi

  # recording_consent is deliberately NOT set. Whether members are asked before
  # being recorded is the co-op's decision, not a default to pick for them.
fi

# user:list --output=json is a uid to display-name map, so grepping it matches
# display names too. user:info keys on the uid alone.
if occ user:info "$ADMIN_USER" >/dev/null 2>&1; then
  log "admin '$ADMIN_USER' exists"
else
  OC_PASS="$ADMIN_PASSWORD" occ user:add --password-from-env --group=admin \
    --display-name="Service Admin" "$ADMIN_USER" >/dev/null
  log "created admin '$ADMIN_USER'"
fi

# uid:Display Name:email, comma separated. Empty means a rebuild comes back with
# the service account alone and every real person has to be recreated by hand.
# $1 = uid:name:email,... list   $2 = group to put them in
provision_accounts() {
  _list="$1"; _group="$2"
  [ -n "$_list" ] || return 0
  # Trailing newline matters: `read` drops a final entry with no line ending, which
  # silently skipped the last account in the list.
  printf '%s\n' "$_list" | tr ',' '\n' | while IFS=: read -r uid name email; do
    [ -n "$uid" ] || continue
    if occ user:info "$uid" >/dev/null 2>&1; then
      # Existing accounts are left alone. Re-sending the welcome mail on every
      # start mailed dormant accounts repeatedly; password reset is the recovery path.
      log "account '$uid' exists"
      continue
    fi
    pw="$(head -c 512 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9' | cut -c1-32)"
    OC_PASS="$pw" occ user:add --password-from-env --group="$_group" --display-name="$name" "$uid" >/dev/null
    if [ -n "${email:-}" ]; then occ user:setting "$uid" settings email "$email" >/dev/null; fi
    occ user:welcome --reset-password "$uid" >/dev/null
    log "created '$uid' in group '$_group'"
  done
}

# Members are ordinary users, NOT admins. Until now the only provisioning path put
# every account in the admin group, so adding a pilot member meant making them an
# administrator of the whole instance. That is the wrong shape for someone who is
# there to use the thing.
occ group:add members >/dev/null 2>&1 || true

provision_accounts "$ADMIN_ACCOUNTS" admin
provision_accounts "$MEMBER_ACCOUNTS" members

# NEXTCLOUD_ADMIN_USER installs as the named account, so on a fresh instance there
# is no built-in admin to disable and the command would abort the run.
if occ user:info admin >/dev/null 2>&1; then
  if occ user:info "$ADMIN_USER" >/dev/null 2>&1; then
    occ user:disable admin >/dev/null
    log "built-in 'admin' disabled"
  fi
fi

log "provisioning complete"
