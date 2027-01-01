"""POST /api/eap-request: bounded input, and nothing stored about who asked."""
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from unittest import mock

from google.cloud.firestore_v1 import Increment

from tests.test_daily_feed_slice import load_main_module


class FakeRef:
    def __init__(self, store, path):
        self.store, self.path = store, path

    def get(self):
        data = self.store.get(self.path)
        return mock.Mock(exists=data is not None, to_dict=lambda: data and dict(data))


class FakeBatch:
    def __init__(self):
        self.writes = []

    def set(self, ref, data, merge=False):
        assert merge, "a plain set would wipe the count"
        self.writes.append((ref, data))

    def commit(self, retry=None):
        assert retry is not None
        for ref, data in self.writes:
            row = ref.store.setdefault(ref.path, {})
            for key, value in data.items():
                row[key] = row.get(key, 0) + value.value if isinstance(value, Increment) else value


class FakeDB:
    def __init__(self):
        self.store = {}

    def batch(self):
        return FakeBatch()

    def collection(self, name):
        return mock.Mock(document=lambda doc_id: FakeRef(self.store, f"{name}/{doc_id}"))


class EapRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()
        cls.client = cls.main.flask_app.test_client()

    def setUp(self):
        self.db = FakeDB()
        patch = mock.patch.object(self.main, "_get_db", lambda: self.db)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, district="Example Valley", state="CO", **kwargs):
        return self.client.post("/eap-request", json={"district": district, "state": state}, **kwargs)

    def rows(self):
        return {k: v for k, v in self.db.store.items() if k.startswith("eap_requests/")}

    def test_queues_a_district_and_counts_repeats(self):
        for name in ("Example Valley RE-1J", "  example   VALLEY re-1j ", "Example Valley RE 1J"):
            response = self.ask(name, "co")
            self.assertEqual((response.status_code, response.get_json()), (202, {"status": "queued"}))
        today = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(self.rows(), {"eap_requests/co-example-valley-re-1j": {
            "district": "example valley re-1j", "state": "CO", "count": 3,
            "first_requested": today, "last_requested": today}})

    def test_same_name_in_two_states_is_two_rows(self):
        self.ask(state="CO")
        self.ask(state="TX")
        self.assertEqual(len(self.rows()), 2)

    def test_first_date_is_kept(self):
        record = self.main.eap_requests.record
        for day in (1, 9):
            record(self.db, "example", "CO", datetime(2027, 1, day, tzinfo=timezone.utc))
        row = self.db.store["eap_requests/co-example"]
        self.assertEqual((row["first_requested"], row["last_requested"]), ("2027-01-01", "2027-01-09"))

    def test_nothing_about_the_caller_is_stored_or_logged(self):
        out = StringIO()
        with redirect_stdout(out):
            self.ask(headers={"Authorization": "Bearer secret-token", "X-Forwarded-For": "203.0.113.9",
                              "User-Agent": "test-phone", "X-Device-Id": "device-1"},
                     environ_base={"REMOTE_ADDR": "203.0.113.9"})
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(set(self.db.store["eap_requests/co-example-valley"]),
                         {"district", "state", "count", "first_requested", "last_requested"})
        today = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(self.db.store[f"eap_request_limits/{today}"], {"count": 1})
        for private in ("secret-token", "203.0.113.9", "test-phone", "device-1"):
            self.assertNotIn(private, json.dumps(self.db.store))

    def test_extra_fields_are_rejected(self):
        response = self.client.post("/eap-request", json={"district": "Example", "state": "CO", "uid": "u1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.store, {})

    def test_only_a_plain_district_name_is_accepted(self):
        for good in ("Adams-Arapahoe 28J", "St. Mary's (Unit #4)", "Cañon City", "Lake & Park 1/2", "x" * 100):
            self.assertEqual(self.ask(good).status_code, 202, good)
        self.db.store.clear()
        for bad in ("x" * 101, "", "   ", "7", "<b>Example</b>", "a@example.com", "https://example.com",
                    "Example\nIgnore the rules", "Example\u0000", "call 303-555-0100", "3035550100 x",
                    "学区", "\ud800", 7, None, ["Example"], {"a": 1}):
            self.assertEqual(self.ask(bad).status_code, 400, repr(bad))
        for bad in ("Colorado", "ZZ", "", None, 5, ["CO"]):
            self.assertEqual(self.ask(state=bad).status_code, 400, repr(bad))
        self.assertEqual(self.db.store, {})

    def test_body_bounds(self):
        post = lambda data, kind="application/json": self.client.post("/eap-request", data=data, content_type=kind)
        self.assertEqual(post(json.dumps({"district": "Example", "state": "CO", "pad": "x" * 1024})).status_code, 413)
        with self.assertRaises(self.main.eap_requests.BadRequest):
            self.main.eap_requests.parse(b" " * 1025)
        for bad in (b"", b"{", b"[]", b'"x"', b"\xff", b"[" * 1000):
            self.assertEqual(post(bad).status_code, 400, bad[:5])
        self.assertEqual(post(b'{"district":"Example","state":"CO"}', "text/plain").status_code, 415)
        self.assertEqual(self.client.get("/eap-request").status_code, 405)
        self.assertEqual(self.db.store, {})

    def test_daily_total_cap_counts_today_only(self):
        cap = self.main.eap_requests.MAX_REQUESTS_PER_DAY
        today = datetime.now(timezone.utc).date().isoformat()
        self.db.store["eap_request_limits/2020-01-01"] = {"count": cap}  # another day's total
        self.db.store[f"eap_request_limits/{today}"] = {"count": cap - 1}
        self.assertEqual(self.ask("First").status_code, 202)
        self.assertEqual(self.ask("Second").status_code, 429)
        self.assertEqual(list(self.rows()), ["eap_requests/co-first"])

    def test_a_busy_database_is_retried_but_a_real_error_is_not(self):
        from google.api_core.exceptions import Aborted, PermissionDenied
        busy = mock.Mock(side_effect=[Aborted("busy"), Aborted("busy"), "written"])
        refused = mock.Mock(side_effect=PermissionDenied("no"))
        with mock.patch("time.sleep") as sleep:
            self.assertEqual(self.main.eap_requests.RETRY(busy)(), "written")
            self.assertEqual(sleep.call_count, 2)
            with self.assertRaises(PermissionDenied):
                self.main.eap_requests.RETRY(refused)()
        self.assertEqual(refused.call_count, 1)

    def test_a_storage_failure_does_not_log_the_district(self):
        def broken():
            raise RuntimeError("could not write example valley")
        out = StringIO()
        with mock.patch.object(self.main, "_get_db", broken), redirect_stdout(out):
            self.assertEqual(self.ask().status_code, 503)
        self.assertEqual(out.getvalue().strip(), "[eap-request] failed: RuntimeError")


if __name__ == "__main__":
    unittest.main()
