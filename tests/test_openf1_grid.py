"""
Phase 8, Step 8: grid OpenF1 yang belum terbit adalah informasi, bukan peringatan.

404 atau daftar kosong dari OpenF1 (sessions atau starting_grid) = grid resmi belum dipublikasikan -> satu baris
[INFO], tanpa [WARN]. Kegagalan sungguhan (timeout, error server, jawaban tak terbaca) tetap [WARN].
Perilaku dan data yang ditulis tidak berubah: grid tetap jatuh ke urutan Qualifying (`qualifying_fallback`).
Semua tes offline: `requests.get` dan Ergast di-mock.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
import requests

import fetch_f1_data as f

INFO_NO_GRID = "[INFO] OpenF1 has no grid for round 18 yet; using the qualifying order, which ignores grid penalties"


# ---------------------------------------------------------------------------
# Jawaban OpenF1 palsu
# ---------------------------------------------------------------------------

def _resp(status=200, data=None, raw=None):
    """requests.Response sungguhan, supaya raise_for_status() dan json() berperilaku seperti aslinya."""
    r = requests.Response()
    r.status_code = status
    r.url = "https://api.openf1.org/v1/test"
    r._content = raw if raw is not None else json.dumps(data if data is not None else []).encode()
    return r


SESSIONS = [{"session_key": 9999}]
GRID = [{"driver_number": 1, "position": 1}, {"driver_number": 12, "position": 2}]
DRIVERS = [
    {"driver_number": 1, "full_name": "MAX VERSTAPPEN", "name_acronym": "VER", "team_name": "Red Bull Racing"},
    {"driver_number": 12, "full_name": "KIMI ANTONELLI", "name_acronym": "ANT", "team_name": "Mercedes"},
]
NOT_FOUND = _resp(404, {"detail": "No results found."})


def _openf1(sessions=None, grid=None, drivers=None, session_result=None):
    """Pengganti requests.get: tiap endpoint menjawab sesuai argumen (objek Response atau exception)."""
    answers = {
        "sessions": _resp(200, SESSIONS) if sessions is None else sessions,
        "starting_grid": _resp(200, GRID) if grid is None else grid,
        "drivers": _resp(200, DRIVERS) if drivers is None else drivers,
        "session_result": NOT_FOUND if session_result is None else session_result,
    }

    def fake_get(url, params=None, timeout=None):
        answer = answers[url.rsplit("/", 1)[1]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fake_get


def _run_fetch(fake_get, capsys, round_no=18, location="Singapore"):
    """fetch_starting_grid untuk satu round, dengan Qualifying (fallback) dari Ergast palsu."""
    quali = pd.DataFrame([
        {"position": 1, "givenName": "Max", "familyName": "Verstappen", "driverCode": "VER", "constructorName": "Red Bull"},
        {"position": 2, "givenName": "Kimi", "familyName": "Antonelli", "driverCode": "ANT", "constructorName": "Mercedes"},
    ])
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[quali]))
    with patch.object(f.requests, "get", side_effect=fake_get):
        rows = f.fetch_starting_grid(ergast, 2026, {round_no}, {round_no: "next"}, {round_no: location} if location else {})
    return rows, capsys.readouterr().out


def _lines(out, tag):
    return [line.strip() for line in out.splitlines() if tag in line]


FALLBACK_ROWS = [
    {"round": 18, "round_relation": "next", "position": 1, "driver_name": "Max Verstappen", "driver_abbr": "VER", "team_name": "Red Bull", "grid_source": "qualifying_fallback"},
    {"round": 18, "round_relation": "next", "position": 2, "driver_name": "Kimi Antonelli", "driver_abbr": "ANT", "team_name": "Mercedes", "grid_source": "qualifying_fallback"},
]


# ---------------------------------------------------------------------------
# Belum terbit: [INFO], bukan [WARN]
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label, fake", [
    ("starting_grid 404", _openf1(grid=NOT_FOUND)),
    ("starting_grid daftar kosong", _openf1(grid=_resp(200, []))),
    ("sessions 404", _openf1(sessions=NOT_FOUND)),
    ("sessions daftar kosong", _openf1(sessions=_resp(200, []))),
])
def test_missing_grid_is_info_not_warn(label, fake, capsys):
    rows, out = _run_fetch(fake, capsys)

    assert _lines(out, "[WARN]") == [], f"{label}: tidak boleh ada [WARN]\n{out}"
    assert _lines(out, "OpenF1 has no grid") == [f"  {INFO_NO_GRID}".strip()]
    assert rows == FALLBACK_ROWS


def test_info_line_names_the_round_and_appears_once_per_round(capsys):
    quali = pd.DataFrame([{"position": 1, "givenName": "A", "familyName": "Bee", "driverCode": "BEE", "constructorName": "T"}])
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[quali]))
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND)):
        f.fetch_starting_grid(ergast, 2026, {17, 18}, {17: "now", 18: "next"}, {17: "Monza", 18: "Singapore"})
    out = capsys.readouterr().out

    info = _lines(out, "OpenF1 has no grid")
    assert info == [
        "[INFO] OpenF1 has no grid for round 17 yet; using the qualifying order, which ignores grid penalties",
        "[INFO] OpenF1 has no grid for round 18 yet; using the qualifying order, which ignores grid penalties",
    ]
    assert _lines(out, "[WARN]") == []


def test_not_published_status_and_no_rows():
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND)):
        result = f.fetch_openf1_starting_grid(2026, "Singapore")
    assert result.rows is None
    assert result.status == f.GRID_NOT_PUBLISHED


# ---------------------------------------------------------------------------
# Kegagalan sungguhan: tetap [WARN]
# ---------------------------------------------------------------------------

REAL_FAILURES = [
    ("timeout pada starting_grid", _openf1(grid=requests.exceptions.Timeout("read timed out"))),
    ("koneksi putus pada starting_grid", _openf1(grid=requests.exceptions.ConnectionError("reset"))),
    ("500 pada starting_grid", _openf1(grid=_resp(500, {"detail": "boom"}))),
    ("503 pada starting_grid", _openf1(grid=_resp(503, {"detail": "unavailable"}))),
    ("429 pada starting_grid", _openf1(grid=_resp(429, {"detail": "slow down"}))),
    ("timeout pada sessions", _openf1(sessions=requests.exceptions.Timeout("read timed out"))),
    ("500 pada sessions", _openf1(sessions=_resp(500, {}))),
    ("jawaban starting_grid bukan JSON", _openf1(grid=_resp(200, raw=b"<html>gateway error</html>"))),
    ("jawaban starting_grid bukan daftar", _openf1(grid=_resp(200, {"detail": "oops"}))),
    ("jawaban sessions bukan JSON", _openf1(sessions=_resp(200, raw=b"not json"))),
    ("sesi tanpa session_key", _openf1(sessions=_resp(200, [{"unexpected": True}]))),
    ("drivers 404 padahal grid ada", _openf1(drivers=NOT_FOUND)),
    ("drivers 500", _openf1(drivers=_resp(500, {}))),
    ("grid tanpa satu pun driver yang cocok", _openf1(drivers=_resp(200, [{"driver_number": 99, "name_acronym": "ZZZ"}]))),
]


@pytest.mark.parametrize("label, fake", REAL_FAILURES, ids=[label for label, _ in REAL_FAILURES])
def test_real_failure_stays_warn(label, fake, capsys):
    rows, out = _run_fetch(fake, capsys)

    assert _lines(out, "[WARN]"), f"{label}: harus ada [WARN]\n{out}"
    assert _lines(out, "OpenF1 has no grid") == [], f"{label}: bukan 'belum terbit'\n{out}"
    # Perilaku tidak berubah: tetap jatuh ke urutan Qualifying.
    assert rows == FALLBACK_ROWS


def test_failed_status_and_no_rows():
    with patch.object(f.requests, "get", side_effect=_openf1(grid=requests.exceptions.Timeout("t"))):
        result = f.fetch_openf1_starting_grid(2026, "Singapore")
    assert result.rows is None
    assert result.status == f.GRID_FAILED


def test_missing_location_is_a_warning(capsys):
    """Round tanpa lokasi di schedule: data yang kurang, bukan 'belum terbit' -> tetap [WARN]."""
    rows, out = _run_fetch(_openf1(), capsys, location=None)
    assert _lines(out, "[WARN]")
    assert _lines(out, "OpenF1 has no grid") == []
    assert rows == FALLBACK_ROWS


# ---------------------------------------------------------------------------
# Yang tidak berubah
# ---------------------------------------------------------------------------

def test_published_grid_unchanged(capsys):
    rows, out = _run_fetch(_openf1(), capsys)

    assert _lines(out, "[WARN]") == []
    assert _lines(out, "OpenF1 has no grid") == []
    assert _lines(out, "[INFO]") == ["[INFO] Round 18: starting grid dari OpenF1 (actual, post-penalty)"]
    assert rows == [
        {"round": 18, "round_relation": "next", "position": 1, "driver_name": "Max Verstappen", "driver_abbr": "VER", "team_name": "Red Bull Racing", "grid_source": "openf1"},
        {"round": 18, "round_relation": "next", "position": 2, "driver_name": "Kimi Antonelli", "driver_abbr": "ANT", "team_name": "Mercedes", "grid_source": "openf1"},
    ]


def test_data_written_is_the_same_for_not_published_and_failed(capsys):
    """Pesannya beda (INFO vs WARN), datanya persis sama: itu yang dijanjikan Step 8."""
    not_published, _ = _run_fetch(_openf1(grid=NOT_FOUND), capsys)
    failed, _ = _run_fetch(_openf1(grid=requests.exceptions.Timeout("t")), capsys)
    assert not_published == failed == FALLBACK_ROWS


def test_openf1_get_returns_the_list_on_success():
    with patch.object(f.requests, "get", side_effect=_openf1()):
        assert f._openf1_get("sessions", {"year": 2026}) == SESSIONS


def test_openf1_get_404_is_not_found_not_a_generic_http_error():
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND)):
        with pytest.raises(f.OpenF1NotFound):
            f._openf1_get("starting_grid", {"session_key": 9999})


def test_openf1_get_other_http_errors_stay_http_errors():
    with patch.object(f.requests, "get", side_effect=_openf1(grid=_resp(500, {}))):
        with pytest.raises(requests.HTTPError):
            f._openf1_get("starting_grid", {"session_key": 9999})


def test_info_line_does_not_change_when_qualifying_is_also_missing(capsys):
    """Kalau Qualifying juga belum ada, perilaku lama: tidak ada baris, tidak ada error; INFO tetap sekali."""
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[]))
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND)):
        rows = f.fetch_starting_grid(ergast, 2026, {18}, {18: "next"}, {18: "Singapore"})
    out = capsys.readouterr().out
    assert rows == []
    assert len(_lines(out, "OpenF1 has no grid")) == 1
    assert _lines(out, "[WARN]") == []


def test_falls_back_to_openf1_qualifying_when_ergast_is_empty(capsys):
    """Kalau OpenF1 starting_grid 404 dan Ergast belum merilis Q, pakai OpenF1 session_result Qualifying."""
    quali_result = [
        {"driver_number": 12, "position": 2},
        {"driver_number": 1, "position": 1},
        {"driver_number": 99, "position": None},  # belum punya posisi -> dilewati
    ]
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[]))
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND, session_result=_resp(200, quali_result))):
        rows = f.fetch_starting_grid(ergast, 2026, {18}, {18: "next"}, {18: "Singapore"})
    out = capsys.readouterr().out
    assert rows == [
        {"round": 18, "round_relation": "next", "position": 1, "driver_name": "Max Verstappen", "driver_abbr": "VER", "team_name": "Red Bull Racing", "grid_source": "qualifying_fallback"},
        {"round": 18, "round_relation": "next", "position": 2, "driver_name": "Kimi Antonelli", "driver_abbr": "ANT", "team_name": "Mercedes", "grid_source": "qualifying_fallback"},
    ]
    assert _lines(out, "[WARN]") == []
    assert _lines(out, "Qualifying OpenF1")


def test_openf1_qualifying_error_warns_without_crashing(capsys):
    """Error dari OpenF1 session_result dicatat sebagai [WARN] dan mengembalikan list kosong."""
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[]))
    with patch.object(f.requests, "get", side_effect=_openf1(grid=NOT_FOUND, session_result=_resp(500, {}))):
        rows = f.fetch_starting_grid(ergast, 2026, {18}, {18: "next"}, {18: "Singapore"})
    out = capsys.readouterr().out
    assert rows == []
    assert _lines(out, "[WARN]")


# ---------------------------------------------------------------------------
# Phase G1: OpenF1 starting_grid pakai session_key Qualifying + pencocokan tanggal
# ---------------------------------------------------------------------------

def test_starting_grid_queries_qualifying_session_name():
    """OpenF1 menyimpan starting_grid di bawah session_key sesi Qualifying (bukan Race)."""
    calls = []

    def recording_get(url, params=None, timeout=None):
        endpoint = url.rsplit("/", 1)[1]
        calls.append((endpoint, dict(params or {})))
        return _openf1()(url, params=params, timeout=timeout)

    with patch.object(f.requests, "get", side_effect=recording_get):
        result = f.fetch_openf1_starting_grid(2026, "Yas Marina")

    assert result.status == f.GRID_OK
    session_calls = [p for ep, p in calls if ep == "sessions"]
    assert session_calls == [{"year": 2026, "location": "Yas Marina", "session_name": "Qualifying"}]
    assert all(p.get("session_name") != "Race" for _, p in calls)


def test_starting_grid_matches_qualifying_by_date_ignoring_location_mismatch():
    """Pencocokan via quali_start_utc tetap akurat walau ejaan location berbeda."""
    dated_sessions = [
        {"session_key": 11400, "location": "Mexico City", "date_start": "2026-10-31T21:00:00+00:00"},
        {"session_key": 11408, "location": "São Paulo", "date_start": "2026-11-07T18:00:00+00:00"},
        {"session_key": 11416, "location": "Las Vegas", "date_start": "2026-11-21T04:00:00+00:00"},
    ]
    calls = []

    def fake_get(url, params=None, timeout=None):
        endpoint = url.rsplit("/", 1)[1]
        calls.append((endpoint, dict(params or {})))
        if endpoint == "sessions":
            return _resp(200, dated_sessions)
        if endpoint == "starting_grid":
            assert params == {"session_key": 11408}
            return _resp(200, GRID)
        if endpoint == "drivers":
            assert params == {"session_key": 11408}
            return _resp(200, DRIVERS)
        return NOT_FOUND

    with patch.object(f.requests, "get", side_effect=fake_get):
        result = f.fetch_openf1_starting_grid(
            2026, "Sao Paulo", quali_start_utc="2026-11-07T18:00:00Z"
        )

    assert result.status == f.GRID_OK
    assert len(result.rows) == 2
    assert calls[0] == ("sessions", {"year": 2026, "session_name": "Qualifying"})


def test_starting_grid_date_not_yet_published_is_info_fallback(capsys):
    """Jika sesi Qualifying target belum ada di daftar OpenF1 bertanggal -> GRID_NOT_PUBLISHED + [INFO]."""
    dated_sessions = [
        {"session_key": 11400, "location": "Mexico City", "date_start": "2026-10-31T21:00:00+00:00"},
    ]
    quali = pd.DataFrame([
        {"position": 1, "givenName": "Max", "familyName": "Verstappen", "driverCode": "VER", "constructorName": "Red Bull"},
        {"position": 2, "givenName": "Kimi", "familyName": "Antonelli", "driverCode": "ANT", "constructorName": "Mercedes"},
    ])
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[quali]))

    with patch.object(f.requests, "get", side_effect=_openf1(sessions=_resp(200, dated_sessions))):
        rows = f.fetch_starting_grid(
            ergast, 2026, {18}, {18: "next"}, {18: "Singapore"},
            quali_start_by_round={18: "2026-10-10T13:00:00Z"},
        )
    out = capsys.readouterr().out
    assert rows == FALLBACK_ROWS
    assert _lines(out, "[WARN]") == []
    assert _lines(out, "OpenF1 has no grid for round 18 yet")


def test_post_penalty_grid_sorted_and_filters_invalid_positions(capsys):
    """Input tak berurutan + position None/0 difilter, urutan post-penalty dipertahankan."""
    grid_payload = [
        {"driver_number": 12, "position": 6},
        {"driver_number": 1, "position": 1},
        {"driver_number": 99, "position": None},
        {"driver_number": 63, "position": 0},
        {"driver_number": 63, "position": 2},
    ]
    drivers_payload = [
        {"driver_number": 1, "full_name": "MAX VERSTAPPEN", "name_acronym": "VER", "team_name": "Red Bull Racing"},
        {"driver_number": 12, "full_name": "KIMI ANTONELLI", "name_acronym": "ANT", "team_name": "Mercedes"},
        {"driver_number": 63, "full_name": "GEORGE RUSSELL", "name_acronym": "RUS", "team_name": "Mercedes"},
        {"driver_number": 99, "full_name": "TEST DRIVER", "name_acronym": "TST", "team_name": "Other"},
    ]
    ergast = SimpleNamespace(get_qualifying_results=lambda **kw: SimpleNamespace(content=[]))
    with patch.object(
        f.requests,
        "get",
        side_effect=_openf1(grid=_resp(200, grid_payload), drivers=_resp(200, drivers_payload)),
    ):
        rows = f.fetch_starting_grid(ergast, 2026, {21}, {21: "previous"}, {21: "Las Vegas"})

    assert [(r["position"], r["driver_abbr"], r["grid_source"]) for r in rows] == [
        (1, "VER", "openf1"),
        (2, "RUS", "openf1"),
        (6, "ANT", "openf1"),
    ]
    assert _lines(capsys.readouterr().out, "[WARN]") == []


def test_openf1_qualifying_grid_matches_by_date():
    """Fallback session_result Qualifying OpenF1 juga mencocokkan session_key via quali_start_utc."""
    dated_sessions = [
        {"session_key": 11408, "location": "São Paulo", "date_start": "2026-11-07T18:00:00+00:00"},
        {"session_key": 11416, "location": "Las Vegas", "date_start": "2026-11-21T04:00:00+00:00"},
    ]
    quali_result = [
        {"driver_number": 12, "position": 1},
        {"driver_number": 1, "position": 2},
    ]

    def fake_get(url, params=None, timeout=None):
        endpoint = url.rsplit("/", 1)[1]
        if endpoint == "sessions":
            return _resp(200, dated_sessions)
        if endpoint == "session_result":
            assert params == {"session_key": 11416}
            return _resp(200, quali_result)
        if endpoint == "drivers":
            assert params == {"session_key": 11416}
            return _resp(200, DRIVERS)
        return NOT_FOUND

    with patch.object(f.requests, "get", side_effect=fake_get):
        rows = f.fetch_openf1_qualifying_grid(
            2026, "Las Vegas", quali_start_utc="2026-11-21T04:00:00Z"
        )

    assert [(r["position"], r["driver_abbr"]) for r in rows] == [(1, "ANT"), (2, "VER")]
