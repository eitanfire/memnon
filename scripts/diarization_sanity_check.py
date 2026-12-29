#!/usr/bin/env python3
"""Sanity-check diarization on one real multi-speaker recording, using a
phrase you know another speaker said (e.g. "is my wife"): that line must
not be attributed to the owner.

Runs the configured whisper.cpp model + diarization backend into a scratch
runtime dir (the vault and runtime/ are not touched), then reports:

  - speakers found, speech seconds and voiceprint similarity per speaker
  - which label the turn containing --phrase got (the label only, never text);
    PASS when that turn is NOT the owner's
  - DER against a hand-made reference RTTM, if --reference is given

    python3 scripts/diarization_sanity_check.py --config config.json \\
        --audio /path/to/multi-speaker-recording.m4a --phrase "is my wife" \\
        [--reference recording.rttm] [--out /tmp/diarization-check]

Needs an HF token (docs/diarization.md). Exit code 0 = pass, 1 = fail,
2 = could not run.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import diarization  # noqa: E402
import voice_pipeline as vp  # noqa: E402


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9']+", " ", text.lower().replace("\u2019", "'")).split())


def phrase_labels(segments: list[dict], phrase: str, max_typos: int = 1) -> list[str]:
    """Labels of the segments that `phrase` falls in, matched over a sliding
    window of words across segment boundaries (with -ojf, segments are single
    words), ignoring case and punctuation and allowing `max_typos` word-level
    differences for whisper mishearings."""
    target = _norm(phrase).split()
    if not target:
        return []
    words: list[tuple[str, int]] = []  # (word, index of its segment)
    for index, segment in enumerate(segments):
        words.extend((word, index) for word in _norm(segment.get("text", "")).split())
    hits: list[int] = []
    width = len(target)
    for start in range(len(words) - width + 1):
        window = words[start:start + width]
        misses = sum(a != b for (a, _i), b in zip(window, target))
        if misses <= min(max_typos, width // 3):
            hits.extend(i for _w, i in window)
    return [segments[i].get("label", "") for i in dict.fromkeys(hits)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True)
    parser.add_argument("--audio", required=True, type=Path)
    parser.add_argument("--phrase", required=True, help="Words another speaker (not the owner) said.")
    parser.add_argument("--reference", type=Path, help="Reference RTTM for a DER score.")
    parser.add_argument("--out", type=Path, help="Keep the scratch transcript + sidecar here.")
    args = parser.parse_args()

    config = vp.load_config(Path(args.config))
    config.setdefault("diarization", {})["enabled"] = True
    cfg = diarization.settings(config)
    if not diarization.hf_token(cfg):
        print("Cannot run: no Hugging Face token (docs/diarization.md).")
        return 2

    scratch = args.out or Path(tempfile.mkdtemp(prefix="memnon-diar-check-"))
    config["runtime_dir"] = str(scratch)
    _plain, transcript_path = vp.transcribe_audio(config, args.audio.expanduser())
    result = vp.maybe_diarize(config, args.audio.expanduser(), transcript_path, "fallback")
    if result is None:
        print("Cannot run: diarization returned nothing (reason logged above).")
        return 2

    sidecar = result.sidecar
    print(f"backend {sidecar['backend']} · model {sidecar['model']} · {sidecar['elapsed_seconds']}s")
    print(f"voiceprint loaded: {sidecar['voiceprint']}")
    for speaker in sidecar["speakers"]:
        print(f"  {speaker['label']:12} {speaker['speech_seconds']:8.1f}s  similarity {speaker['similarity']}")

    passed = True
    labels = phrase_labels(sidecar["segments"], args.phrase)
    if not labels:
        print("phrase not found in the transcript; cannot check attribution")
        passed = False
    else:
        owner_hits = [label for label in labels if label == cfg["owner_name"]]
        print(f"phrase found in {len(labels)} segment(s), labelled {sorted(set(labels))}")
        print("PASS: not attributed to the owner" if not owner_hits else "FAIL: attributed to the owner")
        passed = passed and not owner_hits

    if args.reference:
        hypothesis = [
            {"start": s["start"], "end": s["end"], "speaker": s["label"]} for s in sidecar["segments"]
        ]
        score = diarization.diarization_error_rate(diarization.read_rttm(args.reference), hypothesis)
        print("DER " + json.dumps(score))
    else:
        print("No --reference RTTM: DER not computed.")
    print(f"scratch output: {scratch}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
