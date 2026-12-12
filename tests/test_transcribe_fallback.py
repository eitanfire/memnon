"""Cloud transcription fallback (functions/workflows/ai.py). Mocked HTTP only."""
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions"))
import ai_chat  # noqa: E402
from workflows import ai  # noqa: E402


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _ok(text):
    return _Response(json.dumps({"text": f" {text} "}).encode())


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(b"{}"))


class TranscribeFallbackTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {"HUGGING_FACE_API_KEY": "hf-test"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def _run(self, responses, audio=b"\0" * 1024):
        with patch.object(ai.urllib.request, "urlopen", side_effect=responses) as urlopen:
            text = ai.transcribe_audio_bytes(audio, "memo.m4a", "sk-test")
        return text, urlopen.call_args_list

    def test_openai_first(self):
        text, calls = self._run([_ok("hello there")])
        self.assertEqual(text, "hello there")
        self.assertEqual(calls[0].args[0].full_url, ai.OPENAI_TRANSCRIBE_URL)
        self.assertIn(b"whisper-1", calls[0].args[0].data)

    def test_quota_falls_back_to_pinned_hf_whisper(self):
        text, calls = self._run([_http_error(ai.OPENAI_TRANSCRIBE_URL, 429), _ok("from hf")])
        self.assertEqual(text, "from hf")
        request = calls[1].args[0]
        self.assertEqual(request.full_url, ai.HF_TRANSCRIBE_URL)
        self.assertIn(b"openai/whisper-large-v3:deepinfra", request.data)
        self.assertEqual(request.get_header("Authorization"), "Bearer hf-test")

    def test_timeout_falls_back(self):
        text, _ = self._run([urllib.error.URLError("timed out"), _ok("from hf")])
        self.assertEqual(text, "from hf")

    def test_bad_request_is_not_retried_elsewhere(self):
        with self.assertRaises(urllib.error.HTTPError):
            self._run([_http_error(ai.OPENAI_TRANSCRIBE_URL, 400)])

    def test_all_failing_raises(self):
        with self.assertRaises(ai_chat.AllProvidersFailed):
            self._run([_http_error(ai.OPENAI_TRANSCRIBE_URL, 429), _http_error(ai.HF_TRANSCRIBE_URL, 503)])

    def test_long_audio_is_chunked_and_joined_in_order(self):
        chunks = [(b"a", "chunk-000.m4a"), (b"b", "chunk-001.m4a")]
        with patch.object(ai, "CHUNK_TRIGGER_BYTES", 10), \
                patch.object(ai, "split_audio", return_value=chunks) as split:
            text, calls = self._run(
                [_http_error(ai.OPENAI_TRANSCRIBE_URL, 429), _ok("first half"), _http_error(ai.OPENAI_TRANSCRIBE_URL, 429), _ok("second half")],
                audio=b"\0" * 100,
            )
        split.assert_called_once()
        self.assertEqual(text, "first half second half")
        self.assertEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
