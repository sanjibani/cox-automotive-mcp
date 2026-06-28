"""cox_automotive_mcp MCP server.

Exposes CoxAutomotive's API as MCP tools so Claude / Cursor / any MCP client
can read and write resources.

Quick start:
    pip install -e .
    export COX_AUTO_API_KEY=...
    cox_automotive_mcp
"""
from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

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
        return (
            "Authentication failed against CoxAutomotive. "
            f"Check COX_AUTO_API_KEY. Details: {e}"
        )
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
        "Tools for CoxAutomotive — <one-line description>. "
        "Read and create <resources>. "
        "<Auth description>."
    ),
)


def _client() -> CoxAutomotiveClient:
    return CoxAutomotiveClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too."""
    try:
        # Call the simplest list/read endpoint — replace with your own.
        await _client()._request("GET", "/")
        return _json({"status": "ok"})
    except CoxAutomotiveError:
        # Re-raise so FastMCP sets isError=true on the wire response.
        # Returning the error string (OLD pattern) makes the agent
        # retry indefinitely because it can't tell the tool failed.
        raise


# --- Tool stubs (replace with your real endpoints) -------------------------
#
# Tool pattern (see server.py in practicepanther-mcp for ~25 worked examples):
_TOOL_PATTERN = """
@mcp.tool()
async def list_<resources>(...) -> str:
    \"\"\"<one-line>. <when to use>. <example>.\"\"\"
    try:
        return _json(await _client().list_<resources>(...))
    except CoxAutomotiveError as e:
        return _format_error(e)
"""
# Remove the example above; it's documentation for you, not a tool to register.
del _TOOL_PATTERN
#


def main() -> None:
    try:
        mcp.run()
    except CoxAutomotiveAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
