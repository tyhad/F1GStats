"""
OpenF1 REST API client (pure Python + requests).

Menyediakan pacing (default 0.35s antar request), retry backoff pada HTTP 429/5xx,
dan pemisahan jelas antara:
- 404 -> OpenF1NotFound (data belum terbit; normal)
- 401/403 -> OpenF1RestrictedError (sesi live terkunci tier berbayar)
- error HTTP/jaringan/JSON lain -> exception biasa
"""

from __future__ import annotations

import time

import requests

OPENF1_BASE_URL = "https://api.openf1.org/v1"
_RETRYABLE_STATUSES = (429, 500, 502, 503, 504)


class OpenF1NotFound(Exception):
    """OpenF1 menjawab 404 (data belum dipublikasikan)."""


class OpenF1RestrictedError(Exception):
    """OpenF1 menjawab 401/403 (sesi live dibatasi untuk tier terautentikasi)."""


def _retry_after_seconds(resp: requests.Response, fallback: float) -> float:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return fallback
    try:
        value = float(raw.strip())
    except ValueError:
        return fallback
    return max(0.0, value)


class OpenF1Client:
    """Klien HTTP ringan untuk OpenF1 v1 REST API."""

    def __init__(
        self,
        base_url: str = OPENF1_BASE_URL,
        timeout: int = 20,
        min_interval: float = 0.35,
        max_retries: int = 3,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._last_request_ts = 0.0

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request_ts = time.monotonic()

    def get(self, endpoint: str, params: dict | None = None) -> list[dict]:
        """GET endpoint OpenF1 dan kembalikan list JSON."""
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        for attempt in range(self.max_retries + 1):
            self._pace()
            resp = requests.get(url, params=params, timeout=self.timeout)
            if resp.status_code == 404:
                raise OpenF1NotFound(f"OpenF1 menjawab 404 untuk '{endpoint}'")
            if resp.status_code in (401, 403):
                raise OpenF1RestrictedError(
                    f"OpenF1 menjawab {resp.status_code} untuk '{endpoint}' "
                    "(sesi live dibatasi; data terbuka setelah sesi selesai)."
                )
            if resp.status_code in _RETRYABLE_STATUSES and attempt < self.max_retries:
                backoff = _retry_after_seconds(resp, 0.8 * (2 ** attempt))
                time.sleep(backoff)
                continue
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                raise ValueError(f"Jawaban OpenF1 untuk '{endpoint}' bukan daftar ({type(data).__name__})")
            return data
        raise RuntimeError(f"Gagal mengambil '{endpoint}' dari OpenF1")

    def get_optional(self, endpoint: str, params: dict | None = None) -> list[dict]:
        """Sama seperti `get`, tetapi 404 dikembalikan sebagai list kosong."""
        try:
            return self.get(endpoint, params=params)
        except OpenF1NotFound:
            return []
