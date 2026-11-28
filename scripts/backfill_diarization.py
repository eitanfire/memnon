#!/usr/bin/env python3
"""Backfill speaker labels onto existing voice notes. Dry run unless --apply.

For each processed recording (runtime/metadata/*.json) whose note is not yet
diarized: re-transcribe the archived audio with the configured whisper.cpp
model (timestamps are needed), diarize, then rewrite the note's Transcript
section as labelled turns and add the speaker frontmatter. Summaries, tags
and action items are left as they are.

    python3 scripts/backfill_diarization.py --config config.json            # count only
    python3 scripts/backfill_diarization.py --config config.json --apply --limit 5

Each recording costs one whisper run on this Mac plus one diarization call.
Prints ids and counts only, never transcript text.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import diarization  # noqa: E402
import voice_pipeline as vp  # noqa: E402
from context_pack import parse_frontmatter  # noqa: E402


def candidates(config: dict, since: str) -> list[dict]:
    rows = []
    for path in sorted((Path(config["runtime_dir"]) / "metadata").glob("*.json")):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        note, audio = Path(meta.get("note_path") or ""), Path(meta.get("archived_audio_path") or "")
        if not note.is_file() or not audio.exists():
            continue
        if since and (meta.get("processed_at") or "")[:10] < since:
            continue
        text = note.read_text(encoding="utf-8", errors="replace")
        if parse_frontmatter(text)[0].get("speakers") == "diarized":
            continue
        rows.append({"id": path.stem, "note": note, "audio": audio, "routing_reason": meta.get("routing_reason", "")})
    return rows


def rewrite_note(text: str, labelled: str, speaker_meta: str) -> str:
    text = re.sub(r"^(ai_backend: .*)$", lambda m: m.group(1) + speaker_meta, text, count=1, flags=re.M)
    match = re.search(r"^## Transcript\n", text, re.M)
    if not match:
        raise ValueError("note has no '## Transcript' section")
    rest = text[match.end():]
    after = re.search(r"^#{1,2} ", rest, re.M)
    tail = rest[after.start():] if after else ""
    return text[: match.end()] + labelled + "\n" + ("\n" + tail if tail else "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True)
    parser.add_argument("--apply", action="store_true", help="Actually transcribe, diarize and rewrite notes.")
    parser.add_argument("--limit", type=int, default=0, help="Stop after this many notes (0 = all).")
    parser.add_argument("--since", default="", help="Only recordings processed on/after YYYY-MM-DD.")
    args = parser.parse_args()

    config = vp.load_config(Path(args.config))
    config.setdefault("diarization", {})["enabled"] = True
    rows = candidates(config, args.since)
    if args.limit:
        rows = rows[: args.limit]
    print(f"{len(rows)} notes without speaker labels")
    if not args.apply:
        print("Dry run. Re-run with --apply to diarize them.")
        return 0
    if not diarization.hf_token(diarization.settings(config)):
        print("No Hugging Face token: set HF_TOKEN or the keychain item (docs/diarization.md).")
        return 2

    done = skipped = 0
    for row in rows:
        try:
            _plain, transcript_path = vp.transcribe_audio(config, row["audio"])
            # maybe_diarize strips a spoken lane label from the first segment.
            result = vp.maybe_diarize(config, row["audio"], transcript_path, row["routing_reason"])
            if result is None:
                skipped += 1
                print(f"skip {row['id']}: not diarized (reason logged above)")
                continue
            text = row["note"].read_text(encoding="utf-8")
            row["note"].write_text(
                rewrite_note(text, result.text, vp.speaker_frontmatter(config, result)), encoding="utf-8"
            )
            done += 1
            print(f"ok   {row['id']}: {len(result.labels)} speakers")
        except Exception as exc:  # keep going; one bad file should not stop the batch
            skipped += 1
            print(f"skip {row['id']}: {str(exc)[:200]}")
    print(f"{done} diarized, {skipped} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
