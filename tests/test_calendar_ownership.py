"""Whose calendar event it is, in the daily brief.

A shared family calendar puts other people's plans in front of the listener.
Visible is not the same as theirs: an event another person added, which the
listener is not attending, is spoken as that person's activity, and no
segment may fold it into the listener's work or reflections. All names,
addresses and titles here are synthetic.
"""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.test_calendar_today import EpisodeRef, FakeCalendarService
from tests.test_daily_feed_slice import FakeDB, FakeUserRef, load_main_module


NOW_UTC = datetime(2026, 11, 8, 13, 0, tzinfo=timezone.utc)  # Sunday, 6 AM Denver
DENVER = ZoneInfo("America/Denver")
TODAY = NOW_UTC.astimezone(DENVER).date()

LISTENER = "jordan@example.com"
PARTNER = "sam@example.net"
FAMILY_CAL = "fam123abc@group.calendar.google.com"
PEOPLE_BY_EMAIL = {PARTNER: "Sam"}

USER = {
    "email": LISTENER,
    "preferred_name": "Jordan",
    "spoken_name": "Jordan",
    "reflection_style": "complete",
    "daily_feed_timezone": "America/Denver",
    "google_calendar_connected": True,
}

CALENDARS = [
    {"id": LISTENER, "summary": LISTENER, "primary": True, "selected": True, "accessRole": "owner"},
    {"id": FAMILY_CAL, "summary": "Rivera family", "selected": True, "accessRole": "owner"},
]


def _shift(creator):
    """The shape Google returns for an event someone added to a shared
    calendar the listener owns: the calendar is the organizer, with self set."""
    return {
        "id": "s1", "summary": "PTBV reg. shift", "status": "confirmed",
        "start": {"dateTime": "2026-11-08T14:00:00-07:00"}, "end": {"dateTime": "2026-11-08T18:00:00-07:00"},
        "creator": creator,
        "organizer": {"email": FAMILY_CAL, "displayName": "Rivera family", "self": True},
    }


PARTNER_SHIFT = _shift({"email": PARTNER})
UNKNOWN_SHIFT = _shift({"email": "someone@example.org"})
ATTENDED_DINNER = {
    "id": "d1", "summary": "Dinner at Juniper", "status": "confirmed",
    "start": {"dateTime": "2026-11-08T18:30:00-07:00"}, "end": {"dateTime": "2026-11-08T20:00:00-07:00"},
    "creator": {"email": PARTNER},
    "organizer": {"email": PARTNER, "displayName": "Sam"},
    "attendees": [
        {"email": PARTNER, "displayName": "Sam", "organizer": True, "responseStatus": "accepted"},
        {"email": LISTENER, "self": True, "responseStatus": "accepted"},
    ],
}
OWN_ERRAND = {
    "id": "o1", "summary": "Pick up library holds", "status": "confirmed",
    "start": {"dateTime": "2026-11-08T10:00:00-07:00"}, "end": {"dateTime": "2026-11-08T10:30:00-07:00"},
    "creator": {"email": LISTENER, "self": True},
    "organizer": {"email": FAMILY_CAL, "displayName": "Rivera family", "self": True},
}

BASE_SEGMENTS = {
    "opening": "Good morning, Jordan. Today is Sunday, November 8th.",
    "practical_briefing": "Planning the February PD sessions is central now.",
    "reflective_grounding": (
        "There's a pattern here of learning to respond rather than react. "
        "That's not a one-time fix; it's something you return to."
    ),
    "meditative_close": "What do you need to let go of, just for this breath?",
}


def _result(**segments):
    return {
        "title": "November 8 — Holding steady",
        "description": "desc",
        "time_anchor": "Today is Sunday, November 8th.",
        "continuity_anchor": "Respond rather than react",
        "segments": {**BASE_SEGMENTS, **segments},
    }


class OwnershipUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def own(self, item, calendar_id=FAMILY_CAL, people=PEOPLE_BY_EMAIL):
        return self.main._calendar_event_ownership(item, {LISTENER}, people, calendar_id)

    def test_shared_calendar_event_created_by_known_person_is_theirs(self):
        # The calendar's organizer.self must not make it the listener's.
        self.assertEqual(self.own(PARTNER_SHIFT), {"kind": "other", "name": "Sam", "listener_attending": False})

    def test_shared_calendar_event_by_unknown_creator_has_no_owner(self):
        self.assertEqual(self.own(UNKNOWN_SHIFT), {"kind": "unknown", "name": "", "listener_attending": False})
        # Known address, but the private map was not available today.
        self.assertEqual(self.own(PARTNER_SHIFT, people={})["kind"], "unknown")

    def test_attendee_event_is_the_listeners_even_when_another_person_organized_it(self):
        self.assertEqual(self.own(ATTENDED_DINNER), {"kind": "listener", "name": "", "listener_attending": True})

    def test_attendee_matched_by_address_without_self_flag(self):
        item = {**ATTENDED_DINNER, "attendees": [{"email": LISTENER.upper(), "responseStatus": "accepted"}]}
        self.assertTrue(self.own(item)["listener_attending"])

    def test_listener_created_event_on_shared_calendar_is_theirs(self):
        self.assertEqual(self.own(OWN_ERRAND)["kind"], "listener")

    def test_person_organizer_outranks_creator(self):
        item = {**PARTNER_SHIFT, "creator": {"email": LISTENER, "self": True}, "organizer": {"email": PARTNER}}
        self.assertEqual(self.own(item), {"kind": "other", "name": "Sam", "listener_attending": False})

    def test_display_name_used_when_not_an_address(self):
        item = _shift({"email": "x@example.org", "displayName": "Robin"})
        self.assertEqual(self.own(item)["name"], "Robin")
        item = _shift({"email": "x@example.org", "displayName": "x@example.org"})
        self.assertEqual(self.own(item)["kind"], "unknown")

    def test_without_creator_falls_back_on_whose_calendar(self):
        bare = {"id": "b", "summary": "Thing"}
        self.assertEqual(self.own(bare, calendar_id="primary")["kind"], "listener")
        self.assertEqual(self.own(bare, calendar_id=PARTNER), {"kind": "other", "name": "Sam", "listener_attending": False})
        self.assertEqual(self.own(bare, calendar_id=FAMILY_CAL)["kind"], "unknown")

    def test_context_pack_people_map_lowercases_and_skips_bad_entries(self):
        people = [
            {"name": "Sam", "emails": ["Sam@Example.net"]},
            {"name": "", "emails": ["nobody@example.net"]},
            {"name": "Ava", "emails": ["not-an-address"]},
            "junk",
        ]
        self.assertEqual(self.main._context_pack_people_by_email(people), {"sam@example.net": "Sam"})
        self.assertEqual(self.main._context_pack_people_by_email(None), {})


class OwnershipBriefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def _generate(self, events, model_result=None, summarize_error=None, people=PEOPLE_BY_EMAIL, notes=None):
        service = FakeCalendarService(calendars=CALENDARS, events={FAMILY_CAL: events, LISTENER: []})
        user_ref = FakeUserRef(dict(USER))
        prompts = []

        def fake_summarize(prompt, *_args, **_kwargs):
            prompts.append(prompt)
            if summarize_error:
                raise summarize_error
            result = model_result or _result()
            return {**result, "segments": dict(result["segments"])}

        pack = {"markdown": "# Context pack\n- Sam: the listener's partner", "generated_at": "", "source_ids": [],
                "people_by_email": people}
        if notes is None:
            notes = [{"title": "Respond rather than react", "summary": "Stay steady", "insight": "Pause first"}]
        with (
            patch.dict(self.main.os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False),
            patch.object(self.main, "_get_db", return_value=FakeDB(user_ref)),
            patch.object(self.main, "_daily_feed_episode_ref", return_value=EpisodeRef()),
            patch.object(self.main, "_load_recent_feed_notes", return_value=notes),
            patch.object(self.main, "_daily_feed_has_recent_reflection", return_value=bool(notes)),
            patch.object(self.main, "_load_context_pack", return_value=(pack, "")),
            patch.object(self.main, "daily_feed_passages", return_value=[]),
            patch.object(self.main, "_load_overview_tasks", return_value=([], "not_connected")),
            patch.object(self.main, "_upload_daily_feed_audio", return_value="daily-feed/u/2026-11-08.mp3"),
            patch.object(self.main, "synthesize_daily_brief_bytes", return_value=(b"audio", {"used_music_beds": False})),
            patch.object(self.main, "_summarize", side_effect=fake_summarize),
            patch.object(self.main, "load_weather_context", return_value=(None, {}, {"available": False}), create=True),
            patch.object(self.main, "_calendar_service_for_user", return_value=service),
            patch.object(self.main, "_log_usage_event"),
        ):
            episode = self.main._build_daily_feed_episode("user123", user_ref.data, now_utc=NOW_UTC, force=True)
        return episode, prompts

    # ── Prompt ───────────────────────────────────────────────────────────────

    def test_prompt_says_whose_event_and_never_shows_addresses(self):
        _, prompts = self._generate([OWN_ERRAND, PARTNER_SHIFT, ATTENDED_DINNER])
        prompt = prompts[0]
        self.assertIn(
            '[C2] Sunday afternoon, 2 PM to 6 PM — PTBV reg. shift — Sam\'s event, added by Sam on the '
            '"Rivera family" calendar; the listener is not attending',
            prompt,
        )
        self.assertIn("Pick up library holds — the listener's own plan on the \"Rivera family\" calendar", prompt)
        self.assertIn("Dinner at Juniper — with Sam — the listener is attending", prompt)
        self.assertNotIn(PARTNER, prompt)
        self.assertNotIn(LISTENER, prompt)
        self.assertNotIn(FAMILY_CAL, prompt)
        self.assertIn("never pull another person's calendar event", prompt)
        self.assertIn("Being visible on the listener's calendars does not make an event the listener's", prompt)

    def test_prompt_marks_unknown_owner_without_a_name(self):
        _, prompts = self._generate([UNKNOWN_SHIFT])
        self.assertIn('PTBV reg. shift — owner unknown on the "Rivera family" calendar; the listener is not attending', prompts[0])
        self.assertNotIn("someone@example.org", prompts[0])

    # ── Guard on the model's script ──────────────────────────────────────────

    def test_calendar_today_that_claims_anothers_event_is_rewritten(self):
        """The observed failure: the listener told they are scheduled for the
        partner's shift, then a sentence pointing back at it."""
        result = _result(calendar_today=(
            "Later today, from 2 PM to 6 PM, you're scheduled for your regular shift with PTBV. "
            "That's the first thing on your calendar, and it gives you space this morning to move at your own pace."
        ))
        episode, _ = self._generate([PARTNER_SHIFT], model_result=result)
        text = episode["script_segments"]["calendar_today"]
        self.assertEqual(text, "Sam has PTBV reg. shift from 2 PM to 6 PM.")
        corrections = episode["generation_meta"]["calendar_ownership_corrections"]
        self.assertEqual(
            corrections,
            [{"segment": "calendar_today", "event": "C1", "action": "rewritten"},
             {"segment": "calendar_today", "event": "C1", "action": "removed_followup"}],
        )
        self.assertEqual(episode["generation_meta"]["calendar_owners_offered"], {"listener": 0, "other": 1, "unknown": 0})

    def test_non_calendar_segment_that_folds_anothers_event_into_the_listeners_story_loses_that_sentence(self):
        grounding = (
            "There's a pattern here of showing up for others while carrying quiet weight. "
            "Your PTBV shift this afternoon is part of that. "
            "You're learning to respond rather than react."
        )
        result = _result(
            calendar_today="Sam has the PTBV shift from 2 PM to 6 PM.",
            reflective_grounding=grounding,
        )
        episode, _ = self._generate([PARTNER_SHIFT], model_result=result)
        segments = episode["script_segments"]
        self.assertEqual(
            segments["reflective_grounding"],
            "There's a pattern here of showing up for others while carrying quiet weight. "
            "You're learning to respond rather than react.",
        )
        # The correctly attributed calendar line and the therapeutic thread stay.
        self.assertEqual(segments["calendar_today"], "Sam has the PTBV shift from 2 PM to 6 PM.")
        self.assertEqual(
            episode["generation_meta"]["calendar_ownership_corrections"],
            [{"segment": "reflective_grounding", "event": "C1", "action": "removed"}],
        )

    def test_unknown_owner_is_spoken_as_a_family_calendar_item(self):
        result = _result(calendar_today="From 2 PM to 6 PM you have your PTBV registration shift.")
        episode, _ = self._generate([UNKNOWN_SHIFT], model_result=result)
        self.assertEqual(
            episode["script_segments"]["calendar_today"],
            "On the Rivera family calendar, PTBV reg. shift, from 2 PM to 6 PM.",
        )

    def test_abbreviated_title_is_rewritten_whole(self):
        result = _result(calendar_today="At 2 PM you head to your PTBV reg. shift until 6. Evening is open.")
        episode, _ = self._generate([PARTNER_SHIFT], model_result=result)
        self.assertEqual(
            episode["script_segments"]["calendar_today"],
            "Sam has PTBV reg. shift from 2 PM to 6 PM. Evening is open.",
        )

    def test_sentence_that_names_the_owner_is_left_alone(self):
        line = "Sam has the PTBV shift from 2 PM to 6 PM, so you'll have the afternoon at home."
        episode, _ = self._generate([PARTNER_SHIFT], model_result=_result(calendar_today=line))
        self.assertEqual(episode["script_segments"]["calendar_today"], line)
        self.assertEqual(episode["generation_meta"]["calendar_ownership_corrections"], [])

    def test_attendee_event_still_reads_as_the_listeners_plan(self):
        line = "This evening at 6:30 you have dinner at Juniper with Sam; give yourself time to get there."
        episode, _ = self._generate([ATTENDED_DINNER], model_result=_result(calendar_today=line))
        self.assertEqual(episode["script_segments"]["calendar_today"], line)
        self.assertEqual(episode["generation_meta"]["calendar_ownership_corrections"], [])

    # ── Fallback without the model ───────────────────────────────────────────

    def test_fallback_speaks_others_events_as_theirs(self):
        episode, _ = self._generate([OWN_ERRAND, PARTNER_SHIFT], summarize_error=RuntimeError("model down"))
        self.assertEqual(episode["episode_type"], "fallback")
        text = episode["script_segments"]["calendar_today"]
        self.assertIn("You have 1 appointment on the calendar today.", text)
        self.assertIn("At 10 AM to 10:30 AM, Pick up library holds.", text)
        self.assertIn("Sam has PTBV reg. shift from 2 PM to 6 PM.", text)
        self.assertNotIn("You have 2", text)

    def test_fallback_never_anchors_the_day_on_anothers_event(self):
        episode, _ = self._generate([PARTNER_SHIFT], summarize_error=RuntimeError("model down"), notes=[])
        self.assertNotIn("Arrive at PTBV", episode["script_text"])
        self.assertNotIn("PTBV", episode["title"])


class PackPeopleTests(unittest.TestCase):
    def test_pack_carries_known_addresses_outside_the_markdown(self):
        from src import context_pack as cp

        people = cp.known_people_identities([
            {"name": "Sam", "relationship": "partner", "emails": ["Sam@Example.net", "sam@example.net"]},
            {"name": "Ava", "relationship": "daughter"},
            {"name": "Lee", "relationship": "friend", "emails": "lee@example.org"},
        ])
        self.assertEqual(people, [
            {"name": "Sam", "emails": ["sam@example.net"]},
            {"name": "Lee", "emails": ["lee@example.org"]},
        ])
        lines = cp.merge_known_people([{"name": "Sam", "relationship": "partner", "emails": ["sam@example.net"]}], [])
        self.assertNotIn("@", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
