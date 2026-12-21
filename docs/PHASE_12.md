# Phase 12: Data sesi OpenF1 ke `f1gstats-sessions.sqlite` (Fase G3)

Branch: `fix/openf1-grid` (melanjutkan G1–G2 sesuai kesepakatan bekerja di branch yang sama sampai perencanaan awal selesai).

## Tujuan

Menyediakan pipeline fetch data lap-level (`drivers`, `laps`, `stints`, `pits`, `weather`, `race_control`, `session_results`, `starting_grid`) ke file SQLite terpisah `f1gstats-sessions.sqlite` tanpa menyentuh kontrak `f1gstats.sqlite` (agar `LiveOverlay Studio` tetap aman dan fetch standings tetap ringan).

## Komponen

- `openf1.py`: klien OpenF1 REST API (`requests` murni, pacing `0.35s`, `OpenF1NotFound` pada 404, `OpenF1RestrictedError` pada 401/403, retry backoff pada 429/5xx).
- `sessions_validation.py`: validasi murni S1–S5 (tanpa network/sqlite).
- `fetch_sessions.py`: CLI (`--season`, `--round`, `--session`, `--output`, `--force`, `--verbose`), pencocokan sesi Jolpica ↔ OpenF1 via `session_type` dan selisih waktu ±18 jam, skip inkremental `is_final = 1`, satu transaksi SQLite per sesi, exit code 0/1/2.
- `docs/SESSIONS_CONTRACT.md`: kontrak skema dan validasi `f1gstats-sessions.sqlite`.
- Tes offline: `tests/test_openf1_client.py`, `tests/test_sessions_validation.py`, `tests/test_fetch_sessions.py`.

## Catatan

- Musim **2026** di-fetch ulang bersih dari OpenF1 (tidak mengimpor cache proyek `FastF1` yang tercampur) dan disimpan permanen sebagai referensi *"2026 reference"* untuk musim **2027**.
- Tidak ada perhitungan analisis/strategi di sini: semua kalkulasi hidup sebagai fungsi murni TypeScript di `to-the-flag/engine/`.
