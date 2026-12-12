"""Chat client with provider fallback (functions/ai_chat.py, src/ai_chat.py).

Mocked HTTP only: nothing here reaches the network.
"""
import io
import json
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import ai_chat  # noqa: E402
import voice_pipeline as vp  # noqa: E402

KEYS = {"openai": "sk-test", "huggingface": "hf-test"}


def _reply(content, finish_reason="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


def _http_error(url, code, body=b"{}"):
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(body))


class FakePost:
    """Answers per provider: a dict reply, or an exception to raise."""

    def __init__(self, openai=None, huggingface=None):
        self.answers = {"openai": list(openai or []), "huggingface": list(huggingface or [])}
        self.calls = []

    def __call__(self, url, payload, headers):
        provider = "openai" if url == ai_chat.OPENAI_URL else "huggingface"
        self.calls.append((provider, payload, headers))
        answer = self.answers[provider].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class ChatFallbackTests(unittest.TestCase):
    def setUp(self):
        ai_chat._cooldown_until.clear()
        self.env = patch.dict("os.environ", {}, clear=False)
        self.env.start()
        for name in ("MEMNON_AI_PROVIDERS", "MEMNON_HF_CHAT_MODEL", "MEMNON_HF_JSON_MODE"):
            __import__("os").environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        ai_chat._cooldown_until.clear()

    def test_openai_answers_first_by_default(self):
        post = FakePost(openai=[_reply("hi")])
        result = ai_chat.chat([{"role": "user", "content": "x"}], keys=KEYS, post=post)
        self.assertEqual((result.text, result.provider, result.model), ("hi", "openai", "gpt-4o-mini"))
        self.assertEqual([c[0] for c in post.calls], ["openai"])

    def test_quota_exhausted_falls_back_to_pinned_hf_provider(self):
        quota = _http_error(ai_chat.OPENAI_URL, 429, b'{"error":{"code":"insufficient_quota"}}')
        post = FakePost(openai=[quota], huggingface=[_reply("from hf")])
        result = ai_chat.chat([{"role": "user", "content": "x"}], keys=KEYS, post=post)
        self.assertEqual(result.provider, "huggingface")
        self.assertEqual(result.model, ai_chat.DEFAULT_HF_MODEL)
        self.assertTrue(result.model.endswith(":deepinfra"))  # pinned, never :auto
        self.assertEqual(post.calls[1][2]["Authorization"], "Bearer hf-test")

    def test_quota_failure_cools_the_provider_down(self):
        quota = _http_error(ai_chat.OPENAI_URL, 429, b'{"error":{"code":"insufficient_quota"}}')
        post = FakePost(openai=[quota], huggingface=[_reply("a"), _reply("b")])
        ai_chat.chat([{"role": "user", "content": "x"}], keys=KEYS, post=post)
        ai_chat.chat([{"role": "user", "content": "y"}], keys=KEYS, post=post)
        self.assertEqual([c[0] for c in post.calls], ["openai", "huggingface", "huggingface"])

    def test_falls_back_on_auth_server_errors_and_timeouts(self):
        for failure in (
            _http_error(ai_chat.OPENAI_URL, 401),
            _http_error(ai_chat.OPENAI_URL, 402),
            _http_error(ai_chat.OPENAI_URL, 503),
            urllib.error.URLError("down"),
            socket.timeout("slow"),
        ):
            ai_chat._cooldown_until.clear()
            post = FakePost(openai=[failure], huggingface=[_reply("ok")])
            result = ai_chat.chat([{"role": "user", "content": "x"}], keys=KEYS, post=post)
            self.assertEqual(result.provider, "huggingface", failure)

    def test_no_fallback_on_bad_request(self):
        post = FakePost(openai=[_http_error(ai_chat.OPENAI_URL, 400, b'{"error":"bad param"}')])
        with self.assertRaises(RuntimeError) as ctx:
            ai_chat.chat([{"role": "user", "content": "x"}], keys=KEYS, post=post)
        self.assertNotIsInstance(ctx.exception, ai_chat.AllProvidersFailed)
        self.assertEqual([c[0] for c in post.calls], ["openai"])

    def test_provider_order_from_env_and_missing_key_skipped(self):
        with patch.dict("os.environ", {"MEMNON_AI_PROVIDERS": "huggingface,openai"}):
            post = FakePost(huggingface=[_reply("hf")])
            self.assertEqual(ai_chat.chat([], keys=KEYS, post=post).provider, "huggingface")
        post = FakePost(huggingface=[_reply("hf")])
        result = ai_chat.chat([], keys={"openai": "", "huggingface": "hf"}, post=post, providers=["openai", "huggingface"])
        self.assertEqual(result.provider, "huggingface")

    def test_all_providers_failing_raises_retryable_error(self):
        post = FakePost(openai=[_http_error(ai_chat.OPENAI_URL, 429)],
                        huggingface=[_http_error(ai_chat.HF_URL, 502)])
        with self.assertRaises(ai_chat.AllProvidersFailed):
            ai_chat.chat([], keys=KEYS, post=post)

    def test_hf_json_mode_without_response_format_asks_in_prompt(self):
        with patch.dict("os.environ", {"MEMNON_HF_JSON_MODE": "0"}):
            post = FakePost(huggingface=[_reply('```json\n{"a": 1}\n```')])
            parsed, result = ai_chat.chat_json([{"role": "user", "content": "x"}], keys=KEYS,
                                               providers=["huggingface"], post=post)
        payload = post.calls[0][1]
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertEqual(parsed, {"a": 1})

    def test_json_repair_path_retries_once(self):
        post = FakePost(huggingface=[_reply('{"a": '), _reply('{"a": 2}')])
        parsed, _ = ai_chat.chat_json([], keys=KEYS, providers=["huggingface"], post=post)
        self.assertEqual(parsed, {"a": 2})
        self.assertEqual(len(post.calls), 2)
        self.assertEqual(post.calls[0][1]["response_format"], {"type": "json_object"})

    def test_log_line_names_provider_not_prompt(self):
        post = FakePost(openai=[_reply("ok")])
        with patch("builtins.print") as printed:
            ai_chat.chat([{"role": "user", "content": "therapy secret"}], keys=KEYS, post=post, purpose="note")
        logged = " ".join(str(c.args) for c in printed.call_args_list)
        self.assertIn("openai", logged)
        self.assertNotIn("therapy secret", logged)

    def test_functions_and_src_copies_match(self):
        self.assertEqual((ROOT / "functions" / "ai_chat.py").read_text(), (ROOT / "src" / "ai_chat.py").read_text())


class PipelineRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name in ("raw", "archive", "failed", "notes", "runtime", "inbox"):
            (root / name).mkdir()
        self.raw = root / "raw"
        self.audio = self.raw / "memo.m4a"
        self.audio.write_bytes(b"\0" * 8192)
        self.config = {
            "raw_audio_dir": str(self.raw),
            "archive_audio_dir": str(root / "archive"),
            "failed_audio_dir": str(root / "failed"),
            "runtime_dir": str(root / "runtime"),
            "state_file": str(root / "runtime" / "state.json"),
            "ai": {"backend": "openai_http", "api_key": "sk-test", "retry_backoff_seconds": 3600},
            "transcription": {"backend": "mock"},
            "obsidian_inbox_dir": str(root / "inbox"),
            "gpt_handoff": {"enabled": False},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _process(self):
        failed = ai_chat.AllProvidersFailed("note: no provider answered")
        with patch.object(vp, "transcribe_audio", return_value=("a long enough transcript here", None)), \
                patch.object(vp, "detect_workflow", side_effect=lambda t, c: ("default", "fallback", t)), \
                patch.object(vp, "run_ai", side_effect=failed):
            return vp.process_file(self.config, self.audio)

    def test_all_providers_failing_leaves_audio_in_raw(self):
        result = self._process()
        self.assertEqual(result.status, "retry")
        self.assertTrue(self.audio.exists())
        self.assertEqual(list(Path(self.config["failed_audio_dir"]).iterdir()), [])

    def test_other_failures_still_move_to_failed(self):
        with patch.object(vp, "transcribe_audio", side_effect=RuntimeError("whisper crashed")):
            result = vp.process_file(self.config, self.audio)
        self.assertEqual(result.status, "error")
        self.assertFalse(self.audio.exists())

    def test_process_pending_backs_off_then_retries(self):
        candidate = vp.CandidateAudio(lane="batch", path=self.audio)
        retry = vp.ProcessResult("retry", "batch", str(self.audio), None, None, None, None, "no provider")
        with patch.object(vp, "candidate_files", return_value=[candidate]), \
                patch.object(vp, "is_locally_readable", return_value=True), \
                patch.object(vp, "write_last_run"), \
                patch.object(vp, "process_file", return_value=retry) as process:
            vp.process_pending(self.config)  # first poll: size snapshot only
            vp.process_pending(self.config)  # stable: attempt 1, fails
            vp.process_pending(self.config)  # within backoff: skipped
            self.assertEqual(process.call_count, 1)
            state = json.loads(Path(self.config["state_file"]).read_text())
            entry = next(iter(state["processed"].values()))
            self.assertEqual((entry["status"], entry["attempts"]), ("retry", 1))
            entry["next_attempt_at"] = time.time() - 1
            Path(self.config["state_file"]).write_text(json.dumps(state))
            vp.process_pending(self.config)  # backoff elapsed: attempt 2
            self.assertEqual(process.call_count, 2)
            state = json.loads(Path(self.config["state_file"]).read_text())
            self.assertEqual(next(iter(state["processed"].values()))["attempts"], 2)

    def test_lane_action_ai_failure_retries_without_duplicates(self):
        root = Path(self.tmp.name)
        intake = root / "intake.jsonl"
        coaching_dir = root / "coaching"
        coaching_dir.mkdir()
        self.config["lane_actions"] = {
            "professional": {"append_jsonl": str(intake), "generate_coaching_note": True},
        }
        self.config["note_template_path"] = str(ROOT / "templates" / "voice-note.md")
        self.config["tag_reference_dirs"] = []
        payload = {"title": "Team sync", "summary": "S", "action_items": [], "suggested_tags": []}
        coaching = Mock(side_effect=[
            ai_chat.AllProvidersFailed("coaching: no provider answered"),
            {"coaching_title": "Coaching", "observations": "O"},
        ])

        def fake_coaching_note(config, source_note_path, transcript, file_mtime, coaching):
            path = coaching_dir / f"{source_note_path.stem}-coaching.md"
            path.write_text(coaching["observations"])
            return path

        candidate = vp.CandidateAudio(lane="batch", path=self.audio)
        with patch.object(vp, "candidate_files", side_effect=lambda c: [candidate] if self.audio.exists() else []), \
                patch.object(vp, "is_locally_readable", return_value=True), \
                patch.object(vp, "write_last_run"), \
                patch.object(vp, "transcribe_audio", return_value=("a long enough transcript here", None)), \
                patch.object(vp, "detect_workflow", side_effect=lambda t, c: ("professional", "keyword", t)), \
                patch.object(vp, "run_ai", return_value=payload), \
                patch.object(vp, "load_context_feeds", return_value=""), \
                patch.object(vp, "run_ai_coaching_analysis", coaching), \
                patch.object(vp, "write_coaching_note", side_effect=fake_coaching_note), \
                patch.object(vp, "maybe_run_orchestration"):
            vp.process_pending(self.config)  # first poll: size snapshot only
            [first] = vp.process_pending(self.config)  # note AI ok, coaching AI fails

            self.assertEqual(first.status, "retry")
            self.assertTrue(self.audio.exists())
            self.assertEqual(list(Path(self.config["archive_audio_dir"]).rglob("*")), [])
            self.assertEqual(list(Path(self.config["failed_audio_dir"]).iterdir()), [])
            self.assertEqual(list(Path(self.config["obsidian_inbox_dir"]).rglob("*.md")), [])
            self.assertFalse(intake.exists())
            self.assertEqual(list(coaching_dir.iterdir()), [])

            state = json.loads(Path(self.config["state_file"]).read_text())
            entry = next(iter(state["processed"].values()))
            entry["next_attempt_at"] = time.time() - 1
            Path(self.config["state_file"]).write_text(json.dumps(state))
            [second] = vp.process_pending(self.config)  # backoff elapsed: completes

        self.assertEqual(second.status, "done", second.error)
        self.assertFalse(self.audio.exists())
        self.assertTrue(Path(second.archived_audio_path).exists())
        self.assertEqual(len([p for p in Path(self.config["archive_audio_dir"]).rglob("*") if p.is_file()]), 1)
        self.assertEqual(len(list(Path(self.config["obsidian_inbox_dir"]).rglob("*.md"))), 1)
        lines = intake.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["source_audio_path"], second.archived_audio_path)
        self.assertEqual(len(list(coaching_dir.iterdir())), 1)
        state = json.loads(Path(self.config["state_file"]).read_text())
        self.assertEqual([e["status"] for e in state["processed"].values()], ["done"])

    def test_note_records_the_answering_backend(self):
        quota = _http_error(ai_chat.OPENAI_URL, 429, b'{"error":{"code":"insufficient_quota"}}')
        post = FakePost(openai=[quota], huggingface=[_reply('{"title": "T", "summary": "S"}')])
        ai_chat._cooldown_until.clear()
        config = {"ai": {"backend": "openai_http", "api_key": "sk", "hf_api_key": "hf"}}
        real_chat = ai_chat.chat
        with patch.object(vp, "collect_preferred_tags", return_value=[]), \
                patch.object(vp, "ai_prompt", return_value="prompt"), \
                patch.object(vp, "lane_ai_instruction", return_value=""), \
                patch.object(vp.ai_chat, "chat", side_effect=lambda m, **kw: real_chat(m, post=post, **kw)):
            payload = vp.run_ai_openai_http(config, "transcript")
        ai_chat._cooldown_until.clear()
        self.assertEqual(payload["ai_backend"], "huggingface")
        self.assertEqual(payload["ai_model"], ai_chat.DEFAULT_HF_MODEL)


if __name__ == "__main__":
    unittest.main()
