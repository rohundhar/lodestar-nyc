"""One HTTP policy for every live API.

Technical Spec, "Failure handling": 20 s timeout; 3 tries with exponential backoff on
429, 5xx and timeouts. Any other 4xx becomes a non-retryable error, which the calling
scan turns into ScanError(retryable=False).

A fresh AsyncClient per request keeps the volume here (tens of calls per run) simple and
lets respx intercept in tests without any client lifecycle to manage.
"""

from __future__ import annotations

from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

TIMEOUT_S = 20.0
MAX_ATTEMPTS = 3
BACKOFF_MULTIPLIER = 0.5  # tests set this to 0 to keep retries instant
BACKOFF_MAX_S = 8.0
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class HttpError(Exception):
    """A request that failed after the retry policy was applied."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, HttpError):
        return exc.retryable
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


async def _send(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            response = await client.request(
                method, url, params=params, json=json, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise HttpError(f"timeout after {timeout}s: {url}", retryable=True) from exc

    if response.status_code >= 400:
        retryable = response.status_code in RETRYABLE_STATUS
        raise HttpError(
            f"HTTP {response.status_code} from {url}: {response.text[:200]}",
            status=response.status_code,
            retryable=retryable,
        )
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise HttpError(f"non-JSON response from {url}", retryable=False) from exc


async def request_json(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    """Send a request under the retry policy and return its parsed JSON body."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=wait_exponential(multiplier=BACKOFF_MULTIPLIER, max=BACKOFF_MAX_S),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    ):
        with attempt:
            return await _send(method, url, **kwargs)
    raise AssertionError("unreachable")  # pragma: no cover


async def get_json(url: str, **kwargs: Any) -> dict[str, Any]:
    return await request_json("GET", url, **kwargs)


async def _fetch(url: str, timeout: float, headers: dict[str, str] | None) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        try:
            response = await client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            raise HttpError(f"timeout after {timeout}s: {url}", retryable=True) from exc
    if response.status_code >= 400:
        raise HttpError(
            f"HTTP {response.status_code} from {url}",
            status=response.status_code,
            retryable=response.status_code in RETRYABLE_STATUS,
        )
    return response


async def get_bytes(
    url: str, timeout: float = 120.0, headers: dict[str, str] | None = None
) -> bytes:
    """Download a file under the retry policy. A longer default timeout: these are PDFs."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=wait_exponential(multiplier=BACKOFF_MULTIPLIER, max=BACKOFF_MAX_S),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    ):
        with attempt:
            return (await _fetch(url, timeout, headers)).content
    raise AssertionError("unreachable")  # pragma: no cover


async def get_text(
    url: str, timeout: float = TIMEOUT_S, headers: dict[str, str] | None = None
) -> str:
    """Download a page as text, for the rare case of having to read one."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=wait_exponential(multiplier=BACKOFF_MULTIPLIER, max=BACKOFF_MAX_S),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    ):
        with attempt:
            return (await _fetch(url, timeout, headers)).text
    raise AssertionError("unreachable")  # pragma: no cover


async def post_json(url: str, **kwargs: Any) -> dict[str, Any]:
    return await request_json("POST", url, **kwargs)
