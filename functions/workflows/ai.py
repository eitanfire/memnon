from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request

import ai_chat


def _call_json_completion(prompt: str, api_key: str) -> dict:
    """Strict-JSON completion. api_key is the OpenAI key; Hugging Face takes
    over when OpenAI can't answer. The answering provider and model ride
    along as _ai_backend / _model."""
    parsed, result = ai_chat.chat_json(
        [
            {"role": "system", "content": "You return strict JSON only."},
            {"role": "user", "content": prompt},
        ],
        purpose="workflow_note",
        timeout=45,
        keys={"openai": api_key},
    )
    if isinstance(parsed, dict):
        parsed["_ai_backend"] = result.provider
        parsed["_model"] = result.model
    return parsed


def generate_professional_note(
    source_text: str,
    context_hint: str,
    profile: dict,
    api_key: str,
    *,
    allow_next_step: bool = True,
) -> dict:
    next_step_rule = (
        "next_step should be one concrete action when the source supports it\n"
        "- if the source does not support a concrete next step, return an empty string for next_step"
        if allow_next_step
        else "return an empty string for next_step\n"
        "- do not infer or invent a next step when the source does not explicitly contain one"
    )
    prompt = f"""Turn this captured thought into one useful professional note.

Return strict JSON with:
- title
- framing_line
- summary
- next_step
- source_quote

Rules:
- one note only
- title should be specific enough to feel worth revisiting, but short enough to read like a saved note title rather than a headline; condense it from the summary you write below, not from a separate read of the source
- prefer the concrete topic, person, product, or decision over generic role labels
- if the source is not teacher-specific, do not inject teacher framing from the saved profile
- framing_line should describe why this saved object is worth keeping, not just that it is professional
- framing_line should read like a saved object worth reopening, not an executive summary
- summary should describe what this capture actually is and what it actually contains, in plain language a stranger could use without hearing the recording -- not a single takeaway
- scale the summary's length to the source's actual topic density: a short note or reminder gets one to two sentences; a single-topic conversation gets two to four sentences; a long, multi-topic recording (a talk, a workshop, a meeting covering several distinct subjects) should use multiple sentences or bullet points, one per distinct topic, instead of compressing everything into one sentence -- do not pad a short source into a long summary, and do not compress a long, multi-topic source into one
- summary should name the concrete specifics the source actually gives (who is involved, what the deliverable or decision is, any date mentioned) instead of a vague paraphrase
- if the source leaves a specific detail genuinely unresolved (for example, which document, whose deadline, or which meeting), say so directly in framing_line instead of silently picking one interpretation
- next_step should be derived from the summary you just wrote, not independently re-read from the source
- {next_step_rule}
- if the summary describes reference material, a recorded talk, or anything with no owner-side action, next_step must be an empty string -- do not invent one to fill the field
- if next_step is present, keep summary distinct from the action; do not use the same sentence for both
- source_quote must be copied verbatim, word-for-word, from the source text -- never paraphrased, shortened with your own words, or invented
- source_quote should be the single sentence (or short passage) from the source that best illustrates or connects to the summary you wrote, not just whatever appears first
- practical, direct language
- avoid phrases like "professional note worth shaping", "important for ensuring", "crucial to ensure", "competitive landscape", or "clear direction for positioning"
- do not mention workflows, confidence, or routing
- use the saved profile only when it clearly matches the source text or context hint
- do not import domain-specific interpretations that are not present in the source text

Optional saved profile:
- lane: {profile.get("lane", "professional")}
- profession: {profile.get("profession", "professional")}
- reflection_style: {profile.get("reflection_style", "practical")}

Context hint: {context_hint or "(none)"}

Source text:
{source_text}
"""
    return _call_json_completion(prompt, api_key)


def generate_social_post(
    source_text: str,
    context_hint: str,
    profile: dict,
    api_key: str,
) -> dict:
    prompt = f"""Turn this saved result into one concise public-facing social post draft.

Return strict JSON with:
- title
- framing_line
- body
- sections

Rules:
- one draft only
- body should read like a clean post draft the user can copy as-is
- keep it public-facing and concise
- stay grounded in the source text
- do not expose internal workflow language
- do not add hashtags unless the source clearly supports them
- sections may be an empty array or at most one short support section
- do not mention derivation or lineage

Optional saved profile:
- lane: {profile.get("lane", "professional")}
- profession: {profile.get("profession", "professional")}

Context hint: {context_hint or "(none)"}

Source text:
{source_text}
"""
    return _call_json_completion(prompt, api_key)


def generate_professional_analysis(
    source_text: str,
    context_hint: str,
    profile: dict,
    api_key: str,
) -> dict:
    prompt = f"""Turn this saved result into one concise professional analysis.

Return strict JSON with:
- title
- framing_line
- body
- sections

Rules:
- one analysis only
- body should summarize the central read in plain language
- sections should contain 2 or 3 short analytical blocks with label and text
- keep it grounded in the source text
- do not add teacher-specific framing unless the source clearly supports it
- do not expose workflow language, derivation, or lineage
- avoid generic business filler

Optional saved profile:
- lane: {profile.get("lane", "professional")}
- profession: {profile.get("profession", "professional")}

Context hint: {context_hint or "(none)"}

Source text:
{source_text}
"""
    return _call_json_completion(prompt, api_key)


def load_openai_api_key() -> str:
    return os.environ.get("OPENAI_API_KEY", "")


OPENAI_TRANSCRIBE_URL = "https://api.openai.com/v1/audio/transcriptions"
HF_TRANSCRIBE_URL = "https://router.huggingface.co/v1/audio/transcriptions"
OPENAI_TRANSCRIBE_MODEL = "whisper-1"
# Pinned like the chat model: DeepInfra keeps no audio or transcripts.
HF_TRANSCRIBE_MODEL = "openai/whisper-large-v3:deepinfra"
# OpenAI rejects files over 25 MB; long captures (a 47-min meeting is ~43 MB
# of m4a) are cut into compact segments first.
CHUNK_TRIGGER_BYTES = 20 * 1024 * 1024
CHUNK_SECONDS = 600


def _multipart(fields: dict, audio_bytes: bytes, filename: str) -> tuple[bytes, str]:
    boundary = "MemnonWhisper" + hashlib.md5(audio_bytes[:64]).hexdigest()
    ext = Path(filename).suffix.lower() or ".m4a"
    mime = "audio/mp4" if ext in (".m4a", ".mp4") else f"audio/{ext.lstrip('.')}"
    head = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    )
    body = head + (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + audio_bytes + f"\r\n--{boundary}--\r\n".encode()
    return body, boundary


def _transcribe_once(audio_bytes: bytes, filename: str, provider: str, api_key: str) -> str:
    url, model = (
        (OPENAI_TRANSCRIBE_URL, OPENAI_TRANSCRIBE_MODEL)
        if provider == "openai"
        else (HF_TRANSCRIBE_URL, os.environ.get("MEMNON_HF_TRANSCRIBE_MODEL", "") or HF_TRANSCRIBE_MODEL)
    )
    body, boundary = _multipart({"model": model, "language": "en"}, audio_bytes, filename)
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(req, timeout=300) as response:
        return json.loads(response.read())["text"].strip()


def _transcribe_with_fallback(audio_bytes: bytes, filename: str, keys: dict) -> str:
    failures = []
    for provider in ai_chat.provider_order():
        api_key = keys.get(provider) or ""
        if provider not in ("openai", "huggingface") or not api_key:
            failures.append(f"{provider} unavailable")
            continue
        try:
            text = _transcribe_once(audio_bytes, filename, provider, api_key)
        except urllib.error.HTTPError as exc:
            if exc.code in ai_chat.FALLBACK_STATUSES or exc.code >= 500:
                failures.append(f"{provider} HTTP {exc.code}")
                print(f"[transcribe] {provider} HTTP {exc.code}; trying next provider")
                continue
            raise
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            failures.append(f"{provider} unreachable: {type(exc).__name__}")
            print(f"[transcribe] {provider} unreachable; trying next provider")
            continue
        print(f"[transcribe] answered by {provider}")
        return text
    raise ai_chat.AllProvidersFailed(f"transcribe: no provider answered ({'; '.join(failures)})")


def _ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or ""


def split_audio(audio_bytes: bytes, filename: str, chunk_seconds: int = CHUNK_SECONDS) -> list[tuple[bytes, str]]:
    """Cut audio into mono 16 kHz m4a segments (~5 MB per 10 min), in order."""
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg:
        raise RuntimeError("ffmpeg unavailable for chunking long audio")
    ext = Path(filename).suffix.lower() or ".m4a"
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / f"source{ext}"
        source.write_bytes(audio_bytes)
        subprocess.run(
            [ffmpeg, "-loglevel", "error", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "aac", "-b:a", "64k", "-f", "segment", "-segment_time", str(chunk_seconds),
             "-reset_timestamps", "1", str(Path(tmp) / "chunk-%03d.m4a")],
            check=True, capture_output=True, timeout=600,
        )
        return [(p.read_bytes(), p.name) for p in sorted(Path(tmp).glob("chunk-*.m4a"))]


def transcribe_audio_bytes(audio_bytes: bytes, filename: str, api_key: str) -> str:
    """Whisper transcription: OpenAI first, HF-hosted whisper-large-v3 when
    OpenAI can't answer. api_key is the OpenAI key; the HF key comes from
    HUGGING_FACE_API_KEY. Long audio is transcribed in segments."""
    keys = {**ai_chat.default_keys(), **({"openai": api_key} if api_key else {})}
    if len(audio_bytes) <= CHUNK_TRIGGER_BYTES:
        return _transcribe_with_fallback(audio_bytes, filename, keys)
    parts = [_transcribe_with_fallback(chunk, name, keys) for chunk, name in split_audio(audio_bytes, filename)]
    return " ".join(part for part in parts if part).strip()
