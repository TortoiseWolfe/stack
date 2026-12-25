#!/bin/sh
# What docker-compose.full.yml adds to init.sh: audit log, maintenance window,
# sample contact, call recording and transcription. Runs after init.sh, as www-data.
set -eu

log() { printf '[init] %s\n' "$*"; }
die() { printf '[init] %s\n' "$*" >&2; exit 1; }
cd /var/www/html
occ() { php occ "$@"; }
TALK_ENABLED="${TALK_ENABLED:-true}"

# A --lazy write asks for a typed 'yes', and a key the app reads lazily is ignored
# when stored non-lazy. The check reads the flag and never prints the value.
occ_set_lazy() { # app key value
  printf 'yes\n' | occ config:app:set "$1" "$2" --value="$3" --lazy >/dev/null 2>&1 || true
  occ config:app:get "$1" "$2" --details --output=json 2>/dev/null \
    | grep -q '"lazy":true' \
    || die "$1/$2 is still stored non-lazy; the app reads it lazily and will ignore it"
}

# admin_audit writes at INFO, which the default log level drops.
occ config:system:set log_type_audit --value=file >/dev/null
occ config:system:set logfile_audit --value=/var/www/html/data/audit.log >/dev/null
occ config:system:set log.condition matches 0 apps 0 --value=admin_audit >/dev/null
occ config:system:set log.condition matches 0 loglevel --value=1 --type=integer >/dev/null

# UTC start hour of the heavy daily jobs; keep clear of the backup.
occ config:system:set maintenance_window_start --value="${MAINTENANCE_WINDOW_START:-8}" --type=integer >/dev/null

# Keep the sample contact, not the sample event.
occ config:app:set dav createExampleContact --value=yes >/dev/null
occ config:app:set dav createExampleEvent --value=no >/dev/null

# Transcription on CPU is slow; both keys are read lazily.
occ_set_lazy integration_openai stt_request_timeout "${STT_REQUEST_TIMEOUT:-14400}"
occ_set_lazy integration_openai request_timeout "${STT_REQUEST_TIMEOUT:-14400}"

# Talk transcribes a finished recording once a provider is registered.
# integration_openai is patched for speaker names only at the exact upstream file
# the patch targets. recording_consent is the co-op's choice and is not set here.
if [ "$TALK_ENABLED" = true ]; then
  if [ "${RECORDING_ENABLED:-true}" = true ] && [ -n "$RECORDING_SECRET" ]; then
    occ config:app:set spreed recording_servers --value \
      "{\"servers\":[{\"server\":\"${RECORDING_URL:-http://talk-recording:1234}\",\"verify\":false}],\"secret\":\"$RECORDING_SECRET\"}" >/dev/null
    occ config:app:set spreed call_recording --value yes >/dev/null
    occ config:app:set spreed call_recording_transcription --value yes >/dev/null
    log "talk: recording ${RECORDING_URL:-http://talk-recording:1234}, auto-transcribe on"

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
        occ app_api:app:register stt_whisper2 manual_install --json-info \
          "{\"id\":\"stt_whisper2\",\"name\":\"Local Whisper Speech To Text\",\"daemon_config_name\":\"manual_install\",\"version\":\"${STT_VERSION:-2.5.0}\",\"secret\":\"$STT_SECRET\",\"host\":\"${STT_HOST:-stt-whisper2}\",\"port\":${STT_PORT:-9030},\"scopes\":[\"AI_PROVIDERS\"],\"system\":true}" \
          --wait-finish >/dev/null 2>&1 \
          && log "registered stt_whisper2 speech-to-text provider" \
          || log "WARN stt_whisper2 registration failed -- is it up on ${STT_HOST:-stt-whisper2}:${STT_PORT:-9030}?"
      fi
      occ app:enable stt_whisper2 >/dev/null 2>&1 || true
    fi

    if [ "${LOCALAI_ENABLED:-true}" = true ]; then
      occ app:install integration_openai >/dev/null 2>&1 || true
      occ app:enable integration_openai >/dev/null 2>&1 || true
      _app=custom_apps/integration_openai
      if grep -q formatSpeakerTurns "$_app/lib/Service/OpenAiAPIService.php"; then
        log "speaker patch already applied"
      elif [ "$(sha256sum "$_app/lib/Service/OpenAiAPIService.php" | cut -d' ' -f1)" = 6aa5406973c6c4a27fbc93b78d4eed97e2b8e8a88a766539d5cd7491cd5c569f ]; then
        patch -p1 -d "$_app" --fuzz=0 < /speaker-turns.patch >/dev/null || die "speaker patch failed to apply"
        occ app:disable integration_openai >/dev/null
        occ app:enable integration_openai >/dev/null
        log "speaker patch applied"
      else
        log "WARN integration_openai is not the version the speaker patch targets; transcripts will have no speaker labels"
      fi
      if grep -q formatSpeakerTurns "$_app/lib/Service/OpenAiAPIService.php"; then
        _sig="$_app/appinfo/signature.json"
        _released="$_app/appinfo/signature.released.json"
        _copy=$(mktemp -d)
        cp -a "$_app/." "$_copy/"
        if { [ -f "$_copy/appinfo/signature.json" ] \
              || mv "$_copy/appinfo/signature.released.json" "$_copy/appinfo/signature.json"; } \
          && rm -f "$_copy/appinfo/signature.released.json" \
          && patch -R -p1 -d "$_copy" --fuzz=0 < /speaker-turns.patch >/dev/null \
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
      occ_set_lazy integration_openai stt_url "${LOCALAI_STT_URL:-http://stt-proxy:9040/v1}"
      occ_set_lazy integration_openai default_stt_model_id "${LOCALAI_STT_MODEL:-whisper-base-en-q5_1}"
      occ config:app:set integration_openai stt_provider_enabled --value=1 >/dev/null
      occ_set_lazy integration_openai service_name "LocalAI (self-hosted)"
      log "transcription provider: LocalAI ${LOCALAI_STT_MODEL:-whisper-base-en-q5_1} at ${LOCALAI_URL:-http://localai:8080/v1}"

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
      occ config:app:set core ai.taskprocessing_provider_preferences \
        --value="{\"core:audio2text\":\"$_pref\"}" >/dev/null
      log "audio2text preference pinned to $_pref"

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
fi

log "full provisioning complete"
