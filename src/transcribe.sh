#!/bin/bash
# Wrapper: convert any audio format to 16kHz WAV, run whisper-cli, write {output_prefix}.txt
# and {output_prefix}.json (timestamped segments, used by speaker diarization).
set -euo pipefail

# Use full paths so this works from launchd (minimal PATH)
FFMPEG=/opt/homebrew/bin/ffmpeg
WHISPER=/opt/homebrew/bin/whisper-cli

INPUT="$1"
OUTPUT_PREFIX="$2"
MODEL="${3:-/opt/homebrew/share/whisper-cpp/models/ggml-base.en.bin}"
LANGUAGE="${4:-en}"
# "gpu" uses Metal (large-v3-turbo runs ~4x real time on an M1 that way);
# anything else keeps the CPU-only -ng run this script always used.
DEVICE="${5:-cpu}"

# Long recordings are cut into chunks: whisper.cpp drifts into [INAUDIBLE] or
# loops ("I can. I can.") on the back half of a 47-min meeting, and 5-min
# chunks run with -mc 0 (no carried-over text context) fixed that (12-11).
CHUNK_THRESHOLD_SECONDS="${MEMNON_WHISPER_CHUNK_THRESHOLD:-600}"
CHUNK_SECONDS="${MEMNON_WHISPER_CHUNK_SECONDS:-300}"
MAX_CONTEXT="${MEMNON_WHISPER_MAX_CONTEXT:-0}"
# A chunk whose lines are more than this share loops/[INAUDIBLE] is re-run once.
BAD_RATIO_LIMIT="${MEMNON_WHISPER_BAD_RATIO:-0.20}"
PYTHON=/usr/bin/python3
CHUNKS_PY="$(cd "$(dirname "$0")" && pwd)/whisper_chunks.py"

WORK_DIR="$(mktemp -d /tmp/memnon_whisper_XXXXXX)"
WAV_TMP="$WORK_DIR/full.wav"
INPUT_TMP="$WORK_DIR/input"
trap 'rm -rf "$WORK_DIR"' EXIT

# Copy input locally first — avoids iCloud Drive VFS deadlock when ffmpeg
# tries to open a file that hasn't fully materialised on disk yet
cp "$INPUT" "$INPUT_TMP"

"$FFMPEG" -i "$INPUT_TMP" -ar 16000 -ac 1 -c:a pcm_s16le -f wav "$WAV_TMP" -y -loglevel error

# One whisper process at a time (8 GB RAM): chunks run sequentially.
run_whisper() {
  local wav="$1" prefix="$2"
  shift 2
  "$WHISPER" \
    -m "$MODEL" \
    -f "$wav" \
    -l "$LANGUAGE" \
    -mc "$MAX_CONTEXT" \
    "$@" \
    -nt \
    -otxt \
    -oj \
    -ojf \
    -of "$prefix"
}

run_on_device() {
  if [ "$DEVICE" = "gpu" ]; then
    # If Metal is unavailable (e.g. from a background session), retry on CPU.
    run_whisper "$@" || { echo "transcribe.sh: GPU run failed, retrying on CPU" >&2; run_whisper "$@" -ng; }
  else
    run_whisper "$@" -ng
  fi
}

DURATION="$("$PYTHON" -c 'import sys, wave; w = wave.open(sys.argv[1]); print(w.getnframes() // w.getframerate())' "$WAV_TMP")"
if [ "$DURATION" -gt "$CHUNK_THRESHOLD_SECONDS" ]; then
  "$FFMPEG" -i "$WAV_TMP" -f segment -segment_time "$CHUNK_SECONDS" -c copy \
    "$WORK_DIR/chunk-%03d.wav" -loglevel error
else
  mv "$WAV_TMP" "$WORK_DIR/chunk-000.wav"
fi

MERGE_ARGS=()
for CHUNK_WAV in "$WORK_DIR"/chunk-*.wav; do
  PREFIX="${CHUNK_WAV%.wav}"
  run_on_device "$CHUNK_WAV" "$PREFIX"
  RATIO="$("$PYTHON" "$CHUNKS_PY" bad-ratio "$PREFIX.txt")"
  if "$PYTHON" -c 'import sys; sys.exit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)' "$RATIO" "$BAD_RATIO_LIMIT"; then
    echo "transcribe.sh: $(basename "$CHUNK_WAV") looks looped (bad-line ratio $RATIO); re-running once" >&2
    run_on_device "$CHUNK_WAV" "$PREFIX.retry" -tp 0.2
    RETRY_RATIO="$("$PYTHON" "$CHUNKS_PY" bad-ratio "$PREFIX.retry.txt")"
    if "$PYTHON" -c 'import sys; sys.exit(0 if float(sys.argv[1]) < float(sys.argv[2]) else 1)' "$RETRY_RATIO" "$RATIO"; then
      mv "$PREFIX.retry.txt" "$PREFIX.txt"
      [ -f "$PREFIX.retry.json" ] && mv "$PREFIX.retry.json" "$PREFIX.json"
    fi
  fi
  MERGE_ARGS+=("$PREFIX" "$CHUNK_WAV")
done

"$PYTHON" "$CHUNKS_PY" merge "$OUTPUT_PREFIX" "${MERGE_ARGS[@]}"
