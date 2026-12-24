"""Founder privilege and landing-page profile boundary tests."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = ROOT / "functions" / "main.py"
LANDING_PATH = ROOT / "public" / "index.html"
RULES_PATH = ROOT / "firestore.rules"


def load_main_module():
    sys.path.insert(0, str(MAIN_PATH.parent))
    spec = importlib.util.spec_from_file_location("memnon_founder_auth_main", MAIN_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FounderAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def setUp(self):
        founder_emails = patch.object(self.main, "FOUNDER_METRICS_EMAILS", {"founder@example.test"})
        founder_emails.start()
        self.addCleanup(founder_emails.stop)

    def founder_profile_db(self):
        db = MagicMock()
        db.collection.return_value.document.return_value.get.return_value = SimpleNamespace(
            exists=True,
            to_dict=lambda: {"email": "founder@example.test"},
        )
        return db

    def test_firestore_email_cannot_grant_founder_access(self):
        # The Firestore document may have been altered by its owner.
        with (
            patch.object(self.main, "_get_db", return_value=self.founder_profile_db()),
            patch.object(self.main.fb_auth, "get_user", return_value=SimpleNamespace(email="teacher@example.com")),
        ):
            self.assertFalse(self.main._user_is_founder("teacher-uid"))

    def test_founder_auth_identity_grants_access(self):
        with patch.object(self.main.fb_auth, "get_user", return_value=SimpleNamespace(email="founder@example.test")):
            self.assertTrue(self.main._user_is_founder("founder-uid"))

    def test_auth_lookup_failure_denies_access(self):
        with patch.object(self.main.fb_auth, "get_user", side_effect=RuntimeError("auth unavailable")):
            self.assertFalse(self.main._user_is_founder("teacher-uid"))

    def test_tampered_profile_cannot_open_founder_only_routes(self):
        client = self.main.flask_app.test_client()
        with (
            patch.object(self.main, "_verify_firebase_token", return_value="teacher-uid"),
            patch.object(self.main, "_get_db", return_value=self.founder_profile_db()),
            patch.object(self.main.fb_auth, "get_user", return_value=SimpleNamespace(email="teacher@example.com")),
        ):
            for method, path in (
                ("get", "/research-summary"),
                ("get", "/research-notes"),
                ("post", "/research-notes"),
                ("post", "/daily-feed/generate-today"),
            ):
                with self.subTest(path=path, method=method):
                    response = getattr(client, method)(path)
                    self.assertEqual(response.status_code, 403)

    def test_me_uses_auth_identity_for_flag_and_omits_oauth_token(self):
        db = self.founder_profile_db()
        db.collection.return_value.document.return_value.get.return_value = SimpleNamespace(
            exists=True,
            to_dict=lambda: {
                "email": "founder@example.test",
                "google_drive_token": {"access_token": "synthetic-secret"},
            },
        )
        client = self.main.flask_app.test_client()
        with (
            patch.object(self.main, "_verify_firebase_token", return_value="teacher-uid"),
            patch.object(self.main, "_get_db", return_value=db),
            patch.object(self.main.fb_auth, "get_user", return_value=SimpleNamespace(email="teacher@example.com")),
            patch.object(self.main, "_load_research_signals", return_value={}),
            patch.object(self.main, "_build_daily_feed_status", return_value={}),
        ):
            response = client.get("/me")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["daily_feed_can_regenerate"])
        self.assertNotIn("google_drive_token", response.get_json())
        self.assertNotIn("synthetic-secret", response.get_data(as_text=True))

    def test_me_founder_flag_uses_auth_identity_even_if_profile_email_differs(self):
        db = self.founder_profile_db()
        db.collection.return_value.document.return_value.get.return_value = SimpleNamespace(
            exists=True,
            to_dict=lambda: {"email": "incorrect@example.com"},
        )
        client = self.main.flask_app.test_client()
        with (
            patch.object(self.main, "_verify_firebase_token", return_value="founder-uid"),
            patch.object(self.main, "_get_db", return_value=db),
            patch.object(self.main.fb_auth, "get_user", return_value=SimpleNamespace(email="founder@example.test")),
            patch.object(self.main, "_load_research_signals", return_value={}),
            patch.object(self.main, "_build_daily_feed_status", return_value={}),
        ):
            response = client.get("/me")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["daily_feed_can_regenerate"])


class ProfileBoundaryTests(unittest.TestCase):
    def test_landing_page_fetches_sanitized_authenticated_profile(self):
        html = LANDING_PATH.read_text(encoding="utf-8")
        self.assertIn("await user.getIdToken()", html)
        self.assertIn("fetch(`${API}/me`", html)
        self.assertIn("Authorization", html)
        self.assertIn("showAuthMessage", html)
        self.assertNotIn("firebase-firestore.js", html)
        self.assertNotIn('getDoc(doc(db, "users", user.uid))', html)

    def test_client_cannot_read_or_write_root_profile(self):
        rules = RULES_PATH.read_text(encoding="utf-8")
        self.assertIn("allow read, write: if false;", rules)
        self.assertIn("match /notes/{noteId}", rules)


if __name__ == "__main__":
    unittest.main()
