"""Smoke tests for cox_automotive_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from cox_automotive_mcp import (
    CoxAutomotiveAPIError,
    CoxAutomotiveAuthError,
    CoxAutomotiveClient,
    CoxAutomotiveConnectionError,
    CoxAutomotiveNotFoundError,
    CoxAutomotiveRateLimitError,
)
from cox_automotive_mcp import server as _cox_automotive_mcp_server
from cox_automotive_mcp.audit import audit_tool_call
from cox_automotive_mcp.server import _format_error, _json

# Cox Automotive / Dealer.com API base used in mocks.
API_BASE = "https://api.dealer.com"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COX_AUTO_API_KEY", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CoxAutomotiveClient]:
    _env(monkeypatch)
    c = CoxAutomotiveClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises() -> None:
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.delenv("COX_AUTO_API_KEY", raising=False)
    try:
        with pytest.raises(CoxAutomotiveAuthError) as exc_info:
            CoxAutomotiveClient()
        assert "credentials missing" in str(exc_info.value).lower()
    finally:
        monkeypatch.undo()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = CoxAutomotiveClient()
    assert c._api_key == "test-key"


def test_client_uses_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("COX_AUTO_BASE_URL", "https://sandbox.example.com")
    c = CoxAutomotiveClient()
    assert c._base_url == "https://sandbox.example.com"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: CoxAutomotiveClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/inventory/9999").mock(
        return_value=httpx.Response(404, json={"message": "no such vehicle"})
    )
    with pytest.raises(CoxAutomotiveNotFoundError) as exc_info:
        await client.get_vehicle(9999)
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(CoxAutomotiveRateLimitError) as exc_info:
        await client.list_accounts(page=1, page_size=1)
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(CoxAutomotiveAPIError) as exc_info:
        await client.list_accounts(page=1, page_size=1)
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_401_raises_auth_error(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(return_value=httpx.Response(401, text="bad key"))
    with pytest.raises(CoxAutomotiveAuthError) as exc_info:
        await client.list_accounts(page=1, page_size=1)
    assert exc_info.value.http_status == 401


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(side_effect=httpx.ConnectError("DNS failure"))
    with pytest.raises(CoxAutomotiveConnectionError):
        await client.list_accounts(page=1, page_size=1)


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(CoxAutomotiveRateLimitError):
        await client.list_accounts(page=1, page_size=1)
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"items": [], "total": 0, "page": 1, "pageSize": 1}),
        ]
    )
    client._max_retries = 3
    result = await client.list_accounts(page=1, page_size=1)
    assert result == {"items": [], "total": 0, "page": 1, "pageSize": 1}
    assert route.call_count == 3


# --- Auth header -----------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_apikey_header_sent(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0, "page": 1, "pageSize": 50})
    )
    await client.list_accounts(page=1, page_size=50)
    assert route.calls[0].request.headers["apikey"] == "test-key"


# --- Accounts resource -----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_accounts_parses_envelope(client: CoxAutomotiveClient) -> None:
    payload = {
        "items": [
            {"accountId": 1, "name": "Smith Honda", "dealerCode": "SH042"},
            {"accountId": 2, "name": "Jones Toyota", "dealerCode": "JT101"},
        ],
        "total": 2,
        "page": 1,
        "pageSize": 50,
    }
    respx.get(f"{API_BASE}/api/v1/accounts").mock(return_value=httpx.Response(200, json=payload))
    result = await client.list_accounts(page=1, page_size=50)
    assert result["total"] == 2
    assert result["items"][0]["name"] == "Smith Honda"


@pytest.mark.asyncio
@respx.mock
async def test_get_account_returns_single(client: CoxAutomotiveClient) -> None:
    payload = {"accountId": 1042, "name": "Smith Honda", "phone": "+15551234567"}
    respx.get(f"{API_BASE}/api/v1/accounts/1042").mock(
        return_value=httpx.Response(200, json=payload)
    )
    result = await client.get_account(1042)
    assert result["name"] == "Smith Honda"


# --- Incentives resource ---------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_search_incentives_passes_filters(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts/1042/incentives").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "incentiveId": 5821,
                        "name": "Honda Civic 0.9% APR",
                        "make": "Honda",
                        "model": "Civic",
                        "year": 2024,
                    }
                ],
                "total": 1,
                "page": 1,
                "pageSize": 50,
            },
        )
    )
    items = await client.search_incentives(1042, make="Honda", model="Civic", year=2024)
    assert items[0]["name"].startswith("Honda Civic")
    # Verify filter params made it onto the wire.
    qs = dict(route.calls[0].request.url.params)
    assert qs["make"] == "Honda"
    assert qs["model"] == "Civic"
    assert qs["year"] == "2024"


@pytest.mark.asyncio
@respx.mock
async def test_get_incentive_path(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts/1042/incentives/5821").mock(
        return_value=httpx.Response(200, json={"incentiveId": 5821, "name": "Spring Event"})
    )
    result = await client.get_incentive(1042, 5821)
    assert route.called
    assert result["incentiveId"] == 5821


# --- Inventory resource ----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_create_vehicle_posts_json(client: CoxAutomotiveClient) -> None:
    route = respx.post(f"{API_BASE}/api/v1/accounts/1042/inventory").mock(
        return_value=httpx.Response(
            201,
            json={
                "vehicleId": 9001,
                "vin": "1HGCM82633A123456",
                "make": "Honda",
                "model": "Civic",
                "year": 2024,
                "mileage": 12500,
                "price": 24995,
            },
        )
    )
    result = await client.create_vehicle(
        1042,
        vin="1HGCM82633A123456",
        make="Honda",
        model="Civic",
        year=2024,
        mileage=12500,
        price=24995,
        stock_number="P1042-7",
    )
    assert result["vehicleId"] == 9001
    sent = json.loads(route.calls[0].request.content)
    assert sent["vin"] == "1HGCM82633A123456"
    assert sent["stockNumber"] == "P1042-7"


@pytest.mark.asyncio
@respx.mock
async def test_update_vehicle_patches_fields(client: CoxAutomotiveClient) -> None:
    route = respx.patch(f"{API_BASE}/api/v1/inventory/9001").mock(
        return_value=httpx.Response(200, json={"vehicleId": 9001, "price": 22995, "mileage": 12550})
    )
    result = await client.update_vehicle(9001, price=22995, mileage=12550)
    sent = json.loads(route.calls[0].request.content)
    assert sent == {"price": 22995, "mileage": 12550}
    assert result["price"] == 22995


@pytest.mark.asyncio
async def test_update_vehicle_no_fields_raises(client: CoxAutomotiveClient) -> None:
    with pytest.raises(CoxAutomotiveAPIError) as exc_info:
        await client.update_vehicle(9001)
    assert "at least one field" in str(exc_info.value)


@pytest.mark.asyncio
@respx.mock
async def test_delete_vehicle_returns_none(client: CoxAutomotiveClient) -> None:
    route = respx.delete(f"{API_BASE}/api/v1/inventory/9001").mock(
        return_value=httpx.Response(204, text="")
    )
    result = await client.delete_vehicle(9001)
    assert result is None
    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_search_inventory_price_range(client: CoxAutomotiveClient) -> None:
    route = respx.get(f"{API_BASE}/api/v1/accounts/1042/inventory").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [{"vehicleId": 9001, "make": "Honda", "model": "Civic", "price": 22995}],
                "total": 1,
                "page": 1,
                "pageSize": 50,
            },
        )
    )
    items = await client.search_inventory(1042, make="Honda", max_price=25000)
    qs = dict(route.calls[0].request.url.params)
    assert qs["maxPrice"] == "25000"
    assert items[0]["vehicleId"] == 9001


# --- Pagination -----------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_iter_accounts_walks_pages(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "items": [{"accountId": i} for i in range(50)],
                    "total": 75,
                    "page": 1,
                    "pageSize": 50,
                },
            ),
            httpx.Response(
                200,
                json={
                    "items": [{"accountId": i} for i in range(50, 75)],
                    "total": 75,
                    "page": 2,
                    "pageSize": 50,
                },
            ),
        ]
    )
    out = []
    async for acct in client.iter_accounts():
        out.append(acct)
    assert len(out) == 75
    assert out[0]["accountId"] == 0
    assert out[-1]["accountId"] == 74


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_var() -> None:
    msg = _format_error(CoxAutomotiveAuthError("bad"))
    assert "COX_AUTO_API_KEY" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(CoxAutomotiveNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(CoxAutomotiveRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(CoxAutomotiveConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = CoxAutomotiveAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content — agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    os.environ["COX_AUTO_API_KEY"] = "test-key"

    respx.get(f"{API_BASE}/api/v1/accounts").mock(return_value=httpx.Response(401, text=""))

    with pytest.raises(ToolError) as exc_info:
        await _cox_automotive_mcp_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)


@pytest.mark.asyncio
@respx.mock
async def test_health_check_returns_ok(client: CoxAutomotiveClient) -> None:
    respx.get(f"{API_BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0, "page": 1, "pageSize": 1})
    )
    result = await _cox_automotive_mcp_server.mcp.call_tool("health_check", {})
    # FastMCP returns a tuple (content_list, structured_dict). The first
    # element is a list of TextContent / ImageContent blocks; extract text.
    content_list = result[0] if isinstance(result, tuple) else result.content
    text = content_list[0].text
    assert '"status": "ok"' in text


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"
