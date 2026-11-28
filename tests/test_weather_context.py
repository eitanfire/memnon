import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
FUNCTIONS_DIR = REPO_ROOT / "functions"
WEATHER_PATH = FUNCTIONS_DIR / "weather_context.py"


def load_weather_module():
    sys.path.insert(0, str(FUNCTIONS_DIR))
    spec = importlib.util.spec_from_file_location("memnon_weather_context", WEATHER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, payload: str):
        self.payload = payload.encode("utf-8")

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class WeatherContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.weather = load_weather_module()

    def test_build_weather_anchor_uses_school_name_and_state(self):
        anchor = self.weather.build_weather_anchor({
            "school_name": "Jefferson Academy",
            "school_state": "CO",
        })
        self.assertEqual(anchor, "Jefferson Academy, CO")

    def test_clear_weather_cache_fields_returns_expected_reset(self):
        self.assertEqual(
            self.weather.clear_weather_cache_fields(),
            {
                "weather_location_label": "",
                "weather_latitude": None,
                "weather_longitude": None,
                "weather_timezone": "",
                "weather_geocoded_from": "",
                "weather_location_updated_at": None,
            },
        )

    def test_load_weather_context_skips_without_anchor(self):
        context, updates, diagnostics = self.weather.load_weather_context({})
        self.assertIsNone(context)
        self.assertEqual(updates, {})
        self.assertEqual(diagnostics["available"], False)
        self.assertEqual(diagnostics["unavailable_reason"], "missing_location_context")

    def test_load_weather_context_uses_cached_coordinates(self):
        forecast_payload = '{"daily":{"temperature_2m_max":[78.0],"temperature_2m_min":[52.0],"precipitation_probability_max":[70],"precipitation_sum":[0.3],"weathercode":[95]}}'
        with patch.object(self.weather.urllib.request, "urlopen", return_value=_FakeResponse(forecast_payload)) as mocked:
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "weather_geocoded_from": "Jefferson Academy, CO",
                "weather_latitude": 39.7392,
                "weather_longitude": -104.9903,
                "weather_timezone": "America/Denver",
            })
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(context["day_type"], "stormy")
        self.assertIn("storm", context["orientation_cue"].lower())
        self.assertEqual(updates, {})
        self.assertEqual(diagnostics["available"], True)
        self.assertEqual(diagnostics["source"], "cached_coordinates")

    def test_load_weather_context_geocodes_and_caches_new_location(self):
        geocode_payload = '{"results":[{"name":"Jefferson Academy","latitude":39.7392,"longitude":-104.9903,"timezone":"America/Denver","admin1":"Colorado"}]}'
        forecast_payload = '{"daily":{"temperature_2m_max":[71.0],"temperature_2m_min":[49.0],"precipitation_probability_max":[5],"precipitation_sum":[0.0],"weathercode":[1]}}'
        with patch.object(
            self.weather.urllib.request,
            "urlopen",
            side_effect=[_FakeResponse(geocode_payload), _FakeResponse(forecast_payload)],
        ):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
            })
        self.assertEqual(context["day_type"], "clear")
        self.assertEqual(updates["weather_geocoded_from"], "Jefferson Academy, CO")
        self.assertEqual(updates["weather_timezone"], "America/Denver")
        self.assertEqual(diagnostics["available"], True)
        self.assertEqual(diagnostics["source"], "geocoded_school_name")

    def test_load_weather_context_skips_ambiguous_geocode(self):
        geocode_payload = '{"results":[{"name":"Wrong Place","latitude":40.0,"longitude":-105.0,"timezone":"","admin1":"Wyoming"}]}'
        with patch.object(self.weather.urllib.request, "urlopen", return_value=_FakeResponse(geocode_payload)):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
            })
        self.assertIsNone(context)
        self.assertEqual(updates, {})
        self.assertEqual(diagnostics["available"], False)
        self.assertEqual(diagnostics["unavailable_reason"], "geocoding_failed")

    def test_load_weather_context_falls_back_to_school_city(self):
        school_miss = '{"results":[]}'
        city_hit = '{"results":[{"name":"Broomfield","latitude":39.92,"longitude":-105.08,"timezone":"America/Denver","admin1":"Colorado"}]}'
        forecast_payload = '{"daily":{"temperature_2m_max":[71.0],"temperature_2m_min":[49.0],"precipitation_probability_max":[5],"precipitation_sum":[0.0],"weathercode":[1]}}'
        with patch.object(
            self.weather.urllib.request,
            "urlopen",
            side_effect=[_FakeResponse(school_miss), _FakeResponse(city_hit), _FakeResponse(forecast_payload)],
        ):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "school_city": "BROOMFIELD",
            })
        self.assertEqual(context["day_type"], "clear")
        self.assertEqual(updates["weather_geocoded_from"], "Jefferson Academy, CO")
        self.assertEqual(updates["weather_latitude"], 39.92)
        self.assertEqual(diagnostics["source"], "geocoded_school_city")

    def test_load_weather_context_marks_mild_day_as_available_but_omitted(self):
        forecast_payload = '{"daily":{"temperature_2m_max":[71.0],"temperature_2m_min":[52.0],"precipitation_probability_max":[5],"precipitation_sum":[0.0],"weathercode":[1],"wind_speed_10m_max":[9.0]}}'
        with patch.object(self.weather.urllib.request, "urlopen", return_value=_FakeResponse(forecast_payload)):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "weather_geocoded_from": "Jefferson Academy, CO",
                "weather_latitude": 39.7392,
                "weather_longitude": -104.9903,
                "weather_timezone": "America/Denver",
            })
        self.assertEqual(diagnostics["available"], True)
        self.assertEqual(context["should_surface"], False)
        self.assertEqual(context["omission_reason"], "below_precip_threshold")
        self.assertEqual(context["micro_cue_text"], "")

    def test_load_weather_context_marks_storm_day_as_speakable(self):
        forecast_payload = '{"daily":{"temperature_2m_max":[78.0],"temperature_2m_min":[52.0],"precipitation_probability_max":[70],"precipitation_sum":[0.3],"weathercode":[95],"wind_speed_10m_max":[18.0]}}'
        with patch.object(self.weather.urllib.request, "urlopen", return_value=_FakeResponse(forecast_payload)):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "weather_geocoded_from": "Jefferson Academy, CO",
                "weather_latitude": 39.7392,
                "weather_longitude": -104.9903,
                "weather_timezone": "America/Denver",
            })
        self.assertEqual(diagnostics["available"], True)
        self.assertEqual(context["should_surface"], True)
        self.assertEqual(context["micro_cue_label"], "Outside context")
        self.assertEqual(context["micro_cue_text"], "Outside context: Storms are possible today.")

    def test_load_weather_context_keeps_windy_day_silent(self):
        forecast_payload = '{"daily":{"temperature_2m_max":[72.0],"temperature_2m_min":[47.0],"precipitation_probability_max":[10],"precipitation_sum":[0.0],"weathercode":[1],"wind_speed_10m_max":[29.0]}}'
        with patch.object(self.weather.urllib.request, "urlopen", return_value=_FakeResponse(forecast_payload)):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "weather_geocoded_from": "Jefferson Academy, CO",
                "weather_latitude": 39.7392,
                "weather_longitude": -104.9903,
                "weather_timezone": "America/Denver",
            })
        self.assertEqual(diagnostics["available"], True)
        # Below the precipitation threshold nothing about the weather is said.
        self.assertEqual(context["should_surface"], False)
        self.assertEqual(context["micro_cue_text"], "")

    def test_load_weather_context_reports_forecast_failure(self):
        with patch.object(self.weather.urllib.request, "urlopen", side_effect=RuntimeError("timeout")):
            context, updates, diagnostics = self.weather.load_weather_context({
                "school_name": "Jefferson Academy",
                "school_state": "CO",
                "weather_geocoded_from": "Jefferson Academy, CO",
                "weather_latitude": 39.7392,
                "weather_longitude": -104.9903,
                "weather_timezone": "America/Denver",
            })
        self.assertIsNone(context)
        self.assertEqual(updates, {})
        self.assertEqual(diagnostics["available"], False)
        self.assertEqual(diagnostics["unavailable_reason"], "forecast_failed")


    def _forecast(self, user_data, *, code, probability, high=40.0, low=30.0, wind=10.0, payloads=None):
        forecast = (
            '{"daily":{"temperature_2m_max":[%s],"temperature_2m_min":[%s],"precipitation_probability_max":[%d],'
            '"precipitation_sum":[2.0],"weathercode":[%d],"wind_speed_10m_max":[%s]}}' % (high, low, probability, code, wind)
        )
        responses = [_FakeResponse(p) for p in (payloads or [])] + [_FakeResponse(forecast)]
        with patch.object(self.weather.urllib.request, "urlopen", side_effect=responses) as urlopen:
            result = self.weather.load_weather_context(user_data)
        return result, [call.args[0].full_url for call in urlopen.call_args_list]

    CACHED = {
        "school_name": "Jefferson Academy",
        "school_state": "CO",
        "weather_geocoded_from": "Jefferson Academy, CO",
        "weather_latitude": 39.9,
        "weather_longitude": -105.0,
        "weather_timezone": "America/Denver",
    }

    def test_snowy_code_at_30_percent_is_not_surfaced_as_snow(self):
        (context, _, _), _ = self._forecast(self.CACHED, code=73, probability=30, high=50.0, low=40.0)
        self.assertEqual(context["day_type"], "mixed")
        self.assertEqual(context["forecast_condition"], "snowy")
        self.assertFalse(context["should_surface"])
        self.assertNotIn("snow", context["micro_cue_text"].lower())

    def test_snowy_code_at_30_percent_on_a_cold_day_says_nothing(self):
        # The 11-28 case: snow code at 34% on a cold day. No "mixed weather
        # day", no "colder day ahead": below the threshold, silence.
        (context, _, _), _ = self._forecast(self.CACHED, code=73, probability=34, high=34.0, low=20.0)
        self.assertFalse(context["should_surface"])
        self.assertEqual(context["omission_reason"], "below_precip_threshold")
        self.assertEqual(context["orientation_cue"], "")

    def test_snowy_code_at_70_percent_is_surfaced_as_forecast(self):
        (context, _, _), _ = self._forecast(self.CACHED, code=73, probability=70)
        self.assertEqual(context["day_type"], "snowy")
        self.assertTrue(context["should_surface"])
        self.assertEqual(context["precipitation_probability"], 70)
        cue = context["micro_cue_text"].lower()
        self.assertEqual(cue, "outside context: snow is possible today.")
        self.assertNotIn("mixed", cue)
        self.assertNotIn("falling", cue)
        self.assertNotIn("is snowing", cue)

    def test_home_address_is_preferred_over_school(self):
        census = '{"result":{"addressMatches":[{"coordinates":{"x":-105.11,"y":40.16}}]}}'
        user = {**self.CACHED, "home_address": "12 Main St, Longmont, CO 80501"}
        (context, updates, diagnostics), urls = self._forecast(user, code=1, probability=0, payloads=[census])
        self.assertEqual(diagnostics["source"], "geocoded_home_address")
        self.assertIn("geocoding.geo.census.gov", urls[0])
        self.assertIn("latitude=40.16", urls[1])
        self.assertEqual(updates["weather_geocoded_from"], "home:12 Main St, Longmont, CO 80501")
        self.assertEqual(updates["weather_location_label"], "Home")
        self.assertNotIn("Main St", repr(context))

    def test_home_address_falls_back_to_town_via_open_meteo(self):
        census = '{"result":{"addressMatches":[]}}'
        town = '{"results":[{"name":"Longmont","admin1":"Colorado","latitude":40.17,"longitude":-105.1,"timezone":"America/Denver"}]}'
        user = {"home_address": "12 Main St, Longmont, CO 80501"}
        (context, updates, diagnostics), urls = self._forecast(user, code=1, probability=0, payloads=[census, town])
        self.assertEqual(diagnostics["source"], "geocoded_home_address")
        self.assertIn("name=Longmont", urls[1])
        self.assertEqual(updates["weather_latitude"], 40.17)

    def test_commute_nudge_only_on_commute_days_at_threshold(self):
        (snow, _, _), _ = self._forecast(self.CACHED, code=73, probability=70)
        nudged = self.weather.with_commute_nudge(snow, True)
        self.assertIn("checking traffic before you leave", nudged["micro_cue_text"])
        self.assertTrue(nudged["commute_nudge"])
        self.assertNotRegex(nudged["micro_cue_text"].lower(), r"\d+\s*(min|minute)")
        self.assertNotRegex(nudged["micro_cue_text"].lower(), r"\bminutes?\b")
        # Not a commute day.
        self.assertNotIn("traffic", self.weather.with_commute_nudge(snow, False)["micro_cue_text"])
        # Below threshold: the snowy code becomes "mixed", so no nudge.
        (light, _, _), _ = self._forecast(self.CACHED, code=73, probability=40, high=34.0, low=20.0)
        self.assertNotIn("traffic", self.weather.with_commute_nudge(light, True)["micro_cue_text"])
        # Freezing rain at threshold counts as ice.
        (ice, _, _), _ = self._forecast(self.CACHED, code=66, probability=65)
        self.assertEqual(ice["day_type"], "icy")
        self.assertIn("traffic", self.weather.with_commute_nudge(ice, True)["micro_cue_text"])

    def test_commute_nudge_at_the_exact_threshold(self):
        (snow60, _, _), _ = self._forecast(self.CACHED, code=73, probability=60)
        self.assertIn("traffic", self.weather.with_commute_nudge(snow60, True)["micro_cue_text"])
        (ice60, _, _), _ = self._forecast(self.CACHED, code=67, probability=60)
        self.assertIn("traffic", self.weather.with_commute_nudge(ice60, True)["micro_cue_text"])
        (snow59, _, _), _ = self._forecast(self.CACHED, code=73, probability=59)
        self.assertFalse(snow59["should_surface"])
        self.assertNotIn("traffic", self.weather.with_commute_nudge(snow59, True)["micro_cue_text"])

    def test_extreme_cold_alone_does_not_nudge_the_commute(self):
        # Surfaced for the temperature, but no snow or ice at threshold.
        (frigid, _, _), _ = self._forecast(self.CACHED, code=73, probability=40, high=14.0, low=2.0)
        self.assertTrue(frigid["should_surface"])
        self.assertNotIn("traffic", self.weather.with_commute_nudge(frigid, True)["micro_cue_text"])

    def test_temperature_is_spoken_only_at_extremes_as_a_number(self):
        cases = [(20.0, "A high of 20 today."), (14.4, "A high of 14 today."), (95.0, "A high of 95 today."),
                 (101.0, "A high of 101 today."), (21.0, ""), (94.0, "")]
        for high, cue in cases:
            (context, _, _), _ = self._forecast(self.CACHED, code=1, probability=0, high=high, low=high - 15)
            self.assertEqual(context["orientation_cue"], cue, high)
            self.assertEqual(context["should_surface"], bool(cue), high)
            for label in ("cold day", "hot day", "colder", "mixed", "frigid", "heat"):
                self.assertNotIn(label, context["orientation_cue"].lower())

    def test_extreme_temperature_joins_a_precipitation_cue(self):
        (context, _, _), _ = self._forecast(self.CACHED, code=73, probability=85, high=12.0, low=0.0)
        self.assertEqual(context["orientation_cue"], "Snow is likely today. A high of 12 today.")

    def test_wind_stays_off(self):
        (context, _, _), _ = self._forecast(self.CACHED, code=1, probability=0, high=60.0, low=40.0, wind=45.0)
        self.assertFalse(context["should_surface"])
        self.assertEqual(context["orientation_cue"], "")

if __name__ == "__main__":
    unittest.main()
