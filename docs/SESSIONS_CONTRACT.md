# Data Contract: `f1gstats-sessions.sqlite`

**Owner:** `F1GStats` (producer).
**Consumer:** `to-the-flag` (workspace *Weekend*, read-only). `LiveOverlay Studio` does **not** read this file.
**Rule:** additive changes only once consumers depend on a table. Never mix session lap-level data into `f1gstats.sqlite`.

`meta.schema_version`: `"1"` (Phase 12).

---

## 1. Sources & discovery

- Authoritative schedule (`round`, `race_name`, `circuit_id`, `circuit_name`, UTC session start times): **Jolpica** (`/{season}.json`).
- Session telemetry & timing (`drivers`, `laps`, `stints`, `pits`, `weather`, `race_control`, `session_results`, `starting_grid`): **OpenF1** (`https://api.openf1.org/v1`).
- Matching: each Jolpica session is matched to the OpenF1 session with the same canonical `session_type` (`FP1`, `FP2`, `FP3`, `Sprint Qualifying`, `Sprint`, `Qualifying`, `Race`) whose `date_start` is closest within **±18 hours**. Pre-season testing and cancelled/unscheduled OpenF1 meetings are automatically excluded.
- `starting_grid` is fetched **only** for `Qualifying` and `Sprint Qualifying` (where OpenF1 publishes it).

## 2. Tables

- `meta (key PRIMARY KEY, value)` — keys: `schema_version` (`"1"`), `last_fetched_at` (ISO 8601 UTC).
- `session_index`: `session_key PK, season, round, race_name, circuit_id, circuit_name, circuit_short_name, location, country_name, meeting_key, session_type, session_name, date_start, date_end, is_final, fetched_at`.
- `drivers`: `(session_key, driver_number) PK, season, driver_abbr, full_name, team_name, team_colour, country_code`.
- `laps`: `(session_key, driver_number, lap_number) PK, season, date_start, lap_duration, duration_sector_1, duration_sector_2, duration_sector_3, is_pit_out_lap, i1_speed, i2_speed, st_speed`.
- `stints`: `(session_key, driver_number, stint_number) PK, season, compound, lap_start, lap_end, tyre_age_at_start`.
- `pits`: `id PK, session_key, season, driver_number, lap_number, date, lane_duration, stop_duration`.
- `weather`: `id PK, session_key, season, date, air_temperature, track_temperature, humidity, pressure, rainfall, wind_direction, wind_speed`.
- `race_control`: `id PK, session_key, season, date, lap_number, driver_number, category, flag, scope, sector, qualifying_phase, message`.
- `session_results`: `(session_key, driver_number) PK, season, position, number_of_laps, points, dnf, dns, dsq, duration_sec, gap_to_leader, q1_sec, q2_sec, q3_sec`.
- `starting_grid`: `(session_key, driver_number) PK, season, position, lap_duration`.
- `data_health`: `id PK, season, session_key, checked_at, status, details_json`.

Indexes: `idx_session_index_season_round`, `idx_laps_session_drv`, `idx_stints_session`, `idx_pits_session`, `idx_rc_session`.

## 3. Write & incremental semantics

- **One explicit transaction per session:** `DELETE ... WHERE session_key = ?` then `INSERT` across all child tables, upsert `session_index`, update `meta`, insert `data_health`. Any error rolls back that session only.
- **Finality:** `is_final = 1` when `now_utc > date_end + 6h` (or `date_start + 8h` if `date_end` is null) **and** at least `drivers` or `laps` is non-empty.
- Final sessions are skipped automatically unless `--force` is passed.
- Future sessions (`date_start > now_utc`) are skipped.
- Live sessions restricted by OpenF1 (`401`/`403`) are logged as `[INFO]` and skipped without failing the run.

## 4. Validation (S1–S5, runs before writing each session)

| ID | Check | On failure |
|---|---|---|
| S1 | `drivers` non-empty when `laps` or `results` exist; at least 10 drivers on `Race`/`Qualifying` | fail / warn |
| S2 | `lap_number >= 1` and no duplicate `(driver_number, lap_number)`; warn if 0 laps on completed session or unknown `driver_number` | fail / warn |
| S3 | `stint_number >= 1`, `lap_start >= 1`, `lap_end >= lap_start`, no duplicate `(driver_number, stint_number)`; warn if overlapping stints for a driver. Zero-lap OpenF1 ghost stints (`lap_end == lap_start - 1`, e.g., red-flag tyre change before completing a lap) are dropped during normalization | fail / warn |
| S4 | `pits`: `lap_number >= 1`, non-negative `lane_duration` / `stop_duration` | fail |
| S5 | `session_results`: no duplicate `driver_number` | fail |

Overall status: `fail` if any fail, else `warn` if any warn, else `ok`.
On `fail`, session data tables are not touched; only `data_health` is recorded.

## 5. Exit codes

| Code | Meaning |
|---|---|
| 0 | All fetched sessions `ok` or `warn` (or skipped) |
| 1 | Unexpected error |
| 2 | One or more sessions failed validation (`data_health` recorded, bad data not written) |
