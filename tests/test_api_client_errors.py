"""The review app's API client tells a stopped API from a slow one and from a failing one (review item 19)."""

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
from api_client import ApiClient, ApiError  # noqa: E402


def _client(handler) -> ApiClient:  # type: ignore[no-untyped-def]
    return ApiClient("http://api.test", http=httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler)))


def _raise(exc: Exception):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc
    return handler


def test_only_a_refused_connection_says_to_start_the_api() -> None:
    with pytest.raises(ApiError) as e:
        _client(_raise(httpx.ConnectError("refused"))).runs()
    assert "specreview serve" in e.value.detail


def test_a_timeout_does_not_tell_the_user_to_start_the_api() -> None:
    with pytest.raises(ApiError) as e:
        _client(_raise(httpx.ReadTimeout("slow"))).runs()
    assert "specreview serve" not in e.value.detail and "did not answer in time" in e.value.detail


def test_a_dropped_connection_is_its_own_message() -> None:
    with pytest.raises(ApiError) as e:
        _client(_raise(httpx.RemoteProtocolError("dropped"))).runs()
    assert "specreview serve" not in e.value.detail and "RemoteProtocolError" in e.value.detail


def test_a_json_500_shows_its_request_id_and_a_plain_text_500_still_works() -> None:
    with pytest.raises(ApiError) as e:
        _client(lambda r: httpx.Response(500, json={"detail": "Internal error (X).", "request_id": "ab12cd34"})).runs()
    assert "ab12cd34" in e.value.detail
    with pytest.raises(ApiError) as e2:
        _client(lambda r: httpx.Response(500, text="Internal Server Error")).runs()
    assert e2.value.detail == "Internal Server Error"
