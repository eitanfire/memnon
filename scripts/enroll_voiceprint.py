#!/usr/bin/env python3
"""Enroll the owner's voice for speaker labelling (src/diarization.py).

Pick 3-10 recordings where you are clearly the only speaker (solo reflective
memos, lane-labelled notes), ideally from different days and places. Each is
diarized with the configured backend; the dominant speaker's embedding is
kept. The voiceprint is the normalised mean of those embeddings, written to
diarization.voiceprint_path (default ./runtime/voiceprint.json, local only).

    # list solo-note candidates (lane-labelled memos) from runtime/metadata
    python3 scripts/enroll_voiceprint.py --config config.json --suggest

    # enroll
    python3 scripts/enroll_voiceprint.py --config config.json a.m4a b.m4a c.m4a

A recording where another voice holds more than --max-other-share of the
speech is skipped as not solo. Prints file names and counts only.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import diarization  # noqa: E402
from voice_pipeline import load_config  # noqa: E402


def suggest(config: dict, limit: int) -> int:
    metadata_dir = Path(config["runtime_dir"]) / "metadata"
    rows = []
    for path in sorted(metadata_dir.glob("*.json")):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("routing_reason") != "voice_label":
            continue
        audio = meta.get("archived_audio_path") or ""
        if audio:
            rows.append((meta.get("processed_at", ""), meta.get("workflow", ""), audio))
    for processed_at, workflow, audio in sorted(rows, reverse=True)[:limit]:
        print(f"{processed_at[:10]}  {workflow:12}  {audio}")
    print(f"{len(rows)} lane-labelled recordings; listen before enrolling — pick ones with only your voice.")
    return 0


def enroll(config: dict, files: list[Path], max_other_share: float, runner=diarization.run_backend) -> int:
    cfg = diarization.settings(config)
    token = diarization.hf_token(cfg)
    if not token:
        print("No Hugging Face token: set HF_TOKEN or the keychain item (docs/diarization.md).")
        return 2
    vectors, sources = [], []
    for path in files:
        try:
            result = runner(cfg, path, token)
        except Exception as exc:  # one bad file should not stop enrollment
            print(f"skip {path.name}: {str(exc)[:200]}")
            continue
        totals = diarization.speech_seconds(result.turns)
        if not totals:
            print(f"skip {path.name}: no speech found")
            continue
        main = max(totals, key=totals.get)
        share = 1 - totals[main] / sum(totals.values())
        if share > max_other_share:
            print(f"skip {path.name}: other voices hold {share:.0%} of the speech (not solo)")
            continue
        if not result.embeddings.get(main):
            print(f"skip {path.name}: backend returned no speaker embedding")
            continue
        vectors.append(result.embeddings[main])
        sources.append({"file": path.name, "speech_seconds": round(totals[main], 1)})
        print(f"ok   {path.name}: {totals[main]:.0f}s of speech")
    if not vectors:
        print("Nothing enrolled.")
        return 1
    voiceprint = {
        "version": 1,
        "owner_name": cfg["owner_name"],
        "model": cfg["model"],
        "dim": len(vectors[0]),
        "count": len(vectors),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sources": sources,
        "centroid": diarization.centroid(vectors),
        # Spread of the enrollment clips around the centroid; a low minimum
        # means one clip is unlike the others (wrong speaker, bad audio).
        "self_similarity": sorted(round(diarization.cosine(v, diarization.centroid(vectors)), 4) for v in vectors),
    }
    out = diarization.resolve(config, cfg["voiceprint_path"])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(voiceprint, indent=2), encoding="utf-8")
    print(f"Enrolled {len(vectors)} recordings -> {out}")
    print(f"Self-similarity min {voiceprint['self_similarity'][0]:.2f} (match_threshold is {cfg['match_threshold']})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True)
    parser.add_argument("--suggest", action="store_true", help="List lane-labelled recordings to choose from.")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--max-other-share", type=float, default=0.15)
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args()
    config = load_config(Path(args.config))
    if args.suggest:
        return suggest(config, args.limit)
    if not args.files:
        parser.error("give audio files to enroll, or --suggest")
    return enroll(config, [f.expanduser() for f in args.files], args.max_other_share)


if __name__ == "__main__":
    sys.exit(main())
