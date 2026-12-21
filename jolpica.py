"""
Jolpica (Ergast-compatible) REST API client.

Pure Python + requests (tanpa fastf1, pandas, atau numpy).
Menangani pagination otomatis (Jolpica membatasi 100 baris per respons dan
diam-diam memotong parameter limit > 100), User-Agent yang jelas, pacing, dan
retry backoff untuk HTTP 429/5xx.
"""

from __future__ import annotations

import time
from typing import Iterator

import requests

JOLPICA_BASE_URL = "https://api.jolpi.ca/ergast/f1"
DEFAULT_USER_AGENT = "F1GStats/1.1 (+https://github.com/tyhad/F1GStats)"
_RETRYABLE_STATUSES = (429, 500, 502, 503, 504)


def _retry_after_seconds(resp: requests.Response, fallback: float) -> float:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return fallback
    try:
        value = float(raw.strip())
    except ValueError:
        return fallback
    return max(0.0, value)


class JolpicaClient:
    """Minimal HTTP client untuk endpoint Jolpica/Ergast F1 API."""

    def __init__(
        self,
        base_url: str = JOLPICA_BASE_URL,
        timeout: int = 20,
        min_interval: float = 0.25,
        max_retries: int = 4,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.user_agent = user_agent
        self._last_request_ts = 0.0

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request_ts = time.monotonic()

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"User-Agent": self.user_agent}
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self._pace()
            resp = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            if resp.status_code in _RETRYABLE_STATUSES and attempt < self.max_retries:
                backoff = _retry_after_seconds(resp, 0.8 * (2 ** attempt))
                time.sleep(backoff)
                continue
            try:
                resp.raise_for_status()
            except Exception as exc:
                last_exc = exc
                raise
            data = resp.json()
            if not isinstance(data, dict) or "MRData" not in data:
                raise ValueError(f"Jawaban Jolpica untuk '{path}' tidak memiliki objek MRData")
            return data

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Gagal mengambil '{path}' dari Jolpica")

    def iter_pages(self, path: str, page_limit: int = 100) -> Iterator[dict]:
        """Yield objek MRData untuk semua halaman hingga `total` tercapai."""
        offset = 0
        while True:
            payload = self._get(path, params={"limit": page_limit, "offset": offset})
            mrdata = payload["MRData"]
            yield mrdata

            total = int(mrdata.get("total", 0) or 0)
            limit = int(mrdata.get("limit", page_limit) or 0)
            if total <= 0 or limit <= 0 or offset + limit >= total:
                return
            offset += limit

    def _collect_races(self, path: str, page_limit: int = 100) -> tuple[list[dict], int]:
        races: list[dict] = []
        expected_total: int | None = None
        for mrdata in self.iter_pages(path, page_limit=page_limit):
            if expected_total is None:
                expected_total = int(mrdata.get("total", 0) or 0)
            table = mrdata.get("RaceTable") or {}
            page_races = table.get("Races") or []
            if isinstance(page_races, list):
                races.extend(page_races)
        return races, int(expected_total or 0)

    def get_schedule(self, season: int) -> list[dict]:
        races, _ = self._collect_races(f"{season}.json", page_limit=100)
        return races

    def get_race_results(self, season: int) -> tuple[list[dict], int]:
        return self._collect_races(f"{season}/results.json", page_limit=100)

    def get_sprint_results(self, season: int) -> tuple[list[dict], int]:
        return self._collect_races(f"{season}/sprint.json", page_limit=100)

    def get_qualifying_results(self, season: int, round_no: int | None = None) -> tuple[list[dict], int]:
        path = f"{season}/{round_no}/qualifying.json" if round_no is not None else f"{season}/qualifying.json"
        return self._collect_races(path, page_limit=100)

    def get_driver_standings(self, season: int) -> list[dict]:
        mrdata = self._get(f"{season}/driverstandings.json", params={"limit": 100})["MRData"]
        lists = (mrdata.get("StandingsTable") or {}).get("StandingsLists") or []
        if not lists:
            return []
        return lists[0].get("DriverStandings") or []

    def get_constructor_standings(self, season: int) -> list[dict]:
        mrdata = self._get(f"{season}/constructorstandings.json", params={"limit": 100})["MRData"]
        lists = (mrdata.get("StandingsTable") or {}).get("StandingsLists") or []
        if not lists:
            return []
        return lists[0].get("ConstructorStandings") or []
