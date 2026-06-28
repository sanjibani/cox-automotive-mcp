"""Async HTTP client for CoxAutomotive.

Cox Automotive is the umbrella for the auto-dealership ecosystem: Dealer.com
(websites + digital marketing), vAuto (inventory + pricing), Dealertrack
(DMS + financing), VinSolutions (CRM), and more. This client targets the
publicly documented `Dealer Developer Portal` API surface at
https://developer.inv.dealer.com — covering the Accounts, Incentives, and
Inventory API groups. Other Cox Automotive brands (vAuto, Dealertrack) have
additional partner-gated APIs that can be added as their surface becomes
publicly documented.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
- **Pagination** as an async iterator that auto-walks ``page``/``page_size``
  style cursors.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from collections.abc import AsyncIterator
from typing import Any, cast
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

# Public Cox Automotive / Dealer Developer Portal API base.
# Override via COX_AUTO_BASE_URL for partner-gated environments (sandbox, EU, etc.).
DEFAULT_BASE_URL = "https://api.dealer.com"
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

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


# --- HTTP status → exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.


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
        "Check COX_AUTO_API_KEY and that your account has access to the API."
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
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class CoxAutomotiveClient:
    """Async client for Cox Automotive's dealer-facing REST API.

    Auth: API key (passed in the ``apikey`` header). The Mashery-backed
    Cox Automotive API uses header-based API keys. Get yours by registering
    at https://developer.inv.dealer.com (My Account → Register).
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_key = api_key or os.environ.get("COX_AUTO_API_KEY")
        base_url = base_url or os.environ.get("COX_AUTO_BASE_URL") or DEFAULT_BASE_URL

        if not api_key:
            raise CoxAutomotiveAuthError("CoxAutomotive credentials missing. Set COX_AUTO_API_KEY.")

        assert api_key is not None
        self._api_key: str = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        keepalive_limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=limits,
            limits=keepalive_limits,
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
            headers = {"apikey": self._api_key}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(method, full_url, json=json, headers=headers)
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
            except (CoxAutomotiveAPIError, CoxAutomotiveAuthError, CoxAutomotiveNotFoundError):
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
        """Map a non-2xx response to the most specific typed exception."""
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

    # --- Pagination helpers ---------------------------------------------------

    async def _iter_pages(
        self,
        path: str,
        *,
        page_param: str = "page",
        page_size_param: str = "pageSize",
        page_size: int = DEFAULT_PAGE_SIZE,
        result_key: str = "items",
        base_params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield one page at a time, walking ``page`` from 1 until short page.

        The Cox Automotive API uses a cursor-free, page-number style pagination.
        We yield each page dict (the full response object, which includes the
        ``items`` list and any envelope metadata). Callers that want a flat
        list should collect or chain through ``_collect``.
        """
        page = 1
        base_params = dict(base_params or {})
        while True:
            params = dict(base_params)
            params[page_param] = page
            params[page_size_param] = min(page_size, MAX_PAGE_SIZE)
            data = await self._request("GET", path, params=params)
            if not isinstance(data, dict):
                # Unexpected envelope shape — yield as a single page so the
                # caller can still surface it.
                yield {"items": data if isinstance(data, list) else [data]}
                return
            yield data
            items = data.get(result_key, [])
            if not isinstance(items, list) or len(items) < page_size:
                return
            page += 1

    async def _collect(
        self,
        path: str,
        *,
        result_key: str = "items",
        page_size: int = DEFAULT_PAGE_SIZE,
        base_params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-paginate and return a flat list of all items across pages."""
        out: list[dict[str, Any]] = []
        async for page in self._iter_pages(
            path,
            result_key=result_key,
            page_size=page_size,
            base_params=base_params,
        ):
            items = page.get(result_key, [])
            if isinstance(items, list):
                out.extend(items)
        return out

    # ============================================================================
    # Accounts — dealer account info
    # ============================================================================

    async def list_accounts(
        self,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        """List dealer accounts the API key has access to.

        Returns the page envelope (items, total, page, pageSize). For the
        flat list across all pages, see ``iter_accounts``.
        """
        return cast(
            dict[str, Any],
            await self._request(
                "GET",
                "/accounts",
                params={"page": page, "pageSize": min(page_size, MAX_PAGE_SIZE)},
            ),
        )

    async def iter_accounts(self) -> AsyncIterator[dict[str, Any]]:
        """Yield one dealer account dict at a time, auto-paginating."""
        async for page in self._iter_pages("/accounts", result_key="items"):
            for item in page.get("items", []):
                yield item

    async def get_account(self, account_id: int | str) -> dict[str, Any]:
        """Fetch one dealer account by id."""
        return cast(dict[str, Any], await self._request("GET", f"/accounts/{account_id}"))

    # ============================================================================
    # Incentives — manufacturer offers, rebates, finance deals
    # ============================================================================

    async def list_incentives(
        self,
        account_id: int | str,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        """List incentives (rebates, finance offers) available for an account."""
        return cast(
            dict[str, Any],
            await self._request(
                "GET",
                f"/accounts/{account_id}/incentives",
                params={"page": page, "pageSize": min(page_size, MAX_PAGE_SIZE)},
            ),
        )

    async def iter_incentives(self, account_id: int | str) -> AsyncIterator[dict[str, Any]]:
        """Yield one incentive at a time, auto-paginating."""
        async for page in self._iter_pages(
            f"/accounts/{account_id}/incentives", result_key="items"
        ):
            for item in page.get("items", []):
                yield item

    async def get_incentive(self, account_id: int | str, incentive_id: int | str) -> dict[str, Any]:
        """Fetch one incentive by id within an account."""
        return cast(
            dict[str, Any],
            await self._request("GET", f"/accounts/{account_id}/incentives/{incentive_id}"),
        )

    async def search_incentives(
        self,
        account_id: int | str,
        *,
        make: str | None = None,
        model: str | None = None,
        year: int | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """Search incentives by vehicle make/model/year for an account."""
        params: dict[str, Any] = {}
        if make is not None:
            params["make"] = make
        if model is not None:
            params["model"] = model
        if year is not None:
            params["year"] = year
        return await self._collect(
            f"/accounts/{account_id}/incentives",
            result_key="items",
            page_size=page_size,
            base_params=params,
        )

    # ============================================================================
    # Inventory — vehicle listings for a dealer account
    # ============================================================================

    async def list_inventory(
        self,
        account_id: int | str,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        """List vehicles in a dealer's inventory."""
        return cast(
            dict[str, Any],
            await self._request(
                "GET",
                f"/accounts/{account_id}/inventory",
                params={"page": page, "pageSize": min(page_size, MAX_PAGE_SIZE)},
            ),
        )

    async def iter_inventory(self, account_id: int | str) -> AsyncIterator[dict[str, Any]]:
        """Yield one vehicle listing at a time, auto-paginating."""
        async for page in self._iter_pages(f"/accounts/{account_id}/inventory", result_key="items"):
            for item in page.get("items", []):
                yield item

    async def get_vehicle(self, vehicle_id: int | str) -> dict[str, Any]:
        """Fetch one vehicle listing by id."""
        return cast(dict[str, Any], await self._request("GET", f"/inventory/{vehicle_id}"))

    async def create_vehicle(
        self,
        account_id: int | str,
        *,
        vin: str,
        make: str,
        model: str,
        year: int,
        mileage: int,
        price: int | float,
        stock_number: str | None = None,
        **extras: Any,
    ) -> dict[str, Any]:
        """Add a new vehicle to a dealer's inventory.

        ``price`` is in USD cents (integer) per common API conventions — pass
        the whole-dollar amount as ``price_cents`` if your upstream expects
        that, or use ``**extras`` for any extra fields the API supports.
        """
        body: dict[str, Any] = {
            "vin": vin,
            "make": make,
            "model": model,
            "year": year,
            "mileage": mileage,
            "price": price,
        }
        if stock_number is not None:
            body["stockNumber"] = stock_number
        body.update(extras)
        return cast(
            dict[str, Any],
            await self._request(
                "POST",
                f"/accounts/{account_id}/inventory",
                json=body,
            ),
        )

    async def update_vehicle(
        self,
        vehicle_id: int | str,
        **fields: Any,
    ) -> dict[str, Any]:
        """Update one or more fields on an existing vehicle listing.

        Only pass the fields you want to change. Unknown fields raise 400.
        """
        if not fields:
            raise CoxAutomotiveAPIError("update_vehicle requires at least one field to change")
        return cast(
            dict[str, Any],
            await self._request(
                "PATCH",
                f"/inventory/{vehicle_id}",
                json=fields,
            ),
        )

    async def delete_vehicle(self, vehicle_id: int | str) -> None:
        """Remove a vehicle from inventory."""
        await self._request("DELETE", f"/inventory/{vehicle_id}")

    async def search_inventory(
        self,
        account_id: int | str,
        *,
        make: str | None = None,
        model: str | None = None,
        year: int | None = None,
        min_price: int | float | None = None,
        max_price: int | float | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """Search a dealer's inventory by make/model/year/price range."""
        params: dict[str, Any] = {}
        if make is not None:
            params["make"] = make
        if model is not None:
            params["model"] = model
        if year is not None:
            params["year"] = year
        if min_price is not None:
            params["minPrice"] = min_price
        if max_price is not None:
            params["maxPrice"] = max_price
        return await self._collect(
            f"/accounts/{account_id}/inventory",
            result_key="items",
            page_size=page_size,
            base_params=params,
        )
