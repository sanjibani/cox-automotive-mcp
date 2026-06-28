"""Async HTTP client for CoxAutomotive.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.

Fill in the auth section below based on your SaaS — OAuth 2 client_credentials,
authorization-code, API key, two-key (developer + customer), etc.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    CoxAutomotiveAPIError,
    CoxAutomotiveAuthError,
    CoxAutomotiveConnectionError,
    CoxAutomotiveError,
    CoxAutomotiveNotFoundError,
    CoxAutomotiveRateLimitError,
)


log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.example.com"
DEFAULT_TIMEOUT = 30.0
API_PATH_PREFIX = "/api/v1"

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status → exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.
#
# Customize per SaaS: replace `_msg_auth_403` body, etc. Add or remove rows
# to match the upstream API's failure surface.


from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"CoxAutomotive resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"CoxAutomotive rejected the request (HTTP {r.status_code}). "
        "Check your credentials and scopes."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "CoxAutomotive rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"CoxAutomotive server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[CoxAutomotiveError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, CoxAutomotiveNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), CoxAutomotiveAuthError, _msg_auth),
    (lambda c: c == 429, CoxAutomotiveRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, CoxAutomotiveAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2 ** attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class CoxAutomotiveClient:
    """Async client for CoxAutomotive's REST API.

    Replace the ``__init__`` parameters with whatever auth scheme your SaaS
    uses (OAuth 2 client_credentials, OAuth 2 authorization-code, API key,
    two-key developer+customer, bearer token, etc.).
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_key = api_key or os.environ.get("COX_AUTO_API_KEY")

        if not api_key:
            raise CoxAutomotiveAuthError(
                "CoxAutomotive credentials missing. Set COX_AUTO_API_KEY."
            )

        assert api_key is not None
        self._api_key: str = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"cox_automotive_mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> CoxAutomotiveClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL with regular params."""
        if not params:
            return f"{API_PATH_PREFIX}{path}"
        # Drop None values; urlencode handles the rest.
        clean = {k: str(v) for k, v in params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"{API_PATH_PREFIX}{path}?{query}" if query else f"{API_PATH_PREFIX}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors."""
        url_path = self._build_url(path, params)
        full_url = f"{self._base_url}{url_path}"

        last_exc: CoxAutomotiveError | None = None
        for attempt in range(self._max_retries + 1):
            headers = {"Authorization": f"Bearer {self._api_key}"}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(
                    method, full_url, json=json, headers=headers
                )
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise CoxAutomotiveConnectionError(
                    f"Network failure calling CoxAutomotive {method} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except CoxAutomotiveRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (CoxAutomotiveAPIError, CoxAutomotiveAuthError,
                    CoxAutomotiveNotFoundError):
                raise
            except CoxAutomotiveError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is CoxAutomotiveRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise CoxAutomotiveAPIError(
            f"CoxAutomotive returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods ---------------------------------------------------
    #
    # Add one method per API endpoint, grouped by resource. Pattern:
    #   async def find_<resources>(self, ...) -> Any
    #   async def get_<resource>(self, id: int) -> Any
    #   async def create_<resource>(self, ...) -> Any
    #   async def update_<resource>(self, id: int, ...) -> Any
    #
    # For list endpoints that may have many pages, add an iter_<resources>()
    # async generator that auto-paginates — see practicepanther_mcp.client for
    # the canonical _iter_pages helper pattern.
