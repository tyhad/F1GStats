"""Tes offline untuk sessions_validation.py (aturan S1-S5)."""
from sessions_validation import validate_session_bundle


def _base_bundle():
    meta = {"session_type": "FP2", "is_final": 1}
    drivers = [{"driver_number": 1}, {"driver_number": 12}]
    laps = [
        {"driver_number": 1, "lap_number": 1},
        {"driver_number": 12, "lap_number": 1},
    ]
    stints = [
        {"driver_number": 1, "stint_number": 1, "lap_start": 1, "lap_end": 10},
        {"driver_number": 1, "stint_number": 2, "lap_start": 11, "lap_end": 20},
    ]
    pits = [{"driver_number": 1, "lap_number": 10, "lane_duration": 21.5, "stop_duration": 2.4}]
    results = [{"driver_number": 1}, {"driver_number": 12}]
    return meta, drivers, laps, stints, pits, [], [], results, []


def test_valid_bundle_is_ok():
    status, details = validate_session_bundle(*_base_bundle())
    assert status == "ok"
    assert [d["id"] for d in details] == ["S1", "S2", "S3", "S4", "S5"]
    assert all(d["status"] == "ok" for d in details)


def test_s1_empty_drivers_with_laps_fails():
    meta, _, laps, stints, pits, w, rc, results, grid = _base_bundle()
    status, details = validate_session_bundle(meta, [], laps, stints, pits, w, rc, results, grid)
    assert status == "fail"
    assert next(d for d in details if d["id"] == "S1")["status"] == "fail"


def test_s1_few_drivers_on_race_warns():
    meta, drivers, laps, stints, pits, w, rc, results, grid = _base_bundle()
    meta["session_type"] = "Race"
    status, details = validate_session_bundle(meta, drivers, laps, stints, pits, w, rc, results, grid)
    assert status == "warn"
    assert next(d for d in details if d["id"] == "S1")["status"] == "warn"


def test_s2_duplicate_lap_fails_and_empty_final_laps_warns():
    meta, drivers, laps, stints, pits, w, rc, results, grid = _base_bundle()
    status, details = validate_session_bundle(meta, drivers, laps + [laps[0]], stints, pits, w, rc, results, grid)
    assert status == "fail"
    assert next(d for d in details if d["id"] == "S2")["status"] == "fail"

    status2, details2 = validate_session_bundle(meta, drivers, [], stints, pits, w, rc, results, grid)
    assert status2 == "warn"
    assert next(d for d in details2 if d["id"] == "S2")["status"] == "warn"


def test_s2_unknown_driver_in_laps_warns():
    meta, drivers, laps, stints, pits, w, rc, results, grid = _base_bundle()
    laps = laps + [{"driver_number": 99, "lap_number": 1}]
    status, details = validate_session_bundle(meta, drivers, laps, stints, pits, w, rc, results, grid)
    assert status == "warn"
    assert next(d for d in details if d["id"] == "S2")["status"] == "warn"


def test_s3_invalid_stint_fails_and_overlap_warns():
    meta, drivers, laps, _, pits, w, rc, results, grid = _base_bundle()
    bad = [{"driver_number": 1, "stint_number": 1, "lap_start": 10, "lap_end": 5}]
    status, details = validate_session_bundle(meta, drivers, laps, bad, pits, w, rc, results, grid)
    assert status == "fail"
    assert next(d for d in details if d["id"] == "S3")["status"] == "fail"

    overlap = [
        {"driver_number": 1, "stint_number": 1, "lap_start": 1, "lap_end": 10},
        {"driver_number": 1, "stint_number": 2, "lap_start": 10, "lap_end": 20},
    ]
    status2, details2 = validate_session_bundle(meta, drivers, laps, overlap, pits, w, rc, results, grid)
    assert status2 == "warn"
    assert next(d for d in details2 if d["id"] == "S3")["status"] == "warn"


def test_s4_negative_pit_duration_fails():
    meta, drivers, laps, stints, _, w, rc, results, grid = _base_bundle()
    bad_pits = [{"driver_number": 1, "lap_number": 5, "lane_duration": -1.0, "stop_duration": 2.0}]
    status, details = validate_session_bundle(meta, drivers, laps, stints, bad_pits, w, rc, results, grid)
    assert status == "fail"
    assert next(d for d in details if d["id"] == "S4")["status"] == "fail"


def test_s5_duplicate_result_driver_fails():
    meta, drivers, laps, stints, pits, w, rc, results, grid = _base_bundle()
    status, details = validate_session_bundle(meta, drivers, laps, stints, pits, w, rc, results + [results[0]], grid)
    assert status == "fail"
    assert next(d for d in details if d["id"] == "S5")["status"] == "fail"
