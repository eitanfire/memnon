"""Speaker diarization: who said what in a recording.

Ambient recordings hold more than one voice, and a single-voice transcript
lets another speaker's life be retold as the listener's ("Jobe is my wife",
said by a parent, read later as the listener's household). This module adds
speaker turns to a whisper transcript:

1. whisper.cpp writes timestamped segments ({output_prefix}.json, -oj).
2. A pyannote pipeline returns speaker turns plus one embedding per speaker.
   Backends: a private Hugging Face ZeroGPU Space (default, see hf_space/),
   an HF Inference Endpoint, or local pyannote.audio on CPU.
3. Each speaker embedding is cosine-matched against the owner's enrolled
   voiceprint (scripts/enroll_voiceprint.py). A match is labelled with the
   owner's name; everyone else is "Speaker 1", "Speaker 2", ...
4. The transcript becomes labelled turns ("Eitan: ..." / "Speaker 1: ...")
   and a JSON sidecar keeps the segments.

Config (config.json, all keys optional):

    "diarization": {
      "enabled": true,
      "backend": "hf_space",            # hf_space | hf_endpoint | local
      "space_url": "https://<user>-memnon-diarize.hf.space",
      "endpoint_url": "",
      "model": "pyannote/speaker-diarization-community-1",
      "owner_name": "Eitan",
      "voiceprint_path": "./runtime/voiceprint.json",
      "match_threshold": 0.55,
      "keychain_service": "huggingface-token",
      "timeout_seconds": 600
    }

Never fatal: with no token, no pyannote, no timestamps or a failed call,
diarize_transcript() returns None with a logged reason and the pipeline
keeps the single-voice transcript, as before.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "backend": "hf_space",
    "space_url": "",
    "endpoint_url": "",
    "model": "pyannote/speaker-diarization-community-1",
    "owner_name": "Eitan",
    "voiceprint_path": "./runtime/voiceprint.json",
    # Cosine similarity between a speaker's embedding and the owner's
    # centroid. WeSpeaker ResNet34 embeddings (what community-1 uses) put
    # same-speaker pairs around 0.6-0.8 and different speakers below ~0.4.
    # Tune with scripts/diarization_sanity_check.py once real numbers exist.
    "match_threshold": 0.55,
    "keychain_service": "huggingface-token",
    "timeout_seconds": 600,
    # Speakers with less total speech than this are folded into "Speaker N"
    # numbering but never matched to the owner (too little audio to trust).
    "min_owner_seconds": 3.0,
}
SPEAKER_PREFIX = "Speaker"
SIDECAR_SUFFIX = ".speakers.json"


def log(message: str) -> None:
    print(f"[diarization] {message}")


def settings(config: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(DEFAULTS)
    merged.update(config.get("diarization") or {})
    return merged


def resolve(config: Dict[str, Any], raw: str) -> Path:
    path = Path(str(raw)).expanduser()
    if path.is_absolute():
        return path
    return (Path(config.get("_config_dir", ".")) / path).resolve()


# ── Token ────────────────────────────────────────────────────────────────────

def hf_token(cfg: Dict[str, Any], run: Callable[..., Any] = subprocess.run) -> str:
    """HF_TOKEN from the environment, else the macOS keychain. Never config."""
    token = os.environ.get("HF_TOKEN", "").strip()
    if token:
        return token
    service = cfg.get("keychain_service") or ""
    if not service:
        return ""
    try:
        result = run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, ValueError):
        return ""
    return (result.stdout or "").strip() if result.returncode == 0 else ""


# ── Data ─────────────────────────────────────────────────────────────────────

@dataclass
class Diarization:
    """Speaker turns plus one embedding per raw speaker id."""
    turns: List[Dict[str, Any]]  # {"start": s, "end": s, "speaker": "SPEAKER_00"}
    embeddings: Dict[str, List[float]] = field(default_factory=dict)
    model: str = ""

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "Diarization":
        turns = [
            {"start": float(t["start"]), "end": float(t["end"]), "speaker": str(t["speaker"])}
            for t in payload.get("turns") or payload.get("segments") or []
        ]
        embeddings = {str(k): [float(x) for x in v] for k, v in (payload.get("embeddings") or {}).items() if v}
        return cls(turns=turns, embeddings=embeddings, model=str(payload.get("model") or ""))


def _token_words(tokens: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Words from whisper.cpp -ojf tokens: a token starting with a space
    starts a word; special tokens ([_BEG_], [_TT_..]) are dropped."""
    words: List[Dict[str, Any]] = []
    for token in tokens:
        text = str(token.get("text") or "")
        offsets = token.get("offsets") or {}
        if not text or text.startswith("[_") or "from" not in offsets:
            continue
        start, end = offsets["from"] / 1000.0, offsets.get("to", offsets["from"]) / 1000.0
        if words and not text.startswith(" "):
            words[-1]["text"] += text
            words[-1]["end"] = max(words[-1]["end"], end)
        else:
            words.append({"start": start, "end": end, "text": text.strip()})
    return [w for w in words if w["text"]]


def whisper_segments(json_path: Path) -> List[Dict[str, Any]]:
    """Timestamped pieces from whisper.cpp's JSON output, in seconds.

    With -ojf (full JSON) these are words, so a speaker change inside one
    of whisper's ~30-second segments still lands in the right place; with
    plain -oj they are whole segments."""
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    segments = []
    for item in payload.get("transcription") or []:
        words = _token_words(item.get("tokens") or [])
        if words:
            segments.extend(words)
            continue
        offsets = item.get("offsets") or {}
        text = str(item.get("text") or "").strip()
        if not text or "from" not in offsets:
            continue
        segments.append({
            "start": offsets["from"] / 1000.0,
            "end": offsets.get("to", offsets["from"]) / 1000.0,
            "text": text,
        })
    return segments


# ── Speaker identification ───────────────────────────────────────────────────

def _unit(vector: List[float]) -> List[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else list(vector)


def cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    return sum(x * y for x, y in zip(_unit(a), _unit(b)))


def centroid(vectors: List[List[float]]) -> List[float]:
    """Mean of unit vectors, itself unit length: the enrolled voiceprint."""
    units = [_unit(v) for v in vectors if v]
    if not units:
        return []
    dim = len(units[0])
    units = [u for u in units if len(u) == dim]
    return _unit([sum(u[i] for u in units) / len(units) for i in range(dim)])


def load_voiceprint(path: Path) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if payload.get("centroid") else None


def speech_seconds(turns: List[Dict[str, Any]]) -> Dict[str, float]:
    totals: Dict[str, float] = {}
    for turn in turns:
        totals[turn["speaker"]] = totals.get(turn["speaker"], 0.0) + max(0.0, turn["end"] - turn["start"])
    return totals


def label_speakers(
    diarization: Diarization,
    voiceprint: Optional[Dict[str, Any]],
    owner_name: str,
    threshold: float,
    min_owner_seconds: float = 0.0,
) -> Tuple[Dict[str, str], Dict[str, float]]:
    """Map raw speaker ids to display labels, and report each id's similarity.

    At most one speaker gets the owner's name: the best match at or above the
    threshold. Others are numbered by first appearance. With no voiceprint,
    nobody is the owner — an unknown voice is never assumed to be the listener.
    """
    totals = speech_seconds(diarization.turns)
    order: List[str] = []
    for turn in sorted(diarization.turns, key=lambda t: t["start"]):
        if turn["speaker"] not in order:
            order.append(turn["speaker"])

    scores: Dict[str, float] = {}
    owner: Optional[str] = None
    reference = (voiceprint or {}).get("centroid") or []
    if reference:
        for speaker in order:
            scores[speaker] = round(cosine(diarization.embeddings.get(speaker, []), reference), 4)
        eligible = [
            s for s in order
            if scores[s] >= threshold and totals.get(s, 0.0) >= min_owner_seconds
        ]
        if eligible:
            owner = max(eligible, key=lambda s: scores[s])

    labels: Dict[str, str] = {}
    number = 0
    for speaker in order:
        if speaker == owner:
            labels[speaker] = owner_name
        else:
            number += 1
            labels[speaker] = f"{SPEAKER_PREFIX} {number}"
    return labels, scores


# ── Alignment and formatting ─────────────────────────────────────────────────

def assign_speakers(segments: List[Dict[str, Any]], turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Give each whisper segment the speaker it overlaps most; if it overlaps
    nobody (diarization dropped it as non-speech), the nearest turn."""
    assigned = []
    for segment in segments:
        best, best_overlap = None, 0.0
        for turn in turns:
            overlap = min(segment["end"], turn["end"]) - max(segment["start"], turn["start"])
            if overlap > best_overlap:
                best, best_overlap = turn["speaker"], overlap
        if best is None and turns:
            middle = (segment["start"] + segment["end"]) / 2
            best = min(turns, key=lambda t: min(abs(t["start"] - middle), abs(t["end"] - middle)))["speaker"]
        assigned.append({**segment, "speaker": best or ""})
    return assigned


def format_turns(segments: List[Dict[str, Any]]) -> str:
    """Consecutive segments by one speaker merge into a turn: 'Label: text'."""
    turns: List[Tuple[str, List[str]]] = []
    for segment in segments:
        label = segment.get("label") or segment.get("speaker") or SPEAKER_PREFIX
        if turns and turns[-1][0] == label:
            turns[-1][1].append(segment["text"])
        else:
            turns.append((label, [segment["text"]]))
    return "\n\n".join(f"{label}: {' '.join(parts).strip()}" for label, parts in turns)


_TURN = re.compile(r"^([A-Z][\w .'-]{0,40}?):\s(.*)$")


def parse_turns(text: str, labels: Optional[List[str]] = None) -> List[Tuple[str, str]]:
    """Inverse of format_turns. With `labels`, only those count as speakers
    (so 'Note: ...' inside a turn is not a new speaker)."""
    allowed = set(labels) if labels else None
    turns: List[Tuple[str, str]] = []
    for block in re.split(r"\n\s*\n", (text or "").strip()):
        match = _TURN.match(block.strip())
        if match and (allowed is None or match.group(1) in allowed):
            turns.append((match.group(1), match.group(2).strip()))
        elif turns:
            turns[-1] = (turns[-1][0], (turns[-1][1] + " " + block.strip()).strip())
    return turns


def owner_text(transcript: str, owner_name: str, labels: Optional[List[str]] = None) -> str:
    """Only the owner's turns, joined. Empty when the owner never spoke."""
    return "\n\n".join(text for speaker, text in parse_turns(transcript, labels) if speaker == owner_name)


# ── Audio ────────────────────────────────────────────────────────────────────

def _ffmpeg() -> str:
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(candidate).exists():
            return candidate
    return shutil.which("ffmpeg") or ""


@contextlib.contextmanager
def wav_copy(audio_path: Path, run: Optional[Callable[..., Any]] = None) -> Iterator[Path]:
    """A 16 kHz mono WAV copy of `audio_path` in a temp file, removed on exit.

    pyannote 4 decodes uploads itself and rejects iPhone m4a whose container
    duration disagrees with the decoded samples ("resulted in 477888 samples
    instead of 480000"), so every backend gets plain PCM instead."""
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise AudioConversionError("ffmpeg not found")
    handle, raw = tempfile.mkstemp(prefix="memnon_diar_", suffix=".wav")
    os.close(handle)
    wav = Path(raw)
    try:
        result = (run or subprocess.run)(
            [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", str(audio_path),
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", str(wav)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
            raise AudioConversionError(f"ffmpeg failed: {(result.stderr or '').strip()[-200:]}")
        yield wav
    finally:
        wav.unlink(missing_ok=True)


class AudioConversionError(RuntimeError):
    pass


# ── Backends ─────────────────────────────────────────────────────────────────

def _multipart(field_name: str, filename: str, data: bytes) -> Tuple[bytes, str]:
    boundary = "memnon" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def _http(url: str, token: str, data: Optional[bytes] = None, content_type: str = "", timeout: int = 600) -> bytes:
    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def diarize_hf_space(cfg: Dict[str, Any], audio_path: Path, token: str, http: Callable[..., bytes] = _http) -> Diarization:
    """Call the private Gradio Space in hf_space/ over Gradio's HTTP API:
    upload the file, start a `diarize` call, read the event stream."""
    base = str(cfg.get("space_url") or "").rstrip("/")
    if not base:
        raise RuntimeError("diarization.space_url is not set")
    timeout = int(cfg["timeout_seconds"])
    with wav_copy(audio_path) as wav:
        body, content_type = _multipart("files", f"{audio_path.stem}.wav", wav.read_bytes())
    uploaded = json.loads(http(f"{base}/gradio_api/upload", token, body, content_type, timeout))
    file_data = {"path": uploaded[0], "meta": {"_type": "gradio.FileData"}}
    started = json.loads(http(
        f"{base}/gradio_api/call/diarize", token,
        json.dumps({"data": [file_data]}).encode(), "application/json", timeout,
    ))
    stream = http(f"{base}/gradio_api/call/diarize/{started['event_id']}", token, None, "", timeout).decode("utf-8")
    event = ""
    for line in stream.splitlines():
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and event in {"complete", "error"}:
            data = line.split(":", 1)[1].strip()
            if event == "error":
                raise RuntimeError(f"Space returned an error: {data[:200]}")
            result = json.loads(data)[0]
            return Diarization.from_payload(result if isinstance(result, dict) else json.loads(result))
    raise RuntimeError("Space stream ended without a result")


def diarize_hf_endpoint(cfg: Dict[str, Any], audio_path: Path, token: str, http: Callable[..., bytes] = _http) -> Diarization:
    """POST raw audio to an Inference Endpoint running hf_space/handler.py."""
    url = str(cfg.get("endpoint_url") or "")
    if not url:
        raise RuntimeError("diarization.endpoint_url is not set")
    with wav_copy(audio_path) as wav:
        audio = wav.read_bytes()
    raw = http(url, token, audio, "application/octet-stream", int(cfg["timeout_seconds"]))
    return Diarization.from_payload(json.loads(raw))


def diarize_local(cfg: Dict[str, Any], audio_path: Path, token: str) -> Diarization:
    """pyannote.audio on this Mac's CPU. Slow; a fallback, not the default."""
    try:
        from pyannote.audio import Pipeline  # type: ignore
    except ImportError as exc:
        raise RuntimeError("pyannote.audio is not installed") from exc
    pipeline = Pipeline.from_pretrained(cfg["model"], token=token)
    with wav_copy(audio_path) as wav:
        output = pipeline(str(wav))
    annotation = getattr(output, "exclusive_speaker_diarization", None) or getattr(output, "speaker_diarization", output)
    labels = list(annotation.labels())
    turns = [
        {"start": float(turn.start), "end": float(turn.end), "speaker": str(speaker)}
        for turn, _track, speaker in annotation.itertracks(yield_label=True)
    ]
    embeddings: Dict[str, List[float]] = {}
    raw_embeddings = getattr(output, "speaker_embeddings", None)
    if raw_embeddings is not None:
        for index, speaker in enumerate(labels):
            embeddings[str(speaker)] = [float(x) for x in raw_embeddings[index]]
    return Diarization(turns=turns, embeddings=embeddings, model=cfg["model"])


BACKENDS: Dict[str, Callable[..., Diarization]] = {
    "hf_space": diarize_hf_space,
    "hf_endpoint": diarize_hf_endpoint,
    "local": diarize_local,
}


def run_backend(cfg: Dict[str, Any], audio_path: Path, token: str) -> Diarization:
    backend = BACKENDS.get(str(cfg["backend"]))
    if backend is None:
        raise RuntimeError(f"unknown diarization backend: {cfg['backend']}")
    return backend(cfg, audio_path, token)


# ── Entry point ──────────────────────────────────────────────────────────────

@dataclass
class DiarizedTranscript:
    text: str  # labelled turns
    labels: List[str]  # display labels in order of first appearance
    sidecar: Dict[str, Any]


def failure_class(exc: BaseException) -> str:
    """A short, text-free reason for a failed backend call, for logs and the
    note's frontmatter (`diarization: failed (<class>)`)."""
    if isinstance(exc, AudioConversionError):
        return "audio_conversion"
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in str(exc).lower():
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        return "network"
    if isinstance(exc, RuntimeError) and str(exc).startswith("Space returned an error"):
        return "space_error"
    if isinstance(exc, (ValueError, KeyError, IndexError)):
        return "bad_response"
    return "backend_error"


def unavailable_reason(cfg: Dict[str, Any], token: str) -> str:
    """Why diarization cannot run right now, or '' when it can."""
    if not cfg.get("enabled"):
        return "disabled in config"
    if not token and cfg["backend"] in {"hf_space", "hf_endpoint", "local"}:
        return "no Hugging Face token (set HF_TOKEN or the keychain item; see docs/diarization.md)"
    return ""


def diarize_transcript(
    config: Dict[str, Any],
    audio_path: Path,
    segments: List[Dict[str, Any]],
    runner: Optional[Callable[[Dict[str, Any], Path, str], Diarization]] = None,
    token: Optional[str] = None,
    status: Optional[Dict[str, str]] = None,
) -> Optional[DiarizedTranscript]:
    """Labelled transcript for `audio_path`, or None (reason logged) so the
    caller keeps the plain single-voice transcript. When diarization is
    enabled but fails, status["failure"] gets a short reason class."""
    status = {} if status is None else status
    cfg = settings(config)
    if not cfg.get("enabled"):
        return None
    token = hf_token(cfg) if token is None else token

    def failed(reason_class: str, detail: str) -> None:
        status["failure"] = reason_class
        log(f"failed for {audio_path.name}: {reason_class}: {detail}")

    if unavailable_reason(cfg, token):
        failed("no_token", unavailable_reason(cfg, token))
        return None
    if not segments:
        failed("no_timestamps", "transcript has no timestamps (needs whisper.cpp -oj output)")
        return None

    started = time.monotonic()
    try:
        diarization = (runner or run_backend)(cfg, audio_path, token)
    except (RuntimeError, OSError, ValueError, KeyError, IndexError, urllib.error.URLError) as exc:
        failed(failure_class(exc), f"{cfg['backend']}: {str(exc)[:200]}")
        return None
    if not diarization.turns:
        failed("no_speech", "no speech turns returned")
        return None
    elapsed = time.monotonic() - started

    voiceprint = load_voiceprint(resolve(config, cfg["voiceprint_path"]))
    if voiceprint is None:
        log(f"no voiceprint at {cfg['voiceprint_path']}; every speaker stays 'Speaker N' "
            "(run scripts/enroll_voiceprint.py)")
    labels, scores = label_speakers(
        diarization, voiceprint, cfg["owner_name"], float(cfg["match_threshold"]),
        float(cfg["min_owner_seconds"]),
    )
    aligned = assign_speakers(segments, diarization.turns)
    for segment in aligned:
        segment["label"] = labels.get(segment["speaker"], f"{SPEAKER_PREFIX} ?")
    ordered_labels = list(dict.fromkeys(labels[s] for s in labels))
    text = format_turns(aligned)
    totals = speech_seconds(diarization.turns)
    sidecar = {
        "version": 1,
        "audio": audio_path.name,
        "backend": cfg["backend"],
        "model": diarization.model or cfg["model"],
        "owner_name": cfg["owner_name"],
        "match_threshold": float(cfg["match_threshold"]),
        "voiceprint": bool(voiceprint),
        "elapsed_seconds": round(elapsed, 2),
        "speakers": [
            {
                "id": speaker,
                "label": labels[speaker],
                "similarity": scores.get(speaker),
                "speech_seconds": round(totals.get(speaker, 0.0), 2),
            }
            for speaker in labels
        ],
        "segments": aligned,
    }
    log(f"{audio_path.name}: {len(labels)} speakers, owner "
        f"{'found' if cfg['owner_name'] in labels.values() else 'not found'}, {elapsed:.1f}s")
    return DiarizedTranscript(text=text, labels=ordered_labels, sidecar=sidecar)


def write_sidecar(transcript_path: Path, sidecar: Dict[str, Any]) -> Path:
    path = transcript_path.with_suffix(SIDECAR_SUFFIX)
    path.write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


# ── Evaluation ───────────────────────────────────────────────────────────────

def diarization_error_rate(
    reference: List[Dict[str, Any]],
    hypothesis: List[Dict[str, Any]],
    step: float = 0.01,
    collar: float = 0.25,
) -> Dict[str, float]:
    """Frame-level DER (missed + false alarm + confusion) / reference speech.

    Speakers are mapped one-to-one greedily by overlap, so this is an upper
    bound on the optimally-mapped DER; good enough as a sanity check. Frames
    within `collar` seconds of a reference boundary are not scored. Overlapped
    speech counts each frame once, by the longest-running reference turn."""
    if not reference:
        return {"der": 0.0, "missed": 0.0, "false_alarm": 0.0, "confusion": 0.0, "scored_seconds": 0.0}
    end = max(t["end"] for t in reference + hypothesis)
    frames = int(math.ceil(end / step))

    def paint(turns: List[Dict[str, Any]]) -> List[Optional[str]]:
        track: List[Optional[str]] = [None] * frames
        for turn in sorted(turns, key=lambda t: t["end"] - t["start"]):
            for i in range(int(turn["start"] / step), min(frames, int(math.ceil(turn["end"] / step)))):
                track[i] = turn["speaker"]
        return track

    ref, hyp = paint(reference), paint(hypothesis)
    skip = [False] * frames
    for turn in reference:
        for edge in (turn["start"], turn["end"]):
            for i in range(max(0, int((edge - collar) / step)), min(frames, int(math.ceil((edge + collar) / step)))):
                skip[i] = True

    overlap: Dict[Tuple[str, str], int] = {}
    for r, h, s in zip(ref, hyp, skip):
        if r and h and not s:
            overlap[(r, h)] = overlap.get((r, h), 0) + 1
    mapping: Dict[str, str] = {}
    for (r, h), _count in sorted(overlap.items(), key=lambda kv: -kv[1]):
        if h not in mapping and r not in mapping.values():
            mapping[h] = r

    missed = false_alarm = confusion = scored = 0
    for r, h, s in zip(ref, hyp, skip):
        if s:
            continue
        if r:
            scored += 1
            if not h:
                missed += 1
            elif mapping.get(h) != r:
                confusion += 1
        elif h:
            false_alarm += 1
    total = max(scored, 1)
    return {
        "der": round((missed + false_alarm + confusion) / total, 4),
        "missed": round(missed / total, 4),
        "false_alarm": round(false_alarm / total, 4),
        "confusion": round(confusion / total, 4),
        "scored_seconds": round(scored * step, 2),
    }


def read_rttm(path: Path) -> List[Dict[str, Any]]:
    """SPEAKER <file> 1 <start> <duration> <NA> <NA> <speaker> <NA> <NA>"""
    turns = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[0] == "SPEAKER":
            start, duration = float(parts[3]), float(parts[4])
            turns.append({"start": start, "end": start + duration, "speaker": parts[7]})
    return turns
