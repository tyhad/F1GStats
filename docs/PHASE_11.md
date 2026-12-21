# Phase 11: Hapus `fastf1` dan pindah ke klien `jolpica.py` (Fase G2)

Branch: `fix/openf1-grid` (melanjutkan G1 sesuai kesepakatan bekerja di branch yang sama sampai perencanaan awal selesai).

## Tujuan

Menghapus ketergantungan pada library Python `fastf1` (aksesnya dibatasi) dan menggantinya dengan klien HTTP ringan `jolpica.py` berbasis `requests` untuk seluruh data resmi (`schedule`, `race_results`, `sprint_results`, `qualifying_results`, `driver_standings`, `constructor_standings`). OpenF1 tetap dipakai untuk `starting_grid` (dan fallback Qualifying).

## Perubahan

- Tambah `jolpica.py`: klien pure Python + `requests` dengan `User-Agent` eksplisit, pacing (`min_interval=0.25s`), retry backoff pada HTTP 429/5xx (menghormati header `Retry-After`), validasi objek `MRData`, dan pagination otomatis `iter_pages` (batas 100 baris Jolpica).
- Refactor `fetch_f1_data.py`:
  - Hapus `import fastf1`, `Ergast`, dan pembuatan `.fastf1_cache`.
  - Jadwal sesi dan `schedule_full` dibangun langsung dari Jolpica `/{season}.json` (`_extract_event_sessions`, aware UTC).
  - `driver_abbr_from_row` mendukung dict datar maupun baris bersarang Jolpica (`r["Driver"]`).
  - Seluruh fetcher (`fetch_circuit_names`, `fetch_all_race_results`, `fetch_results_rows`, `fetch_qualifying_rows`, `fetch_driver_standings`, `fetch_constructor_standings`, `fetch_starting_grid`) menggunakan `JolpicaClient`.
- Hapus `fastf1` dari `requirements.txt` dan `pyproject.toml`; tambahkan `jolpica` ke `py-modules`.
- Tambah `scripts/compare_db.py` untuk membandingkan dua file `f1gstats.sqlite` baris per baris (mengabaikan `id`, `meta.last_fetched_at`, dan `data_health.checked_at`).
- Perbarui tes offline (`test_fetch_results_rows`, `test_fetch_qualifying_rows`, `test_driver_abbr`, `test_verbose`, `test_main_gate`, `test_openf1_grid`) agar tidak mengimpor `fastf1`/`pandas`/`numpy`, dan tambah `tests/test_jolpica.py`.

## Hasil verifikasi paritas 2026 (`scripts/compare_db.py`)

- `pytest tests -q`: **110 passed in 0.87s**.
- Import check: `fetch_f1_data` dan `jolpica` bersih tanpa `fastf1` maupun `pandas`.
- Tabel strict (exit code `0`):
  - `driver_standings`: 25 rows identical
  - `constructor_standings`: 11 rows identical
  - `starting_grid`: 22 rows identical
  - `race_results`: 638 rows identical
  - `qualifying_results`: 501 rows identical
  - `sessions`: 5 rows identical
  - `meta`: 2 rows identical
  - `data_health`: 1 rows identical
- `schedule_full`: hanya 3 perbedaan metadata yang memang berasal dari perbedaan penamaan/jam Jolpica vs FastF1:
  - R4 Miami GP: `race_start_utc` `2026-05-03T17:00:00Z` (FastF1) → `2026-05-03T20:00:00Z` (Jolpica)
  - R16: `'Bahrain Grand Prix'` → `'Bahrain Grand Prix in Malaysia'`
  - R20: `'São Paulo Grand Prix'` → `'Brazilian Grand Prix'`
- Kompatibilitas `to-the-flag`: `bun run check` dengan DB baru lolos (exit code `0`).
