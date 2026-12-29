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

WAV_TMP="$(mktemp /tmp/memnon_wav_XXXXXX)"
INPUT_TMP="$(mktemp /tmp/memnon_input_XXXXXX)"
trap 'rm -f "$WAV_TMP" "$INPUT_TMP"' EXIT

# Copy input locally first — avoids iCloud Drive VFS deadlock when ffmpeg
# tries to open a file that hasn't fully materialised on disk yet
cp "$INPUT" "$INPUT_TMP"

"$FFMPEG" -i "$INPUT_TMP" -ar 16000 -ac 1 -c:a pcm_s16le -f wav "$WAV_TMP" -y -loglevel error

run_whisper() {
  "$WHISPER" \
    -m "$MODEL" \
    -f "$WAV_TMP" \
    -l "$LANGUAGE" \
    "$@" \
    -nt \
    -otxt \
    -oj \
    -ojf \
    -of "$OUTPUT_PREFIX"
}

if [ "$DEVICE" = "gpu" ]; then
  # If Metal is unavailable (e.g. from a background session), retry on CPU.
  run_whisper || { echo "transcribe.sh: GPU run failed, retrying on CPU" >&2; run_whisper -ng; }
else
  run_whisper -ng
fi
