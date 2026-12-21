"""Tes offline untuk openf1.py (OpenF1Client)."""
import json
from unittest.mock import patch

import pytest
import requests

from openf1 import OpenF1Client, OpenF1NotFound, OpenF1RestrictedError


def _resp(status=200, data=None, headers=None):
    r = requests.Response()
    r.status_code = status
    r.url = "https://api.openf1.org/v1/test"
    if headers:
        r.headers.update(headers)
    r._content = json.dumps(data if data is not None else []).encode()
    return r


def test_get_returns_list_on_200():
    client = OpenF1Client(min_interval=0)
    with patch("openf1.requests.get", return_value=_resp(200, [{"session_key": 1}])):
        assert client.get("sessions", {"year": 2026}) == [{"session_key": 1}]


def test_get_404_raises_not_found_and_optional_returns_empty():
    client = OpenF1Client(min_interval=0)
    with patch("openf1.requests.get", return_value=_resp(404, {"detail": "No results"})):
        with pytest.raises(OpenF1NotFound):
            client.get("starting_grid", {"session_key": 1})
    with patch("openf1.requests.get", return_value=_resp(404, {"detail": "No results"})):
        assert client.get_optional("starting_grid", {"session_key": 1}) == []


@pytest.mark.parametrize("code", [401, 403])
def test_restricted_status_raises_restricted_error(code):
    client = OpenF1Client(min_interval=0)
    with patch("openf1.requests.get", return_value=_resp(code, {"detail": "auth"})):
        with pytest.raises(OpenF1RestrictedError):
            client.get("laps", {"session_key": 1})


def test_retries_on_429_and_503_then_succeeds():
    seq = [_resp(429, headers={"Retry-After": "0"}), _resp(503, {}), _resp(200, [{"ok": True}])]
    client = OpenF1Client(min_interval=0, max_retries=3)
    with patch("openf1.requests.get", side_effect=seq) as mock_get, patch("openf1.time.sleep"):
        assert client.get("laps", {"session_key": 1}) == [{"ok": True}]
    assert mock_get.call_count == 3


def test_non_list_json_raises_value_error():
    client = OpenF1Client(min_interval=0)
    with patch("openf1.requests.get", return_value=_resp(200, {"not": "a list"})):
        with pytest.raises(ValueError):
            client.get("laps", {"session_key": 1})
