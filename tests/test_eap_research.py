"""The research script drafts for review only: schema-valid, checked against the
pages opened, and never written where the directory or the public repo would pick it up."""
import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("research_eap_requests", ROOT / "scripts" / "research_eap_requests.py")
research = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(research)

URL = "https://www.example-schools.org/eap"
PAGE = "Our EAP is Example Care. Staff get up to 6 free visits per issue. Call (303) 555-0100 any time."


def submitted(**changes):
    return {"district_name": "Example Valley Schools", "short_name": "EVS", "city": "Example", "confidence": "high",
            "notes": "", "has_eap": True, "provider": "Example Care", "sessions": "up to 6 free visits per issue",
            "session_basis_conflict": None, "phone": "303-555-0100", "web_access": None, "who_is_covered": None,
            "extra_benefits": None, "source_quote": "Staff get up to 6 free visits per issue.",
            "other_services": [], "official_source_urls": [URL], "login_in_guide": False, **changes}


def entry(**changes):
    made = {**submitted(), "slug": "example-valley-schools", "state": "CO", "last_verified": "2027-01-01", **changes}
    return made


def fetched(url=URL, text=PAGE):
    source = NS(type="text", data=text) if text is not None else NS(type="base64", data="JVBERi0=")
    return NS(type="web_fetch_tool_result", content=NS(type="web_fetch_result", url=url, content=NS(source=source)))


class FakeClient:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
        self.beta = NS(messages=NS(stream=self.stream))

    def stream(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        response = self.responses.pop(0)
        return contextlib.nullcontext(NS(get_final_message=lambda: response))


def reply(*content, stop="tool_use"):
    return NS(stop_reason=stop, content=list(content))


def submit(**changes):
    return NS(type="tool_use", name="submit_entry", input=submitted(**changes))


class SchemaTests(unittest.TestCase):
    def test_every_directory_entry_validates(self):
        for e in json.loads((ROOT / "data" / "eap" / "colorado-districts.json").read_text()):
            self.assertEqual(research.validate_entry(e), [], e["slug"])

    def test_bad_entries_are_reported(self):
        for changes, message in [
            ({"state": "Colorado"}, "state"), ({"confidence": "sure"}, "confidence"), ({"slug": "A b"}, "slug"),
            ({"official_source_urls": []}, "empty"), ({"official_source_urls": ["javascript:x"]}, "web address"),
            ({"phone": "see guide"}, "phone"), ({"sessions": 6}, "sessions"), ({"extra": 1}, "unknown"),
            ({"confidence": "low"}, "low confidence"), ({"has_eap": None}, "has_eap is null"),
            ({"last_verified": "soon"}, "last_verified"),
        ]:
            self.assertIn(message, " ".join(research.validate_entry(entry(**changes))), changes)
        missing = entry()
        del missing["phone"]
        self.assertEqual(research.validate_entry(missing), ["missing phone"])

    def test_the_submitted_schema_covers_the_directory_schema(self):
        asked = set(research._entry_schema()["properties"])
        self.assertEqual(asked | {"slug", "state", "last_verified"}, research.REQUIRED | research.OPTIONAL)


class EvidenceTests(unittest.TestCase):
    def test_a_backed_up_entry_has_no_warnings(self):
        self.assertEqual(research.check_evidence(entry(), {URL + "/": PAGE}), [])
        self.assertEqual(research.check_evidence(
            entry(phone="1-303-555-CARE (2273)", source_quote=None), {URL: "Call 303.555.2273"}), [])

    def test_phone_quote_and_source_must_come_from_opened_pages(self):
        found = research.check_evidence(entry(phone="303-555-0199", source_quote="Ten visits."), {URL: PAGE})
        self.assertEqual(len(found), 2)
        self.assertIn("phone 3035550199 is not in any page text", found[0])
        self.assertIn("never opened", research.check_evidence(entry(), {"https://other.example.org": PAGE})[0])

    def test_a_pdf_is_named_as_the_place_to_look(self):
        found = research.check_evidence(entry(), {URL: None})
        self.assertTrue(all(f"look in the PDF: {URL}" in w for w in found) and found)

    def test_passwords_and_staff_names_are_flagged(self):
        self.assertEqual(research.privacy_warnings(entry(notes="Confirm with benefits@example.org.")), [])
        self.assertIn("password", research.privacy_warnings(entry(notes="Password: abc"))[0])
        for note in ("Contact Jane Sample in HR", "jane.sample@example.org"):
            self.assertIn("staff member", research.privacy_warnings(entry(notes=note))[0])


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def run_main(self, *args, client=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = research.main([*args, "--out", str(self.out)], client=client)
        return code, out.getvalue() + err.getvalue()

    def test_stops_without_an_api_key(self):
        with mock.patch.dict("os.environ"), mock.patch.object(research, "read_queue") as queue:
            research.os.environ.pop("ANTHROPIC_API_KEY", None)
            code, text = self.run_main("--from-queue")
        self.assertEqual(code, 2)
        self.assertIn("ANTHROPIC_API_KEY is not set", text)
        queue.assert_not_called()

    def test_draft_goes_to_a_review_file_and_nowhere_else(self):
        tracked = [*ROOT.glob("data/eap/*"), *ROOT.glob("functions/eap/*"), *ROOT.glob("public/eap/*")]
        before = {p: p.read_bytes() for p in tracked}
        client = FakeClient(reply(fetched(), stop="pause_turn"), reply(submit()))
        code, _ = self.run_main("--district", "Example Valley", "--state", "co", client=client)
        self.assertEqual(code, 0)
        record = json.loads((self.out / "co-example-valley.json").read_text())
        self.assertIn("UNVERIFIED", record["notice"])
        self.assertEqual((record["schema_errors"], record["check_first"]), ([], []))
        self.assertEqual(research.validate_entry(record["draft"]), [])
        self.assertEqual(record["draft"]["state"], "CO")
        self.assertEqual(len(client.calls[1]["messages"]), 2)  # the paused turn was sent back
        self.assertEqual({p: p.read_bytes() for p in tracked}, before)

    def test_a_review_file_cannot_be_loaded_as_the_directory(self):
        path = self.out / "draft.json"
        path.write_text(json.dumps(research.review_record(entry(), {URL: PAGE}, {})))
        with self.assertRaises(Exception):
            research.load(path)

    def test_drafts_cannot_be_written_into_the_public_repo(self):
        for bad in ("data/eap", "functions/eap", "public/eap", ".", ".local/../data/eap"):
            with self.assertRaises(research.ResearchError):
                research.check_output_dir(ROOT / bad)
        research.check_output_dir(research.DRAFTS)
        ignored = subprocess.run(["git", "check-ignore", "-q", str(research.DRAFTS / "x.json")], cwd=ROOT)
        self.assertEqual(ignored.returncode, 0)

    def test_queue_run_skips_listed_and_drafted_and_survives_a_failure(self):
        rows = [{"district": d, "state": s, "count": 1} for d, s in
                [("aurora", "CO"), ("drafted", "CO"), ("refused", "CO"), ("aurora", "IL"), ("over limit", "CO")]]
        (self.out / "co-drafted.json").write_text("{}")
        client = FakeClient(reply(stop="refusal"), reply(fetched(), submit()))
        with mock.patch.object(research, "read_queue", return_value=rows):
            code, text = self.run_main("--from-queue", "--limit", "2", client=client)
        self.assertEqual(code, 1)
        self.assertIn("refused (CO): ResearchError", text)
        self.assertEqual({p.name for p in self.out.iterdir()}, {"co-drafted.json", "il-aurora.json"})

    def test_compare_lists_differences(self):
        client = FakeClient(reply(fetched(), submit()))
        self.run_main("--district", "Aurora", "--state", "CO", "--compare", "aurora", client=client)
        record = json.loads((self.out / "co-aurora.json").read_text())
        self.assertIn("phone", [d["field"] for d in record["differs_from_hand_checked"]])


if __name__ == "__main__":
    unittest.main()
