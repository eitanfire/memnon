"""Shared by the Space (app.py) and an Inference Endpoint (handler.py)."""
import os
import shutil
import subprocess
import tempfile

MODEL_ID = os.environ.get("DIARIZATION_MODEL", "pyannote/speaker-diarization-community-1")


def load_pipeline(token):
    from pyannote.audio import Pipeline

    return Pipeline.from_pretrained(MODEL_ID, token=token or None)


def load_audio(audio_path):
    """Decode any upload to 16 kHz mono with ffmpeg and hand pyannote an
    in-memory waveform. pyannote 4's own decoder rejects iPhone m4a whose
    container duration disagrees with the samples ("resulted in 477888
    samples instead of 480000"). Without ffmpeg, the path is passed as is."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return audio_path
    import soundfile
    import torch

    with tempfile.NamedTemporaryFile(suffix=".wav") as wav:
        subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", audio_path,
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", wav.name],
            check=True, capture_output=True,
        )
        samples, rate = soundfile.read(wav.name, dtype="float32", always_2d=True)
    return {"waveform": torch.from_numpy(samples.T.copy()), "sample_rate": rate}


def run_pipeline(pipeline, audio_path):
    output = pipeline(load_audio(audio_path))
    # exclusive_speaker_diarization has no overlapping turns, which is what
    # aligning to whisper segments needs; speaker_embeddings follow the
    # label order of speaker_diarization.
    exclusive = getattr(output, "exclusive_speaker_diarization", None)
    regular = getattr(output, "speaker_diarization", output)
    annotation = exclusive if exclusive is not None else regular
    turns = [
        {"start": round(float(turn.start), 3), "end": round(float(turn.end), 3), "speaker": str(speaker)}
        for turn, _track, speaker in annotation.itertracks(yield_label=True)
    ]
    embeddings = {}
    raw = getattr(output, "speaker_embeddings", None)
    if raw is not None:
        for index, speaker in enumerate(regular.labels()):
            embeddings[str(speaker)] = [round(float(x), 6) for x in raw[index]]
    return {"model": MODEL_ID, "turns": turns, "embeddings": embeddings}
