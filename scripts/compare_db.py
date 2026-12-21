"""
Bandingkan dua file f1gstats.sqlite baris per baris (verifikasi paritas Phase 11).

Kolom volatile (`meta.last_fetched_at`, `data_health.checked_at`, dan kolom
autoincrement `id`) diabaikan. Keluar dengan exit code 1 bila ada perbedaan pada
tabel strict (`driver_standings`, `constructor_standings`, `starting_grid`,
`race_results`, `qualifying_results`).

Penggunaan:
    python scripts/compare_db.py <old_db> <new_db>
"""

from __future__ import annotations

import sqlite3
import sys

STRICT_TABLES = (
    "driver_standings",
    "constructor_standings",
    "starting_grid",
    "race_results",
    "qualifying_results",
)
SCHEDULE_TABLES = ("sessions", "schedule_full")
OTHER_TABLES = ("meta", "data_health")
ALL_TABLES = STRICT_TABLES + SCHEDULE_TABLES + OTHER_TABLES


def _load_table(conn: sqlite3.Connection, table: str) -> tuple[list[str], list[tuple]]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not exists:
        return [], []
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall() if r[1] != "id"]
    if not cols:
        return [], []
    col_sql = ", ".join(cols)
    rows = conn.execute(f"SELECT {col_sql} FROM {table}").fetchall()
    return cols, rows


def _filter_rows(table: str, cols: list[str], rows: list[tuple]) -> list[tuple]:
    if table == "meta":
        key_idx = cols.index("key")
        return [r for r in rows if r[key_idx] != "last_fetched_at"]
    if table == "data_health":
        drop = {i for i, c in enumerate(cols) if c in ("checked_at",)}
        return [tuple(v for i, v in enumerate(r) if i not in drop) for r in rows]
    return rows


def _sort_key(row: tuple) -> tuple:
    return tuple("" if v is None else str(v) for v in row)


def compare_databases(old_path: str, new_path: str) -> int:
    old_conn = sqlite3.connect(old_path)
    new_conn = sqlite3.connect(new_path)
    strict_failed = False

    try:
        for table in ALL_TABLES:
            old_cols, old_rows = _load_table(old_conn, table)
            new_cols, new_rows = _load_table(new_conn, table)
            if old_cols != new_cols:
                print(f"[DIFF] {table}: columns old={old_cols} vs new={new_cols}")
                if table in STRICT_TABLES:
                    strict_failed = True
                continue

            old_norm = sorted(_filter_rows(table, old_cols, old_rows), key=_sort_key)
            new_norm = sorted(_filter_rows(table, new_cols, new_rows), key=_sort_key)

            if old_norm == new_norm:
                print(f"[OK]   {table}: {len(new_norm)} rows identical")
                continue

            old_set = set(old_norm)
            new_set = set(new_norm)
            removed = sorted(old_set - new_set, key=_sort_key)
            added = sorted(new_set - old_set, key=_sort_key)
            tag = "FAIL" if table in STRICT_TABLES else "DIFF"
            print(f"[{tag}] {table}: old={len(old_norm)} new={len(new_norm)} (-{len(removed)} / +{len(added)})")
            for r in removed[:10]:
                print(f"       - {r}")
            for r in added[:10]:
                print(f"       + {r}")
            if table in STRICT_TABLES:
                strict_failed = True
    finally:
        old_conn.close()
        new_conn.close()

    return 1 if strict_failed else 0


def main() -> None:
    if len(sys.argv) != 3:
        print("Usage: python scripts/compare_db.py <old_db> <new_db>", file=sys.stderr)
        sys.exit(2)
    sys.exit(compare_databases(sys.argv[1], sys.argv[2]))


if __name__ == "__main__":
    main()
