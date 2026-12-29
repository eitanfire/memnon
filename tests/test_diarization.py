"""Speaker diarization (src/diarization.py) and its use downstream."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import context_pack as cp  # noqa: E402
import diarization as dz  # noqa: E402
import voice_pipeline as vp  # noqa: E402

NOW = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
OWNER = [1.0, 0.0, 0.0, 0.0]
PARENT = [0.0, 1.0, 0.0, 0.0]
KID = [0.1, 0.2, 0.97, 0.0]

SEGMENTS = [
    {"start": 0.0, "end": 4.0, "text": "Thanks for coming in today."},
    {"start": 4.2, "end": 7.0, "text": "Of course. Sam is my wife, by the way."},
    {"start": 7.1, "end": 9.0, "text": "She teaches upstairs."},
    {"start": 9.5, "end": 12.0, "text": "Nice to meet you both."},
]
TURNS = [
    {"start": 0.0, "end": 4.1, "speaker": "SPEAKER_01"},
    {"start": 4.1, "end": 9.2, "speaker": "SPEAKER_00"},
    {"start": 9.3, "end": 12.0, "speaker": "SPEAKER_01"},
]


def fake_runner(embeddings=None):
    def run(cfg, audio_path, token):
        return dz.Diarization(
            turns=TURNS,
            embeddings=embeddings if embeddings is not None else {"SPEAKER_00": PARENT, "SPEAKER_01": [0.9, 0.1, 0, 0]},
            model="fake",
        )
    return run


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir()
        self.audio = self.root / "Recording 1.m4a"
        self.audio.write_bytes(b"\0" * 8000)
        self.config = {
            "_config_dir": str(self.root),
            "runtime_dir": str(self.root / "runtime"),
            "diarization": {"enabled": True, "backend": "hf_space", "space_url": "https://x.hf.space"},
        }
        self.write_voiceprint(OWNER)

    def tearDown(self):
        self.tmp.cleanup()

    def write_voiceprint(self, centroid):
        (self.root / "runtime" / "voiceprint.json").write_text(json.dumps({"centroid": centroid}))


class TokenAndFallbackTests(Base):
    def test_token_from_env_then_keychain(self):
        with patch.dict(os.environ, {"HF_TOKEN": "hf_env"}):
            self.assertEqual(dz.hf_token(dz.DEFAULTS), "hf_env")
        ok = subprocess.CompletedProcess([], 0, stdout="hf_keychain\n", stderr="")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dz.hf_token(dz.DEFAULTS, run=lambda *a, **k: ok), "hf_keychain")
            missing = subprocess.CompletedProcess([], 44, stdout="", stderr="not found")
            self.assertEqual(dz.hf_token(dz.DEFAULTS, run=lambda *a, **k: missing), "")

    def test_no_token_keeps_single_voice_and_logs_why(self):
        called = []
        with patch("builtins.print") as printed:
            result = dz.diarize_transcript(self.config, self.audio, SEGMENTS,
                                           runner=lambda *a: called.append(a), token="")
        self.assertIsNone(result)
        self.assertEqual(called, [])
        self.assertIn("no Hugging Face token", printed.call_args[0][0])
        self.assertIn("no_token", printed.call_args[0][0])

    def test_disabled_or_no_timestamps_or_backend_error_falls_back(self):
        self.config["diarization"]["enabled"] = False
        self.assertIsNone(dz.diarize_transcript(self.config, self.audio, SEGMENTS, runner=fake_runner(), token="t"))
        self.config["diarization"]["enabled"] = True
        with patch("builtins.print") as printed:
            self.assertIsNone(dz.diarize_transcript(self.config, self.audio, [], runner=fake_runner(), token="t"))
        self.assertIn("no timestamps", printed.call_args[0][0])

        def broken(*_a):
            raise RuntimeError("pyannote.audio is not installed")

        with patch("builtins.print") as printed:
            self.assertIsNone(dz.diarize_transcript(self.config, self.audio, SEGMENTS, runner=broken, token="t"))
        self.assertIn("not installed", printed.call_args[0][0])

    def test_local_backend_without_pyannote_is_a_clean_error(self):
        with patch.dict(sys.modules, {"pyannote": None, "pyannote.audio": None}):
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                dz.diarize_local(dz.settings(self.config), self.audio, "t")

    def test_config_switch_picks_backend(self):
        seen = []
        fakes = {name: (lambda n: lambda cfg, path, token: seen.append(n) or dz.Diarization(TURNS))(name)
                 for name in ("hf_space", "hf_endpoint", "local")}
        with patch.dict(dz.BACKENDS, fakes):
            for name in ("hf_endpoint", "local", "hf_space"):
                self.config["diarization"]["backend"] = name
                dz.run_backend(dz.settings(self.config), self.audio, "t")
        self.assertEqual(seen, ["hf_endpoint", "local", "hf_space"])
        self.config["diarization"]["backend"] = "nope"
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            dz.run_backend(dz.settings(self.config), self.audio, "t")


class LabellingTests(Base):
    def test_owner_matched_by_voiceprint_others_numbered(self):
        result = dz.diarize_transcript(self.config, self.audio, SEGMENTS, runner=fake_runner(), token="t")
        self.assertEqual(result.labels, ["Eitan", "Speaker 1"])
        self.assertEqual(result.text, (
            "Eitan: Thanks for coming in today.\n\n"
            "Speaker 1: Of course. Sam is my wife, by the way. She teaches upstairs.\n\n"
            "Eitan: Nice to meet you both."
        ))
        speakers = {s["label"]: s for s in result.sidecar["speakers"]}
        self.assertGreater(speakers["Eitan"]["similarity"], 0.9)
        self.assertEqual(len(result.sidecar["segments"]), 4)
        self.assertEqual(result.sidecar["segments"][1]["label"], "Speaker 1")

    def test_below_threshold_or_no_voiceprint_never_assumes_owner(self):
        labels, scores = dz.label_speakers(dz.Diarization(TURNS, {"SPEAKER_00": PARENT, "SPEAKER_01": KID}),
                                           {"centroid": OWNER}, "Eitan", 0.55)
        self.assertEqual(sorted(labels.values()), ["Speaker 1", "Speaker 2"])
        self.assertLess(max(scores.values()), 0.55)
        labels, _ = dz.label_speakers(dz.Diarization(TURNS, {"SPEAKER_01": OWNER}), None, "Eitan", 0.55)
        self.assertNotIn("Eitan", labels.values())

    def test_only_best_match_gets_owner_name(self):
        both = {"SPEAKER_00": [0.8, 0.2, 0, 0], "SPEAKER_01": [0.95, 0.05, 0, 0]}
        labels, _ = dz.label_speakers(dz.Diarization(TURNS, both), {"centroid": OWNER}, "Eitan", 0.55)
        self.assertEqual(labels, {"SPEAKER_01": "Eitan", "SPEAKER_00": "Speaker 1"})

    def test_centroid_and_cosine(self):
        c = dz.centroid([[2, 0], [0, 2]])
        self.assertAlmostEqual(dz.cosine(c, [1, 1]), 1.0)
        self.assertEqual(dz.cosine([1, 0], [1, 0, 0]), -1.0)

    def test_parse_turns_round_trip_and_owner_text(self):
        text = dz.format_turns([
            {"label": "Eitan", "text": "One."}, {"label": "Eitan", "text": "Two."},
            {"label": "Speaker 1", "text": "Note: three."},
        ])
        self.assertEqual(dz.parse_turns(text, ["Eitan", "Speaker 1"]),
                         [("Eitan", "One. Two."), ("Speaker 1", "Note: three.")])
        self.assertEqual(dz.owner_text(text, "Eitan"), "One. Two.")
        self.assertEqual(dz.owner_text("just a legacy transcript", "Eitan"), "")

    def test_whisper_json_segments(self):
        path = self.root / "x.json"
        path.write_text(json.dumps({"transcription": [
            {"offsets": {"from": 0, "to": 1500}, "text": " Hello."},
            {"offsets": {"from": 1500, "to": 2000}, "text": "  "},
        ]}))
        self.assertEqual(dz.whisper_segments(path), [{"start": 0.0, "end": 1.5, "text": "Hello."}])
        self.assertEqual(dz.whisper_segments(self.root / "missing.json"), [])

    def test_der(self):
        ref = [{"start": 0, "end": 10, "speaker": "A"}, {"start": 10, "end": 20, "speaker": "B"}]
        perfect = [{"start": 0, "end": 10, "speaker": "x"}, {"start": 10, "end": 20, "speaker": "y"}]
        self.assertEqual(dz.diarization_error_rate(ref, perfect, collar=0)["der"], 0.0)
        one_voice = [{"start": 0, "end": 20, "speaker": "x"}]
        self.assertAlmostEqual(dz.diarization_error_rate(ref, one_voice, collar=0)["confusion"], 0.5, places=2)


class EnrollmentTests(Base):
    def test_enroll_keeps_solo_recordings_and_writes_centroid(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import enroll_voiceprint as ev

        solo = [{"start": 0, "end": 60, "speaker": "A"}, {"start": 60, "end": 62, "speaker": "B"}]
        mixed = [{"start": 0, "end": 30, "speaker": "A"}, {"start": 30, "end": 60, "speaker": "B"}]
        runs = {"solo1.m4a": dz.Diarization(solo, {"A": [1, 0.1, 0, 0], "B": PARENT}),
                "solo2.m4a": dz.Diarization(solo, {"A": [1, -0.1, 0, 0], "B": KID}),
                "meeting.m4a": dz.Diarization(mixed, {"A": OWNER, "B": PARENT})}
        files = [self.root / name for name in runs]
        with patch.dict(os.environ, {"HF_TOKEN": "t"}), patch("builtins.print"):
            code = ev.enroll(self.config, files, 0.15, runner=lambda cfg, path, token: runs[path.name])
        self.assertEqual(code, 0)
        voiceprint = json.loads((self.root / "runtime" / "voiceprint.json").read_text())
        self.assertEqual(voiceprint["count"], 2)
        self.assertEqual([s["file"] for s in voiceprint["sources"]], ["solo1.m4a", "solo2.m4a"])
        self.assertAlmostEqual(dz.cosine(voiceprint["centroid"], OWNER), 1.0, places=6)

    def test_enroll_needs_token(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import enroll_voiceprint as ev

        with patch.dict(os.environ, {}, clear=True), patch.object(dz, "hf_token", lambda cfg: ""), \
                patch("builtins.print"):
            self.assertEqual(ev.enroll(self.config, [self.audio], 0.15, runner=fake_runner()), 2)


class BackfillTests(unittest.TestCase):
    def test_rewrite_note_replaces_transcript_and_adds_frontmatter(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import backfill_diarization as bf

        text = "---\ntitle: T\nai_backend: openai_http\n---\n\n# T\n\n## Summary\nS\n\n## Transcript\nold text\n"
        out = bf.rewrite_note(text, "Eitan: Hi.\n\nSpeaker 1: Yo.", "\nspeakers: diarized")
        meta, body = cp.parse_frontmatter(out)
        self.assertEqual(meta["speakers"], "diarized")
        self.assertIn("## Summary\nS", body)
        self.assertTrue(body.rstrip().endswith("## Transcript\nEitan: Hi.\n\nSpeaker 1: Yo."))
        self.assertNotIn("old text", body)


WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt fake-16k-mono"


def fake_ffmpeg(seen=None, returncode=0):
    """Stands in for subprocess.run(ffmpeg ...): writes WAV_BYTES to the output path."""
    def run(args, **_kwargs):
        if seen is not None:
            seen.append(list(args))
        if returncode == 0:
            Path(args[-1]).write_bytes(WAV_BYTES)
        return subprocess.CompletedProcess(args, returncode, stdout="", stderr="" if returncode == 0 else "bad input")
    return run


class HfSpaceClientTests(Base):
    def setUp(self):
        super().setUp()
        self.ffmpeg_calls = []
        patches = [
            patch.object(dz, "_ffmpeg", return_value="/usr/bin/ffmpeg"),
            patch.object(dz.subprocess, "run", side_effect=fake_ffmpeg(self.ffmpeg_calls)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_gradio_http_flow(self):
        calls = []

        def http(url, token, data=None, content_type="", timeout=0):
            calls.append((url, token))
            if url.endswith("/upload"):
                return b'["/tmp/gradio/abc/a.m4a"]'
            if url.endswith("/call/diarize"):
                self.assertEqual(json.loads(data)["data"][0]["path"], "/tmp/gradio/abc/a.m4a")
                return b'{"event_id": "e1"}'
            payload = {"model": "m", "turns": TURNS, "embeddings": {"SPEAKER_00": PARENT}}
            return f"event: generating\ndata: null\n\nevent: complete\ndata: {json.dumps([payload])}\n".encode()

        result = dz.diarize_hf_space(dz.settings(self.config), self.audio, "tok", http=http)
        self.assertEqual(len(result.turns), 3)
        self.assertEqual(result.embeddings["SPEAKER_00"], PARENT)
        self.assertEqual([u for u, _ in calls], ["https://x.hf.space/gradio_api/upload",
                                                 "https://x.hf.space/gradio_api/call/diarize",
                                                 "https://x.hf.space/gradio_api/call/diarize/e1"])
        self.assertTrue(all(t == "tok" for _, t in calls))

    def test_m4a_is_uploaded_as_16k_mono_wav_and_temp_file_removed(self):
        uploads = []

        def http(url, token, data=None, content_type="", timeout=0):
            if url.endswith("/upload"):
                uploads.append(data)
                return b'["/tmp/gradio/abc/a.wav"]'
            if url.endswith("/call/diarize"):
                return b'{"event_id": "e1"}'
            payload = {"model": "m", "turns": TURNS, "embeddings": {}}
            return f"event: complete\ndata: {json.dumps([payload])}\n".encode()

        dz.diarize_hf_space(dz.settings(self.config), self.audio, "tok", http=http)
        args = self.ffmpeg_calls[0]
        self.assertEqual(args[args.index("-i") + 1], str(self.audio))
        self.assertEqual(args[args.index("-ar") + 1], "16000")
        self.assertEqual(args[args.index("-ac") + 1], "1")
        self.assertIn(WAV_BYTES, uploads[0])
        self.assertNotIn(b"\0" * 8000, uploads[0])  # the raw m4a bytes never go up
        self.assertIn(b'filename="Recording 1.wav"', uploads[0])
        self.assertFalse(Path(args[-1]).exists())

    def test_temp_wav_removed_when_upload_fails(self):
        def http(url, *_a, **_k):
            raise dz.urllib.error.HTTPError(url, 503, "busy", {}, None)

        with self.assertRaises(dz.urllib.error.HTTPError):
            dz.diarize_hf_space(dz.settings(self.config), self.audio, "tok", http=http)
        self.assertFalse(Path(self.ffmpeg_calls[0][-1]).exists())

    def test_endpoint_also_gets_wav(self):
        sent = []

        def http(url, token, data=None, content_type="", timeout=0):
            sent.append(data)
            return json.dumps({"turns": TURNS}).encode()

        self.config["diarization"]["endpoint_url"] = "https://e.endpoints.hf"
        dz.diarize_hf_endpoint(dz.settings(self.config), self.audio, "tok", http=http)
        self.assertEqual(sent, [WAV_BYTES])

    def test_ffmpeg_failure_is_a_loud_audio_conversion_failure(self):
        with patch.object(dz.subprocess, "run", side_effect=fake_ffmpeg(returncode=1)):
            status = {}
            with patch("builtins.print") as printed:
                result = dz.diarize_transcript(self.config, self.audio, SEGMENTS, token="t", status=status)
        self.assertIsNone(result)
        self.assertEqual(status, {"failure": "audio_conversion"})
        self.assertIn("failed for Recording 1.m4a: audio_conversion", printed.call_args[0][0])
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("memnon_diar_*.wav")), [])


class FailureReportingTests(Base):
    def test_reason_classes(self):
        http_error = dz.urllib.error.HTTPError("u", 429, "quota", {}, None)
        cases = [
            (http_error, "http_429"),
            (dz.urllib.error.URLError("nodename nor servname provided"), "network"),
            (dz.urllib.error.URLError(TimeoutError("timed out")), "timeout"),
            (TimeoutError("timed out"), "timeout"),
            (RuntimeError("Space returned an error: GPU quota exceeded"), "space_error"),
            (KeyError("event_id"), "bad_response"),
            (RuntimeError("Space stream ended without a result"), "backend_error"),
        ]
        for exc, expected in cases:
            self.assertEqual(dz.failure_class(exc), expected, exc)

    def test_backend_failure_sets_status_and_logs_one_line(self):
        def broken(*_a):
            raise RuntimeError("Space returned an error: ZeroGPU quota exceeded")

        status = {}
        with patch("builtins.print") as printed:
            self.assertIsNone(dz.diarize_transcript(self.config, self.audio, SEGMENTS, runner=broken,
                                                    token="t", status=status))
        self.assertEqual(status, {"failure": "space_error"})
        self.assertEqual(printed.call_count, 1)

    def test_disabled_sets_no_failure(self):
        self.config["diarization"]["enabled"] = False
        status = {}
        self.assertIsNone(dz.diarize_transcript(self.config, self.audio, SEGMENTS, runner=fake_runner(),
                                                token="t", status=status))
        self.assertEqual(status, {})

    def test_frontmatter_records_reason_class_only(self):
        self.assertEqual(vp.speaker_frontmatter(self.config, None), "")
        self.assertEqual(vp.speaker_frontmatter(self.config, None, "http_503"),
                         '\ndiarization: "failed (http_503)"')


class SanityCheckPhraseTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import diarization_sanity_check as sc
        self.sc = sc

    def words(self, *spoken):
        """Word-level segments as whisper -ojf gives them: leading spaces, punctuation glued on."""
        out = []
        for label, text in spoken:
            out.extend({"text": w, "label": label} for w in text.split())
        return out

    def test_phrase_split_across_word_segments(self):
        segments = self.words(("Eitan", "Thanks for coming."), ("Speaker 1", "Of course, Sam IS my Wife."))
        self.assertEqual(set(self.sc.phrase_labels(segments, "is my wife")), {"Speaker 1"})

    def test_phrase_across_whisper_segment_boundary(self):
        segments = [
            {"text": " Sam is", "label": "Speaker 1"},
            {"text": " my wife, by the way.", "label": "Speaker 1"},
            {"text": " Nice.", "label": "Eitan"},
        ]
        self.assertEqual(self.sc.phrase_labels(segments, "Is my wife"), ["Speaker 1", "Speaker 1"])

    def test_one_misheard_word_still_matches_but_unrelated_text_does_not(self):
        segments = self.words(("Speaker 1", "Sam is my life by the way"))
        self.assertEqual(set(self.sc.phrase_labels(segments, "is my wife")), {"Speaker 1"})
        self.assertEqual(self.sc.phrase_labels(self.words(("Eitan", "this is not it at all")), "is my wife"), [])
        self.assertEqual(self.sc.phrase_labels(segments, ""), [])


class PipelineTests(Base):
    def setUp(self):
        super().setUp()
        self.config.update({
            "transcription": {"backend": "command", "language": "en", "model_path": "/models/turbo.bin",
                              "fallback_model_path": "/models/base.bin",
                              "command_template": ["whisper", "{model_path}", "{output_prefix}"]},
            "ai": {"backend": "mock", "enabled": True},
        })

    def test_transcription_falls_back_to_base_model(self):
        runs = []

        def fake_run(args, cwd=None):
            runs.append(args[1])
            if args[1] == "/models/turbo.bin":
                return subprocess.CompletedProcess(args, 1, "", "failed to allocate")
            Path(args[2] + ".txt").write_text("hello there world")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(vp, "run_subprocess", side_effect=fake_run), patch("builtins.print"):
            text, _ = vp.transcribe_audio(self.config, self.audio)
        self.assertEqual(runs, ["/models/turbo.bin", "/models/base.bin"])
        self.assertEqual(text, "hello there world")

    def test_maybe_diarize_writes_labelled_transcript_and_sidecar(self):
        prefix = self.root / "runtime" / "transcripts" / self.audio.stem
        prefix.parent.mkdir(parents=True)
        vp.segments_path(prefix).write_text(json.dumps({"transcription": [
            {"offsets": {"from": int(s["start"] * 1000), "to": int(s["end"] * 1000)}, "text": s["text"]}
            for s in SEGMENTS]}))
        transcript_path = prefix.with_suffix(".txt")
        with patch.object(dz, "run_backend", fake_runner()), patch.object(dz, "hf_token", lambda cfg: "t"), \
                patch("builtins.print"):
            result = vp.maybe_diarize(self.config, self.audio, transcript_path, "keywords(2)")
        self.assertTrue(transcript_path.read_text().startswith("Eitan: Thanks"))
        sidecar = json.loads(transcript_path.with_suffix(".speakers.json").read_text())
        self.assertEqual([s["label"] for s in sidecar["speakers"]], ["Eitan", "Speaker 1"])
        meta = vp.speaker_frontmatter(self.config, result)
        self.assertIn("speakers: diarized", meta)
        self.assertIn('speaker_owner: "Eitan"', meta)
        self.assertEqual(vp.speaker_frontmatter(self.config, None), "")

    def test_spoken_lane_label_is_stripped_from_segments(self):
        config = {"lanes": {"reflect": {}, "good-morning": {"label": "good morning"}}}
        words = [{"start": 0, "end": 1, "text": "Reflect."}, {"start": 1, "end": 2, "text": "Today"}]
        self.assertEqual([w["text"] for w in vp.strip_spoken_label(words, config)], ["Today"])
        two = [{"start": 0, "end": 1, "text": "Good"}, {"start": 1, "end": 2, "text": "morning,"},
               {"start": 2, "end": 3, "text": "sun"}]
        self.assertEqual([w["text"] for w in vp.strip_spoken_label(two, config)], ["sun"])
        whole = [{"start": 0, "end": 9, "text": "Reflect. Today was long."}]
        self.assertEqual(vp.strip_spoken_label(whole, config)[0]["text"], "Today was long.")
        plain = [{"start": 0, "end": 1, "text": "Hello"}]
        self.assertEqual(vp.strip_spoken_label(plain, config), plain)

    def test_whisper_full_json_gives_words(self):
        path = self.root / "full.json"
        path.write_text(json.dumps({"transcription": [{"offsets": {"from": 0, "to": 3000}, "text": " Hi there.", "tokens": [
            {"text": "[_BEG_]", "offsets": {"from": 0, "to": 0}},
            {"text": " Hi", "offsets": {"from": 0, "to": 500}},
            {"text": " there", "offsets": {"from": 600, "to": 1200}},
            {"text": ".", "offsets": {"from": 1200, "to": 1300}},
            {"text": "[_TT_150]", "offsets": {"from": 3000, "to": 3000}},
        ]}]}))
        self.assertEqual(dz.whisper_segments(path), [
            {"start": 0.0, "end": 0.5, "text": "Hi"}, {"start": 0.6, "end": 1.3, "text": "there."}])

    def test_maybe_diarize_without_token_returns_none(self):
        with patch.object(dz, "hf_token", lambda cfg: ""), patch("builtins.print"):
            status = {}
            self.assertIsNone(vp.maybe_diarize(self.config, self.audio, self.root / "t.txt", "fallback", status))
        self.assertEqual(status, {"failure": "no_token"})

    def test_failed_diarization_note_keeps_plain_transcript_and_records_reason(self):
        self.config["note_template_path"] = str(Path(vp.__file__).resolve().parents[1] / "templates" / "voice-note.md")
        content = vp.build_note_content(
            self.config, self.audio, self.audio, "Plain single-voice transcript.",
            {"title": "T", "summary": "s", "action_items": [], "suggested_tags": []},
            speaker_meta=vp.speaker_frontmatter(self.config, None, "space_error"),
        )
        meta, body = cp.parse_frontmatter(content)
        self.assertEqual(meta["diarization"], "failed (space_error)")
        self.assertNotIn("speakers", meta)
        self.assertIn("Plain single-voice transcript.", body)

    def test_ai_prompt_carries_speaker_rule_only_for_labelled_transcripts(self):
        labelled = vp.ai_prompt("Eitan: Hi.\n\nSpeaker 1: Sam is my wife.", 5, [], config=self.config)
        self.assertIn("never about Eitan", labelled)
        plain = vp.ai_prompt("Sam is my wife.", 5, [], config=self.config)
        self.assertNotIn("speaker turns", plain)

    def test_note_frontmatter_round_trips_into_context_pack(self):
        self.config["note_template_path"] = str(Path(vp.__file__).resolve().parents[1] / "templates" / "voice-note.md")
        content = vp.build_note_content(
            self.config, self.audio, self.audio, "Eitan: Hi.\n\nSpeaker 1: Sam is my wife.",
            {"title": "T", "summary": "s", "action_items": [], "suggested_tags": []},
            speaker_meta=vp.speaker_frontmatter(self.config, dz.DiarizedTranscript("", ["Eitan", "Speaker 1"], {})),
        )
        meta, _body = cp.parse_frontmatter(content)
        self.assertEqual(meta["speakers"], "diarized")
        self.assertEqual(meta["speaker_owner"], "Eitan")
        self.assertEqual(meta["speaker_labels"], "Eitan, Speaker 1")
        self.assertEqual(meta["ai_backend"], "mock")


def note(created, title, body, **meta):
    lines = ["---", f"title: \"{title}\"", f"created: {created}"] + [f"{k}: {v}" for k, v in meta.items()] + ["---", "", body]
    return "\n".join(lines)


class ContextPackSpeakerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        vault = Path(self.tmp.name) / "vault" / "Inbox" / "Voice"
        vault.mkdir(parents=True)
        write = lambda name, text: (vault / name).write_text(text, encoding="utf-8")
        # Diarized ambient recording: a parent says "Sam is my wife"; Eitan talks about his own family.
        write("2026-08-24 pickup.md", note(
            "2026-08-24T10:49:00-06:00", "School pickup",
            "## Summary\nA parent mentioned that Sam is his wife.\n\n## Transcript\n"
            "Eitan: My daughter Mia loves the new classroom.\n\n"
            "Speaker 1: Sam is my wife, she teaches upstairs.\n\n"
            "Eitan: Alex will pick her up today.\n",
            type="voice-note", routing_reason="keywords(2)", speakers="diarized",
            speaker_owner="\"Eitan\"", speaker_labels="\"Eitan, Speaker 1\""))
        # Diarized but Eitan never spoke: nothing from it.
        write("2026-08-23 other.md", note(
            "2026-08-23T10:00:00-06:00", "Overheard",
            "## Transcript\nSpeaker 1: My husband Tom is a pilot.\n",
            type="voice-note", routing_reason="keywords(2)", speakers="diarized",
            speaker_owner="\"Eitan\"", speaker_labels="\"Speaker 1\""))
        # Legacy unlabelled ambient recording: still excluded, as before.
        write("2026-08-20 legacy.md", note(
            "2026-08-20T10:00:00-06:00", "Legacy ambient",
            "## Summary\nA colleague said his wife Dana is in the hospital.\n\n## Transcript\nmy wife Dana\n",
            type="voice-note", routing_reason="keywords(3)"))
        # Legacy lane-labelled memo: still a speaker source (summary).
        write("2026-08-19 solo.md", note(
            "2026-08-19T10:00:00-06:00", "Solo memo",
            "## Summary\nEitan reflects on time with his wife Alex.\n",
            type="voice-note", routing_reason="voice_label"))
        self.config = {"_config_dir": self.tmp.name, "runtime_dir": str(Path(self.tmp.name) / "runtime"),
                       "ai": {"api_key": "k"},
                       "context_pack": {"enabled": True, "uid": "u", "vault_dir": "./vault"}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_speaker_corpus_takes_only_the_owners_turns(self):
        cfg = cp.settings(self.config)
        text = cp.speaker_source_text(cp.load_vault(Path(self.tmp.name) / "vault"), cfg)
        self.assertIn("My daughter Mia loves the new classroom.", text)
        self.assertIn("Alex will pick her up today.", text)
        self.assertIn("own words from a recording with other speakers", text)
        self.assertNotIn("Sam", text)  # neither the other speaker's turn nor the mixed summary
        self.assertNotIn("Tom", text)
        self.assertNotIn("Overheard", text)
        self.assertNotIn("Dana", text)  # legacy ambient stays out
        self.assertIn("wife Alex", text)  # legacy lane-labelled memo stays in

    def test_other_speakers_line_never_reaches_the_people_model(self):
        prompts = []

        def fake_post(url, payload, headers):
            prompts.append(payload["messages"][0]["content"])
            return {"choices": [{"message": {"content": json.dumps({"people": [
                {"name": "Mia", "relationship": "daughter", "note": ""}]})}}]}

        pack = cp.build_and_upload(self.config, {}, now=NOW, post=fake_post, upload=lambda *a: None, dry_run=True)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Sam", prompts[0])
        people = pack["markdown"].split("## People and household")[1].split("\n## ")[0]
        self.assertIn("Mia: the listener's daughter", people)
        self.assertNotIn("Sam", people)


@unittest.skipUnless(os.environ.get("HF_TOKEN") and os.environ.get("MEMNON_SANITY_AUDIO")
                     and os.environ.get("MEMNON_SANITY_PHRASE"),
                     "needs HF_TOKEN, MEMNON_SANITY_AUDIO (a multi-speaker recording) and MEMNON_SANITY_PHRASE "
                     "(words another speaker said); see docs/diarization.md")
class RealRecordingSanityTest(unittest.TestCase):
    """Live check: the line with MEMNON_SANITY_PHRASE must not be the owner's."""

    def test_multi_speaker_recording(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, str(root / "scripts" / "diarization_sanity_check.py"),
             "--config", os.environ.get("MEMNON_CONFIG", str(root / "config.json")),
             "--audio", os.environ["MEMNON_SANITY_AUDIO"], "--phrase", os.environ["MEMNON_SANITY_PHRASE"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
