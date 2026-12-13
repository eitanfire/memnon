"""The updater must leave the live checkout on its old commit when validation fails."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prod-update.sh"
PLIST = Path(__file__).resolve().parents[1] / "launchd" / "com.memnon.voice-pipeline.prod.plist"


def run(*args: str, cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=False)


class ProdUpdateSafetyTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "darwin" or not shutil.which("plutil"):
            self.skipTest("the updater renders a macOS launchd plist")
        self.temp = tempfile.TemporaryDirectory(prefix="memnon-prod-update-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dev = self.root / "dev"
        self.prod = self.root / "prod"
        self.remote = self.root / "remote.git"
        self.config = self.root / "config.json"
        self.dev.mkdir()

        for args in [
            ("git", "init", "--bare", str(self.remote)),
            ("git", "init", "-b", "main", str(self.dev)),
            ("git", "config", "user.email", "test@example.com"),
            ("git", "config", "user.name", "Test"),
        ]:
            cwd = self.dev if args[1] == "config" else None
            result = run(*args, cwd=cwd)
            self.assertEqual(result.returncode, 0, result.stderr)

        (self.dev / "src").mkdir()
        (self.dev / "launchd").mkdir()
        (self.dev / "templates").mkdir()
        (self.dev / "src" / "voice_pipeline.py").write_text("print('old')\n")
        (self.dev / "launchd" / PLIST.name).write_bytes(PLIST.read_bytes())
        (self.dev / "templates" / "voice-note.md").write_text("template\n")
        (self.dev / "requirements-prod.txt").write_text("# empty fixture\n")
        self._commit("old")
        self.old = run("git", "rev-parse", "HEAD", cwd=self.dev).stdout.strip()

        (self.dev / "src" / "voice_pipeline.py").write_text("print('candidate')\n")
        self._commit("candidate")
        self.assertEqual(run("git", "remote", "add", "origin", str(self.remote), cwd=self.dev).returncode, 0)
        self.assertEqual(run("git", "push", "-u", "origin", "main", cwd=self.dev).returncode, 0)
        self.assertEqual(run("git", "worktree", "add", "--detach", str(self.prod), self.old, cwd=self.dev).returncode, 0)

        # Avoid network installs: only the updater's order and exit status matter here.
        fake_pip = self.root / "fake_modules" / "pip"
        fake_pip.mkdir(parents=True)
        (fake_pip / "__main__.py").write_text("print('fake pip')\n")
        fake_python = self.prod / ".venv" / "bin" / "python"
        fake_python.parent.mkdir(parents=True)
        fake_python.symlink_to(sys.executable)
        self.env = dict(os.environ)
        self.env.update({
            "MEMNON_DEV": str(self.dev),
            "MEMNON_PROD": str(self.prod),
            "MEMNON_CONFIG": str(self.config),
            "PYTHONPATH": str(fake_pip.parent),
        })

    def _commit(self, message: str):
        self.assertEqual(run("git", "add", ".", cwd=self.dev).returncode, 0)
        result = run("git", "commit", "-m", message, cwd=self.dev)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _run_updater(self):
        return run("bash", str(SCRIPT), cwd=self.dev, env=self.env)

    def _prod_head(self):
        return run("git", "rev-parse", "HEAD", cwd=self.prod).stdout.strip()

    def test_tracked_dev_path_fails_without_switching(self):
        self.config.write_text(json.dumps({
            "runtime_dir": str(self.root / "runtime"),
            "note_template_path": str(self.dev / "templates" / "voice-note.md"),
        }))
        result = self._run_updater()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("tracked code from the dev checkout", result.stderr)
        self.assertEqual(self._prod_head(), self.old)

    def test_failed_smoke_check_keeps_live_commit(self):
        (self.dev / "src" / "voice_pipeline.py").write_text("raise SystemExit(7)\n")
        self._commit("broken candidate")
        self.assertEqual(run("git", "push", "origin", "main", cwd=self.dev).returncode, 0)
        self.config.write_text(json.dumps({"runtime_dir": str(self.root / "runtime")}))
        result = self._run_updater()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._prod_head(), self.old)

    def test_valid_candidate_switches_after_checks(self):
        self.config.write_text(json.dumps({"runtime_dir": str(self.root / "runtime")}))
        result = self._run_updater()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self._prod_head(), self.old)


if __name__ == "__main__":
    unittest.main()
