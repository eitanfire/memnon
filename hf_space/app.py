"""Memnon diarization Space: pyannote speaker diarization on ZeroGPU.

Deploy as a PRIVATE Gradio Space under your own account with ZeroGPU
hardware (see docs/diarization.md). Add HF_TOKEN as a Space secret so the
gated pyannote model can download. Memnon calls the `diarize` API endpoint
from src/diarization.py with your token; nothing is stored here.

Returns JSON: {"model", "turns": [{"start", "end", "speaker"}],
"embeddings": {speaker: [floats]}}.
"""
import os

import gradio as gr
import spaces
import torch

from diarize_core import MODEL_ID, load_pipeline, run_pipeline

pipeline = load_pipeline(os.environ.get("HF_TOKEN", ""))
pipeline.to(torch.device("cuda"))


def _duration(audio_path):
    # About 1 GPU-second per minute of audio, plus model warm-up; ZeroGPU
    # stops the call at this limit, so leave headroom for long recordings.
    try:
        import soundfile

        minutes = soundfile.info(audio_path).duration / 60
    except Exception:
        minutes = 60
    return int(min(300, 30 + minutes * 3))


@spaces.GPU(duration=_duration)
def diarize(audio_path):
    return run_pipeline(pipeline, audio_path)


demo = gr.Interface(
    fn=diarize,
    inputs=gr.File(type="filepath", label="Audio"),
    outputs=gr.JSON(label="Diarization"),
    title=f"Memnon diarization ({MODEL_ID})",
    api_name="diarize",
)

if __name__ == "__main__":
    demo.launch()
