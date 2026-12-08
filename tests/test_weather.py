"""Weather for a day: where the home is, which service holds that day, and honest answers when there is none."""
import json
import logging
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

import app
from test_app import configure_tmp_paths

TODAY = date(2026, 12, 7)
OLD_DAY = "2024-01-01"
TZ = "America/New_York"


class Services:
    """Stands in for the three outside services and records what each was asked."""

    def __init__(self):
        self.calls = []
        self.address = {"candidates": [{
            "score": 100, "location": {"x": -82.6887, "y": 35.5365},
            "attributes": {"City": "Candler", "RegionAbbr": "NC", "Region": "North Carolina", "Postal": "28715", "Country": "USA"},
        }]}
        self.zip = {"results": [{"latitude": 35.54, "longitude": -82.69, "name": "Candler", "admin1": "North Carolina"}]}
        self.archive = hours(OLD_DAY)
        self.recent = hours(OLD_DAY)

    def __call__(self, url):
        host = urlsplit(url).netloc
        kind = {"geocode.arcgis.com": "address", "geocoding-api.open-meteo.com": "zip",
                "archive-api.open-meteo.com": "archive", "api.open-meteo.com": "recent"}[host]
        self.calls.append((kind, {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}))
        answer = getattr(self, kind)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def asked(self, kind):
        return [query for name, query in self.calls if name == kind]


def hours(day, temperatures=(41.2, 40.1)):
    count = len(temperatures)
    return {"hourly": {
        "time": [f"{day}T{hour:02d}:00" for hour in range(count)],
        "temperature_2m": list(temperatures), "apparent_temperature": list(temperatures),
        "precipitation": [0.0] * count, "weather_code": [3] * count, "cloud_cover": [84] * count, "wind_speed_10m": [7.2] * count,
    }}


EMPTY = hours(OLD_DAY, temperatures=(None, None))


@pytest.fixture
def services(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    fake = Services()
    monkeypatch.setattr(app, "fetch_json", fake)
    monkeypatch.setattr(app, "weather_today", lambda tz_name: TODAY)
    app.save_account_profile("acct-1", display_name="Winterberry Lane")
    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC", "zip_code": "28715"})
    return fake


def days_ago(count):
    return (TODAY - timedelta(days=count)).isoformat()


def cached_rows():
    with app.get_db_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT weather_date, data_json FROM weather_daily_cache").fetchall()]


# --- Where the home is ----------------------------------------------------------------------------

def test_a_street_address_is_found_by_the_address_service_and_remembered(services):
    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["available"] is True and weather["location_name"] == "Candler, NC"
    asked = services.asked("address")[0]
    assert asked["SingleLine"] == "33 Winterberry Lane, Candler NC, 28715, USA" and asked["countryCode"] == "USA"
    assert services.asked("zip") == []                       # The place-name service is never sent a street address.
    profile = app.load_household_profile("acct-1")
    assert (round(profile["latitude"], 4), round(profile["longitude"], 4)) == (35.5365, -82.6887)

    app.load_day_weather("acct-1", "2024-01-02", TZ)
    assert len(services.asked("address")) == 1               # Looked up once, then kept.


def test_when_the_address_is_not_found_the_zip_code_alone_is_used(services):
    services.address = {"candidates": []}

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["available"] is True and weather["location_name"] == "Candler, North Carolina"
    assert services.asked("zip") == [{"name": "28715", "count": "1", "language": "en", "format": "json", "countryCode": "US"}]


def test_a_zip_code_kept_inside_an_old_address_line_still_works(services):
    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC 28715-1234", "zip_code": ""})
    services.address = RuntimeError("address service down")

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["available"] is True and services.asked("zip")[0]["name"] == "28715"


def test_a_match_in_another_zip_code_or_with_a_low_score_is_not_used(services):
    services.address = {"candidates": [
        {"score": 100, "location": {"x": -80.8, "y": 35.2}, "attributes": {"City": "Charlotte", "RegionAbbr": "NC", "Postal": "28202", "Country": "USA"}},
        {"score": 60, "location": {"x": -82.6, "y": 35.5}, "attributes": {"City": "Candler", "RegionAbbr": "NC", "Postal": "28715", "Country": "USA"}},
    ]}
    services.zip = {"results": []}

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather == {"available": False, "reason": "We could not find the saved service address on the map. Check the address and ZIP code in Account."}
    assert services.asked("archive") == [] and app.load_household_profile("acct-1")["latitude"] is None


def test_no_address_and_a_lookup_that_is_down_each_say_what_happened(services, caplog):
    app.save_account_profile("acct-2", display_name="No address")
    assert app.load_day_weather("acct-2", OLD_DAY, TZ)["reason"].startswith("Add the service address or ZIP code")

    services.address = RuntimeError("address service down")
    services.zip = RuntimeError("zip service down")
    with caplog.at_level(logging.ERROR, logger=app.APP_LOGGER_NAME):
        down = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert down == {"available": False, "reason": "The service address could not be looked up right now. Try again in a few minutes."}
    assert any("weather.address_lookup_failed" in record.getMessage() for record in caplog.records)
    assert any("weather.location_lookup_failed" in record.getMessage() for record in caplog.records)


def test_changing_the_zip_code_or_address_forgets_the_old_map_position(services):
    app.load_day_weather("acct-1", OLD_DAY, TZ)
    assert app.load_household_profile("acct-1")["latitude"] is not None

    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC", "zip_code": "28716"})
    assert app.load_household_profile("acct-1")["latitude"] is None

    app.load_day_weather("acct-1", OLD_DAY, TZ)
    app.save_household_profile("acct-1", {"address": "9 Other Road, Candler NC", "zip_code": "28716"})
    assert app.load_household_profile("acct-1")["latitude"] is None


# --- Which service holds the day ------------------------------------------------------------------

def test_the_request_is_for_that_one_local_day_in_the_account_time_zone(services):
    app.load_day_weather("acct-1", OLD_DAY, "America/Chicago")

    asked = services.asked("archive")[0]
    assert (asked["start_date"], asked["end_date"], asked["timezone"]) == (OLD_DAY, OLD_DAY, "America/Chicago")
    assert (asked["temperature_unit"], asked["wind_speed_unit"], asked["precipitation_unit"]) == ("fahrenheit", "mph", "inch")
    assert (asked["latitude"], asked["longitude"]) == ("35.5365", "-82.6887")


def test_an_older_day_comes_from_the_archive_and_is_kept(services):
    first = app.load_day_weather("acct-1", OLD_DAY, TZ)
    again = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert first == again and first["source"] == "archive" and "not a reading from a station" in first["source_note"]
    assert first["summary"]["high_temp_f"] == 41.2 and len(first["hourly"]) == 2
    assert len(services.asked("archive")) == 1 and services.asked("recent") == []
    assert [row["weather_date"] for row in cached_rows()] == [OLD_DAY]


@pytest.mark.parametrize("age", [0, 1, 6])
def test_a_day_newer_than_the_archive_comes_from_recent_data_and_is_not_kept(services, age):
    day = days_ago(age)
    services.recent = hours(day)

    first = app.load_day_weather("acct-1", day, TZ)
    app.load_day_weather("acct-1", day, TZ)

    assert first["available"] is True and first["source"] == "recent" and "can be revised" in first["source_note"]
    assert services.asked("archive") == [] and len(services.asked("recent")) == 2     # Asked again: it may have been revised.
    assert cached_rows() == []


def test_a_day_the_archive_does_not_have_yet_falls_back_to_recent_data(services):
    day = days_ago(8)
    services.archive, services.recent = EMPTY, hours(day)

    weather = app.load_day_weather("acct-1", day, TZ)

    assert weather["available"] is True and weather["source"] == "recent" and cached_rows() == []
    assert [name for name, _ in services.calls if name in ("archive", "recent")] == ["archive", "recent"]


def test_a_day_that_has_not_happened_asks_no_service(services):
    weather = app.load_day_weather("acct-1", days_ago(-1), TZ)

    assert weather == {"available": False, "reason": "That day has not happened yet, so there is no weather to show."}
    assert services.calls == []


def test_today_is_judged_by_the_account_time_zone(services, monkeypatch):
    # Late evening in New York is already tomorrow in UTC.
    monkeypatch.undo()
    assert isinstance(app.weather_today("America/New_York"), date)
    assert isinstance(app.weather_today("Not/AZone"), date)       # A bad zone name falls back instead of failing.
    assert app.weather_sources_for_day(date(2026, 12, 8), date(2026, 12, 7)) == []
    assert app.weather_sources_for_day(date(2026, 12, 7), date(2026, 12, 7)) == ["recent"]
    assert app.weather_sources_for_day(date(2026, 11, 30), date(2026, 12, 7)) == ["archive", "recent"]
    assert app.weather_sources_for_day(date(2026, 9, 8), date(2026, 12, 7)) == ["archive", "recent"]
    assert app.weather_sources_for_day(date(2026, 9, 7), date(2026, 12, 7)) == ["archive"]


# --- Honest answers when there is no weather ------------------------------------------------------

def test_empty_hours_are_never_shown_as_weather_or_kept(services):
    services.archive = EMPTY

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather == {"available": False, "reason": "The weather service has no record for that day at this location."}
    assert cached_rows() == []
    services.archive = {"hourly": {}}
    assert app.load_day_weather("acct-1", OLD_DAY, TZ)["available"] is False and cached_rows() == []


def test_a_recent_day_with_nothing_yet_says_it_is_not_published(services):
    services.recent = EMPTY

    weather = app.load_day_weather("acct-1", days_ago(1), TZ)

    assert weather == {"available": False, "reason": "Weather for that day has not been published yet. It usually appears within a day or two."}


def test_a_service_that_cannot_be_reached_says_so_and_is_logged(services, caplog):
    services.archive = OSError("timed out")

    with caplog.at_level(logging.ERROR, logger=app.APP_LOGGER_NAME):
        weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather == {"available": False, "reason": "The weather service could not be reached. Try again in a few minutes."}
    assert any("weather.archive_request_failed" in record.getMessage() for record in caplog.records) and cached_rows() == []

    services.archive = hours(OLD_DAY)                         # Back up: the same day now loads.
    assert app.load_day_weather("acct-1", OLD_DAY, TZ)["available"] is True


def test_an_empty_answer_kept_by_an_older_version_is_looked_up_again(services):
    app.load_day_weather("acct-1", OLD_DAY, TZ)
    empty = app.build_weather_payload(EMPTY["hourly"], "Candler, NC", OLD_DAY)
    assert empty["available"] is True                          # What the older version would have kept and shown.
    with app.get_db_connection() as conn:
        conn.execute("UPDATE weather_daily_cache SET data_json = ?", (json.dumps(empty),))
        conn.commit()

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["summary"]["high_temp_f"] == 41.2 and len(services.asked("archive")) == 2
    assert json.loads(cached_rows()[0]["data_json"])["summary"]["high_temp_f"] == 41.2


def test_weather_kept_before_the_source_was_recorded_is_still_shown_with_its_source(services):
    app.load_day_weather("acct-1", OLD_DAY, TZ)
    with app.get_db_connection() as conn:
        kept = json.loads(conn.execute("SELECT data_json FROM weather_daily_cache").fetchone()["data_json"])
        kept.pop("source"), kept.pop("source_note")
        conn.execute("UPDATE weather_daily_cache SET data_json = ?", (json.dumps(kept),))
        conn.commit()

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["source"] == "archive" and weather["source_note"] and len(services.asked("archive")) == 1


def test_no_day_chosen_asks_nothing(services):
    assert app.load_day_weather("acct-1", None, TZ) == {"available": False, "reason": "Choose a day to load the weather."}
    assert services.calls == []
