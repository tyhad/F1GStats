"""
F1GStats — fetch_f1_data
========================
Mengambil data musim Formula 1 dan menyimpannya ke file SQLite lokal yang
kompatibel dengan skema LiveOverlay Studio.

Data yang di-fetch
------------------
- **Jadwal sesi** (FP1/2/3, Qualifying, Sprint, Race) untuk round
  Previous / Now / Next relatif terhadap waktu saat script dijalankan.
- **WDC standing** (posisi, poin, menang, podium, DNF/DNS).
- **WCC standing** (posisi, poin, menang, podium, DNF/DNS).
- **Starting grid** actual (post-penalty) via OpenF1, dengan fallback ke
  hasil Qualifying dari Ergast jika data OpenF1 belum tersedia.

Sumber data
-----------
- fastf1.get_event_schedule()   : jadwal sesi (kolom *_DateUtc dalam UTC)
- fastf1.ergast.Ergast()        : standings, nama sirkuit, hasil race
- OpenF1 API (api.openf1.org)   : starting grid actual (post-penalty)

Penggunaan
----------
    python fetch_f1_data.py --season 2026 --output ./f1gstats.sqlite
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import fastf1
import requests
from fastf1.ergast import Ergast

from validation import run_checks

VERBOSE = False


def _is_missing(value) -> bool:
    """True untuk None, NaN/NA pandas, dan string kosong / 'nan' / 'none' / '<NA>'."""
    if value is None:
        return True
    try:
        if value != value:  # NaN != NaN
            return True
    except (TypeError, ValueError):
        pass
    return str(value).strip().lower() in ("", "nan", "none", "<na>")


def driver_abbr_from_row(r) -> str:
    """
    Kode 3 huruf driver dari satu baris Ergast/Jolpica (Series atau dict).

    1. driverCode kalau diisi API (apa adanya; validitas format dinilai V5).
    2. Kalau tidak ada (mis. driver baru yang belum punya `code` di API, kolomnya NaN),
       turunkan dari familyName: buang aksen, huruf besar, 3 huruf pertama
       (Hirakawa -> HIR, Câmara -> CAM). Konvensi ini sama dengan kode resmi F1
       untuk kebanyakan driver. Kalau butuh pengecualian, isi _ABBR_OVERRIDES.
    3. Kalau masih gagal, kembalikan "" (V5 akan menggagalkan run, bukan 'nan').

    SEMUA fetcher harus lewat fungsi ini supaya kode driver konsisten antara
    race_results, qualifying_results, driver_standings, dan starting_grid
    (V3 mencocokkan lewat driver_abbr).
    """
    driver_id = str(r.get("driverId") or "")
    if driver_id in _ABBR_OVERRIDES:
        return _ABBR_OVERRIDES[driver_id]

    code = r.get("driverCode")
    if not _is_missing(code):
        return str(code).strip()  # apa adanya seperti API; validitas dinilai V5

    family = r.get("familyName")
    if _is_missing(family):
        return ""
    ascii_family = unicodedata.normalize("NFKD", str(family)).encode("ascii", "ignore").decode()
    letters = re.sub(r"[^A-Za-z]", "", ascii_family).upper()
    return letters[:3] if len(letters) >= 3 else ""


# Pengecualian manual: driverId (Jolpica) -> kode resmi. Kosong = pakai aturan di atas.
_ABBR_OVERRIDES: dict[str, str] = {}

# ---------------------------------------------------------------------------
# Konversi negara -> emoji flag
# ---------------------------------------------------------------------------

def country_code_to_flag_emoji(country_code: str) -> str:
    """
    ISO 3166-1 alpha-2 (contoh: "SG", "IT", "JP") -> emoji flag.
    Return "" kalau input tidak valid.
    """
    code = country_code.strip().upper()
    if len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(char) - ord('A')) for char in code)


# fastf1.get_event_schedule() mengembalikan nama negara penuh di kolom
# "Country" (contoh: "Singapore", "United Kingdom", "United States").
# Ergast/Jolpica juga memakai nama negara penuh yang gaya penulisannya bisa
# sedikit beda ("UK" utk sirkuit Silverstone, dsb). Mapping di bawah dibuat
# berdasarkan daftar negara yang benar-benar muncul di kalender F1
# (musim-musim modern). Kalau suatu saat ada race di negara baru yang belum
# ada di daftar ini, tambahkan barisnya -- jangan menebak kodenya.
COUNTRY_NAME_TO_ISO2 = {
    "australia": "AU",
    "austria": "AT",
    "azerbaijan": "AZ",
    "bahrain": "BH",
    "belgium": "BE",
    "brazil": "BR",
    "canada": "CA",
    "china": "CN",
    "france": "FR",
    "germany": "DE",
    "hungary": "HU",
    "italy": "IT",
    "italy/imola": "IT",
    "emilia romagna": "IT",
    "japan": "JP",
    "mexico": "MX",
    "monaco": "MC",
    "netherlands": "NL",
    "portugal": "PT",
    "qatar": "QA",
    "russia": "RU",
    "saudi arabia": "SA",
    "singapore": "SG",
    "south africa": "ZA",
    "spain": "ES",
    "turkey": "TR",
    "uae": "AE",
    "united arab emirates": "AE",
    "abu dhabi": "AE",
    "uk": "GB",
    "united kingdom": "GB",
    "great britain": "GB",
    "usa": "US",
    "united states": "US",
    "vietnam": "VN",
    "korea": "KR",
    "south korea": "KR",
    "india": "IN",
    "malaysia": "MY",
    "sweden": "SE",
    "switzerland": "CH",
    "argentina": "AR",
    "morocco": "MA",
    "san marino": "SM",
    "luxembourg": "LU",
    "indonesia": "ID",
}


def clean_team_name(raw_team: str) -> str:
    """
    Ergast driverStandings kadang mengembalikan constructorNames sebagai
    representasi list Python dalam string, contoh: "['Mercedes']",
    "['A', 'B']" (driver pindah tim musim ini), atau bahkan varian yang
    kurang rapi seperti "'Red Bull']" (sisa split yang tidak simetris).
    Buang semua tanda kurung siku & kutip dulu, baru split by koma dan
    ambil elemen terakhir (tim terkini).
    """
    if not raw_team:
        return ""
    cleaned = re.sub(r"[\[\]'\"]", "", raw_team).strip()
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    return parts[-1] if parts else cleaned


def country_to_flag(country_name: str) -> str:
    if not country_name:
        return ""
    iso2 = COUNTRY_NAME_TO_ISO2.get(country_name.strip().lower())
    if not iso2:
        print(f"  [WARN] Negara tidak ada di mapping: '{country_name}' "
              f"-> flag dikosongkan. Tambahkan ke COUNTRY_NAME_TO_ISO2 kalau perlu.")
        return ""
    return country_code_to_flag_emoji(iso2)


# ---------------------------------------------------------------------------
# Fetch: schedule
# ---------------------------------------------------------------------------

SESSION_TYPE_MAP = {
    "Practice 1": "FP1",
    "Practice 2": "FP2",
    "Practice 3": "FP3",
    "Qualifying": "Qualifying",
    "Sprint": "Sprint",
    "Sprint Qualifying": "Sprint Qualifying",
    "Sprint Shootout": "Sprint Qualifying",
    "Race": "Race",
}


def _weekend_bounds(event):
    """Ambil (waktu_sesi_paling_awal, waktu_sesi_paling_akhir) satu event/round."""
    session_times = [
        event.get(f"Session{i}DateUtc") for i in range(1, 6)
    ]
    session_times = [t for t in session_times if t is not None and str(t) != "NaT"]
    if not session_times:
        return None, None
    return min(session_times), max(session_times)


def select_relevant_rounds(schedule, now_utc: datetime):
    """
    Tentukan round Previous, Now, Next relatif terhadap now_utc, berdasarkan
    rentang weekend tiap round (sesi paling awal s/d sesi paling akhir):

      - Now      = round yang weekend-nya SEDANG BERLANGSUNG saat now_utc
                   (start_weekend <= now_utc <= end_weekend).
      - Previous = round terakhir yang weekend-nya SUDAH SELESAI sebelum now_utc.
      - Next     = round terdekat yang weekend-nya BELUM MULAI setelah now_utc.

    Kalau now_utc di antara dua weekend (tidak ada race yang sedang
    berlangsung), Now akan kosong -- cuma Previous & Next yang terisi.
    """
    schedule = schedule.sort_values("RoundNumber").reset_index(drop=True)
    now_naive = now_utc.replace(tzinfo=None)

    previous_round, now_round, next_round = None, None, None
    previous_end, next_start = None, None

    for _, event in schedule.iterrows():
        round_no = int(event["RoundNumber"])
        start, end = _weekend_bounds(event)
        if start is None:
            continue

        if start <= now_naive <= end:
            now_round = round_no
        elif end < now_naive:
            if previous_end is None or end > previous_end:
                previous_end = end
                previous_round = round_no
        elif start > now_naive:
            if next_start is None or start < next_start:
                next_start = start
                next_round = round_no

    selected_rounds = {r for r in (previous_round, now_round, next_round) if r is not None}
    round_relations: dict[int, str] = {}
    if previous_round is not None:
        round_relations[previous_round] = "previous"
    if now_round is not None:
        round_relations[now_round] = "now"
    if next_round is not None:
        round_relations[next_round] = "next"

    print(f"      -> Previous: round {previous_round} | Now: round {now_round} | Next: round {next_round}")
    print(f"      -> round yang di-load: {sorted(selected_rounds) if selected_rounds else '(tidak ada)'}")

    filtered = schedule[schedule["RoundNumber"].isin(selected_rounds)]
    return filtered, round_relations, selected_rounds


def fetch_sessions(schedule, circuit_names_by_round: dict[int, str], now_utc: datetime):
    schedule, round_relations, selected_rounds = select_relevant_rounds(schedule, now_utc)
    rows = []
    location_by_round: dict[int, str] = {}
    for _, event in schedule.iterrows():
        round_no = int(event["RoundNumber"])
        race_name = str(event["EventName"])
        country = str(event["Country"])
        flag = country_to_flag(country)
        circuit_name = circuit_names_by_round.get(round_no, str(event["Location"]))
        # Dipakai buat cocokin sesi di OpenF1 API (starting grid actual),
        # yang identifikasi sesi pakai nama lokasi/venue, bukan round number.
        location_by_round[round_no] = str(event["Location"])

        for i in range(1, 6):
            session_label = event.get(f"Session{i}")
            session_utc = event.get(f"Session{i}DateUtc")
            if not session_label or session_utc is None or str(session_utc) == "NaT":
                continue
            session_type = SESSION_TYPE_MAP.get(str(session_label), str(session_label))
            # session_utc sudah dalam UTC (naive timestamp, tanpa tzinfo)
            start_time_utc = session_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            rows.append({
                "round": round_no,
                "race_name": race_name,
                "session_type": session_type,
                "start_time_utc": start_time_utc,
                "circuit_name": circuit_name,
                "country_flag": flag,
                "round_relation": round_relations.get(round_no),
            })
    return rows, round_relations, selected_rounds, location_by_round


def build_schedule_full(schedule, season: int, now_utc: datetime) -> list[dict]:
    """
    Bangun list semua round musim (tidak difilter) untuk tabel schedule_full.

    Fields per baris:
      season, round, race_name, has_sprint, race_start_utc, sprint_start_utc, status

    has_sprint  = 1 kalau ada label "Sprint" di Session1..Session5, else 0.
    race_start_utc  = timestamp sesi berlabel "Race" (ISO 8601 UTC), else None.
    sprint_start_utc = timestamp sesi berlabel "Sprint" (ISO 8601 UTC), else None.
    status = "completed" kalau race_start_utc + 3 jam < now_utc, else "scheduled".
    """
    from datetime import timedelta

    now_naive = now_utc.replace(tzinfo=None)
    rows = []
    for _, event in schedule.sort_values("RoundNumber").iterrows():
        round_no = int(event["RoundNumber"])
        race_name = str(event["EventName"])

        race_start = None
        sprint_start = None

        for i in range(1, 6):
            label = event.get(f"Session{i}")
            ts = event.get(f"Session{i}DateUtc")
            if not label or ts is None or str(ts) == "NaT":
                continue
            label_str = str(label)
            if label_str == "Race" and race_start is None:
                race_start = ts
            elif label_str == "Sprint" and sprint_start is None:
                sprint_start = ts

        has_sprint = 1 if sprint_start is not None else 0

        def _fmt(ts):
            if ts is None:
                return None
            return ts.strftime("%Y-%m-%dT%H:%M:%SZ")

        race_start_utc = _fmt(race_start)
        sprint_start_utc = _fmt(sprint_start)

        if race_start is not None and (race_start + timedelta(hours=3)) < now_naive:
            status = "completed"
        else:
            status = "scheduled"

        rows.append({
            "season": season,
            "round": round_no,
            "race_name": race_name,
            "has_sprint": has_sprint,
            "race_start_utc": race_start_utc,
            "sprint_start_utc": sprint_start_utc,
            "status": status,
        })

    return rows


# ---------------------------------------------------------------------------
# Fetch: circuit names per round (dari Ergast, karena schedule fastf1 cuma
# punya "Location", bukan nama sirkuit resmi)
# ---------------------------------------------------------------------------

def fetch_circuit_names(ergast: Ergast, season: int) -> dict[int, str]:
    resp = ergast.get_race_schedule(season=season)
    result = {}
    for _, race in resp.iterrows():
        result[int(race["round"])] = str(race["circuitName"])
    return result


# ---------------------------------------------------------------------------
# Fetch: hasil tiap race musim ini, dipakai utk hitung podium & DNF/DNS
# ---------------------------------------------------------------------------


def _iter_result_pages(resp):
    """
    Yield `resp` lalu semua halaman berikutnya (Jolpica membatasi 100 baris per respons).

    FastF1 tidak auto-paginate, jadi satu request hanya mengembalikan halaman pertama.
    Satu round bisa terbelah di batas halaman; pemanggil cukup memproses tiap halaman
    apa adanya (round selalu diambil dari description halaman yang sama).
    """
    while True:
        yield resp
        try:
            resp = resp.get_next_result_page()
        except ValueError:  # tidak ada halaman berikutnya
            return


def fetch_all_race_results(ergast: Ergast, season: int):
    """
    Return dict:
      driver_abbr -> {"podiums": int, "dnf_dns": int}
      constructor_name -> {"podiums": int, "dnf_dns": int}

    Deteksi finish/DNF pakai `positionText` (field resmi Ergast/Jolpica),
    BUKAN parsing string `status`. `positionText` isinya angka posisi kalau
    finish/classified, atau kode huruf kalau tidak: "R" (Retired),
    "D" (Disqualified), "W" (Withdrawn), "N" (Not classified), "E" (Excluded),
    "F" (Failed to qualify). Cara lama (cek awalan string status seperti
    "Finished"/"+") tidak reliable karena variasi teks status dari API.
    """
    driver_stats: dict[str, dict] = {}
    constructor_stats: dict[str, dict] = {}

    # PENTING: Jolpica membatasi respons maksimal 100 baris dan diam-diam memotong
    # `limit` yang lebih besar (limit=2000 TIDAK cukup). FastF1 juga tidak
    # auto-paginate. Satu musim bisa 350+ baris hasil race, jadi semua halaman harus
    # diambil; kalau tidak, podium & DNF/DNS hanya menghitung beberapa round awal.
    resp = ergast.get_race_results(season=season, limit=2000)
    # tiap halaman: resp.content = list of DataFrame (satu per race/round)
    for page in _iter_result_pages(resp):
        for race_results in page.content:
            for _, r in race_results.iterrows():
                d_code = driver_abbr_from_row(r)
                c_name = str(r.get("constructorName"))
                position_text = str(r.get("positionText", r.get("position", ""))).strip()

                for key, table in ((d_code, driver_stats), (c_name, constructor_stats)):
                    if key not in table:
                        table[key] = {"podiums": 0, "dnf_dns": 0}

                is_finished = position_text.isdigit()
                is_podium = is_finished and int(position_text) <= 3

                if is_podium:
                    driver_stats[d_code]["podiums"] += 1
                    constructor_stats[c_name]["podiums"] += 1

                if not is_finished:
                    driver_stats[d_code]["dnf_dns"] += 1
                    constructor_stats[c_name]["dnf_dns"] += 1

    return driver_stats, constructor_stats


# ---------------------------------------------------------------------------
# Fetch: per-round race / sprint results rows  (untuk tabel race_results)
# ---------------------------------------------------------------------------

# Confirmed Ergast columns (printed once from live API, 2026-10-06):
#   number, position, positionText, points, grid, laps, status,
#   driverId, driverNumber, driverCode, driverUrl,
#   givenName, familyName, dateOfBirth, driverNationality,
#   constructorId, constructorUrl, constructorName, constructorNationality,
#   totalRaceTimeMillis, totalRaceTime, fastestLapRank, fastestLapNumber, fastestLapTime
#
# resp.description columns (per-round metadata):
#   season, round, url, raceName, circuitId, circuitUrl, circuitName,
#   lat, long, locality, country, date, time

def fetch_results_rows(ergast: Ergast, season: int, session: str, verbose: bool | None = None) -> list[dict]:
    """
    Return list[dict] — satu baris per driver per round yang sudah selesai.

    session: "Race" → pakai get_race_results
             "Sprint" → pakai get_sprint_results (belum ada sprint → content kosong → [], tidak raise)

    Semua halaman hasil diambil (Jolpica membatasi 100 baris per respons).

    Error sungguhan (jaringan, HTTP, JSON) sengaja TIDAK ditelan: biar naik ke __main__
    dan exit code 1. Kalau ditelan, season tanpa sprint palsu akan menimpa data lama.

    Kolom yang di-map (sesuai konfirmasi dari API, lihat komentar di atas):
      driver_abbr    ← driverCode (fallback: 3 huruf pertama familyName, lihat driver_abbr_from_row)
      driver_name    ← givenName + " " + familyName
      team_name      ← constructorName (via clean_team_name)
      constructor_id ← constructorId
      grid           ← grid
      position       ← position (urutan akhir dari API; terisi juga untuk R/D/dst.)
      position_text  ← positionText
      points         ← points
      status         ← status
      is_classified  ← positionText.isdigit()
    """
    if verbose is None:
        verbose = VERBOSE
    if session == "Race":
        resp = ergast.get_race_results(season=season, limit=2000)
    elif session == "Sprint":
        resp = ergast.get_sprint_results(season=season, limit=2000)
    else:
        raise ValueError(f"session harus 'Race' atau 'Sprint', bukan {session!r}")

    # Jolpica membatasi `limit` (maks 100 baris per respons) dan DIAM-DIAM memotong
    # permintaan limit=2000. Karena itu semua halaman harus diambil. Satu round bisa
    # terpotong di batas halaman; tidak masalah karena baris di-append per halaman
    # dan nomor round selalu diambil dari description halaman yang sama.
    expected_total = resp.total_results
    if verbose:
        print(f"  [DEBUG] {session} total_results={expected_total}, "
              f"limit per halaman={resp._response_headers.get('limit')}")

    _printed_header = False
    rows = []

    while True:
        for round_df, desc_row in zip(resp.content, resp.description.itertuples()):
            if round_df.empty:
                continue

            # Print columns + sample row sekali saja (sesuai aturan AGENTS.md)
            if not _printed_header:
                if verbose:
                    print(f"  [DEBUG] {session} resp.description columns: {list(resp.description.columns)}")
                    print(f"  [DEBUG] {session} result df.columns: {round_df.columns.tolist()}")
                    print(f"  [DEBUG] sample row: {round_df.iloc[0].to_dict()}")
                _printed_header = True

            round_no = int(desc_row.round)

            for _, r in round_df.iterrows():
                abbr = driver_abbr_from_row(r)
                given = str(r.get("givenName", "") or "")
                family = str(r.get("familyName", "") or "")
                driver_name = f"{given} {family}".strip()
                team_name = clean_team_name(str(r.get("constructorName", "") or ""))
                constructor_id = str(r.get("constructorId", "") or "")
                grid = r.get("grid")
                grid = int(grid) if grid is not None and str(grid) not in ("", "nan") else None
                pos_text = str(r.get("positionText", r.get("position", "")) or "").strip()
                is_classified = 1 if pos_text.isdigit() else 0
                raw_pos = r.get("position")
                if raw_pos is None or str(raw_pos) in ("", "nan", "<NA>"):
                    position = None  # V5 akan menggagalkan run kalau API benar-benar tidak mengisi
                else:
                    position = int(raw_pos)
                points = float(r.get("points", 0) or 0)
                status = str(r.get("status", "") or "")

                rows.append({
                    "season": season,
                    "round": round_no,
                    "session": session,
                    "driver_abbr": abbr,
                    "driver_name": driver_name,
                    "team_name": team_name,
                    "constructor_id": constructor_id,
                    "grid": grid,
                    "position": position,
                    "position_text": pos_text,
                    "points": points,
                    "status": status,
                    "is_classified": is_classified,
                })

        try:
            resp = resp.get_next_result_page()
        except ValueError:  # tidak ada halaman berikutnya
            break

    if len(rows) != expected_total:
        print(f"  [WARN] {session}: {len(rows)} baris terbaca, tapi API melaporkan total {expected_total}")
    return rows


# ---------------------------------------------------------------------------
# Fetch: hasil Qualifying per round  (untuk tabel qualifying_results, Step 7)
# ---------------------------------------------------------------------------

def fetch_qualifying_rows(ergast: Ergast, season: int, verbose: bool | None = None) -> list[dict]:
    """
    Return list[dict] — satu baris per driver per round yang qualifying-nya sudah selesai:
      {season, round, driver_abbr, position}

    Hanya Qualifying reguler (bukan Sprint Qualifying). `position` = urutan hasil
    Qualifying resmi dari API. Belum ada qualifying -> [] (tidak raise). Semua halaman
    diambil (Jolpica membatasi 100 baris per respons, lihat _iter_result_pages).
    Error sungguhan (jaringan, HTTP, JSON) tidak ditelan.
    """
    if verbose is None:
        verbose = VERBOSE
    resp = ergast.get_qualifying_results(season=season, limit=2000)
    expected_total = resp.total_results

    _printed_header = False
    rows = []

    for page in _iter_result_pages(resp):
        for round_df, desc_row in zip(page.content, page.description.itertuples()):
            if round_df.empty:
                continue

            # Print columns + sample row sekali saja (sesuai aturan AGENTS.md)
            if not _printed_header:
                if verbose:
                    print(f"  [DEBUG] Qualifying result df.columns: {round_df.columns.tolist()}")
                    print(f"  [DEBUG] Qualifying sample row: {round_df.iloc[0].to_dict()}")
                _printed_header = True

            round_no = int(desc_row.round)
            for _, r in round_df.iterrows():
                raw_pos = r.get("position")
                position = None if raw_pos is None or str(raw_pos) in ("", "nan", "<NA>") else int(raw_pos)
                rows.append({
                    "season": season,
                    "round": round_no,
                    "driver_abbr": driver_abbr_from_row(r),
                    "position": position,
                })

    if len(rows) != expected_total:
        print(f"  [WARN] Qualifying: {len(rows)} baris terbaca, tapi API melaporkan total {expected_total}")
    return rows


# ---------------------------------------------------------------------------
# Fetch: starting grid ACTUAL via OpenF1 (post-penalty), fallback Qualifying
# ---------------------------------------------------------------------------

OPENF1_BASE_URL = "https://api.openf1.org/v1"

# Hasil pengambilan grid OpenF1 untuk satu round:
GRID_OK = "ok"                        # grid resmi ada
GRID_NOT_PUBLISHED = "not_published"  # OpenF1 menjawab 404 / daftar kosong: grid resmi belum terbit (normal)
GRID_FAILED = "failed"                # timeout, error server, jawaban tak terbaca, atau data tak lengkap (masalah)


class OpenF1NotFound(Exception):
    """OpenF1 menjawab 404 ("No results found"): datanya belum dipublikasikan. Bukan kegagalan."""


class OpenF1Grid(NamedTuple):
    rows: list[dict] | None
    status: str  # GRID_OK / GRID_NOT_PUBLISHED / GRID_FAILED


def _openf1_get(path: str, params: dict, timeout: int = 10) -> list:
    """
    GET ke OpenF1. Mengembalikan daftar hasil.
    404 -> OpenF1NotFound (belum ada datanya). Error HTTP lain, timeout, JSON rusak, atau jawaban yang bukan
    daftar -> exception biasa (kegagalan sungguhan).
    """
    resp = requests.get(f"{OPENF1_BASE_URL}/{path}", params=params, timeout=timeout)
    if resp.status_code == 404:
        raise OpenF1NotFound(f"OpenF1 menjawab 404 untuk '{path}'")
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise ValueError(f"jawaban OpenF1 untuk '{path}' bukan daftar ({type(data).__name__})")
    return data


def _map_openf1_grid_rows(items: list, drivers: list, min_position: int = 0) -> list[dict]:
    """Petakan daftar baris OpenF1 (`starting_grid` atau `session_result`) + `drivers` ke baris grid."""
    drivers_by_number = {d.get("driver_number"): d for d in drivers if isinstance(d, dict)}

    rows = []
    for item in items:
        driver = drivers_by_number.get(item.get("driver_number")) if isinstance(item, dict) else None
        raw_pos = item.get("position") if isinstance(item, dict) else None
        if not driver or raw_pos is None:
            continue
        pos = int(raw_pos)
        if pos < min_position:
            continue
        rows.append({
            "position": pos,
            "driver_name": str(driver.get("full_name", "")).title(),
            "driver_abbr": driver.get("name_acronym", ""),
            "team_name": driver.get("team_name", ""),
        })
    return rows


def _parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse ISO-8601 timestamp ke datetime UTC (aware). Tangani suffix 'Z' untuk Python 3.10."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _find_openf1_qualifying_session_key(
    season: int,
    location: str,
    quali_start_utc: str | None = None,
) -> tuple[int | None, str]:
    """
    Cari session_key untuk sesi Qualifying di OpenF1.

    OpenF1 menyimpan `starting_grid` dan `session_result` kualifikasi di bawah
    session_key sesi **Qualifying** (BUKAN sesi Race).
    Jika `quali_start_utc` tersedia, pencocokan utama memakai selisih waktu
    terdekat (<= 18 jam) agar tidak rapuh terhadap perbedaan ejaan `location`.
    """
    target_dt = _parse_iso_utc(quali_start_utc)
    if target_dt is not None:
        try:
            sessions = _openf1_get("sessions", {
                "year": season, "session_name": "Qualifying",
            })
        except OpenF1NotFound:
            return None, GRID_NOT_PUBLISHED
        except Exception as exc:
            print(f"  [WARN] OpenF1: gagal cari sesi Qualifying {season}: {exc}")
            return None, GRID_FAILED

        if not sessions:
            return None, GRID_NOT_PUBLISHED

        has_dated = False
        best_session = None
        best_diff = None
        max_diff = timedelta(hours=18)
        for s in sessions:
            if not isinstance(s, dict):
                continue
            dt = _parse_iso_utc(s.get("date_start"))
            if dt is None:
                continue
            has_dated = True
            diff = abs(dt - target_dt)
            if diff <= max_diff and (best_diff is None or diff < best_diff):
                best_diff = diff
                best_session = s

        if best_session is not None:
            try:
                return best_session["session_key"], GRID_OK
            except (KeyError, TypeError) as exc:
                print(f"  [WARN] OpenF1: jawaban sesi Qualifying untuk '{quali_start_utc}' tidak terbaca: {exc!r}")
                return None, GRID_FAILED

        if has_dated:
            return None, GRID_NOT_PUBLISHED

        if not location:
            return None, GRID_FAILED

    try:
        sessions = _openf1_get("sessions", {
            "year": season, "location": location, "session_name": "Qualifying",
        })
    except OpenF1NotFound:
        return None, GRID_NOT_PUBLISHED
    except Exception as exc:
        print(f"  [WARN] OpenF1: gagal cari sesi Qualifying untuk lokasi '{location}' {season}: {exc}")
        return None, GRID_FAILED

    if not sessions:
        return None, GRID_NOT_PUBLISHED
    try:
        session_key = sessions[-1]["session_key"]
    except (KeyError, TypeError) as exc:
        print(f"  [WARN] OpenF1: jawaban sesi Qualifying untuk lokasi '{location}' {season} tidak terbaca: {exc!r}")
        return None, GRID_FAILED
    return session_key, GRID_OK


def fetch_openf1_starting_grid(
    season: int,
    location: str,
    quali_start_utc: str | None = None,
) -> OpenF1Grid:
    """
    Ambil starting grid ACTUAL (sudah termasuk grid penalty kalau ada) dari
    OpenF1 API -- BUKAN raw hasil Qualifying. OpenF1 menyimpan endpoint
    `starting_grid` di bawah session_key sesi **Qualifying** (bukan Race), dan
    memperbaruinya setelah FIA mengumumkan starting grid resmi.

    Status hasil:
      - GRID_OK: `rows` berisi grid.
      - GRID_NOT_PUBLISHED: sesi Qualifying atau grid-nya belum ada di OpenF1 (404 atau daftar kosong; endpoint ini
        "sparse/beta"). Ini keadaan normal sebelum grid resmi terbit; tidak ada yang dicetak di sini.
      - GRID_FAILED: kegagalan sungguhan (timeout, error server, jawaban tak terbaca, data driver tak cocok);
        sebabnya dicetak sebagai [WARN] di sini.

    Caller WAJIB fallback ke Qualifying kalau `rows` None.
    """
    session_key, status = _find_openf1_qualifying_session_key(
        season, location, quali_start_utc=quali_start_utc
    )
    if session_key is None:
        return OpenF1Grid(None, status)

    try:
        grid_rows = _openf1_get("starting_grid", {"session_key": session_key})
    except OpenF1NotFound:
        return OpenF1Grid(None, GRID_NOT_PUBLISHED)
    except Exception as exc:
        print(f"  [WARN] OpenF1: gagal fetch starting_grid (session_key={session_key}): {exc}")
        return OpenF1Grid(None, GRID_FAILED)

    if not grid_rows:
        return OpenF1Grid(None, GRID_NOT_PUBLISHED)

    # Dari sini grid-nya ada. Kalau data driver-nya tidak bisa diambil atau tidak cocok, itu data yang rusak
    # (bukan "belum terbit"): tetap [WARN].
    try:
        drivers = _openf1_get("drivers", {"session_key": session_key})
    except Exception as exc:
        print(f"  [WARN] OpenF1: gagal fetch drivers (session_key={session_key}): {exc}")
        return OpenF1Grid(None, GRID_FAILED)

    rows = _map_openf1_grid_rows(grid_rows, drivers, min_position=1)
    rows.sort(key=lambda r: r["position"])
    if not rows:
        return OpenF1Grid(None, GRID_FAILED)
    return OpenF1Grid(rows, GRID_OK)


def fetch_openf1_qualifying_grid(
    season: int,
    location: str,
    quali_start_utc: str | None = None,
) -> list[dict] | None:
    """
    Fallback urutan Qualifying dari OpenF1 (`session_result` untuk sesi Qualifying) saat
    Ergast/Jolpica belum merilis hasil Qualifying round tersebut.
    """
    session_key, _ = _find_openf1_qualifying_session_key(
        season, location, quali_start_utc=quali_start_utc
    )
    if session_key is None:
        return None

    try:
        result_rows = _openf1_get("session_result", {"session_key": session_key})
    except OpenF1NotFound:
        return None
    except Exception as exc:
        print(f"  [WARN] OpenF1: gagal fetch session_result Qualifying (session_key={session_key}): {exc}")
        return None

    if not result_rows:
        return None

    try:
        drivers = _openf1_get("drivers", {"session_key": session_key})
    except Exception as exc:
        print(f"  [WARN] OpenF1: gagal fetch drivers Qualifying (session_key={session_key}): {exc}")
        return None

    rows = _map_openf1_grid_rows(result_rows, drivers, min_position=1)
    rows.sort(key=lambda r: r["position"])
    return rows or None


def fetch_starting_grid(ergast: Ergast, season: int, rounds_to_fetch: set[int],
                         round_relations: dict[int, str],
                         location_by_round: dict[int, str],
                         quali_start_by_round: dict[int, str] | None = None) -> list[dict]:
    """
    Ambil starting grid untuk tiap round yang relevan (previous/now/next).
    Prioritas sumber data:
      1. OpenF1 starting grid ACTUAL (sudah termasuk grid penalty)
      2. Fallback: hasil Qualifying dari Ergast, atau kalau Ergast belum merilisnya,
         hasil Qualifying OpenF1 (`session_result`), keduanya disimpan sebagai `qualifying_fallback`.

    Kolom `grid_source` disimpan per baris ('openf1' / 'qualifying_fallback')
    supaya kamu bisa cek round mana yang masih pakai fallback.

    Log: fallback karena grid resmi belum terbit (OpenF1 404 / daftar kosong) = [INFO]; fallback karena
    kegagalan sungguhan (timeout, error server, jawaban tak terbaca) = [WARN]. Data yang ditulis sama.
    """
    rows = []
    for round_no in sorted(rounds_to_fetch):
        location = location_by_round.get(round_no, "")
        quali_start = (quali_start_by_round or {}).get(round_no)
        has_lookup = bool(location or quali_start)

        # Tanpa lokasi dan tanggal Qualifying, OpenF1 tidak bisa ditanya: diperlakukan sebagai gagal.
        grid = (
            fetch_openf1_starting_grid(season, location, quali_start_utc=quali_start)
            if has_lookup
            else OpenF1Grid(None, GRID_FAILED)
        )
        if grid.rows:
            print(f"  [INFO] Round {round_no}: starting grid dari OpenF1 (actual, post-penalty)")
            for row in grid.rows:
                rows.append({
                    "round": round_no,
                    "round_relation": round_relations.get(round_no),
                    "position": row["position"],
                    "driver_name": row["driver_name"],
                    "driver_abbr": row["driver_abbr"],
                    "team_name": row["team_name"],
                    "grid_source": "openf1",
                })
            continue

        if grid.status == GRID_NOT_PUBLISHED:
            # Normal: grid resmi belum terbit. Informasi, bukan peringatan.
            print(f"  [INFO] OpenF1 has no grid for round {round_no} yet; "
                  f"using the qualifying order, which ignores grid penalties")
        else:
            print(f"  [WARN] Round {round_no}: starting grid OpenF1 belum tersedia "
                  f"-> fallback ke hasil Qualifying (BELUM termasuk grid penalty kalau ada)")

        ergast_rows = []
        try:
            resp = ergast.get_qualifying_results(season=season, round=round_no, limit=100)
            if resp.content and not resp.content[0].empty:
                for _, q in resp.content[0].iterrows():
                    abbr = driver_abbr_from_row(q)
                    given = str(q.get("givenName", ""))
                    family = str(q.get("familyName", ""))
                    team = str(q.get("constructorName", ""))
                    ergast_rows.append({
                        "round": round_no,
                        "round_relation": round_relations.get(round_no),
                        "position": int(q["position"]),
                        "driver_name": f"{given} {family}".strip(),
                        "driver_abbr": abbr,
                        "team_name": team,
                        "grid_source": "qualifying_fallback",
                    })
        except Exception as exc:
            print(f"  [WARN] Gagal fetch qualifying round {round_no}: {exc}")

        if ergast_rows:
            rows.extend(ergast_rows)
            continue

        if has_lookup:
            openf1_quali = fetch_openf1_qualifying_grid(
                season, location, quali_start_utc=quali_start
            )
            if openf1_quali:
                print(f"  [INFO] Round {round_no}: memakai hasil Qualifying OpenF1 (Ergast belum tersedia)")
                for row in openf1_quali:
                    rows.append({
                        "round": round_no,
                        "round_relation": round_relations.get(round_no),
                        "position": row["position"],
                        "driver_name": row["driver_name"],
                        "driver_abbr": row["driver_abbr"],
                        "team_name": row["team_name"],
                        "grid_source": "qualifying_fallback",
                    })
    return rows


# ---------------------------------------------------------------------------
# Fetch: standings
# ---------------------------------------------------------------------------

def fetch_driver_standings(ergast: Ergast, season: int, race_stats: dict) -> list[dict]:
    resp = ergast.get_driver_standings(season=season, limit=100)
    df = resp.content[0]  # standings terbaru == elemen terakhir/pertama tergantung query; ambil yg tersedia
    rows = []
    for _, d in df.iterrows():
        abbr = driver_abbr_from_row(d)
        given = str(d.get("givenName", ""))
        family = str(d.get("familyName", ""))
        team_raw = str(d.get("constructorNames", ""))  # bisa berisi >1 tim kalau driver pindah tim musim ini
        team = clean_team_name(team_raw)
        stats = race_stats.get(abbr, {"podiums": 0, "dnf_dns": 0})
        rows.append({
            "position": int(d["position"]),
            "driver_name": f"{given} {family}".strip(),
            "driver_abbr": abbr,
            "team_name": team,  # tim terakhir/terkini, sudah dibersihkan
            "points": float(d["points"]),
            "wins": int(d["wins"]),
            "podiums": stats["podiums"],
            "dnf_dns": stats["dnf_dns"],
        })
    return rows


def fetch_constructor_standings(ergast: Ergast, season: int, race_stats: dict) -> list[dict]:
    resp = ergast.get_constructor_standings(season=season, limit=100)
    df = resp.content[0]
    rows = []
    for _, c in df.iterrows():
        name = str(c["constructorName"])
        stats = race_stats.get(name, {"podiums": 0, "dnf_dns": 0})
        rows.append({
            "position": int(c["position"]),
            "team_name": name,
            "points": float(c["points"]),
            "wins": int(c["wins"]),
            "podiums": stats["podiums"],
            "dnf_dns": stats["dnf_dns"],
        })
    return rows


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  round INTEGER,
  race_name TEXT,
  session_type TEXT,
  start_time_utc TEXT,
  circuit_name TEXT,
  country_flag TEXT,
  round_relation TEXT
);

CREATE TABLE IF NOT EXISTS driver_standings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  position INTEGER,
  driver_name TEXT,
  driver_abbr TEXT,
  team_name TEXT,
  points REAL,
  wins INTEGER,
  podiums INTEGER,
  dnf_dns INTEGER
);

CREATE TABLE IF NOT EXISTS constructor_standings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  position INTEGER,
  team_name TEXT,
  points REAL,
  wins INTEGER,
  podiums INTEGER,
  dnf_dns INTEGER
);

CREATE TABLE IF NOT EXISTS starting_grid (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  round INTEGER,
  round_relation TEXT,
  position INTEGER,
  driver_name TEXT,
  driver_abbr TEXT,
  team_name TEXT,
  grid_source TEXT
);

CREATE TABLE IF NOT EXISTS schedule_full (
  season INTEGER NOT NULL,
  round INTEGER NOT NULL,
  race_name TEXT,
  has_sprint INTEGER NOT NULL,
  race_start_utc TEXT,
  sprint_start_utc TEXT,
  status TEXT NOT NULL,
  PRIMARY KEY (season, round)
);

CREATE TABLE IF NOT EXISTS race_results (
  season INTEGER NOT NULL,
  round INTEGER NOT NULL,
  session TEXT NOT NULL,
  driver_abbr TEXT NOT NULL,
  driver_name TEXT,
  team_name TEXT,
  constructor_id TEXT,
  grid INTEGER,
  position INTEGER,
  position_text TEXT,
  points REAL NOT NULL,
  status TEXT,
  is_classified INTEGER NOT NULL,
  PRIMARY KEY (season, round, session, driver_abbr)
);

CREATE TABLE IF NOT EXISTS data_health (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  season INTEGER NOT NULL,
  checked_at TEXT NOT NULL,
  status TEXT NOT NULL,
  details_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qualifying_results (
  season INTEGER NOT NULL,
  round INTEGER NOT NULL,
  driver_abbr TEXT NOT NULL,
  position INTEGER,
  PRIMARY KEY (season, round, driver_abbr)
);
"""


def _migrate_schema(cur: sqlite3.Cursor) -> None:
    """Tambah kolom baru ke tabel lama kalau skema berubah (idempotent)."""
    cur.execute("PRAGMA table_info(sessions)")
    existing_columns = {row[1] for row in cur.fetchall()}
    if "round_relation" not in existing_columns:
        cur.execute("ALTER TABLE sessions ADD COLUMN round_relation TEXT")

    cur.execute("PRAGMA table_info(starting_grid)")
    existing_grid_columns = {row[1] for row in cur.fetchall()}
    if "grid_source" not in existing_grid_columns:
        cur.execute("ALTER TABLE starting_grid ADD COLUMN grid_source TEXT")


SCHEMA_VERSION = "2"


def write_to_sqlite(db_path: str, season: int, sessions, driver_rows, constructor_rows, starting_grid_rows, schedule_full_rows, race_results_rows, health=None, qualifying_rows=None):
    """
    Tulis semua tabel data dalam SATU transaksi SQLite. Error apa pun -> rollback
    (tabel tetap seperti sebelumnya), koneksi ditutup, lalu exception dilempar ulang.

    - sessions / driver_standings / constructor_standings / starting_grid:
      dihapus seluruhnya lalu diisi ulang (perilaku lama, jangan diubah).
    - schedule_full / race_results: DIGANTI per season (DELETE ... WHERE season = ?
      lalu INSERT), bukan upsert. Satu musim datang dalam satu panggilan API, jadi
      mengganti juga membawa koreksi pasca-race dan baris yang dihapus.

    qualifying_rows: list[dict] untuk qualifying_results; DIGANTI per season seperti
    race_results. None = pemanggil tidak menyediakan data qualifying, tabel tidak disentuh.

    health: (status, details) dari validation.run_checks. Kalau diberikan, satu baris
    data_health ditulis di transaksi yang SAMA dengan data (ok/warn).

    Pembuatan tabel (CREATE TABLE IF NOT EXISTS) dan migrasi kolom dijalankan
    sebelum transaksi data; keduanya idempotent dan tidak menyentuh data.
    """
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.executescript(SCHEMA_SQL)
        _migrate_schema(cur)
        conn.commit()

        cur.execute("BEGIN")  # mulai transaksi data (eksplisit)

        for table in ("sessions", "driver_standings", "constructor_standings", "starting_grid"):
            cur.execute(f"DELETE FROM {table}")

        # schedule_full + race_results: replace per season
        cur.execute("DELETE FROM schedule_full WHERE season = ?", (season,))
        cur.execute("DELETE FROM race_results WHERE season = ?", (season,))
        if qualifying_rows is not None:
            cur.execute("DELETE FROM qualifying_results WHERE season = ?", (season,))

        cur.executemany(
            "INSERT INTO sessions (round, race_name, session_type, start_time_utc, circuit_name, country_flag, round_relation) "
            "VALUES (:round, :race_name, :session_type, :start_time_utc, :circuit_name, :country_flag, :round_relation)",
            sessions,
        )
        cur.executemany(
            "INSERT INTO driver_standings (position, driver_name, driver_abbr, team_name, points, wins, podiums, dnf_dns) "
            "VALUES (:position, :driver_name, :driver_abbr, :team_name, :points, :wins, :podiums, :dnf_dns)",
            driver_rows,
        )
        cur.executemany(
            "INSERT INTO constructor_standings (position, team_name, points, wins, podiums, dnf_dns) "
            "VALUES (:position, :team_name, :points, :wins, :podiums, :dnf_dns)",
            constructor_rows,
        )
        cur.executemany(
            "INSERT INTO starting_grid (round, round_relation, position, driver_name, driver_abbr, team_name, grid_source) "
            "VALUES (:round, :round_relation, :position, :driver_name, :driver_abbr, :team_name, :grid_source)",
            starting_grid_rows,
        )
        cur.executemany(
            "INSERT INTO schedule_full (season, round, race_name, has_sprint, race_start_utc, sprint_start_utc, status) "
            "VALUES (:season, :round, :race_name, :has_sprint, :race_start_utc, :sprint_start_utc, :status)",
            schedule_full_rows,
        )
        cur.executemany(
            "INSERT INTO race_results "
            "(season, round, session, driver_abbr, driver_name, team_name, constructor_id, "
            "grid, position, position_text, points, status, is_classified) "
            "VALUES (:season, :round, :session, :driver_abbr, :driver_name, :team_name, :constructor_id, "
            ":grid, :position, :position_text, :points, :status, :is_classified)",
            race_results_rows,
        )
        if qualifying_rows:
            cur.executemany(
                "INSERT INTO qualifying_results (season, round, driver_abbr, position) "
                "VALUES (:season, :round, :driver_abbr, :position)",
                qualifying_rows,
            )

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('season', ?)", (str(season),))
        cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_fetched_at', ?)", (now_iso,))
        cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))

        if health is not None:
            _insert_data_health(cur, season, health[0], health[1], now_iso)

        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _insert_data_health(cur: sqlite3.Cursor, season: int, status: str, details: list[dict], checked_at: str) -> None:
    cur.execute(
        "INSERT INTO data_health (season, checked_at, status, details_json) VALUES (?, ?, ?, ?)",
        (season, checked_at, status, json.dumps(details, ensure_ascii=False)),
    )


def write_data_health(db_path: str, season: int, status: str, details: list[dict]) -> None:
    """Catat satu baris data_health dalam transaksi kecilnya sendiri (dipakai saat validasi fail)."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.executescript(SCHEMA_SQL)
        _migrate_schema(cur)
        conn.commit()

        cur.execute("BEGIN")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _insert_data_health(cur, season, status, details, now_iso)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def write_or_reject(db_path: str, season: int, payload: dict, health_status: str, details: list[dict]) -> int:
    """
    Gerbang validasi. Return exit code.
      fail    -> tabel data TIDAK disentuh; hanya data_health yang dicatat; return 2.
      ok/warn -> data + data_health ditulis dalam satu transaksi; return 0.
    payload: kwargs untuk write_to_sqlite selain db_path, season, health.
    """
    if health_status == "fail":
        write_data_health(db_path, season, health_status, details)
        return 2
    write_to_sqlite(db_path, season, **payload, health=(health_status, details))
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch data F1 ke SQLite untuk LiveOverlay Studio")
    parser.add_argument("--season", type=int, required=True, help="Tahun musim, contoh: 2026")
    parser.add_argument("--output", type=str, default="./f1gstats.sqlite", help="Path file SQLite output")
    parser.add_argument("--verbose", action="store_true", help="Tampilkan output debug ([DEBUG])")
    return parser


def main():
    global VERBOSE
    parser = build_parser()
    args = parser.parse_args()
    VERBOSE = args.verbose

    os.makedirs("./.fastf1_cache", exist_ok=True)
    fastf1.Cache.enable_cache("./.fastf1_cache")

    now_utc = datetime.now(timezone.utc)

    print(f"[1/12] Fetch season schedule {args.season} ...")
    ergast = Ergast()
    schedule = fastf1.get_event_schedule(args.season, include_testing=False)
    print(f"      -> {len(schedule)} round di kalender musim ini")

    print("[2/12] Fetch nama sirkuit resmi per ronde ...")
    circuit_names_by_round = fetch_circuit_names(ergast, args.season)

    sessions, round_relations, selected_rounds, location_by_round = fetch_sessions(
        schedule, circuit_names_by_round, now_utc
    )
    print(f"      -> {len(sessions)} sesi ditemukan (round before/now/after saja)")

    print("[3/12] Build schedule_full (semua round musim) ...")
    schedule_full_rows = build_schedule_full(schedule, args.season, now_utc)
    sprint_count = sum(r["has_sprint"] for r in schedule_full_rows)
    completed_count = sum(1 for r in schedule_full_rows if r["status"] == "completed")
    print(f"      -> {len(schedule_full_rows)} round total, {sprint_count} sprint weekend, {completed_count} completed")

    print("[4/12] Fetch hasil tiap race musim ini (untuk podium & DNF/DNS) ...")
    driver_race_stats, constructor_race_stats = fetch_all_race_results(ergast, args.season)

    print("[5/12] Fetch race_results (Grand Prix, per driver per round) ...")
    race_results_rows = fetch_results_rows(ergast, args.season, "Race")
    gp_rounds = len({r["round"] for r in race_results_rows})
    print(f"      -> {len(race_results_rows)} baris ({gp_rounds} round GP)")

    print("[6/12] Fetch race_results (Sprint, per driver per round) ...")
    sprint_rows = fetch_results_rows(ergast, args.season, "Sprint")
    sprint_rounds = {r["round"] for r in sprint_rows}
    print(f"      -> {len(sprint_rows)} baris ({len(sprint_rounds)} round sprint)")
    # Sanity check informatif (bukan validasi; validasi resmi ada di Step 6)
    sprint_weekends = {r["round"] for r in schedule_full_rows if r["has_sprint"]}
    unexpected = sorted(sprint_rounds - sprint_weekends)
    if unexpected:
        print(f"      [WARN] round {unexpected} punya hasil sprint tapi has_sprint=0 di schedule_full")
    race_results_rows = race_results_rows + sprint_rows

    print("[7/12] Fetch qualifying_results (Qualifying, per driver per round) ...")
    qualifying_rows = fetch_qualifying_rows(ergast, args.season)
    qualifying_rounds = {r["round"] for r in qualifying_rows}
    print(f"      -> {len(qualifying_rows)} baris ({len(qualifying_rounds)} round qualifying)")
    # Sanity check informatif (bukan validasi; qualifying tidak masuk V1-V6)
    no_quali = sorted({r["round"] for r in race_results_rows if r["session"] == "Race"} - qualifying_rounds)
    if no_quali:
        print(f"      [WARN] round {no_quali} punya hasil Race tapi tidak punya hasil Qualifying")

    print("[8/12] Fetch WDC standing ...")
    driver_rows = fetch_driver_standings(ergast, args.season, driver_race_stats)
    print(f"      -> {len(driver_rows)} driver")

    print("[9/12] Fetch WCC standing ...")
    constructor_rows = fetch_constructor_standings(ergast, args.season, constructor_race_stats)
    print(f"      -> {len(constructor_rows)} constructor")

    print("[10/12] Fetch starting grid (OpenF1 actual, fallback Qualifying) round terkait ...")
    quali_start_by_round = {
        s["round"]: s["start_time_utc"]
        for s in sessions
        if s["session_type"] == "Qualifying"
    }
    starting_grid_rows = fetch_starting_grid(
        ergast, args.season, selected_rounds, round_relations, location_by_round,
        quali_start_by_round=quali_start_by_round,
    )
    print(f"      -> {len(starting_grid_rows)} baris starting grid")

    print("[11/12] Validasi data (V1-V6) ...")
    health_status, health_details = run_checks(
        driver_rows, constructor_rows, race_results_rows, schedule_full_rows
    )

    for d in health_details:
        print(f"      {d['id']} [{d['status']}] {d['message']}")
    print(f"      -> status keseluruhan: {health_status}")

    print(f"[12/12] Tulis ke SQLite: {args.output}")
    exit_code = write_or_reject(
        args.output, args.season,
        dict(
            sessions=sessions, driver_rows=driver_rows, constructor_rows=constructor_rows,
            starting_grid_rows=starting_grid_rows, schedule_full_rows=schedule_full_rows,
            race_results_rows=race_results_rows, qualifying_rows=qualifying_rows,
        ),
        health_status, health_details,
    )
    if exit_code == 2:
        print("\n[FAIL] Validasi gagal: tabel data TIDAK diubah, data_health dicatat. "
              "Lihat pesan V1-V6 di atas.", file=sys.stderr)
        sys.exit(2)

    print()
    print("=== FETCH SELESAI ===")
    print(f"Season         : {args.season}")
    print(f"Schedule full  : {len(schedule_full_rows)} round ({sprint_count} sprint, {completed_count} completed)")
    print(f"Race results   : {len(race_results_rows) - len(sprint_rows)} baris GP ({gp_rounds} round), "
          f"{len(sprint_rows)} baris Sprint ({len(sprint_rounds)} round)")
    print(f"Qualifying     : {len(qualifying_rows)} baris ({len(qualifying_rounds)} round)")
    print(f"Sessions       : {len(sessions)}")
    print(f"Driver standing: {len(driver_rows)}")
    print(f"Constructor    : {len(constructor_rows)}")
    print(f"Starting grid  : {len(starting_grid_rows)}")
    print(f"Data health    : {health_status}")
    print(f"Output file    : {args.output}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\n[ERROR] Fetch gagal: {exc}", file=sys.stderr)
        sys.exit(1)