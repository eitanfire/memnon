"""Helpers for src/transcribe.sh: loop detection and merging chunked whisper.cpp output.

whisper.cpp drifts on long recordings: on the 47-min NR75 meeting base.en
went to [INAUDIBLE] from about 40% in and large-v3-turbo looped on "I can."
transcribe.sh therefore cuts long audio into 5-minute chunks run with -mc 0,
re-runs a chunk whose output looks looped, then merges the chunks here with
every timestamp shifted by the chunk's start.

Runs under the system /usr/bin/python3 (3.9) from launchd: stdlib only.

  whisper_chunks.py bad-ratio CHUNK.txt
  whisper_chunks.py merge OUT_PREFIX CHUNK_PREFIX CHUNK_WAV [CHUNK_PREFIX CHUNK_WAV ...]
"""
from __future__ import annotations

import json
import re
import sys
import wave
from pathlib import Path
from typing import List, Optional, Tuple

_INAUDIBLE = re.compile(r"^\W*\[?\(?\s*inaudible\s*\]?\)?\W*$", re.IGNORECASE)


def _normalize(line: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", line.lower()).strip()


def _self_repeating(line: str) -> bool:
    """True for a line that is one short phrase said 3+ times ("I can. I can. I can.")."""
    words = _normalize(line).split()
    for size in range(1, 6):
        if len(words) < size * 3:
            break
        unit = words[:size]
        repeats = 0
        for start in range(0, len(words) - size + 1, size):
            if words[start:start + size] != unit:
                break
            repeats += 1
        if repeats >= 3 and repeats * size >= len(words) - size:
            return True
    return False


def bad_line_ratio(text: str) -> float:
    """Share of non-empty lines that are [INAUDIBLE], repeat the previous line, or loop on themselves."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return 0.0
    bad = 0
    previous = None
    for line in lines:
        norm = _normalize(line)
        if _INAUDIBLE.match(line) or (norm and norm == previous) or _self_repeating(line):
            bad += 1
        previous = norm
    return bad / len(lines)


def wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as handle:
        return int(round(handle.getnframes() * 1000 / handle.getframerate()))


def _timestamp(ms: int) -> str:
    hours, rem = divmod(int(ms), 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _shift(item: dict, offset_ms: int) -> dict:
    shifted = dict(item)
    offsets = item.get("offsets")
    if isinstance(offsets, dict):
        shifted["offsets"] = {k: v + offset_ms if isinstance(v, (int, float)) else v for k, v in offsets.items()}
        shifted["timestamps"] = {k: _timestamp(v) for k, v in shifted["offsets"].items() if isinstance(v, (int, float))}
    if isinstance(item.get("tokens"), list):
        shifted["tokens"] = [_shift(token, offset_ms) for token in item["tokens"]]
    return shifted


def merge(out_prefix: str, chunks: List[Tuple[str, str]]) -> None:
    """Concatenate chunk .txt files and merge chunk .json files with shifted offsets."""
    texts: List[str] = []
    merged: Optional[dict] = None
    offset_ms = 0
    for prefix, wav_path in chunks:
        txt = Path(prefix + ".txt")
        if txt.exists():
            text = txt.read_text(encoding="utf-8").strip()
            if text:
                texts.append(text)
        js = Path(prefix + ".json")
        if js.exists():
            payload = json.loads(js.read_text(encoding="utf-8", errors="replace"))
            segments = [_shift(item, offset_ms) for item in payload.get("transcription") or []]
            if merged is None:
                merged = dict(payload)
                merged["transcription"] = segments
            else:
                merged["transcription"].extend(segments)
        offset_ms += wav_duration_ms(Path(wav_path))
    Path(out_prefix + ".txt").write_text("\n".join(texts) + "\n", encoding="utf-8")
    if merged is not None:
        Path(out_prefix + ".json").write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "bad-ratio":
        path = Path(argv[1])
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        print(f"{bad_line_ratio(text):.3f}")
        return 0
    if len(argv) >= 4 and argv[0] == "merge" and len(argv[2:]) % 2 == 0:
        pairs = list(zip(argv[2::2], argv[3::2]))
        merge(argv[1], pairs)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
