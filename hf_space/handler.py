"""Custom handler for a Hugging Face Inference Endpoint (alternative to the
ZeroGPU Space). Memnon POSTs raw audio bytes; this returns the same JSON as
app.py. Set HF_TOKEN as an endpoint secret for the gated model."""
import os
import tempfile

import torch

from diarize_core import load_pipeline, run_pipeline


class EndpointHandler:
    def __init__(self, path=""):
        self.pipeline = load_pipeline(os.environ.get("HF_TOKEN", ""))
        if torch.cuda.is_available():
            self.pipeline.to(torch.device("cuda"))

    def __call__(self, data):
        audio = data.get("inputs", data) if isinstance(data, dict) else data
        with tempfile.NamedTemporaryFile(suffix=".audio") as handle:
            handle.write(audio)
            handle.flush()
            return run_pipeline(self.pipeline, handle.name)
