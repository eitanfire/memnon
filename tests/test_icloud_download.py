"""Dataless iCloud files in raw/ get a `brctl download` request (src/voice_pipeline.py).

subprocess.run, shutil.which and the readability probe are mocked: nothing here
touches a real iCloud path or runs brctl.
"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import voice_pipeline as vp  # noqa: E402

BRCTL = "/usr/bin/brctl"
REAL_PROBE = vp.is_locally_readable


def _ok(args, **kwargs):
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


class ICloudDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name in ("raw", "archive", "failed", "runtime", "inbox"):
            (root / name).mkdir()
        self.raw = root / "raw"
        self.audio = self.raw / "Memo 2026-01-02 090000.m4a"
        self.audio.write_bytes(b"\0" * 8192)
        self.config = {
            "raw_audio_dir": str(self.raw),
            "archive_audio_dir": str(root / "archive"),
            "failed_audio_dir": str(root / "failed"),
            "runtime_dir": str(root / "runtime"),
            "state_file": str(root / "runtime" / "state.json"),
            "ai": {"backend": "mock"},
            "transcription": {"backend": "mock"},
            "obsidian_inbox_dir": str(root / "inbox"),
            "gpt_handoff": {"enabled": False},
        }
        self.clock = 1_000_000.0
        self.done = vp.ProcessResult("done", "batch", str(self.audio), None, None, None, None, None)

    def tearDown(self):
        self.tmp.cleanup()

    def _poll(self, paths=None, readable=False, which=BRCTL, run=None):
        """One watch --once run over `paths`; returns (subprocess.run mock, process_file mock, stdout)."""
        candidates = [vp.CandidateAudio(lane="batch", path=p) for p in (paths or [self.audio])]
        readable_fn = readable if callable(readable) else (lambda p: readable)
        run = run or Mock(side_effect=_ok)
        out = io.StringIO()
        with patch.object(vp, "candidate_files", return_value=candidates), \
                patch.object(vp, "is_locally_readable", side_effect=readable_fn), \
                patch.object(vp, "write_last_run"), \
                patch.object(vp.shutil, "which", return_value=which), \
                patch.object(vp.subprocess, "run", run), \
                patch.object(vp.time, "time", return_value=self.clock), \
                patch.object(vp, "process_file", return_value=self.done) as process, \
                redirect_stdout(out):
            vp.process_pending(self.config)
        return run, process, out.getvalue()

    def _state(self):
        return json.loads(Path(self.config["state_file"]).read_text())

    def test_dataless_file_requests_download_with_real_path_and_is_not_processed(self):
        run, process, out = self._poll()
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0], [BRCTL, "download", str(self.audio)])
        self.assertEqual(kwargs["timeout"], 10)
        self.assertTrue(kwargs["capture_output"])
        process.assert_not_called()
        self.assertIn("iCloud download requested for", out)
        self.assertEqual(self._state()["icloud_download_requests"], {str(self.audio): self.clock})
        self.assertNotIn(str(self.audio), self._state()["size_snapshots"])

    def test_requests_at_most_once_per_ten_minutes_across_runs(self):
        self._poll()
        self.clock += 60
        run, _, _ = self._poll()
        run.assert_not_called()
        self.clock += 540  # 600 s after the first request
        run, _, _ = self._poll()
        run.assert_called_once()

    def test_icloud_shadow_present_targets_real_name(self):
        shadow = self.raw / f".{self.audio.name}.icloud"
        shadow.write_bytes(b"")
        run, _, _ = self._poll(readable=REAL_PROBE)  # the real probe sees the shadow
        self.assertEqual(run.call_args[0][0], [BRCTL, "download", str(self.audio)])
        self.assertNotIn(".icloud", " ".join(run.call_args[0][0]))

    def test_brctl_missing_is_a_quiet_skip(self):
        run, process, out = self._poll(which=None)
        run.assert_not_called()
        process.assert_not_called()
        self.assertEqual(out, "")

    def test_brctl_failure_and_timeout_are_logged_and_loop_continues(self):
        failing = self.raw / "Memo A.m4a"
        hanging = self.raw / "Memo B.m4a"
        readable_file = self.raw / "Memo C.m4a"
        for path in (failing, hanging, readable_file):
            path.write_bytes(b"\0" * 8192)

        def run_side_effect(args, **kwargs):
            if args[2] == str(failing):
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="brctl: no such item")
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        paths = [failing, hanging, readable_file]
        readable = lambda p: p == readable_file  # noqa: E731
        run, _, out = self._poll(paths, readable=readable, run=Mock(side_effect=run_side_effect))
        self.assertEqual(run.call_count, 2)
        self.assertIn("failed (exit 1): brctl: no such item", out)
        self.assertIn("timed out after 10s", out)
        # The readable file behind them still got its size snapshot this poll.
        self.assertIn(str(readable_file), self._state()["size_snapshots"])
        # Both failures are rate-limited like successes.
        self.clock += 60
        run, _, _ = self._poll(paths, readable=readable, run=Mock(side_effect=run_side_effect))
        run.assert_not_called()

    def test_brctl_oserror_does_not_raise(self):
        run, process, out = self._poll(run=Mock(side_effect=OSError("exec failed")))
        process.assert_not_called()
        self.assertIn("failed: exec failed", out)

    def test_readable_file_follows_normal_path_without_request(self):
        run, process, _ = self._poll(readable=True)  # first poll: size snapshot
        run.assert_not_called()
        process.assert_not_called()
        run, process, _ = self._poll(readable=True)  # stable: processed
        run.assert_not_called()
        process.assert_called_once()
        self.assertNotIn(str(self.audio), self._state()["icloud_download_requests"])

    def test_disabled_by_config(self):
        self.config["icloud_auto_download"] = False
        run, process, _ = self._poll()
        run.assert_not_called()
        process.assert_not_called()

    def test_load_config_defaults_to_enabled(self):
        root = Path(self.tmp.name)
        config_path = root / "config.json"
        config_path.write_text(json.dumps({k: v for k, v in self.config.items() if k.endswith("_dir")}))
        self.assertIs(vp.load_config(config_path)["icloud_auto_download"], True)

    def test_request_entry_pruned_once_file_leaves_raw(self):
        self._poll()
        self.audio.unlink()
        self._poll(paths=[])
        self.assertEqual(self._state()["icloud_download_requests"], {})


if __name__ == "__main__":
    unittest.main()
