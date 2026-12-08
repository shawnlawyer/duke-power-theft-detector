"""Weather for a day comes from named US government weather stations, or the answer says there is none.

The Census geocoder, NCEI search and NCEI daily-summary answers below have the shape the live
services returned for Asheville, NC. The Weather Service answers follow its published format.
"""
import json
import logging
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

import app
import weather_noaa
from test_app import configure_tmp_paths

TODAY = date(2026, 12, 7)
OLD_DAY = "2024-01-01"
TZ = "America/New_York"
HOME = (35.5365, -82.6887)


def station_file(station_id, name, longitude, latitude):
    return {
        "id": f"daily-summaries-latest.tar.gz:{station_id}.csv", "name": f"{station_id}.csv",
        "centroid": [longitude, latitude], "location": {"coordinates": [longitude, latitude], "type": "point"},
        "stations": [{"id": station_id, "name": name, "dataTypes": [{"id": "TMAX"}]}],
    }


AIRPORT = station_file("USW00003812", "ASHEVILLE REGIONAL AIRPORT, NC US", -82.53787, 35.43178)
CANDLER = station_file("USC00311420", "CANDLER 1 W, NC US", -82.6987, 35.5453)
FAR_AWAY = station_file("USW00013881", "CHARLOTTE DOUGLAS AIRPORT, NC US", -80.9552, 35.2236)


def airport_day(day=OLD_DAY, **changes):
    return {"STATION": "USW00003812", "DATE": day, "TMAX": "38", "TMIN": "30", "PRCP": "0.00", "SNOW": "0.0",
            "AWND": "12.30", "WSF2": "23.9", "WSF5": "33.1", "RHMX": "   85", **changes}


def observation(when, celsius=5.0, wind_kmh=16.0, rain_mm=None, text="Cloudy", **more):
    return {"properties": {
        "timestamp": when, "textDescription": text,
        "temperature": {"unitCode": "wmoUnit:degC", "value": celsius},
        "windSpeed": {"unitCode": "wmoUnit:km_h-1", "value": wind_kmh},
        "precipitationLastHour": {"unitCode": "wmoUnit:mm", "value": rain_mm},
        "heatIndex": {"unitCode": "wmoUnit:degC", "value": None},
        "windChill": {"unitCode": "wmoUnit:degC", "value": None}, **more,
    }}


class Services:
    """Stands in for the outside services and records what each was asked."""

    def __init__(self):
        self.calls = []
        self.census = {"result": {"addressMatches": [{
            "coordinates": {"x": HOME[1], "y": HOME[0]}, "matchedAddress": "33 WINTERBERRY LN, CANDLER, NC, 28715",
            "addressComponents": {"city": "CANDLER", "state": "NC", "zip": "28715"},
        }]}}
        self.search = {"count": 3, "results": [CANDLER, FAR_AWAY, AIRPORT]}
        self.daily = [airport_day()]
        self.points = {"properties": {"observationStations": "https://api.weather.gov/gridpoints/GSP/49,61/stations", "timeZone": TZ}}
        self.station_list = {"features": [
            {"geometry": {"coordinates": [-82.5379, 35.4318]}, "properties": {"stationIdentifier": "KAVL", "name": "Asheville Regional Airport"}},
        ]}
        self.observations = {"features": []}

    def __call__(self, url):
        parts = urlsplit(url)
        if parts.netloc == "geocoding.geo.census.gov":
            kind = "census"
        elif parts.path.startswith("/access/services/search/"):
            kind = "search"
        elif parts.path.startswith("/access/services/data/"):
            kind = "daily"
        elif parts.path.startswith("/points/"):
            kind = "points"
        elif parts.path.endswith("/observations"):
            kind = "observations"
        else:
            kind = "station_list"
        assert parts.scheme == "https" and parts.netloc in {"geocoding.geo.census.gov", "www.ncei.noaa.gov", "api.weather.gov"}, url
        self.calls.append((kind, parts.path, {key: values[0] for key, values in parse_qs(parts.query).items()}))
        answer = getattr(self, kind)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def asked(self, kind):
        return [query for name, _path, query in self.calls if name == kind]


@pytest.fixture
def services(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    weather_noaa._station_lists.clear(), weather_noaa._unsaved_locations.clear()
    fake = Services()
    monkeypatch.setattr(app, "fetch_public_json", fake)
    monkeypatch.setattr(app, "fetch_json", lambda url: pytest.fail(f"Only the open-data services may be asked: {url}"))
    monkeypatch.setattr(app, "weather_today", lambda tz_name: TODAY)
    app.save_account_profile("acct-1", display_name="Winterberry Lane")
    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC", "zip_code": "28715"})
    return fake


def days_ago(count):
    return (TODAY - timedelta(days=count)).isoformat()


def kept_days():
    with app.get_db_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT weather_date, data_json FROM weather_daily_cache").fetchall()]


def a_day_of_readings(day, hours=range(24), **each):
    """One reading per local hour (Eastern standard time is UTC-5 in December)."""
    start = date.fromisoformat(day)
    readings = []
    for hour in hours:
        utc_hour = hour + 5
        stamp_day = start + timedelta(days=utc_hour // 24)
        readings.append(observation(f"{stamp_day.isoformat()}T{utc_hour % 24:02d}:54:00+00:00", celsius=float(hour), **each))
    return {"features": readings}


# --- Where the home is ----------------------------------------------------------------------------

def test_the_street_address_is_found_by_the_census_geocoder_and_remembered(services):
    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["available"] is True
    assert services.asked("census") == [{"address": "33 Winterberry Lane, Candler NC 28715", "benchmark": "Public_AR_Current", "format": "json"}]
    profile = app.load_household_profile("acct-1")
    assert (round(profile["latitude"], 4), round(profile["longitude"], 4)) == HOME and profile["weather_location"] == "Candler, NC"

    app.load_day_weather("acct-1", "2024-01-02", TZ)
    assert len(services.asked("census")) == 1                # Looked up once, then kept.


def test_an_address_the_census_does_not_know_is_found_another_way_but_not_stored(services, monkeypatch):
    services.census = {"result": {"addressMatches": []}}
    asked = []

    def map_service(zip_code, address=None):
        asked.append((zip_code, address))
        return {"latitude": HOME[0], "longitude": HOME[1], "match_address": "28715, Candler, North Carolina"}
    monkeypatch.setattr(app, "geocode_electric_service_location", map_service)

    first = app.load_day_weather("acct-1", OLD_DAY, TZ)
    app.load_day_weather("acct-1", "2024-01-02", TZ)

    assert first["available"] is True and asked == [("28715", "33 Winterberry Lane, Candler NC")]    # Asked once per process.
    assert app.load_household_profile("acct-1")["latitude"] is None      # That service's answer is used, never saved.


def test_a_zip_code_kept_inside_an_old_address_line_is_recognised(services):
    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC 28715-1234", "zip_code": ""})

    assert app.load_day_weather("acct-1", OLD_DAY, TZ)["available"] is True
    assert services.asked("census")[0]["address"] == "33 Winterberry Lane, Candler NC 28715-1234"


def test_each_way_of_not_finding_the_home_says_what_happened(services, monkeypatch, caplog):
    app.save_account_profile("acct-2", display_name="No address")
    assert app.load_day_weather("acct-2", OLD_DAY, TZ)["reason"].startswith("Add the service address or ZIP code")

    services.census = {"result": {"addressMatches": []}}
    monkeypatch.setattr(app, "geocode_electric_service_location", lambda zip_code, address=None: None)
    assert app.load_day_weather("acct-1", OLD_DAY, TZ) == {
        "available": False, "reason": "We could not find the saved service address on the map. Check the address and ZIP code in Account."}

    def down(zip_code, address=None):
        raise OSError("map service down")
    services.census = OSError("census down")
    monkeypatch.setattr(app, "geocode_electric_service_location", down)
    with caplog.at_level(logging.ERROR, logger=app.APP_LOGGER_NAME):
        unreachable = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert unreachable == {"available": False, "reason": "The service address could not be looked up right now. Try again in a few minutes."}
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "weather.address_lookup_failed" in logged and "weather.zip_lookup_failed" in logged and "weather.location_lookup_failed" in logged
    assert services.asked("search") == []


def test_changing_the_zip_code_or_address_forgets_the_old_map_position(services):
    app.load_day_weather("acct-1", OLD_DAY, TZ)
    assert app.load_household_profile("acct-1")["latitude"] is not None

    app.save_household_profile("acct-1", {"address": "33 Winterberry Lane, Candler NC", "zip_code": "28716"})
    assert app.load_household_profile("acct-1")["latitude"] is None

    app.load_day_weather("acct-1", OLD_DAY, TZ)
    app.save_household_profile("acct-1", {"address": "9 Other Road, Candler NC", "zip_code": "28716"})
    assert app.load_household_profile("acct-1")["latitude"] is None


# --- Which station ---------------------------------------------------------------------------------

def test_the_day_is_what_the_nearest_calendar_day_station_recorded(services):
    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["summary"] == {
        "high_temp_f": 38.0, "low_temp_f": 30.0, "high_apparent_f": None, "precipitation_in": 0.0, "snow_in": 0.0,
        "max_wind_mph": 23.9, "average_wind_mph": 12.3, "conditions": "No rain or snow",
    }
    assert weather["station"] == {"id": "USW00003812", "name": "Asheville Regional Airport, NC", "miles": 11.2}
    assert weather["location_name"] == "Asheville Regional Airport, NC (11.2 mi away)"
    assert weather["source_note"] == (
        "Recorded at Asheville Regional Airport, NC (station USW00003812), 11.2 miles from the service address. Source: NOAA daily summaries.")
    assert weather["hourly"] == [] and weather["source"] == "station_daily"

    search = services.asked("search")[0]
    north, west, south, east = (float(value) for value in search["bbox"].split(","))
    assert south < HOME[0] < north and west < HOME[1] < east
    assert (search["dataset"], search["dataTypes"], search["startDate"], search["endDate"]) == ("daily-summaries", "TMAX", "2024-01-01", OLD_DAY)
    # The airport is asked first, then the once-a-day station; the one 100 miles off is never asked.
    assert services.asked("daily") == [{
        "dataset": "daily-summaries", "stations": "USW00003812,USC00311420",
        "startDate": OLD_DAY, "endDate": OLD_DAY, "units": "standard", "format": "json"}]


def test_a_once_a_day_station_is_used_when_the_airport_has_no_record_and_says_so(services):
    services.daily = [
        airport_day(TMAX="", TMIN=""),
        {"STATION": "USC00311420", "DATE": OLD_DAY, "TMAX": "41", "TMIN": "27", "PRCP": "0.35", "SNOW": "1.2"},
    ]

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["station"] == {"id": "USC00311420", "name": "Candler 1 W, NC", "miles": 0.8}
    assert weather["summary"]["conditions"] == "Snow" and weather["summary"]["max_wind_mph"] is None
    assert weather["source_note"].endswith("This station is read once a day, so its high and low can include part of the day before.")


@pytest.mark.parametrize("record, conditions", [
    ({"PRCP": "0.62"}, "Rain"), ({"PRCP": "0.62", "WT03": "1"}, "Thunderstorm"), ({"PRCP": "0.10", "WT04": "1"}, "Freezing rain or ice"),
    ({"PRCP": "0.00", "WT01": "1"}, "Fog"), ({"PRCP": ""}, "Rain not reported"), ({"PRCP": "0.00", "SNOW": ""}, "No rain or snow"),
])
def test_conditions_come_only_from_what_the_station_reported(services, record, conditions):
    services.daily = [airport_day(**record)]

    summary = app.load_day_weather("acct-1", OLD_DAY, TZ)["summary"]

    assert summary["conditions"] == conditions
    assert summary["precipitation_in"] == (None if record["PRCP"] == "" else float(record["PRCP"]))


def test_a_record_for_another_day_or_with_crossed_or_missing_temperatures_is_not_used(services):
    for rows in ([airport_day(day="2024-01-02")], [airport_day(TMAX="20", TMIN="30")], [airport_day(TMIN="")], [], {"errorMessage": "x"}):
        weather_noaa._station_lists.clear()
        services.daily = rows
        assert app.load_day_weather("acct-1", OLD_DAY, TZ) == {
            "available": False, "reason": "No weather station within 40 miles has a record for that day."}, rows
    assert kept_days() == []


def test_no_station_nearby_asks_for_no_daily_record(services):
    services.search = {"count": 1, "results": [FAR_AWAY, {"name": "bad", "centroid": []}]}

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["available"] is False and services.asked("daily") == []


# --- Keeping --------------------------------------------------------------------------------------

def test_a_settled_day_is_kept_and_a_newly_published_one_is_asked_for_again(services):
    first = app.load_day_weather("acct-1", OLD_DAY, TZ)
    assert app.load_day_weather("acct-1", OLD_DAY, TZ) == first
    assert len(services.asked("daily")) == 1 and [row["weather_date"] for row in kept_days()] == [OLD_DAY]

    fresh = days_ago(8)
    services.daily = [airport_day(day=fresh)]
    app.load_day_weather("acct-1", fresh, TZ), app.load_day_weather("acct-1", fresh, TZ)
    assert len(services.asked("daily")) == 3 and len(kept_days()) == 1      # Still open to correction, so not kept.


def test_weather_kept_from_the_earlier_source_is_replaced_by_the_station_record(services):
    app.load_day_weather("acct-1", OLD_DAY, TZ)
    earlier = {"available": True, "date": OLD_DAY, "location_name": "Candler, North Carolina, United States",
               "summary": {"high_temp_f": 44.4, "low_temp_f": 31.0}, "hourly": [{"hour": "00:00", "temperature_f": 33.0}], "source": "archive"}
    with app.get_db_connection() as conn:
        conn.execute("UPDATE weather_daily_cache SET data_json = ?", (json.dumps(earlier),))
        conn.commit()

    weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather["summary"]["high_temp_f"] == 38.0 and weather["source"] == "station_daily"
    assert json.loads(kept_days()[0]["data_json"])["station"]["id"] == "USW00003812"


# --- The last few days ----------------------------------------------------------------------------

def test_yesterday_comes_from_the_weather_service_station_and_is_not_kept(services):
    day = days_ago(1)
    services.observations = a_day_of_readings(day, rain_mm=0.5)

    weather = app.load_day_weather("acct-1", day, TZ)

    assert weather["source"] == "station_recent" and weather["hours_covered"] == 24
    assert weather["summary"] == {"high_temp_f": 73.4, "low_temp_f": 32.0, "high_apparent_f": None,
                                  "precipitation_in": 0.47, "max_wind_mph": 9.9, "conditions": "Cloudy"}
    assert weather["hourly"][0] == {"time": f"{day}T00:54", "hour": "00:00", "temperature_f": 32.0, "apparent_temperature_f": None,
                                    "precipitation_in": 0.02, "wind_mph": 9.9, "cloud_cover_pct": None, "weather_code": None, "weather_label": "Cloudy"}
    assert weather["station"] == {"id": "KAVL", "name": "Asheville Regional Airport", "miles": 11.1}
    assert weather["source_note"].startswith("Early readings from Asheville Regional Airport (station KAVL), 11.1 miles")
    assert "covering 24 hours of the day" in weather["source_note"]
    assert services.asked("daily") == [] and kept_days() == []
    # The request is for that one local day, midnight to midnight Eastern.
    assert services.asked("observations") == [{"start": f"{day}T05:00:00Z", "end": f"{TODAY.isoformat()}T05:00:00Z"}]
    assert [path for kind, path, _ in services.calls if kind == "points"] == ["/points/35.5365,-82.6887"]


def test_readings_outside_the_local_day_or_without_a_temperature_are_left_out(services):
    day = days_ago(1)
    readings = a_day_of_readings(day, hours=range(6))
    readings["features"] += [
        observation(f"{day}T04:54:00+00:00", celsius=40.0),                      # Still the evening before, locally.
        observation(f"{TODAY.isoformat()}T05:10:00+00:00", celsius=-30.0),       # Already the next local day.
        observation(f"{day}T12:54:00+00:00", celsius=None),
        observation("not a time", celsius=99.0),
    ]
    services.observations = readings

    weather = app.load_day_weather("acct-1", day, TZ)

    assert weather["hours_covered"] == 6 and weather["summary"]["high_temp_f"] == 41.0 and weather["summary"]["low_temp_f"] == 32.0
    assert weather["summary"]["precipitation_in"] is None            # No rain figure was reported, so none is shown as zero.


def test_too_few_readings_do_not_describe_a_day(services):
    day = days_ago(0)
    services.observations = a_day_of_readings(day, hours=range(3))

    assert app.load_day_weather("acct-1", day, TZ) == {
        "available": False, "reason": "No nearby weather station has published that day yet. It usually appears within a few days."}


def test_a_day_this_week_uses_the_published_record_first_then_early_readings(services):
    day = days_ago(4)
    services.daily = [airport_day(day=day)]
    assert app.load_day_weather("acct-1", day, TZ)["source"] == "station_daily"

    services.daily = []
    services.observations = a_day_of_readings(day)
    assert app.load_day_weather("acct-1", day, TZ)["source"] == "station_recent"
    assert weather_noaa.sources_for_day(TODAY, TODAY) == ["recent"]
    assert weather_noaa.sources_for_day(TODAY - timedelta(days=1), TODAY) == ["recent"]
    assert weather_noaa.sources_for_day(TODAY - timedelta(days=2), TODAY) == ["daily", "recent"]
    assert weather_noaa.sources_for_day(TODAY - timedelta(days=6), TODAY) == ["daily", "recent"]
    assert weather_noaa.sources_for_day(TODAY - timedelta(days=7), TODAY) == ["daily"]
    assert weather_noaa.sources_for_day(TODAY + timedelta(days=1), TODAY) == []


def test_a_station_link_to_anywhere_else_is_not_followed(services):
    day = days_ago(1)
    services.points = {"properties": {"observationStations": "https://example.com/stations"}}
    services.observations = a_day_of_readings(day)

    assert app.load_day_weather("acct-1", day, TZ)["available"] is False
    assert services.asked("station_list") == [] and services.asked("observations") == []


def test_measurements_are_converted_from_whatever_unit_they_arrive_in():
    measure = weather_noaa._measure
    assert round(measure({"unitCode": "wmoUnit:degC", "value": 0}, "temperature"), 1) == 32.0
    assert round(measure({"unitCode": "wmoUnit:degF", "value": 50}, "temperature"), 1) == 50.0
    assert round(measure({"unitCode": "wmoUnit:K", "value": 273.15}, "temperature"), 1) == 32.0
    assert round(measure({"unitCode": "wmoUnit:m_s-1", "value": 10}, "speed"), 1) == 22.4
    assert round(measure({"unitCode": "wmoUnit:km_h-1", "value": 100}, "speed"), 1) == 62.1
    assert round(measure({"unitCode": "wmoUnit:mm", "value": 25.4}, "depth"), 2) == 1.0
    assert round(measure({"unitCode": "wmoUnit:m", "value": 0.0254}, "depth"), 2) == 1.0
    # An unknown unit or a missing value is no reading at all, never a guess.
    assert measure({"unitCode": "wmoUnit:furlongs", "value": 3}, "speed") is None
    assert measure({"unitCode": "wmoUnit:degC", "value": None}, "temperature") is None and measure(None, "depth") is None


# --- Honest answers when there is no weather ------------------------------------------------------

def test_a_day_that_has_not_happened_or_was_not_chosen_asks_nothing(services):
    assert app.load_day_weather("acct-1", days_ago(-1), TZ) == {
        "available": False, "reason": "That day has not happened yet, so there is no weather to show."}
    assert app.load_day_weather("acct-1", None, TZ) == {"available": False, "reason": "Choose a day to load the weather."}
    assert services.calls == []


def test_a_service_that_cannot_be_reached_says_so_is_logged_and_recovers(services, caplog):
    services.daily = OSError("timed out")

    with caplog.at_level(logging.ERROR, logger=app.APP_LOGGER_NAME):
        weather = app.load_day_weather("acct-1", OLD_DAY, TZ)

    assert weather == {"available": False, "reason": "The weather service could not be reached. Try again in a few minutes."}
    assert any("weather.daily_request_failed" in record.getMessage() for record in caplog.records) and kept_days() == []

    services.daily = [airport_day()]
    assert app.load_day_weather("acct-1", OLD_DAY, TZ)["available"] is True


def test_today_follows_the_account_time_zone(services, monkeypatch):
    monkeypatch.undo()
    assert isinstance(app.weather_today("America/New_York"), date)
    assert isinstance(app.weather_today("Not/AZone"), date)            # A bad zone name falls back instead of failing.


def test_requests_say_who_is_asking(monkeypatch):
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(request, timeout=None):
        seen["agent"], seen["url"] = request.get_header("User-agent"), request.full_url
        return Reply()
    monkeypatch.setattr(app, "urlopen", fake_urlopen)

    assert app.fetch_public_json("https://api.weather.gov/points/35.5,-82.6") == {"ok": True}
    assert seen["agent"] == "(homeenergywatch.com, support@homeenergywatch.com)"


def test_distance_is_measured_over_the_ground():
    assert round(weather_noaa.miles_between(35.5365, -82.6887, 35.43178, -82.53787), 1) == 11.2
    assert weather_noaa.miles_between(35.0, -82.0, 35.0, -82.0) == 0.0
