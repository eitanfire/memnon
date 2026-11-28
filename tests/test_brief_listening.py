"""Brief listening fixes: greeting from learned listening time, weather as
forecast, the social nature of calendar events, and one mention per event."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.test_calendar_today import CONNECTED_USER, EpisodeRef, FakeCalendarService
from tests.test_daily_feed_slice import FakeDB, FakeUserRef, load_main_module


DENVER = ZoneInfo("America/Denver")
# Saturday, November 28, 2026, 4:11 AM Denver.
RELEASE_UTC = datetime(2026, 11, 28, 11, 11, tzinfo=timezone.utc)

CIDERY = {
    "id": "c1", "summary": "St Vrain Cidery", "status": "confirmed",
    "start": {"dateTime": "2026-11-28T16:00:00-07:00"}, "end": {"dateTime": "2026-11-28T17:00:00-07:00"},
}

MODEL_RESULT = {
    "title": "November 28 — A slower Saturday",
    "description": "desc",
    "time_anchor": "Today is Saturday, November 28th.",
    "continuity_anchor": "Rest",
    "segments": {
        "opening": "Good morning. Today is Saturday, November 28th.",
        "practical_briefing": "Later you have St. Vrain Cidery at four, a chance to unwind.",
        "calendar_today": "At 4 PM, St Vrain Cidery, time with friends.",
        "reflective_grounding": "Rest is part of the work.",
        "meditative_close": "Let the day be light.",
    },
}


def listen(day, hour, minute, *, episode_id=None, kind="daily", range_start=None, minutes_after_publish=None):
    local = datetime(2026, 11, day, hour, minute, tzinfo=DENVER)
    return {
        "fetched_at": local.astimezone(timezone.utc),
        "kind": kind,
        "episode_id": episode_id or f"2026-11-{day:02d}",
        "range_present": range_start is not None,
        "range_start": range_start,
        "minutes_after_publish": minutes_after_publish,
    }


class ListeningEstimateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def test_no_data_is_unknown(self):
        estimate = self.main._estimate_listening_time([], DENVER)
        self.assertFalse(estimate["known"])
        self.assertIsNone(estimate["minute_of_day"])

    def test_prefetch_shaped_fetches_are_ignored(self):
        # Each day: the app pulls the whole file at 4:12 (prefetch), then the
        # listener streams it at 7:30 (ranged, repeat, and well after publish).
        listens = []
        for day in (23, 24, 25, 26):
            listens.append(listen(day, 4, 12, minutes_after_publish=1, range_start=0))
            listens.append(listen(day, 7, 30, minutes_after_publish=199, range_start=65536))
        estimate = self.main._estimate_listening_time(listens, DENVER)
        self.assertTrue(estimate["known"])
        self.assertEqual(estimate["minute_of_day"], 7 * 60 + 30)
        self.assertEqual(estimate["prefetch_ignored"], 4)
        self.assertEqual(estimate["days_observed"], 4)

    def test_only_prefetches_stays_unknown(self):
        listens = [listen(day, 4, 12, minutes_after_publish=1) for day in (23, 24, 25, 26)]
        estimate = self.main._estimate_listening_time(listens, DENVER)
        self.assertFalse(estimate["known"])
        self.assertEqual(estimate["prefetch_ignored"], 4)

    def test_repeat_fetch_counts_as_playback_and_median_is_used(self):
        listens = []
        for day, (hour, minute) in zip((23, 24, 25), ((6, 50), (7, 10), (9, 0))):
            listens.append(listen(day, 4, 12, minutes_after_publish=1))
            listens.append(listen(day, hour, minute))  # repeat of the same episode, no metadata
        estimate = self.main._estimate_listening_time(listens, DENVER)
        self.assertTrue(estimate["known"])
        self.assertEqual(estimate["minute_of_day"], 7 * 60 + 10)

    def test_range_start_and_ua_family_parsing(self):
        self.assertEqual(self.main._feed_listen_range_start("bytes=0-1"), 0)
        self.assertEqual(self.main._feed_listen_range_start("bytes=1024-"), 1024)
        self.assertIsNone(self.main._feed_listen_range_start(""))
        self.assertEqual(self.main._feed_listen_ua_family("AppleCoreMedia/1.0.0.21A (iPhone; U; CPU OS 17_0)"), "apple_podcasts")
        self.assertEqual(self.main._feed_listen_ua_family("Overcast/3.0 (+http://overcast.fm/)"), "overcast")
        self.assertEqual(self.main._feed_listen_ua_family(""), "unknown")


class BriefListeningPromptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def _prompt(self, **kwargs):
        local_now = RELEASE_UTC.astimezone(DENVER)
        return self.main._build_daily_feed_prompt(
            {"preferred_name": "Eitan"}, [], "standard", local_now, **kwargs
        )

    def test_no_listening_data_asks_for_a_time_neutral_greeting(self):
        prompt = self._prompt()
        # 4:11 AM is morning: "night" made the model drop the greeting.
        self.assertIn("Release time: Saturday at 4:11 AM (morning)", prompt)
        self.assertIn("Expected listening time: unknown", prompt)
        self.assertIn('begin the opening with "Hi Eitan,"', prompt)
        self.assertIn("never guess when the listener is hearing this", prompt)
        self.assertNotIn("use the expected listening time above", prompt)

    def test_greeting_context_uses_learned_listening_time(self):
        prompt = self._prompt(listening_estimate={"known": True, "minute_of_day": 7 * 60 + 30, "days_observed": 5})
        self.assertIn("Expected listening time: around 7:30 AM (morning), learned from 5 days of playback", prompt)
        self.assertIn("use the expected listening time above, never the release time", prompt)
        self.assertNotIn('"Hi Eitan,"', prompt)

    def test_weather_is_framed_as_forecast_without_day_labels(self):
        prompt = self._prompt(weather_context={
            "day_type": "snowy", "temperature_summary": "High 30F, low 18F", "precipitation_probability": 70,
            "orientation_cue": "Snow is possible today.", "should_surface": True,
        })
        self.assertIn("Chance of precipitation (daily maximum): 70%", prompt)
        self.assertIn("Orientation cue: Snow is possible today.", prompt)
        self.assertIn("This is a forecast made at release time, not an observation.", prompt)
        self.assertIn("never as present fact", prompt)
        self.assertIn('Never give the day a weather label ("a mixed weather day"', prompt)
        self.assertIn("Say only what the orientation cue says", prompt)
        # The day-level label and temperature never reach the model.
        self.assertNotIn("Day type:", prompt)
        self.assertNotIn("High 30F", prompt)

    def test_weather_below_threshold_leaves_no_weather_block(self):
        prompt = self._prompt(weather_context={
            "day_type": "mixed", "orientation_cue": "", "should_surface": False, "precipitation_probability": 34,
        })
        self.assertNotIn("--- WEATHER CONTEXT ---", prompt)
        self.assertIn("No weather was given. Say nothing at all about weather", prompt)
        # No sample weather wording for the model to echo.
        self.assertNotRegex(prompt.lower(), r"snow|rain\b|storm")

    def test_calendar_events_carry_weekday_time_of_day_and_nature_rule(self):
        event = {"title": "St Vrain Cidery", "start": "2026-11-28T16:00:00-07:00",
                 "end": "2026-11-28T17:00:00-07:00", "all_day": False, "location": "", "people": []}
        prompt = self._prompt(calendar_events=[event])
        self.assertIn("[C1] Saturday afternoon, 4 PM to 5 PM — St Vrain Cidery", prompt)
        self.assertIn("weekend or evening event at a cidery", prompt)
        self.assertIn("never connect a leisure event to work threads, students", prompt)
        self.assertIn("those names outrank any inference", prompt)
        self.assertIn("practical_briefing, the opening and every other segment must not name or restate", prompt)

    def test_rewrite_prompt_keeps_weather_as_forecast(self):
        prompt = self.main._build_opening_weather_rewrite_prompt(
            {"preferred_name": "Eitan"}, "Good morning.", {"micro_cue_text": "Outside context: snow likely."}
        )
        self.assertIn("never as present fact", prompt)
        self.assertIn("Do not change any greeting", prompt)


class BriefListeningEpisodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def _generate(self, listens=None, user=None, tts_calls=None):
        user_ref = FakeUserRef(dict(user or CONNECTED_USER))
        prompts = []

        def fake_summarize(prompt, *_args, **_kwargs):
            prompts.append(prompt)
            return {**MODEL_RESULT, "segments": dict(MODEL_RESULT["segments"])}

        service = FakeCalendarService(
            calendars=[{"id": "primary-id", "summary": "Eitan", "primary": True, "selected": True}],
            events={"primary-id": [CIDERY]},
        )
        notes = [{"title": "Recent reflection", "summary": "Stay steady", "insight": "Protect the morning"}]
        with (
            patch.dict(self.main.os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False),
            patch.object(self.main, "_get_db", return_value=FakeDB(user_ref)),
            patch.object(self.main, "_daily_feed_episode_ref", return_value=EpisodeRef()),
            patch.object(self.main, "_load_recent_feed_notes", return_value=notes),
            patch.object(self.main, "_daily_feed_has_recent_reflection", return_value=True),
            patch.object(self.main, "daily_feed_passages", return_value=[]),
            patch.object(self.main, "_load_overview_tasks", return_value=([], "not_connected")),
            patch.object(self.main, "_upload_daily_feed_audio", return_value="daily-feed/user123/2026-11-28.mp3"),
            patch.object(self.main, "synthesize_daily_brief_bytes",
                         side_effect=lambda **kw: (tts_calls.append(kw) if tts_calls is not None else None) or (b"audio", {})),
            patch.object(self.main, "_summarize", side_effect=fake_summarize),
            patch.object(self.main, "load_weather_context", return_value=(None, {}, {"available": False})),
            patch.object(self.main, "_calendar_service_for_user", return_value=service),
            patch.object(self.main, "_load_feed_listens", return_value=listens or []),
            patch.object(self.main, "_log_usage_event"),
        ):
            episode = self.main._build_daily_feed_episode("user123", user_ref.data, now_utc=RELEASE_UTC, force=True)
        return episode, prompts

    def test_calendar_restated_in_briefing_is_recorded(self):
        episode, _ = self._generate()
        self.assertEqual(episode["generation_meta"]["calendar_restated_in_briefing"], ["C1"])
        self.assertEqual(episode["generation_meta"]["calendar_named_in_briefing"], ["C1"])

    def test_no_listening_data_opens_with_a_time_neutral_greeting(self):
        # The model wrote "Good morning." anyway; with no listening data the
        # opening is made time-neutral.
        episode, prompts = self._generate()
        self.assertIn("Expected listening time: unknown", prompts[0])
        self.assertEqual(episode["script_segments"]["opening"], "Hi Eitan, today is Saturday, November 28th.")
        listening = episode["generation_meta"]["listening"]
        self.assertEqual(listening["greeting_basis"], "neutral")
        self.assertTrue(listening["greeting_enforced"])
        self.assertFalse(listening["known"])

    def test_episode_script_says_eitan_and_tts_input_says_ay_tahn(self):
        tts_calls = []
        episode, _ = self._generate(user={**CONNECTED_USER, "spoken_name": "“Ay-tahn”."}, tts_calls=tts_calls)
        self.assertTrue(episode["script_text"].startswith("Hi Eitan, today is Saturday"))
        self.assertNotIn("Ay-tahn", episode["script_text"])
        self.assertTrue(tts_calls[0]["professional_text"].startswith("Hi Ay-tahn, today is Saturday"))

    def test_neutral_greeting_helper(self):
        ensure = self.main._ensure_neutral_greeting
        self.assertEqual(ensure("Good afternoon, Eitan. Today is Saturday.", "Eitan"), ("Hi Eitan, today is Saturday.", True))
        self.assertEqual(ensure("Hi Eitan, today is Saturday.", "Eitan"), ("Hi Eitan, today is Saturday.", False))
        self.assertEqual(ensure("Saturday brings a slower pace.", "Eitan"), ("Hi Eitan. Saturday brings a slower pace.", True))

    def test_script_is_written_with_the_name_and_audio_uses_the_pronunciation(self):
        user = {"preferred_name": "Eitan", "spoken_name": "“Ay-tahn”."}
        prompt = self.main._build_daily_feed_prompt(user, [], "standard", RELEASE_UTC.astimezone(DENVER))
        self.assertIn('begin the opening with "Hi Eitan,"', prompt)
        self.assertNotIn("Ay-tahn", prompt)
        tts = self.main._daily_feed_tts_text
        self.assertEqual(tts("Hi Eitan, today is Saturday. Eitan's week.", user), "Hi Ay-tahn, today is Saturday. Ay-tahn's week.")
        self.assertEqual(tts("Hi Eitanah.", user), "Hi Eitanah.")
        self.assertEqual(tts("Hi Eitan.", {"preferred_name": "Eitan"}), "Hi Eitan.")

    def test_learned_listening_time_reaches_prompt_and_meta(self):
        listens = [listen(day, 7, 30, minutes_after_publish=199) for day in (24, 25, 26, 27)]
        episode, prompts = self._generate(listens)
        self.assertIn("Expected listening time: around 7:30 AM (morning)", prompts[0])
        listening = episode["generation_meta"]["listening"]
        self.assertEqual(listening["greeting_basis"], "listening")
        self.assertEqual(listening["minute_of_day"], 450)
        # A learned window allows a timed greeting; the opening is left as written.
        self.assertEqual(episode["script_segments"]["opening"], "Good morning. Today is Saturday, November 28th.")
        self.assertFalse(listening["greeting_enforced"])

    def test_restated_detection_ignores_events_spoken_once(self):
        segments = {"calendar_today": "At 4 PM, St Vrain Cidery.", "practical_briefing": "Protect the morning."}
        events = [{"title": "St Vrain Cidery"}]
        self.assertEqual(self.main._calendar_events_restated(segments, events), [])
        # Named only in the briefing: not a duplicate, but still recorded as named there.
        briefing_only = {"calendar_today": "", "practical_briefing": "Then St. Vrain Cidery at four."}
        self.assertEqual(self.main._calendar_events_restated(briefing_only, events), [])
        self.assertEqual(self.main._calendar_events_in_segment(briefing_only, events, "practical_briefing"), ["C1"])


class CommuteDayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def test_commute_day_is_a_workday_or_an_away_appointment(self):
        monday = datetime(2026, 11, 30, 5, 0, tzinfo=DENVER)
        saturday = RELEASE_UTC.astimezone(DENVER)
        user = {"home_address": "12 Main St, Longmont, CO"}
        away = {"title": "Cider", "all_day": False, "location": "St Vrain Cidery, Longmont"}
        at_home = {"title": "Call", "all_day": False, "location": "12 Main St, Longmont, CO"}
        self.assertTrue(self.main._is_commute_day(user, monday, []))
        self.assertFalse(self.main._is_commute_day(user, saturday, []))
        self.assertFalse(self.main._is_commute_day(user, saturday, [at_home, {"title": "x", "all_day": False}]))
        self.assertTrue(self.main._is_commute_day(user, saturday, [away]))


class FeedListenLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    def test_record_feed_listen_stores_no_ip_or_raw_user_agent(self):
        added = []

        class Listens:
            def add(self, payload):
                added.append(payload)

        class UserDoc:
            def collection(self, name):
                assert name == "daily_feed_listens"
                return Listens()

        class Users:
            def document(self, uid):
                return UserDoc()

        class DB:
            def collection(self, name):
                return Users()

        now = datetime(2026, 11, 28, 14, 30, tzinfo=timezone.utc)
        with (
            self.main.flask_app.test_request_context(
                "/feed/t/2026-11-28.mp3",
                headers={"Range": "bytes=4096-", "User-Agent": "AppleCoreMedia/1.0 (iPhone)"},
                environ_base={"REMOTE_ADDR": "203.0.113.9"},
            ),
            patch.object(self.main, "_get_db", return_value=DB()),
        ):
            self.main._record_feed_listen("user123", "daily", "2026-11-28", now - timedelta(minutes=199), now_utc=now)
        self.assertEqual(len(added), 1)
        row = added[0]
        self.assertEqual(row["range_start"], 4096)
        self.assertEqual(row["ua_family"], "apple_podcasts")
        self.assertEqual(row["minutes_after_publish"], 199.0)
        self.assertNotIn("203.0.113.9", repr(row))
        self.assertNotIn("AppleCoreMedia", repr(row))


if __name__ == "__main__":
    unittest.main()
