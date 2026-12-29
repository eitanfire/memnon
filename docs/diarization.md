# Speaker diarization and whisper large-v3-turbo

Ambient recordings hold several voices, but the pipeline used to transcribe
them as one. Another speaker's "Sam is my wife" could
later be read as the listener's household. With diarization on, a transcript
reads:

    Eitan: Thanks for coming in today.

    Speaker 1: Of course. Sam is my wife, by the way.

and only the `Eitan:` turns can feed the daily brief's people-and-household
section (`src/context_pack.py`). The summarizer is told the same rule.

## How it fits together

| Step | Where | Runs on |
| --- | --- | --- |
| Transcribe with timestamps (`-oj -ojf`) | `src/transcribe.sh` | this Mac, whisper.cpp |
| Diarize (who spoke when + one voice embedding per speaker) | `hf_space/` | private HF ZeroGPU Space |
| Match speakers to your voiceprint | `src/diarization.py` | this Mac |
| Labelled transcript + `*.speakers.json` sidecar | `runtime/transcripts/` | this Mac |
| Note frontmatter `speakers: diarized`, `speaker_owner`, `speaker_labels` | `templates/voice-note.md` | vault |
| Owner-only turns into the people corpus | `src/context_pack.py` | this Mac |

Nothing here is fatal. With diarization enabled but no token, no
timestamps (OpenAI backend) or a failed call, the log says why in one line
(`[diarization] failed for <file>: <reason class>: <detail>`), the note is
written single-voice as before, and its frontmatter records the reason
class only: `diarization: "failed (http_503)"`. Classes: `no_token`,
`no_timestamps`, `audio_conversion`, `http_<code>`, `timeout`, `network`,
`space_error`, `bad_response`, `no_speech`, `backend_error`, `error`.
Old, unlabelled notes are read exactly as before too.

Audio is converted to 16 kHz mono WAV with ffmpeg (temp file, removed
afterwards) before it goes to any backend: pyannote 4 rejects iPhone m4a
whose container duration disagrees with the decoded samples. The Space
decodes uploads with ffmpeg too (`hf_space/packages.txt`).

## Setup (once)

1. **Token.** huggingface.co → Settings → Access Tokens → *Create new token*,
   type **Read** (fine-grained also works: "Read access to contents of all
   public gated repos you can access" plus read/write on your own Spaces).
   Store it in the keychain, not in config.json:

       security add-generic-password -a "$USER" -s huggingface-token -w
       # paste the token at the prompt

   (`HF_TOKEN` in the environment also works and wins over the keychain, but
   a LaunchAgent does not see your shell's environment.)

2. **Gated model terms.** Done (2026-11-28): the terms for
   `pyannote/speaker-diarization-community-1`, `pyannote/speaker-diarization-3.1`
   and `pyannote/segmentation-3.0` are accepted on Eitan's account. A new
   account must accept them while signed in.

3. **Space.** huggingface.co → New Space → name `memnon-diarize`, SDK
   **Gradio**, hardware **ZeroGPU**, visibility **Private**. Upload the four
   files in `hf_space/` (`app.py`, `diarize_core.py`, `requirements.txt`,
   `README.md`). In the Space's Settings → *Variables and secrets*, add a
   secret `HF_TOKEN` with the same token. Wait for "Running".

4. **config.json** (local only; copy the `diarization` block from
   `config.example.json`):

       "diarization": {
         "enabled": true,
         "backend": "hf_space",
         "space_url": "https://<your-hf-username>-memnon-diarize.hf.space",
         "owner_name": "Eitan",
         "voiceprint_path": "./runtime/voiceprint.json",
         "match_threshold": 0.55,
         "keychain_service": "huggingface-token"
       }

   and switch transcription to large-v3-turbo with base.en as the fallback
   (`{model_path}` in the template is what makes the fallback possible; the
   final `"gpu"` runs whisper on Metal and retries on CPU if that fails):

       "transcription": {
         "backend": "command",
         "command_template": ["/Users/eitan/Sites/memnon/src/transcribe.sh",
           "{input_path}", "{output_prefix}", "{model_path}", "{language}", "gpu"],
         "transcript_file_template": "{output_prefix}.txt",
         "model_path": "/opt/homebrew/share/whisper-cpp/models/ggml-large-v3-turbo.bin",
         "fallback_model_path": "/opt/homebrew/share/whisper-cpp/models/ggml-base.en.bin",
         "language": "en"
       }

   The turbo model is already downloaded to
   `/opt/homebrew/share/whisper-cpp/models/ggml-large-v3-turbo.bin` (1.6 GB).

5. **Enroll your voice.** Pick 3–10 recordings where you are the only voice
   (solo reflective memos), from different days and rooms:

       python3 scripts/enroll_voiceprint.py --config config.json --suggest
       python3 scripts/enroll_voiceprint.py --config config.json a.m4a b.m4a c.m4a

   Recordings where another voice holds more than 15% of the speech are
   skipped. The voiceprint (`runtime/voiceprint.json`, local only) is the
   normalised mean of the per-recording speaker embeddings. Until it exists,
   every voice is "Speaker N" — an unknown voice is never assumed to be you,
   so diarized notes contribute nothing to the people section.

6. **Check it on a long multi-speaker recording** (does not touch the vault).
   Pick a phrase you know another speaker said:

       python3 scripts/diarization_sanity_check.py --config config.json \
         --audio /path/to/multi-speaker-recording.m4a --phrase "is my wife"

   PASS means the turn with that phrase is not labelled as you. The phrase is
   matched over a sliding window of words across segment boundaries,
   ignoring case and punctuation and allowing one misheard word. For a DER
   number, hand-label a few minutes as RTTM and pass `--reference`. The same
   check runs under pytest when `HF_TOKEN`, `MEMNON_SANITY_AUDIO` and
   `MEMNON_SANITY_PHRASE` are set.

7. Restart the LaunchAgent so the new config is read.

## Speaker matching

Each diarized speaker's embedding is compared to the voiceprint by cosine
similarity. The best match at or above `match_threshold` (default 0.55) with
at least 3 s of speech is labelled `owner_name`; at most one speaker per
recording gets it. Similarities are kept in the sidecar
(`speakers[].similarity`), so the threshold can be tuned from real numbers:
raise it if a stranger is ever labelled as you, lower it if you are missed.

## Backfill (not run)

    python3 scripts/backfill_diarization.py --config config.json          # count only
    python3 scripts/backfill_diarization.py --config config.json --apply --limit 5

Re-transcribes each archived recording (timestamps are needed), diarizes it
and rewrites only the note's Transcript section and speaker frontmatter;
summaries are not regenerated.

## Cost and speed

- **Transcription stays local.** On this M1 (8 GB), the first 10 minutes of
  a long multi-speaker recording (2026-11-28): large-v3-turbo on Metal took 123 s (about
  4.9x real time), and base.en on CPU took 120 s. Turbo captured 1,070 words to
  base.en's 618, because base.en drops stretches of cross-talk. Same speed,
  much better coverage, so HF is not needed for transcription.
- **Diarization on ZeroGPU** uses the Pro plan's included 40 GPU-minutes a
  day; past that, pre-paid credits at $1 per 10 GPU-minutes. pyannote needs
  roughly 1–2 GPU-minutes per hour of audio, so normal use is $0 beyond the
  Pro subscription and at most ~$0.10–0.20 per hour of audio past the quota.
  Latency has not been measured yet (no token on this Mac when this was
  written); expect cold-start queueing of tens of seconds on top.
- **Alternatives:** `backend: "hf_endpoint"` (Inference Endpoint running
  `hf_space/handler.py`; T4 $0.50/h billed per minute, scale-to-zero cold
  starts are billed too) or `backend: "local"` (`pip install pyannote.audio`
  in the pipeline's Python; CPU only on this Mac, slow, and heavy on 8 GB).
