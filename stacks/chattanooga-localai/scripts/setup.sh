#!/bin/sh
set -eu

# Fail closed: a backend or model that did not install, or whose checksum is
# wrong, stops the container (Swarm restarts it and retries) rather than
# serving whatever landed.
[ -d /backends/parakeet-lowmem ] ||
  /local-ai backends install "$PARAKEET_BACKEND_URI" parakeet-lowmem ||
  { echo "[localai] parakeet-lowmem backend install failed"; exit 1; }

fetch() { # gallery-name file sha256
  ok() { [ -f "/models/$2" ] && echo "$3  /models/$2" | sha256sum -c >/dev/null 2>&1; }
  ok "$@" && return 0
  /local-ai models install "$1" || true
  ok "$@" && return 0
  echo "[localai] $2 missing or wrong checksum after installing $1"
  rm -f "/models/$2"
  exit 1
}
fetch parakeet-cpp-tdt_ctc-110m parakeet-cpp/tdt_ctc-110m-f16.gguf \
  7f9a6376edde6a74592ace48b2ebdc27a1ac972d0be9dfcc29e668d99381faf1
fetch parakeet-cpp-nemotron-3-diarization parakeet-cpp/nemotron-3-diarization-q8_0.gguf \
  76c5bb1fb20d82706142ad32769b7ab496d2458489473a000fd7074c52ceec22

# 300 s windows keep memory flat on long recordings; 60 s of audio per
# diarization feed.
cat > /models/parakeet-meeting.yaml <<'EOF'
name: parakeet-meeting
backend: parakeet-lowmem
known_usecases:
  - transcript
parameters:
  model: parakeet-cpp/tdt_ctc-110m-f16.gguf
options:
  - diarization_model:parakeet-cpp/nemotron-3-diarization-q8_0.gguf
  - asr_window_seconds:300
  - asr_window_overlap_seconds:20
  - diarization_feed_seconds:60
EOF

exec /entrypoint.sh
