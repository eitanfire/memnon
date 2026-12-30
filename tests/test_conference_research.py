"""Conference research notes load from a server-only Firestore doc, not the repo."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.test_daily_feed_slice import load_main_module

ROOT = Path(__file__).resolve().parents[1]


def _db_with(snapshot=None, error=None):
    db = MagicMock()
    get = db.collection.return_value.document.return_value.get
    if error:
        get.side_effect = error
    else:
        get.return_value = snapshot
    return db


class ConferenceResearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def test_loads_from_server_only_doc(self):
        data = {"user_stories": [{"name": "Contact A"}]}
        snapshot = MagicMock(exists=True)
        snapshot.to_dict.return_value = data
        db = _db_with(snapshot)
        with patch.object(self.main, "_get_db", return_value=db):
            self.assertEqual(self.main._load_conference_research(), data)
        db.collection.assert_called_with("app_metrics")
        db.collection.return_value.document.assert_called_with("conference_research")

    def test_missing_doc_is_empty(self):
        with patch.object(self.main, "_get_db", return_value=_db_with(MagicMock(exists=False))):
            self.assertEqual(self.main._load_conference_research(), {})

    def test_read_error_is_empty(self):
        with patch.object(self.main, "_get_db", return_value=_db_with(error=RuntimeError("down"))), \
                patch.object(self.main.traceback, "print_exc"):
            self.assertEqual(self.main._load_conference_research(), {})

    def test_no_research_data_left_in_source(self):
        self.assertFalse(hasattr(self.main, "INNEDCO_RESEARCH"))
        self.assertNotIn("user_stories", (ROOT / "functions" / "main.py").read_text(encoding="utf-8"))

    def test_upload_script_dry_run(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "research.json"
            path.write_text(json.dumps({"user_stories": [{"name": "Contact A"}], "saved_dates": {}}))
            out = subprocess.run([sys.executable, str(ROOT / "scripts" / "upload_conference_research.py"), str(path), "--dry-run"],
                                 capture_output=True, text=True, check=True).stdout
        self.assertIn("app_metrics/conference_research", out)
        self.assertIn("'user_stories': 1", out)


if __name__ == "__main__":
    unittest.main()
