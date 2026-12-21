"""Tes offline untuk jolpica.py dan fungsi jadwal Jolpica di fetch_f1_data.py."""
from datetime import datetime, timezone
import json
from unittest.mock import patch

import pytest
import requests

import fetch_f1_data as f
from jolpica import JolpicaClient


def _resp(status=200, data=None, headers=None, raw=None):
    r = requests.Response()
    r.status_code = status
    r.url = "https://api.jolpi.ca/ergast/f1/test"
    if headers:
        r.headers.update(headers)
    r._content = raw if raw is not None else json.dumps(data if data is not None else {}).encode()
    return r


def test_iter_pages_handles_100_row_pagination():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        offset = int((params or {}).get("offset", 0))
        calls.append(offset)
        total = 230
        return _resp(200, {"MRData": {
            "total": str(total), "limit": "100", "offset": str(offset),
            "RaceTable": {"Races": [{"round": str(offset // 100 + 1)}]},
        }})

    client = JolpicaClient(min_interval=0)
    with patch("jolpica.requests.get", side_effect=fake_get):
        pages = list(client.iter_pages("2026/results.json", page_limit=100))

    assert calls == [0, 100, 200]
    assert len(pages) == 3


def test_iter_pages_empty_result_stops_immediately():
    client = JolpicaClient(min_interval=0)
    payload = {"MRData": {"total": "0", "limit": "100", "offset": "0", "RaceTable": {"Races": []}}}
    with patch("jolpica.requests.get", return_value=_resp(200, payload)) as mock_get:
        races, total = client.get_sprint_results(2026)

    assert races == [] and total == 0
    assert mock_get.call_count == 1


def test_retries_on_429_and_503_then_succeeds():
    payload = {"MRData": {"total": "0", "limit": "100", "offset": "0", "StandingsTable": {"StandingsLists": []}}}
    seq = [
        _resp(429, headers={"Retry-After": "0"}),
        _resp(503, {}),
        _resp(200, payload),
    ]
    client = JolpicaClient(min_interval=0, max_retries=3)
    with patch("jolpica.requests.get", side_effect=seq) as mock_get, patch("jolpica.time.sleep"):
        assert client.get_driver_standings(2026) == []
    assert mock_get.call_count == 3


def test_raises_after_retries_exhausted_on_500():
    client = JolpicaClient(min_interval=0, max_retries=2)
    with patch("jolpica.requests.get", return_value=_resp(500, {})) as mock_get, patch("jolpica.time.sleep"):
        with pytest.raises(requests.HTTPError):
            client.get_schedule(2026)
    assert mock_get.call_count == 3


def test_invalid_payload_without_mrdata_raises_value_error():
    client = JolpicaClient(min_interval=0)
    with patch("jolpica.requests.get", return_value=_resp(200, {"oops": True})):
        with pytest.raises(ValueError):
            client.get_schedule(2026)


def test_sends_explicit_user_agent():
    payload = {"MRData": {"total": "0", "limit": "100", "offset": "0", "RaceTable": {"Races": []}}}
    client = JolpicaClient(min_interval=0, user_agent="TestAgent/1.0")
    with patch("jolpica.requests.get", return_value=_resp(200, payload)) as mock_get:
        client.get_schedule(2026)
    assert mock_get.call_args.kwargs["headers"]["User-Agent"] == "TestAgent/1.0"


SAMPLE_SCHEDULE = [
    {
        "round": "1",
        "raceName": "Australian Grand Prix",
        "Circuit": {
            "circuitId": "albert_park",
            "circuitName": "Albert Park Grand Prix Circuit",
            "Location": {"locality": "Melbourne", "country": "Australia"},
        },
        "date": "2026-03-08",
        "time": "04:00:00Z",
        "FirstPractice": {"date": "2026-03-06", "time": "01:30:00Z"},
        "SecondPractice": {"date": "2026-03-06", "time": "05:00:00Z"},
        "ThirdPractice": {"date": "2026-03-07", "time": "01:30:00Z"},
        "Qualifying": {"date": "2026-03-07", "time": "05:00:00Z"},
    },
    {
        "round": "2",
        "raceName": "Chinese Grand Prix",
        "Circuit": {
            "circuitId": "shanghai",
            "circuitName": "Shanghai International Circuit",
            "Location": {"locality": "Shanghai", "country": "China"},
        },
        "date": "2026-03-15",
        "time": "07:00:00Z",
        "FirstPractice": {"date": "2026-03-13", "time": "03:30:00Z"},
        "SprintQualifying": {"date": "2026-03-13", "time": "07:30:00Z"},
        "Sprint": {"date": "2026-03-14", "time": "03:00:00Z"},
        "Qualifying": {"date": "2026-03-14", "time": "07:00:00Z"},
    },
]


def test_select_relevant_rounds_and_fetch_sessions():
    now_utc = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    circuit_names = f.fetch_circuit_names(JolpicaClient(min_interval=0), 2026, schedule=SAMPLE_SCHEDULE)
    rows, relations, selected, locs = f.fetch_sessions(SAMPLE_SCHEDULE, circuit_names, now_utc)

    assert relations == {1: "previous", 2: "next"}
    assert selected == {1, 2}
    assert locs == {1: "Melbourne", 2: "Shanghai"}
    assert len(rows) == 10
    r2_types = [r["session_type"] for r in rows if r["round"] == 2]
    assert r2_types == ["FP1", "Sprint Qualifying", "Sprint", "Qualifying", "Race"]
    assert rows[0]["country_flag"] == "🇦🇺"


def test_build_schedule_full_marks_sprint_and_status():
    now_utc = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    full = f.build_schedule_full(SAMPLE_SCHEDULE, 2026, now_utc)

    assert len(full) == 2
    assert full[0] == {
        "season": 2026, "round": 1, "race_name": "Australian Grand Prix",
        "has_sprint": 0, "race_start_utc": "2026-03-08T04:00:00Z",
        "sprint_start_utc": None, "status": "completed",
    }
    assert full[1] == {
        "season": 2026, "round": 2, "race_name": "Chinese Grand Prix",
        "has_sprint": 1, "race_start_utc": "2026-03-15T07:00:00Z",
        "sprint_start_utc": "2026-03-14T03:00:00Z", "status": "scheduled",
    }


def test_standings_mappers_from_jolpica_json():
    client = JolpicaClient(min_interval=0)
    driver_json = [{
        "position": "1", "points": "442", "wins": "10",
        "Driver": {"driverId": "antonelli", "code": "ANT", "givenName": "Andrea Kimi", "familyName": "Antonelli"},
        "Constructors": [{"name": "Old Team"}, {"name": "Mercedes"}],
    }]
    ctor_json = [{
        "position": "1", "points": "736", "wins": "13",
        "Constructor": {"name": "Mercedes"},
    }]
    with patch.object(client, "get_driver_standings", return_value=driver_json):
        d_rows = f.fetch_driver_standings(client, 2026, {"ANT": {"podiums": 15, "dnf_dns": 1}})
    with patch.object(client, "get_constructor_standings", return_value=ctor_json):
        c_rows = f.fetch_constructor_standings(client, 2026, {"Mercedes": {"podiums": 22, "dnf_dns": 2}})

    assert d_rows == [{
        "position": 1, "driver_name": "Andrea Kimi Antonelli", "driver_abbr": "ANT",
        "team_name": "Mercedes", "points": 442.0, "wins": 10, "podiums": 15, "dnf_dns": 1,
    }]
    assert c_rows == [{
        "position": 1, "team_name": "Mercedes", "points": 736.0, "wins": 13, "podiums": 22, "dnf_dns": 2,
    }]
