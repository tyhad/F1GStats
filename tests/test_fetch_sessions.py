"""Tes offline untuk fetch_sessions.py: pencocokan sesi, transaksi, validasi, incremental skip."""
from datetime import datetime, timezone
import sqlite3
from unittest.mock import patch

import pytest

import fetch_sessions as fs
from openf1 import OpenF1RestrictedError

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

SCHEDULE = [
    {
        "round": "21",
        "raceName": "Las Vegas Grand Prix",
        "Circuit": {"circuitId": "vegas", "circuitName": "Las Vegas Strip Street Circuit"},
        "date": "2026-11-22",
        "time": "04:00:00Z",
        "Qualifying": {"date": "2026-11-21", "time": "04:00:00Z"},
    },
    {
        "round": "22",
        "raceName": "Future Grand Prix",
        "Circuit": {"circuitId": "future", "circuitName": "Future Circuit"},
        "date": "2026-12-20",
        "time": "14:00:00Z",
    },
]

OPENF1_SESSIONS = [
    # Pre-Season Testing harus diabaikan
    {
        "session_key": 10001, "meeting_key": 1304, "session_name": "Practice 1",
        "date_start": "2026-02-11T07:00:00+00:00", "date_end": "2026-02-11T15:00:00+00:00",
        "location": "Bahrain", "country_name": "Bahrain", "circuit_short_name": "Sakhir",
    },
    {
        "session_key": 11416, "meeting_key": 1300, "session_name": "Qualifying",
        "date_start": "2026-11-21T04:00:00+00:00", "date_end": "2026-11-21T05:00:00+00:00",
        "location": "Las Vegas", "country_name": "United States", "circuit_short_name": "Las Vegas",
    },
    {
        "session_key": 11420, "meeting_key": 1300, "session_name": "Race",
        "date_start": "2026-11-22T04:00:00+00:00", "date_end": "2026-11-22T06:00:00+00:00",
        "location": "Las Vegas", "country_name": "United States", "circuit_short_name": "Las Vegas",
    },
]


class FakeOpenF1:
    def __init__(self, data_by_ep):
        self.data_by_ep = data_by_ep
        self.calls = []

    def get_optional(self, endpoint, params=None):
        self.calls.append((endpoint, dict(params or {})))
        val = self.data_by_ep.get(endpoint, [])
        if isinstance(val, Exception):
            raise val
        return val


def _sample_data():
    extra_drivers = [
        {"driver_number": n, "name_acronym": f"D{n:02d}", "full_name": f"DRIVER {n}", "team_name": "Team"}
        for n in range(20, 28)
    ]
    return {
        "drivers": [
            {"driver_number": 1, "name_acronym": "VER", "full_name": "MAX VERSTAPPEN", "team_name": "Red Bull Racing"},
            {"driver_number": 12, "name_acronym": "ANT", "full_name": "KIMI ANTONELLI", "team_name": "Mercedes"},
        ] + extra_drivers,
        "laps": [
            {"driver_number": 1, "lap_number": 1, "lap_duration": 92.5, "duration_sector_1": 28.0, "duration_sector_2": 32.0, "duration_sector_3": 32.5, "is_pit_out_lap": False},
            {"driver_number": 12, "lap_number": 1, "lap_duration": 92.8, "duration_sector_1": 28.1, "duration_sector_2": 32.1, "duration_sector_3": 32.6, "is_pit_out_lap": False},
        ],
        "stints": [
            {"driver_number": 1, "stint_number": 1, "compound": "soft", "lap_start": 1, "lap_end": 0, "tyre_age_at_start": 0},
            {"driver_number": 1, "stint_number": 2, "compound": "soft", "lap_start": 1, "lap_end": 5, "tyre_age_at_start": 0},
        ],
        "pit": [
            {"driver_number": 1, "lap_number": 5, "pit_duration": 22.1, "stop_duration": 2.3},
        ],
        "weather": [
            {"date": "2026-11-21T04:00:00+00:00", "air_temperature": 15.0, "track_temperature": 18.0, "humidity": 40.0, "rainfall": 0},
        ],
        "race_control": [
            {"date": "2026-11-21T04:00:00+00:00", "category": "SessionStatus", "qualifying_phase": 1, "message": "SESSION STARTED"},
        ],
        "session_result": [
            {"driver_number": 12, "position": 1, "number_of_laps": 15, "duration": [93.1, 92.5, 92.0], "gap_to_leader": [0.0, 0.0, 0.0]},
            {"driver_number": 1, "position": 2, "number_of_laps": 15, "duration": [93.2, 92.6, 92.2], "gap_to_leader": [0.1, 0.1, 0.2]},
        ],
        "starting_grid": [
            {"driver_number": 1, "position": 1, "lap_duration": 92.2},
            {"driver_number": 12, "position": 6, "lap_duration": 92.0},
            {"driver_number": 99, "position": None},
        ],
    }


def test_match_sessions_excludes_testing_and_future():
    matched = fs.match_sessions(2026, SCHEDULE, OPENF1_SESSIONS, now_utc=NOW)
    assert [(m["round"], m["session_type"], m["session_key"]) for m in matched] == [
        (21, "Qualifying", 11416),
        (21, "Race", 11420),
    ]


def test_fetch_and_store_qualifying_writes_grid_and_q_times(tmp_path):
    db = str(tmp_path / "sessions.sqlite")
    fs.init_sessions_db(db)
    meta = fs.match_sessions(2026, SCHEDULE, OPENF1_SESSIONS, now_utc=NOW, session_filter="Qualifying")[0]
    fake = FakeOpenF1(_sample_data())

    outcome = fs.fetch_and_store_session(fake, db, meta, now_utc=NOW)
    assert outcome == "ok"

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ("1",)
        assert conn.execute("SELECT is_final FROM session_index WHERE session_key=11416").fetchone() == (1,)
        assert conn.execute("SELECT q1_sec, q2_sec, q3_sec, duration_sec FROM session_results WHERE driver_number=12").fetchone() == (93.1, 92.5, 92.0, 92.0)
        assert conn.execute("SELECT driver_number, position FROM starting_grid ORDER BY position").fetchall() == [(1, 1), (12, 6)]
        assert conn.execute("SELECT compound FROM stints").fetchone() == ("SOFT",)
        assert conn.execute("SELECT lane_duration, stop_duration FROM pits").fetchone() == (22.1, 2.3)
        assert 11416 in fs.get_final_session_keys(db)
    finally:
        conn.close()


def test_validation_fail_leaves_existing_session_data_untouched(tmp_path):
    db = str(tmp_path / "sessions.sqlite")
    fs.init_sessions_db(db)
    meta = fs.match_sessions(2026, SCHEDULE, OPENF1_SESSIONS, now_utc=NOW, session_filter="Qualifying")[0]

    # Tulis data awal yang valid
    assert fs.fetch_and_store_session(FakeOpenF1(_sample_data()), db, meta, now_utc=NOW) == "ok"

    # Fetch ulang dengan data buruk (drivers kosong tapi laps ada -> S1 fail)
    bad = _sample_data()
    bad["drivers"] = []
    assert fs.fetch_and_store_session(FakeOpenF1(bad), db, meta, now_utc=NOW) == "fail"

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM drivers WHERE session_key=11416").fetchone()[0] == 10
        statuses = [r[0] for r in conn.execute("SELECT status FROM data_health ORDER BY id").fetchall()]
        assert statuses == ["ok", "fail"]
    finally:
        conn.close()


def test_restricted_live_session_is_skipped_gracefully(tmp_path):
    db = str(tmp_path / "sessions.sqlite")
    fs.init_sessions_db(db)
    meta = fs.match_sessions(2026, SCHEDULE, OPENF1_SESSIONS, now_utc=NOW, session_filter="Race")[0]
    fake = FakeOpenF1({"drivers": OpenF1RestrictedError("403")})
    assert fs.fetch_and_store_session(fake, db, meta, now_utc=NOW) == "skipped_live"


def test_main_incremental_skip_and_force(tmp_path, monkeypatch):
    db = str(tmp_path / "sessions.sqlite")
    calls = {"count": 0}

    def fake_fetch_store(openf1, db_path, meta, *, now_utc, verbose=False):
        calls["count"] += 1
        fs.write_session_bundle(
            db_path, dict(meta, is_final=1), [], [], [], [], [], [], [], [], "ok", [], "2026-12-10T12:00:00Z"
        )
        return "ok"

    monkeypatch.setattr(fs, "fetch_and_store_session", fake_fetch_store)
    monkeypatch.setattr(fs, "JolpicaClient", lambda: type("J", (), {"get_schedule": lambda self, s: SCHEDULE})())
    monkeypatch.setattr(fs, "OpenF1Client", lambda: FakeOpenF1({"sessions": OPENF1_SESSIONS}))

    with patch("sys.argv", ["fetch_sessions", "--season", "2026", "--output", db]):
        fs.main()
    assert calls["count"] == 2

    # Run kedua: kedua sesi sudah final -> di-skip
    with patch("sys.argv", ["fetch_sessions", "--season", "2026", "--output", db]):
        fs.main()
    assert calls["count"] == 2

    # Dengan --force -> diambil ulang
    with patch("sys.argv", ["fetch_sessions", "--season", "2026", "--force", "--output", db]):
        fs.main()
    assert calls["count"] == 4
