"""Shared by the Space (app.py) and an Inference Endpoint (handler.py)."""
import os

MODEL_ID = os.environ.get("DIARIZATION_MODEL", "pyannote/speaker-diarization-community-1")


def load_pipeline(token):
    from pyannote.audio import Pipeline

    return Pipeline.from_pretrained(MODEL_ID, token=token or None)


def run_pipeline(pipeline, audio_path):
    output = pipeline(audio_path)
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
