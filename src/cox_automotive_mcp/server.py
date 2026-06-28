"""cox_automotive_mcp MCP server.

Exposes Cox Automotive's dealer-facing API as MCP tools so Claude, Cursor,
or any MCP client can read accounts, look up incentives, and manage
inventory.

Quick start:
    pip install -e .
    export COX_AUTO_API_KEY=<your-dealer-developer-portal-api-key>
    cox_automotive_mcp

Get an API key: register at https://developer.inv.dealer.com (My Account →
Register). The Cox Automotive APIs are documented there under Accounts,
Incentives, and Inventory.

This is the first MCP for the auto-dealership vertical. 12 tools cover the
core dealer workflow: account lookup, incentive search by vehicle
make/model/year, and full CRUD on inventory listings (create / read /
update / delete).
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import CoxAutomotiveClient
from .exceptions import (
    CoxAutomotiveAPIError,
    CoxAutomotiveAuthError,
    CoxAutomotiveConnectionError,
    CoxAutomotiveError,
    CoxAutomotiveNotFoundError,
    CoxAutomotiveRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any CoxAutomotive error as a human-readable MCP tool response."""
    if isinstance(e, CoxAutomotiveAuthError):
        return f"Authentication failed against CoxAutomotive. Check COX_AUTO_API_KEY. Details: {e}"
    if isinstance(e, CoxAutomotiveNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, CoxAutomotiveRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"CoxAutomotive rate limit hit.{wait} Slow down."
    if isinstance(e, CoxAutomotiveConnectionError):
        return f"Network failure talking to CoxAutomotive: {e}"
    if isinstance(e, CoxAutomotiveAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"CoxAutomotive API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, CoxAutomotiveError):
        return f"CoxAutomotive error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "cox_automotive_mcp",
    instructions=(
        "Tools for Cox Automotive — the umbrella for the auto-dealership "
        "ecosystem (Dealer.com, vAuto, Dealertrack, VinSolutions). "
        "Read and manage dealer accounts, manufacturer incentives, and "
        "inventory listings. "
        "Auth via COX_AUTO_API_KEY (register at "
        "https://developer.inv.dealer.com)."
    ),
)


def _client() -> CoxAutomotiveClient:
    return CoxAutomotiveClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too.

    Use when: starting a session or troubleshooting auth errors.
    Example: call first, expect {"status": "ok"} — if not, re-check COX_AUTO_API_KEY.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            # Cheapest read: list accounts with pageSize=1.
            await _client()._request("GET", "/accounts", params={"page": 1, "pageSize": 1})
            result: dict[str, Any] = {"status": "ok"}
            audit.set_result(_json(result))
            return _json(result)
        except CoxAutomotiveError:
            # Re-raise so FastMCP sets isError=true on the wire response.
            # Returning the error string (OLD pattern) makes the agent
            # retry indefinitely because it can't tell the tool failed.
            raise


# --- Accounts --------------------------------------------------------------


@mcp.tool()
async def list_accounts(
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List dealer accounts the API key can access (paginated).

    Use when: "show me my dealer accounts" or "what stores does this API key cover?"
    Example: page=1, page_size=50 → returns one page of accounts with envelope metadata.
    For the flat list, see iter_accounts.
    """
    args = {"page": page, "page_size": page_size}
    with audit_tool_call("list_accounts", args) as audit:
        try:
            data = await _client().list_accounts(page=page, page_size=page_size)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def iter_accounts() -> str:
    """Yield dealer accounts across all pages as a flat JSON array.

    Use when: "give me every dealer account this key has access to" (no pagination math).
    Example: returns [{"accountId": 1001, "name": "Smith Honda", ...}, ...].
    """
    with audit_tool_call("iter_accounts", {}) as audit:
        try:
            items: list[dict[str, Any]] = []
            async for acct in _client().iter_accounts():
                items.append(acct)
            audit.set_result(_json(items))
            return _json(items)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def get_account(account_id: int) -> str:
    """Fetch one dealer account by id.

    Use when: "what's the phone number for dealer 1042?" or "show me account 1042".
    Example: account_id=1042 returns account record with name, dealerCode, phone, etc.
    """
    args = {"account_id": account_id}
    with audit_tool_call("get_account", args) as audit:
        try:
            data = await _client().get_account(account_id)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


# --- Incentives ------------------------------------------------------------


@mcp.tool()
async def list_incentives(
    account_id: int,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List incentives (rebates, finance offers) for a dealer account.

    Use when: "what rebates are available for dealer 1042 this month?"
    Example: account_id=1042, page=1 → first page of incentives with envelope.
    """
    args = {"account_id": account_id, "page": page, "page_size": page_size}
    with audit_tool_call("list_incentives", args) as audit:
        try:
            data = await _client().list_incentives(account_id, page=page, page_size=page_size)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def get_incentive(account_id: int, incentive_id: int) -> str:
    """Fetch one incentive by id within a dealer's account.

    Use when: "what's the full text of incentive 5821 for dealer 1042?"
    Example: account_id=1042, incentive_id=5821 → full incentive detail.
    """
    args = {"account_id": account_id, "incentive_id": incentive_id}
    with audit_tool_call("get_incentive", args) as audit:
        try:
            data = await _client().get_incentive(account_id, incentive_id)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def search_incentives(
    account_id: int,
    make: str | None = None,
    model: str | None = None,
    year: int | None = None,
) -> str:
    """Search incentives by vehicle make/model/year for a dealer account.

    Use when: "what Honda Civic 2024 incentives are available for dealer 1042?"
    Example: account_id=1042, make="Honda", model="Civic", year=2024 →
             flat list of matching incentives.
    """
    args = {"account_id": account_id, "make": make, "model": model, "year": year}
    with audit_tool_call("search_incentives", args) as audit:
        try:
            data = await _client().search_incentives(account_id, make=make, model=model, year=year)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


# --- Inventory -------------------------------------------------------------


@mcp.tool()
async def list_inventory(
    account_id: int,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List vehicles in a dealer's inventory (paginated).

    Use when: "what's on the lot at dealer 1042?"
    Example: account_id=1042, page=1, page_size=50 → first 50 vehicles.
    """
    args = {"account_id": account_id, "page": page, "page_size": page_size}
    with audit_tool_call("list_inventory", args) as audit:
        try:
            data = await _client().list_inventory(account_id, page=page, page_size=page_size)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def iter_inventory(account_id: int) -> str:
    """Yield all inventory vehicles for a dealer account as a flat JSON array.

    Use when: "every vehicle on the lot" without pagination math.
    Example: account_id=1042 → [{"vehicleId": 9001, "vin": "...", ...}, ...].
    """
    args = {"account_id": account_id}
    with audit_tool_call("iter_inventory", args) as audit:
        try:
            items: list[dict[str, Any]] = []
            async for v in _client().iter_inventory(account_id):
                items.append(v)
            audit.set_result(_json(items))
            return _json(items)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def get_vehicle(vehicle_id: int) -> str:
    """Fetch one vehicle listing by id.

    Use when: "show me full details on vehicle 9001."
    Example: vehicle_id=9001 → full vehicle record.
    """
    args = {"vehicle_id": vehicle_id}
    with audit_tool_call("get_vehicle", args) as audit:
        try:
            data = await _client().get_vehicle(vehicle_id)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def create_vehicle(
    account_id: int,
    vin: str,
    make: str,
    model: str,
    year: int,
    mileage: int,
    price: int,
    stock_number: str | None = None,
) -> str:
    """Add a new vehicle to a dealer's inventory.

    Use when: "I just took in a 2023 Toyota Camry — add it to dealer 1042's lot."
    Example: account_id=1042, vin="1HGCM82633A123456", make="Honda",
             model="Civic", year=2024, mileage=12500, price=24995, stock_number="P1042-7"
             → creates the listing and returns the new vehicle record.
    """
    args = {
        "account_id": account_id,
        "vin": vin,
        "make": make,
        "model": model,
        "year": year,
        "mileage": mileage,
        "price": price,
        "stock_number": stock_number,
    }
    with audit_tool_call("create_vehicle", args) as audit:
        try:
            data = await _client().create_vehicle(
                account_id,
                vin=vin,
                make=make,
                model=model,
                year=year,
                mileage=mileage,
                price=price,
                stock_number=stock_number,
            )
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def update_vehicle(vehicle_id: int, **fields: Any) -> str:
    """Update one or more fields on an existing vehicle listing.

    Use when: "drop the price on vehicle 9001 to $22,995" or
              "vehicle 9001 just got new photos — update the photoUrl".
    Example: vehicle_id=9001, price=22995, mileage=12550 → updated record.
    Common fields: price, mileage, description, photoUrl, status.
    """
    args = {"vehicle_id": vehicle_id, **fields}
    with audit_tool_call("update_vehicle", args) as audit:
        try:
            data = await _client().update_vehicle(vehicle_id, **fields)
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def delete_vehicle(vehicle_id: int) -> str:
    """Remove a vehicle from inventory.

    Use when: "vehicle 9001 sold, remove it."
    Example: vehicle_id=9001 → {"status": "deleted", "vehicleId": 9001}.
    """
    args = {"vehicle_id": vehicle_id}
    with audit_tool_call("delete_vehicle", args) as audit:
        try:
            await _client().delete_vehicle(vehicle_id)
            result: dict[str, Any] = {"status": "deleted", "vehicle_id": vehicle_id}
            audit.set_result(_json(result))
            return _json(result)
        except CoxAutomotiveError:
            raise


@mcp.tool()
async def search_inventory(
    account_id: int,
    make: str | None = None,
    model: str | None = None,
    year: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
) -> str:
    """Search a dealer's inventory by make/model/year/price range.

    Use when: "show me used Honda Civics under $25k at dealer 1042."
    Example: account_id=1042, make="Honda", model="Civic", max_price=25000
             → flat list of matching vehicles.
    """
    args = {
        "account_id": account_id,
        "make": make,
        "model": model,
        "year": year,
        "min_price": min_price,
        "max_price": max_price,
    }
    with audit_tool_call("search_inventory", args) as audit:
        try:
            data = await _client().search_inventory(
                account_id,
                make=make,
                model=model,
                year=year,
                min_price=min_price,
                max_price=max_price,
            )
            audit.set_result(_json(data))
            return _json(data)
        except CoxAutomotiveError:
            raise


# --- CLI entry point -------------------------------------------------------


def main() -> None:
    try:
        mcp.run()
    except CoxAutomotiveAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
