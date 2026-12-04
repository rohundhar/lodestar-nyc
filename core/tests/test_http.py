"""The shared HTTP policy: 20s timeout, 3 tries, backoff on 429/5xx/timeouts."""

from __future__ import annotations

import httpx
import pytest
import respx

from rentsearch.tools import http
from rentsearch.tools.http import HttpError, get_json, post_json

URL = "https://example.test/api"


@pytest.fixture(autouse=True)
def _instant_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)


@respx.mock
async def test_returns_parsed_json():
    respx.get(URL).mock(return_value=httpx.Response(200, json={"ok": True}))
    assert await get_json(URL) == {"ok": True}


@respx.mock
async def test_retries_a_429_then_succeeds():
    route = respx.get(URL).mock(
        side_effect=[
            httpx.Response(429, text="slow down"),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    assert await get_json(URL) == {"ok": True}
    assert route.call_count == 2


@respx.mock
async def test_retries_a_500_then_succeeds():
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"n": 1})]
    )
    assert await get_json(URL) == {"n": 1}
    assert route.call_count == 2


@respx.mock
async def test_gives_up_after_three_attempts():
    route = respx.get(URL).mock(return_value=httpx.Response(500, text="boom"))
    with pytest.raises(HttpError) as exc:
        await get_json(URL)
    assert route.call_count == 3
    assert exc.value.retryable is True
    assert exc.value.status == 500


@respx.mock
async def test_a_timeout_is_retried():
    route = respx.get(URL).mock(
        side_effect=[httpx.TimeoutException("too slow"), httpx.Response(200, json={})]
    )
    assert await get_json(URL) == {}
    assert route.call_count == 2


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_other_4xx_is_not_retried(status: int):
    """These become ScanError(retryable=False); retrying them only burns quota."""
    route = respx.get(URL).mock(return_value=httpx.Response(status, text="nope"))
    with pytest.raises(HttpError) as exc:
        await get_json(URL)
    assert route.call_count == 1
    assert exc.value.retryable is False
    assert exc.value.status == status


@respx.mock
async def test_a_non_json_body_is_a_clear_error():
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(HttpError, match="non-JSON"):
        await get_json(URL)


@respx.mock
async def test_an_empty_body_is_an_empty_dict():
    respx.get(URL).mock(return_value=httpx.Response(204))
    assert await get_json(URL) == {}


@respx.mock
async def test_post_sends_its_json_body_and_headers():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": 1}))
    await post_json(URL, json={"a": 1}, headers={"X-Goog-FieldMask": "routes.duration"})
    request = route.calls[0].request
    assert request.headers["X-Goog-FieldMask"] == "routes.duration"
    assert b'"a"' in request.content


@respx.mock
async def test_the_timeout_default_matches_the_spec():
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={}))
    await get_json(URL)
    assert route.calls[0].request.extensions["timeout"]["connect"] == 20.0
