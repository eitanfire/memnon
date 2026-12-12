"""POST /workflows/captures for a native client that buffers offline and retries:
Idempotency-Key, recorded_at, explicit size/type limits, and the response
contract. Requests without the new fields (the Shortcut) behave as before."""
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from flask import Flask

FUNCTIONS_DIR = Path(__file__).resolve().parents[1] / "functions"
if str(FUNCTIONS_DIR) not in sys.path:
    sys.path.insert(0, str(FUNCTIONS_DIR))

from google.api_core.exceptions import AlreadyExists, FailedPrecondition

from tests.test_capture_tokens import FakeFirestore, audio_form
from tests.test_daily_feed_slice import FakeWorkflowRecord, FakeWorkflowService, load_main_module
from tests.test_workflows_api import FakeRepository
from workflows.blueprint import MAX_INLINE_AUDIO_BYTES, create_workflows_blueprint
from workflows.continuity_bridge import build_daily_feed_continuity_note
from workflows.idempotency import (
    FirestoreIdempotencyStore,
    InMemoryIdempotencyStore,
    idempotency_key_digest,
    parse_recorded_at,
)
from workflows.service import WorkflowService

NOW = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)
TRANSCRIPT = "Remember to call the bus company about the Friday field trip."
M4A_BYTES = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64
KEY = "6f1c2b9e-3d4a-4f5b-9c8d-7e6f5a4b3c2d"


class NativeCaptureApiTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepository()
        self.transcribe_calls = []
        self.archive_calls = []
        self.store = InMemoryIdempotencyStore()
        self.transcript = TRANSCRIPT
        self.service = WorkflowService(
            repository=self.repo,
            note_generator=lambda *_args: {
                "title": "Bus company call",
                "framing_line": "A logistics reminder.",
                "summary": "Call the bus company about Friday's field trip.",
                "next_step": "",
            },
            now_provider=lambda: NOW.isoformat(),
            api_key_provider=lambda: "test-key",
        )
        self.app = self._app(idempotency_store=self.store)
        self.client = self.app.test_client()

    def _app(self, **kwargs):
        def transcribe(audio_bytes, filename, api_key):
            self.transcribe_calls.append(filename)
            return self.transcript

        def archive(**kwargs):
            self.archive_calls.append(kwargs)
            return f"workflow-audio/{kwargs['uid']}/{kwargs['capture_id']}.m4a"

        app = Flask(__name__)
        app.register_blueprint(
            create_workflows_blueprint(
                verify_token=lambda request: request.headers.get("X-Test-User", "user-1"),
                service_provider=lambda: self.service,
                transcribe_audio=transcribe,
                transcription_api_key_provider=lambda: "test-key",
                archive_voice_capture_audio=archive,
                clock=lambda: NOW,
                **kwargs,
            ),
            url_prefix="/workflows",
        )
        return app

    def _post(self, *, key=None, user="user-1", recorded_at=None, content_type="audio/x-m4a",
              filename="voice-note.m4a", body=M4A_BYTES, client=None):
        data = {"file": (io.BytesIO(body), filename, content_type)}
        if recorded_at is not None:
            data["recorded_at"] = recorded_at
        headers = {"X-Test-User": user}
        if key is not None:
            headers["Idempotency-Key"] = key
        return (client or self.client).post(
            "/workflows/captures", data=data, content_type="multipart/form-data", headers=headers
        )

    # ── response contract ────────────────────────────────────────────────

    def test_created_capture_returns_201_with_capture_id_and_status(self):
        response = self._post()
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertTrue(body["capture_id"].startswith("cap-"))
        self.assertEqual(body["status"], "processed")
        self.assertEqual(body["next_route"], f"/today/result/{body['capture_id']}")
        self.assertIsNone(body["recorded_at"])
        self.assertIn(("user-1", body["capture_id"]), self.repo.records)

    # ── idempotency ──────────────────────────────────────────────────────

    def test_same_key_and_user_returns_original_capture_without_reprocessing(self):
        first = self._post(key=KEY)
        second = self._post(key=KEY)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        capture_id = first.get_json()["capture_id"]
        self.assertEqual(
            second.get_json(),
            {
                "capture_id": capture_id,
                "status": "processed",
                "idempotent_replay": True,
                "next_route": f"/today/result/{capture_id}",
            },
        )
        self.assertEqual(len(self.transcribe_calls), 1)
        self.assertEqual(len(self.archive_calls), 1)
        self.assertEqual(list(self.repo.records), [("user-1", capture_id)])

    def test_same_key_from_another_user_is_a_separate_capture(self):
        first = self._post(key=KEY, user="user-1")
        second = self._post(key=KEY, user="user-2")
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertNotEqual(first.get_json()["capture_id"], second.get_json()["capture_id"])
        self.assertEqual(len(self.repo.records), 2)

    def test_repeat_while_first_request_is_processing_returns_202_with_its_id(self):
        self.store.reserve("user-1", KEY, "cap-inflight", NOW - timedelta(seconds=10))
        response = self._post(key=KEY)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers["Retry-After"], "5")
        self.assertEqual(
            response.get_json(),
            {"capture_id": "cap-inflight", "status": "processing", "idempotent_replay": True},
        )
        self.assertEqual(self.transcribe_calls, [])

    def test_stale_processing_reservation_is_taken_over(self):
        self.store.reserve("user-1", KEY, "cap-dead", NOW - timedelta(minutes=10))
        response = self._post(key=KEY)
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.get_json()["capture_id"], "cap-dead")
        self.assertEqual(len(self.transcribe_calls), 1)

    def test_failed_request_releases_key_so_a_retry_can_succeed(self):
        self.transcript = "um"
        failed = self._post(key=KEY)
        self.assertEqual(failed.status_code, 400)
        self.assertEqual(self.store.reservations, {})

        self.transcript = TRANSCRIPT
        retried = self._post(key=KEY)
        self.assertEqual(retried.status_code, 201)
        self.assertEqual(len(self.repo.records), 1)

    def test_exception_mid_capture_releases_key(self):
        def boom(**_kwargs):
            raise RuntimeError("firestore down")

        self.service.create_text_capture = boom
        client = self._app(idempotency_store=self.store)
        client.testing = False
        response = self._post(key=KEY, client=client.test_client())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.store.reservations, {})

    def test_malformed_key_is_rejected_before_processing(self):
        for bad in ("short", "has spaces in it", "x" * 129, "semi;colon-key"):
            response = self._post(key=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("Idempotency-Key", response.get_json()["error"])
        self.assertEqual(self.transcribe_calls, [])

    def test_requests_without_a_key_are_not_deduplicated(self):
        first = self._post()
        second = self._post()
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(len(self.repo.records), 2)

    def test_key_is_ignored_when_no_store_is_configured(self):
        client = self._app().test_client()
        first = self._post(key=KEY, client=client)
        second = self._post(key=KEY, client=client)
        self.assertEqual((first.status_code, second.status_code), (201, 201))

    def test_keys_are_stored_only_as_digests(self):
        self._post(key=KEY)
        self.assertEqual(list(self.store.reservations), [("user-1", idempotency_key_digest(KEY))])
        self.assertNotIn(KEY, repr(self.store.reservations))

    # ── recorded_at ──────────────────────────────────────────────────────

    def test_recorded_at_keeps_the_recording_time_for_a_late_upload(self):
        recorded = "2026-11-28T21:40:00-07:00"
        response = self._post(recorded_at=recorded)
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(body["recorded_at"], recorded)

        stored = self.repo.records[("user-1", body["capture_id"])]
        self.assertEqual(stored["recorded_at"], recorded)
        self.assertEqual(stored["source_event"]["recorded_at"], recorded)
        self.assertEqual(stored["created_at"], NOW.isoformat())
        artifact = stored["result"].get("primary_artifact") or stored["result"].get("saved_note_artifact")
        self.assertIn("Nov 28, 2026", artifact["metadata_line"])

        summary = self.service.list_capture_summaries("user-1")[0]
        self.assertEqual(summary["date"], "2026-11-28")
        self.assertEqual(summary["recorded_at"], recorded)

    def test_offline_capture_sorts_by_when_it_was_recorded(self):
        late = self._post(recorded_at="2026-11-29T06:00:00-07:00").get_json()["capture_id"]
        fresh = self._post().get_json()["capture_id"]
        order = [item["capture_id"] for item in self.service.list_capture_summaries("user-1")]
        self.assertEqual(order, [fresh, late])

    def test_invalid_recorded_at_falls_back_to_server_time(self):
        for bad in (
            "yesterday",
            "2026-11-28T21:40:00",  # no offset
            (NOW + timedelta(hours=1)).isoformat(),  # future
            (NOW - timedelta(days=31)).isoformat(),  # too old
        ):
            body = self._post(recorded_at=bad).get_json()
            self.assertIsNone(body["recorded_at"], bad)
            stored = self.repo.records[("user-1", body["capture_id"])]
            self.assertIsNone(stored["recorded_at"])
            self.assertNotIn("recorded_at", stored["source_event"])

    def test_parse_recorded_at_accepts_offsets_and_z(self):
        self.assertEqual(parse_recorded_at("2026-11-29T10:00:00Z", NOW), "2026-11-29T10:00:00+00:00")
        self.assertEqual(
            parse_recorded_at("2026-11-29T03:00:00.250-07:00", NOW), "2026-11-29T03:00:00.250000-07:00"
        )
        self.assertEqual(parse_recorded_at((NOW + timedelta(minutes=4)).isoformat(), NOW),
                         (NOW + timedelta(minutes=4)).isoformat())
        self.assertIsNone(parse_recorded_at(None, NOW))
        self.assertIsNone(parse_recorded_at(1732900000, NOW))

    def test_json_text_capture_accepts_recorded_at(self):
        response = self.client.post(
            "/workflows/captures",
            json={"text": TRANSCRIPT, "recorded_at": "2026-11-29T08:15:00-07:00"},
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["recorded_at"], "2026-11-29T08:15:00-07:00")

    def test_continuity_note_is_dated_by_recorded_at(self):
        record = {
            "capture_id": "cap-1",
            "created_at": "2026-11-29T18:00:00+00:00",
            "recorded_at": "2026-11-28T21:40:00-07:00",
            "result": {"primary_artifact": {"title": "Bus company call", "summary": "Call them."}},
            "source_event": {"input_type": "voice"},
        }
        note = build_daily_feed_continuity_note(capture_record=record, profile={}, include_teaching_context=None)
        self.assertEqual(note["date"], "2026-11-28")
        self.assertEqual(note["recorded_at"], "2026-11-28T21:40:00-07:00")
        del record["recorded_at"]
        note = build_daily_feed_continuity_note(capture_record=record, profile={}, include_teaching_context=None)
        self.assertEqual(note["date"], "2026-11-29")
        self.assertNotIn("recorded_at", note)

    # ── size and types ───────────────────────────────────────────────────

    def test_oversized_request_gets_413_json_before_the_body_is_read(self):
        response = self.client.post(
            "/workflows/captures",
            data=b"x" * 16,
            headers={"Content-Type": "multipart/form-data; boundary=x", "X-Test-User": "user-1"},
            environ_overrides={"CONTENT_LENGTH": str(MAX_INLINE_AUDIO_BYTES + 128 * 1024)},
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(
            response.get_json(),
            {"error": "audio file is too large for inline capture", "max_bytes": MAX_INLINE_AUDIO_BYTES},
        )
        self.assertEqual(self.transcribe_calls, [])

    def test_ios_audio_types_are_accepted(self):
        for content_type, filename in (
            ("audio/m4a", "rec.m4a"),
            ("audio/mp4", "rec.m4a"),
            ("audio/x-m4a", "rec.m4a"),
            ("audio/aac", "rec.aac"),
            ("audio/x-aac", "rec"),
        ):
            response = self._post(content_type=content_type, filename=filename)
            self.assertEqual(response.status_code, 201, content_type)
        # The transcription API picks its decoder from the extension.
        self.assertEqual(self.transcribe_calls, ["rec.m4a", "rec.m4a", "rec.m4a", "rec.m4a", "rec.m4a"])

    def test_raw_adts_aac_is_rejected_with_a_clear_error(self):
        response = self._post(content_type="audio/aac", filename="rec.aac", body=b"\xff\xf1" + b"\x00" * 64)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "AAC audio must be in an M4A (MP4) container"})
        self.assertEqual(self.transcribe_calls, [])

    def test_unsupported_audio_type_is_still_400(self):
        response = self._post(content_type="audio/flac", filename="rec.flac")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "unsupported audio format"})

    def test_shortcut_request_is_unchanged(self):
        """What the Shortcut sends today: an .m4a file field as audio/x-m4a, no
        key, no recorded_at. Same filename to transcription, one capture."""
        response = self._post(content_type="audio/x-m4a", filename="Recording.m4a")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.transcribe_calls, ["Recording.m4a"])
        self.assertEqual(self.archive_calls[0]["filename"], "Recording.m4a")
        self.assertEqual(self.archive_calls[0]["content_type"], "audio/x-m4a")


class CaptureTokenIdempotencyTests(unittest.TestCase):
    """The production wiring in main.py: capture token + Idempotency-Key."""

    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def setUp(self):
        self.db = FakeFirestore()
        self.db.collection("users").document("user123").set({"email": "someone@example.com"})
        self.service = FakeWorkflowService(FakeWorkflowRecord(capture_id="cap-token1", input_type="voice"))
        self.store = InMemoryIdempotencyStore()
        self.client = self.main.flask_app.test_client()
        self.patches = [
            patch.object(self.main, "_get_db", return_value=self.db),
            patch.object(self.main.firestore, "DELETE_FIELD", FakeFirestore.DELETE_FIELD),
            patch.object(self.main, "_workflow_service", return_value=self.service),
            patch.object(self.main, "transcribe_audio_bytes", return_value=TRANSCRIPT),
            patch.object(self.main, "_upload_workflow_voice_audio", return_value="workflow-audio/user123/cap.m4a"),
            patch.object(self.main, "_log_usage_event"),
            patch.object(self.main, "FirestoreIdempotencyStore", lambda _db: self.store),
            patch.dict(self.main.os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_capture_token_with_key_creates_one_capture(self):
        with patch.object(self.main.fb_auth, "verify_id_token", return_value={"uid": "user123"}):
            token = self.client.post(
                "/capture-token", headers={"Authorization": "Bearer firebase-id-token"}
            ).get_json()["token"]
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": KEY}

        first = self.client.post("/workflows/captures", data=audio_form(),
                                 content_type="multipart/form-data", headers=headers)
        second = self.client.post("/workflows/captures", data=audio_form(),
                                  content_type="multipart/form-data", headers=headers)

        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(second.get_json()["capture_id"], "cap-token1")
        self.assertEqual(len(self.service.calls), 1)


class FakeIdempotencyDoc:
    """Just enough of a Firestore DocumentReference for FirestoreIdempotencyStore."""

    def __init__(self, store, path):
        self.store, self.path = store, path

    def create(self, payload):
        if self.path in self.store:
            raise AlreadyExists("exists")
        self.store[self.path] = (dict(payload), len(self.store) + 1)

    def get(self):
        data, version = self.store.get(self.path, (None, None))
        return type("Snap", (), {
            "exists": data is not None,
            "to_dict": lambda _self: dict(data) if data is not None else None,
            "update_time": version,
        })()

    def update(self, payload, option=None):
        data, version = self.store[self.path]
        if option is not None and option != version:
            raise FailedPrecondition("changed")
        self.store[self.path] = ({**data, **payload}, version + 1000)

    def delete(self):
        self.store.pop(self.path, None)


class FakeIdempotencyDb:
    def __init__(self):
        self.docs = {}

    def collection(self, name):
        return _FakePath(self, name)

    def write_option(self, last_update_time):
        return last_update_time


class _FakePath:
    def __init__(self, db, path):
        self.db, self.path = db, path

    def document(self, name):
        return _FakePath(self.db, f"{self.path}/{name}")

    def collection(self, name):
        return _FakePath(self.db, f"{self.path}/{name}")

    def __getattr__(self, name):
        return getattr(FakeIdempotencyDoc(self.db.docs, self.path), name)


class FirestoreIdempotencyStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeIdempotencyDb()
        self.store = FirestoreIdempotencyStore(self.db)

    def test_first_reservation_wins_and_repeat_sees_it(self):
        self.assertIsNone(self.store.reserve("u", KEY, "cap-1", NOW))
        existing = self.store.reserve("u", KEY, "cap-2", NOW)
        self.assertEqual((existing["capture_id"], existing["status"]), ("cap-1", "processing"))
        self.store.complete("u", KEY, "cap-1")
        self.assertEqual(self.store.reserve("u", KEY, "cap-3", NOW)["status"], "processed")
        path = f"users/u/capture_idempotency/{idempotency_key_digest(KEY)}"
        self.assertIn(path, self.db.docs)
        self.assertEqual(self.db.docs[path][0]["expires_at"], NOW + timedelta(days=7))

    def test_stale_reservation_is_taken_over_once(self):
        self.store.reserve("u", KEY, "cap-dead", NOW - timedelta(minutes=10))
        self.assertIsNone(self.store.reserve("u", KEY, "cap-new", NOW))
        self.assertEqual(self.store.reserve("u", KEY, "cap-other", NOW)["capture_id"], "cap-new")

    def test_release_only_removes_own_reservation(self):
        self.store.reserve("u", KEY, "cap-1", NOW)
        self.store.release("u", KEY, "cap-someone-else")
        self.assertIsNotNone(self.store.reserve("u", KEY, "cap-2", NOW))
        self.store.release("u", KEY, "cap-1")
        self.assertIsNone(self.store.reserve("u", KEY, "cap-2", NOW))


if __name__ == "__main__":
    unittest.main()
