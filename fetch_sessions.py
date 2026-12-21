"""
F1GStats — fetch_sessions
=========================
Mengambil data lap-level per sesi dari OpenF1 API dan menyimpannya ke file
SQLite terpisah (`f1gstats-sessions.sqlite`) sesuai `docs/SESSIONS_CONTRACT.md`.

- Jadwal resmi (round, nama GP, sirkuit, jam mulai) dari Jolpica.
- Data sesi (drivers, laps, stints, pits, weather, race_control,
  session_results, starting_grid untuk Qualifying/Sprint Qualifying) dari OpenF1.
- Inkremental: sesi dengan `is_final = 1` dilewati kecuali `--force`.
- Satu transaksi SQLite per sesi; gagal validasi S1-S5 -> tabel data sesi tidak
  disentuh, `data_health` dicatat, exit code 2.

Penggunaan:
    python fetch_sessions.py --season 2026 --output ./f1gstats-sessions.sqlite
    python fetch_sessions.py --season 2026 --round 21 --output ./f1gstats-sessions.sqlite
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys

from fetch_f1_data import SESSION_TYPE_MAP, _extract_event_sessions, _parse_iso_utc
from jolpica import JolpicaClient
from openf1 import OpenF1Client, OpenF1RestrictedError
from sessions_validation import validate_session_bundle

SESSIONS_SCHEMA_VERSION = "1"

SESSIONS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS session_index (
  session_key INTEGER PRIMARY KEY,
  season INTEGER NOT NULL,
  round INTEGER NOT NULL,
  race_name TEXT NOT NULL,
  circuit_id TEXT,
  circuit_name TEXT,
  circuit_short_name TEXT,
  location TEXT,
  country_name TEXT,
  meeting_key INTEGER NOT NULL,
  session_type TEXT NOT NULL,
  session_name TEXT NOT NULL,
  date_start TEXT NOT NULL,
  date_end TEXT,
  is_final INTEGER NOT NULL,
  fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drivers (
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  driver_abbr TEXT NOT NULL,
  full_name TEXT,
  team_name TEXT,
  team_colour TEXT,
  country_code TEXT,
  PRIMARY KEY (session_key, driver_number)
);

CREATE TABLE IF NOT EXISTS laps (
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  lap_number INTEGER NOT NULL,
  date_start TEXT,
  lap_duration REAL,
  duration_sector_1 REAL,
  duration_sector_2 REAL,
  duration_sector_3 REAL,
  is_pit_out_lap INTEGER NOT NULL,
  i1_speed REAL,
  i2_speed REAL,
  st_speed REAL,
  PRIMARY KEY (session_key, driver_number, lap_number)
);

CREATE TABLE IF NOT EXISTS stints (
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  stint_number INTEGER NOT NULL,
  compound TEXT,
  lap_start INTEGER NOT NULL,
  lap_end INTEGER NOT NULL,
  tyre_age_at_start INTEGER,
  PRIMARY KEY (session_key, driver_number, stint_number)
);

CREATE TABLE IF NOT EXISTS pits (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  lap_number INTEGER NOT NULL,
  date TEXT,
  lane_duration REAL,
  stop_duration REAL
);

CREATE TABLE IF NOT EXISTS weather (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  date TEXT NOT NULL,
  air_temperature REAL,
  track_temperature REAL,
  humidity REAL,
  pressure REAL,
  rainfall INTEGER,
  wind_direction INTEGER,
  wind_speed REAL
);

CREATE TABLE IF NOT EXISTS race_control (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  date TEXT,
  lap_number INTEGER,
  driver_number INTEGER,
  category TEXT,
  flag TEXT,
  scope TEXT,
  sector INTEGER,
  qualifying_phase INTEGER,
  message TEXT
);

CREATE TABLE IF NOT EXISTS session_results (
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  position INTEGER,
  number_of_laps INTEGER,
  points REAL,
  dnf INTEGER NOT NULL,
  dns INTEGER NOT NULL,
  dsq INTEGER NOT NULL,
  duration_sec REAL,
  gap_to_leader TEXT,
  q1_sec REAL,
  q2_sec REAL,
  q3_sec REAL,
  PRIMARY KEY (session_key, driver_number)
);

CREATE TABLE IF NOT EXISTS starting_grid (
  session_key INTEGER NOT NULL,
  season INTEGER NOT NULL,
  driver_number INTEGER NOT NULL,
  position INTEGER NOT NULL,
  lap_duration REAL,
  PRIMARY KEY (session_key, driver_number)
);

CREATE TABLE IF NOT EXISTS data_health (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  season INTEGER NOT NULL,
  session_key INTEGER,
  checked_at TEXT NOT NULL,
  status TEXT NOT NULL,
  details_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_index_season_round ON session_index (season, round);
CREATE INDEX IF NOT EXISTS idx_laps_session_drv ON laps (session_key, driver_number);
CREATE INDEX IF NOT EXISTS idx_stints_session ON stints (session_key);
CREATE INDEX IF NOT EXISTS idx_pits_session ON pits (session_key);
CREATE INDEX IF NOT EXISTS idx_rc_session ON race_control (session_key);
"""

_CHILD_TABLES = (
    "drivers",
    "laps",
    "stints",
    "pits",
    "weather",
    "race_control",
    "session_results",
    "starting_grid",
)


def _to_float(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _fmt_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_session_type(name: str | None) -> str:
    raw = str(name or "").strip()
    return SESSION_TYPE_MAP.get(raw, raw)


def init_sessions_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SESSIONS_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def get_final_session_keys(db_path: str) -> set[int]:
    conn = sqlite3.connect(db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_index'"
        ).fetchone()
        if not exists:
            return set()
        rows = conn.execute("SELECT session_key FROM session_index WHERE is_final = 1").fetchall()
        return {int(r[0]) for r in rows}
    finally:
        conn.close()


def match_sessions(
    season: int,
    schedule: list[dict],
    openf1_sessions: list[dict],
    *,
    now_utc: datetime,
    round_filter: int | None = None,
    session_filter: str | None = None,
) -> list[dict]:
    """
    Cocokkan setiap sesi pada jadwal Jolpica dengan sesi OpenF1 bertipe sama
    dalam selisih <= 18 jam. Mengabaikan Pre-Season Testing dan meeting nyasar.
    Sesi di masa depan (date_start > now_utc) dilewati.
    """
    max_diff = timedelta(hours=18)
    by_type: dict[str, list[tuple[datetime, dict]]] = {}
    for s in openf1_sessions:
        if not isinstance(s, dict):
            continue
        dt = _parse_iso_utc(s.get("date_start"))
        if dt is None or s.get("session_key") is None or s.get("meeting_key") is None:
            continue
        stype = _canonical_session_type(s.get("session_name"))
        by_type.setdefault(stype, []).append((dt, s))

    sess_filter_norm = session_filter.strip().lower() if session_filter else None
    matched: list[dict] = []
    used_keys: set[int] = set()

    for race in sorted(schedule, key=lambda r: int(r["round"])):
        round_no = int(race["round"])
        if round_filter is not None and round_no != round_filter:
            continue
        circuit = race.get("Circuit") or {}
        race_name = str(race.get("raceName", "") or "")
        circuit_id = circuit.get("circuitId")
        circuit_name = circuit.get("circuitName")

        for session_type, target_dt in _extract_event_sessions(race):
            if sess_filter_norm and session_type.lower() != sess_filter_norm:
                continue
            if target_dt > now_utc:
                continue

            candidates = by_type.get(session_type, [])
            best: dict | None = None
            best_diff: timedelta | None = None
            for dt, s in candidates:
                sk = int(s["session_key"])
                if sk in used_keys:
                    continue
                diff = abs(dt - target_dt)
                if diff <= max_diff and (best_diff is None or diff < best_diff):
                    best_diff = diff
                    best = s

            if best is None:
                continue

            sk = int(best["session_key"])
            used_keys.add(sk)
            date_start_dt = _parse_iso_utc(best.get("date_start")) or target_dt
            date_end_dt = _parse_iso_utc(best.get("date_end"))
            matched.append({
                "session_key": sk,
                "season": season,
                "round": round_no,
                "race_name": race_name,
                "circuit_id": str(circuit_id) if circuit_id is not None else None,
                "circuit_name": str(circuit_name) if circuit_name is not None else None,
                "circuit_short_name": best.get("circuit_short_name"),
                "location": best.get("location"),
                "country_name": best.get("country_name"),
                "meeting_key": int(best["meeting_key"]),
                "session_type": session_type,
                "session_name": str(best.get("session_name") or session_type),
                "date_start": _fmt_iso_utc(date_start_dt),
                "date_end": _fmt_iso_utc(date_end_dt) if date_end_dt is not None else None,
            })

    return matched


def normalize_drivers(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for d in raw:
        dn = _to_int(d.get("driver_number"))
        if dn is None:
            continue
        abbr = str(d.get("name_acronym") or dn).strip().upper()
        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "driver_abbr": abbr,
            "full_name": d.get("full_name"),
            "team_name": d.get("team_name"),
            "team_colour": d.get("team_colour"),
            "country_code": d.get("country_code"),
        })
    return rows


def normalize_laps(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for lp in raw:
        dn = _to_int(lp.get("driver_number"))
        ln = _to_int(lp.get("lap_number"))
        if dn is None or ln is None:
            continue
        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "lap_number": ln,
            "date_start": lp.get("date_start"),
            "lap_duration": _to_float(lp.get("lap_duration")),
            "duration_sector_1": _to_float(lp.get("duration_sector_1")),
            "duration_sector_2": _to_float(lp.get("duration_sector_2")),
            "duration_sector_3": _to_float(lp.get("duration_sector_3")),
            "is_pit_out_lap": 1 if lp.get("is_pit_out_lap") else 0,
            "i1_speed": _to_float(lp.get("i1_speed")),
            "i2_speed": _to_float(lp.get("i2_speed")),
            "st_speed": _to_float(lp.get("st_speed")),
        })
    return rows


def normalize_stints(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for st in raw:
        dn = _to_int(st.get("driver_number"))
        sn = _to_int(st.get("stint_number"))
        if dn is None or sn is None:
            continue
        lap_start = _to_int(st.get("lap_start"))
        lap_end = _to_int(st.get("lap_end"))
        if lap_start is None:
            lap_start = 1
        if lap_end is None:
            lap_end = lap_start
        # OpenF1 kadang mencatat stint 0-lap (lap_end == lap_start - 1) saat ban
        # diganti sebelum lap selesai (mis. red flag / formation lap). Abaikan agar
        # stint aktual di lap yang sama tidak dianggap tumpang tindih atau invalid.
        if lap_end == lap_start - 1:
            continue
        raw_comp = st.get("compound")
        comp = (
            str(raw_comp).strip().upper()
            if raw_comp and str(raw_comp).strip().lower() not in ("", "none", "nan")
            else None
        )
        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "stint_number": sn,
            "compound": comp,
            "lap_start": lap_start,
            "lap_end": lap_end,
            "tyre_age_at_start": _to_int(st.get("tyre_age_at_start")),
        })
    return rows


def normalize_pits(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for p in raw:
        dn = _to_int(p.get("driver_number"))
        ln = _to_int(p.get("lap_number"))
        if dn is None or ln is None:
            continue
        lane = p.get("lane_duration")
        if lane is None:
            lane = p.get("pit_duration")
        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "lap_number": ln,
            "date": p.get("date"),
            "lane_duration": _to_float(lane),
            "stop_duration": _to_float(p.get("stop_duration")),
        })
    return rows


def normalize_weather(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for w in raw:
        date_val = w.get("date")
        if not date_val:
            continue
        rainfall_raw = w.get("rainfall")
        rainfall = None if rainfall_raw is None else (1 if rainfall_raw else 0)
        rows.append({
            "session_key": session_key,
            "season": season,
            "date": str(date_val),
            "air_temperature": _to_float(w.get("air_temperature")),
            "track_temperature": _to_float(w.get("track_temperature")),
            "humidity": _to_float(w.get("humidity")),
            "pressure": _to_float(w.get("pressure")),
            "rainfall": rainfall,
            "wind_direction": _to_int(w.get("wind_direction")),
            "wind_speed": _to_float(w.get("wind_speed")),
        })
    return rows


def normalize_race_control(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for rc in raw:
        rows.append({
            "session_key": session_key,
            "season": season,
            "date": rc.get("date"),
            "lap_number": _to_int(rc.get("lap_number")),
            "driver_number": _to_int(rc.get("driver_number")),
            "category": rc.get("category"),
            "flag": rc.get("flag"),
            "scope": rc.get("scope"),
            "sector": _to_int(rc.get("sector")),
            "qualifying_phase": _to_int(rc.get("qualifying_phase")),
            "message": rc.get("message"),
        })
    return rows


def normalize_results(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for r in raw:
        dn = _to_int(r.get("driver_number"))
        if dn is None:
            continue
        dur = r.get("duration")
        q1 = q2 = q3 = duration_sec = None
        if isinstance(dur, list):
            if len(dur) > 0:
                q1 = _to_float(dur[0])
            if len(dur) > 1:
                q2 = _to_float(dur[1])
            if len(dur) > 2:
                q3 = _to_float(dur[2])
            non_null = [v for v in (q1, q2, q3) if v is not None]
            duration_sec = min(non_null) if non_null else None
        else:
            duration_sec = _to_float(dur)

        gap = r.get("gap_to_leader")
        gap_str = None if (gap is None or isinstance(gap, list)) else str(gap)

        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "position": _to_int(r.get("position")),
            "number_of_laps": _to_int(r.get("number_of_laps")),
            "points": _to_float(r.get("points")),
            "dnf": 1 if r.get("dnf") else 0,
            "dns": 1 if r.get("dns") else 0,
            "dsq": 1 if r.get("dsq") else 0,
            "duration_sec": duration_sec,
            "gap_to_leader": gap_str,
            "q1_sec": q1,
            "q2_sec": q2,
            "q3_sec": q3,
        })
    return rows


def normalize_starting_grid(session_key: int, season: int, raw: list[dict]) -> list[dict]:
    rows = []
    for g in raw:
        dn = _to_int(g.get("driver_number"))
        pos = _to_int(g.get("position"))
        if dn is None or pos is None or pos < 1:
            continue
        rows.append({
            "session_key": session_key,
            "season": season,
            "driver_number": dn,
            "position": pos,
            "lap_duration": _to_float(g.get("lap_duration")),
        })
    return rows


def compute_is_final(session_meta: dict, drivers: list[dict], laps: list[dict], now_utc: datetime) -> int:
    if not (drivers or laps):
        return 0
    date_end = _parse_iso_utc(session_meta.get("date_end"))
    if date_end is not None:
        return 1 if now_utc > date_end + timedelta(hours=6) else 0
    date_start = _parse_iso_utc(session_meta.get("date_start"))
    if date_start is not None:
        return 1 if now_utc > date_start + timedelta(hours=8) else 0
    return 0


def write_session_health(
    db_path: str,
    season: int,
    session_key: int | None,
    status: str,
    details: list[dict],
    checked_at: str,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SESSIONS_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO data_health (season, session_key, checked_at, status, details_json) VALUES (?, ?, ?, ?, ?)",
            (season, session_key, checked_at, status, json.dumps(details)),
        )
        conn.commit()
    finally:
        conn.close()


def write_session_bundle(
    db_path: str,
    session_meta: dict,
    drivers: list[dict],
    laps: list[dict],
    stints: list[dict],
    pits: list[dict],
    weather: list[dict],
    race_control: list[dict],
    results: list[dict],
    starting_grid: list[dict],
    health_status: str,
    health_details: list[dict],
    fetched_at: str,
) -> None:
    """Tulis satu sesi lengkap + session_index + meta + data_health dalam SATU transaksi."""
    sk = int(session_meta["session_key"])
    season = int(session_meta["season"])
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.executescript(SESSIONS_SCHEMA_SQL)
        conn.commit()

        cur.execute("BEGIN")
        for table in _CHILD_TABLES:
            cur.execute(f"DELETE FROM {table} WHERE session_key = ?", (sk,))

        cur.executemany(
            """INSERT INTO drivers
               (session_key, season, driver_number, driver_abbr, full_name, team_name, team_colour, country_code)
               VALUES (:session_key, :season, :driver_number, :driver_abbr, :full_name, :team_name, :team_colour, :country_code)""",
            drivers,
        )
        cur.executemany(
            """INSERT INTO laps
               (session_key, season, driver_number, lap_number, date_start, lap_duration,
                duration_sector_1, duration_sector_2, duration_sector_3, is_pit_out_lap,
                i1_speed, i2_speed, st_speed)
               VALUES (:session_key, :season, :driver_number, :lap_number, :date_start, :lap_duration,
                       :duration_sector_1, :duration_sector_2, :duration_sector_3, :is_pit_out_lap,
                       :i1_speed, :i2_speed, :st_speed)""",
            laps,
        )
        cur.executemany(
            """INSERT INTO stints
               (session_key, season, driver_number, stint_number, compound, lap_start, lap_end, tyre_age_at_start)
               VALUES (:session_key, :season, :driver_number, :stint_number, :compound, :lap_start, :lap_end, :tyre_age_at_start)""",
            stints,
        )
        cur.executemany(
            """INSERT INTO pits
               (session_key, season, driver_number, lap_number, date, lane_duration, stop_duration)
               VALUES (:session_key, :season, :driver_number, :lap_number, :date, :lane_duration, :stop_duration)""",
            pits,
        )
        cur.executemany(
            """INSERT INTO weather
               (session_key, season, date, air_temperature, track_temperature, humidity,
                pressure, rainfall, wind_direction, wind_speed)
               VALUES (:session_key, :season, :date, :air_temperature, :track_temperature, :humidity,
                       :pressure, :rainfall, :wind_direction, :wind_speed)""",
            weather,
        )
        cur.executemany(
            """INSERT INTO race_control
               (session_key, season, date, lap_number, driver_number, category, flag,
                scope, sector, qualifying_phase, message)
               VALUES (:session_key, :season, :date, :lap_number, :driver_number, :category, :flag,
                       :scope, :sector, :qualifying_phase, :message)""",
            race_control,
        )
        cur.executemany(
            """INSERT INTO session_results
               (session_key, season, driver_number, position, number_of_laps, points,
                dnf, dns, dsq, duration_sec, gap_to_leader, q1_sec, q2_sec, q3_sec)
               VALUES (:session_key, :season, :driver_number, :position, :number_of_laps, :points,
                       :dnf, :dns, :dsq, :duration_sec, :gap_to_leader, :q1_sec, :q2_sec, :q3_sec)""",
            results,
        )
        cur.executemany(
            """INSERT INTO starting_grid
               (session_key, season, driver_number, position, lap_duration)
               VALUES (:session_key, :season, :driver_number, :position, :lap_duration)""",
            starting_grid,
        )

        cur.execute(
            """INSERT OR REPLACE INTO session_index
               (session_key, season, round, race_name, circuit_id, circuit_name, circuit_short_name,
                location, country_name, meeting_key, session_type, session_name,
                date_start, date_end, is_final, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sk,
                season,
                int(session_meta["round"]),
                session_meta["race_name"],
                session_meta.get("circuit_id"),
                session_meta.get("circuit_name"),
                session_meta.get("circuit_short_name"),
                session_meta.get("location"),
                session_meta.get("country_name"),
                int(session_meta["meeting_key"]),
                session_meta["session_type"],
                session_meta["session_name"],
                session_meta["date_start"],
                session_meta.get("date_end"),
                int(session_meta["is_final"]),
                fetched_at,
            ),
        )
        cur.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (SESSIONS_SCHEMA_VERSION,),
        )
        cur.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_fetched_at', ?)",
            (fetched_at,),
        )
        cur.execute(
            "INSERT INTO data_health (season, session_key, checked_at, status, details_json) VALUES (?, ?, ?, ?, ?)",
            (season, sk, fetched_at, health_status, json.dumps(health_details)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def fetch_and_store_session(
    openf1: OpenF1Client,
    db_path: str,
    session_meta: dict,
    *,
    now_utc: datetime,
    verbose: bool = False,
) -> str:
    """Fetch, normalisasi, validasi, dan simpan satu sesi. Return 'ok'|'warn'|'fail'|'skipped_live'."""
    sk = int(session_meta["session_key"])
    season = int(session_meta["season"])
    stype = session_meta["session_type"]

    try:
        drivers_raw = openf1.get_optional("drivers", {"session_key": sk})
        laps_raw = openf1.get_optional("laps", {"session_key": sk})
        stints_raw = openf1.get_optional("stints", {"session_key": sk})
        pits_raw = openf1.get_optional("pit", {"session_key": sk})
        weather_raw = openf1.get_optional("weather", {"session_key": sk})
        rc_raw = openf1.get_optional("race_control", {"session_key": sk})
        results_raw = openf1.get_optional("session_result", {"session_key": sk})
        grid_raw = (
            openf1.get_optional("starting_grid", {"session_key": sk})
            if stype in ("Qualifying", "Sprint Qualifying")
            else []
        )
    except OpenF1RestrictedError as exc:
        print(f"  [INFO] R{session_meta['round']:02d} {stype} ({sk}) dilewati: {exc}")
        return "skipped_live"

    drivers = normalize_drivers(sk, season, drivers_raw)
    laps = normalize_laps(sk, season, laps_raw)
    stints = normalize_stints(sk, season, stints_raw)
    pits = normalize_pits(sk, season, pits_raw)
    weather = normalize_weather(sk, season, weather_raw)
    race_control = normalize_race_control(sk, season, rc_raw)
    results = normalize_results(sk, season, results_raw)
    starting_grid = normalize_starting_grid(sk, season, grid_raw)

    meta_with_final = dict(session_meta)
    meta_with_final["is_final"] = compute_is_final(session_meta, drivers, laps, now_utc)

    status, details = validate_session_bundle(
        meta_with_final, drivers, laps, stints, pits, weather, race_control, results, starting_grid
    )
    checked_at = _fmt_iso_utc(now_utc)

    if status == "fail":
        write_session_health(db_path, season, sk, status, details, checked_at)
        print(f"  [FAIL] R{session_meta['round']:02d} {stype} ({sk}): validasi gagal")
        for d in details:
            if d["status"] != "ok":
                print(f"         {d['id']} [{d['status']}] {d['message']}")
        return "fail"

    write_session_bundle(
        db_path, meta_with_final,
        drivers, laps, stints, pits, weather, race_control, results, starting_grid,
        status, details, checked_at,
    )
    if verbose or status == "warn":
        extra = " ".join(f"{d['id']}=[{d['status']}]" for d in details if d["status"] != "ok")
        print(
            f"  [{status.upper():4s}] R{session_meta['round']:02d} {stype:17s} ({sk}) "
            f"drv={len(drivers)} laps={len(laps)} stints={len(stints)} pits={len(pits)} "
            f"grid={len(starting_grid)} final={meta_with_final['is_final']} {extra}".rstrip()
        )
    return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch data sesi OpenF1 ke f1gstats-sessions.sqlite")
    parser.add_argument("--season", type=int, required=True, help="Tahun musim, contoh: 2026")
    parser.add_argument("--round", type=int, default=None, help="Hanya fetch satu round")
    parser.add_argument("--session", type=str, default=None, help="Filter tipe sesi (mis. FP2, Qualifying, Race)")
    parser.add_argument("--output", type=str, default="./f1gstats-sessions.sqlite", help="Path file SQLite output")
    parser.add_argument("--force", action="store_true", help="Fetch ulang walau is_final=1")
    parser.add_argument("--verbose", action="store_true", help="Tampilkan log tiap sesi")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    now_utc = datetime.now(timezone.utc)

    init_sessions_db(args.output)
    final_keys = set() if args.force else get_final_session_keys(args.output)

    jolpica = JolpicaClient()
    openf1 = OpenF1Client()

    print(f"[1/3] Fetch jadwal Jolpica & daftar sesi OpenF1 {args.season} ...")
    schedule = jolpica.get_schedule(args.season)
    of1_sessions = openf1.get_optional("sessions", {"year": args.season})
    matched = match_sessions(
        args.season, schedule, of1_sessions,
        now_utc=now_utc, round_filter=args.round, session_filter=args.session,
    )
    print(f"      -> {len(matched)} sesi cocok dengan jadwal ({len(final_keys)} sesi sudah final di DB)")

    print("[2/3] Fetch sesi inkremental ...")
    counts = {"ok": 0, "warn": 0, "fail": 0, "skipped_final": 0, "skipped_live": 0}
    for meta in matched:
        sk = int(meta["session_key"])
        if sk in final_keys:
            counts["skipped_final"] += 1
            if args.verbose:
                print(f"  [SKIP] R{meta['round']:02d} {meta['session_type']:17s} ({sk}) sudah final")
            continue
        outcome = fetch_and_store_session(openf1, args.output, meta, now_utc=now_utc, verbose=args.verbose)
        counts[outcome] += 1

    print("[3/3] Selesai.")
    print(f"      -> ok={counts['ok']} warn={counts['warn']} fail={counts['fail']} "
          f"skipped_final={counts['skipped_final']} skipped_live={counts['skipped_live']}")
    print(f"      -> Output: {args.output}")

    if counts["fail"] > 0:
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\n[ERROR] fetch_sessions gagal: {exc}", file=sys.stderr)
        sys.exit(1)
