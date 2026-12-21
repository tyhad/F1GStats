"""
Validasi murni untuk satu bundle sesi OpenF1 (S1-S5, sesuai docs/SESSIONS_CONTRACT.md).

Tidak mengimpor requests, sqlite3, atau modul jaringan lain.
"""

from __future__ import annotations


def _overall_status(details: list[dict]) -> str:
    statuses = {d["status"] for d in details}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "ok"


def validate_session_bundle(
    session_meta: dict,
    drivers: list[dict],
    laps: list[dict],
    stints: list[dict],
    pits: list[dict],
    weather: list[dict],
    race_control: list[dict],
    results: list[dict],
    starting_grid: list[dict],
) -> tuple[str, list[dict]]:
    """
    Validasi satu sesi sebelum ditulis ke f1gstats-sessions.sqlite.
    Return (overall_status, details) dengan overall_status in {"ok", "warn", "fail"}.
    """
    details: list[dict] = []
    session_type = str(session_meta.get("session_type") or "")
    driver_numbers = {d["driver_number"] for d in drivers}

    # S1: drivers
    if not drivers and (laps or results):
        details.append({
            "id": "S1",
            "status": "fail",
            "message": "drivers kosong padahal laps atau session_results ada.",
        })
    elif session_type in ("Race", "Qualifying") and len(drivers) < 10:
        details.append({
            "id": "S1",
            "status": "warn",
            "message": f"Jumlah driver ({len(drivers)}) kurang dari 10 pada sesi {session_type}.",
        })
    else:
        details.append({
            "id": "S1",
            "status": "ok",
            "message": f"{len(drivers)} driver valid.",
        })

    # S2: laps
    seen_laps: set[tuple[int, int]] = set()
    dup_laps = 0
    invalid_lap_no = 0
    unknown_lap_drvs: set[int] = set()
    for lp in laps:
        dn = lp["driver_number"]
        ln = lp["lap_number"]
        if ln < 1:
            invalid_lap_no += 1
        key = (dn, ln)
        if key in seen_laps:
            dup_laps += 1
        else:
            seen_laps.add(key)
        if driver_numbers and dn not in driver_numbers:
            unknown_lap_drvs.add(dn)

    if invalid_lap_no or dup_laps:
        details.append({
            "id": "S2",
            "status": "fail",
            "message": f"laps tidak valid: lap_number<1={invalid_lap_no}, duplikat={dup_laps}.",
        })
    elif not laps and session_meta.get("is_final"):
        details.append({
            "id": "S2",
            "status": "warn",
            "message": "Sesi final tidak memiliki data laps.",
        })
    elif unknown_lap_drvs:
        details.append({
            "id": "S2",
            "status": "warn",
            "message": f"laps menyebut driver_number yang tidak ada di drivers: {sorted(unknown_lap_drvs)}.",
        })
    else:
        details.append({
            "id": "S2",
            "status": "ok",
            "message": f"{len(laps)} laps valid.",
        })

    # S3: stints
    seen_stints: set[tuple[int, int]] = set()
    stint_errors = 0
    stints_by_drv: dict[int, list[dict]] = {}
    for st in stints:
        dn = st["driver_number"]
        sn = st["stint_number"]
        ls = st["lap_start"]
        le = st["lap_end"]
        key = (dn, sn)
        if sn < 1 or ls < 1 or le < ls or key in seen_stints:
            stint_errors += 1
        else:
            seen_stints.add(key)
            stints_by_drv.setdefault(dn, []).append(st)

    overlaps = 0
    for drv_stints in stints_by_drv.values():
        ordered = sorted(drv_stints, key=lambda x: x["stint_number"])
        for prev, curr in zip(ordered, ordered[1:]):
            if curr["lap_start"] <= prev["lap_end"]:
                overlaps += 1

    if stint_errors:
        details.append({
            "id": "S3",
            "status": "fail",
            "message": f"{stint_errors} baris stints tidak valid atau duplikat.",
        })
    elif overlaps:
        details.append({
            "id": "S3",
            "status": "warn",
            "message": f"{overlaps} pasangan stints tumpang tindih.",
        })
    else:
        details.append({
            "id": "S3",
            "status": "ok",
            "message": f"{len(stints)} stints valid.",
        })

    # S4: pits
    pit_errors = 0
    for p in pits:
        if p["lap_number"] < 1:
            pit_errors += 1
            continue
        lane = p.get("lane_duration")
        stop = p.get("stop_duration")
        if (lane is not None and lane < 0) or (stop is not None and stop < 0):
            pit_errors += 1

    if pit_errors:
        details.append({
            "id": "S4",
            "status": "fail",
            "message": f"{pit_errors} baris pits tidak valid (lap_number<1 atau durasi negatif).",
        })
    else:
        details.append({
            "id": "S4",
            "status": "ok",
            "message": f"{len(pits)} pits valid.",
        })

    # S5: session_results
    seen_res: set[int] = set()
    dup_res = 0
    for r in results:
        dn = r["driver_number"]
        if dn in seen_res:
            dup_res += 1
        else:
            seen_res.add(dn)

    if dup_res:
        details.append({
            "id": "S5",
            "status": "fail",
            "message": f"{dup_res} baris session_results memiliki driver_number duplikat.",
        })
    else:
        details.append({
            "id": "S5",
            "status": "ok",
            "message": f"{len(results)} session_results valid.",
        })

    return _overall_status(details), details
