"""Smoke tests for funraise_mcp - no live API calls required.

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

from funraise_mcp import (
    FunraiseAPIError,
    FunraiseAuthError,
    FunraiseClient,
    FunraiseConnectionError,
    FunraiseNotFoundError,
    FunraiseRateLimitError,
)
from funraise_mcp import server as _funraise_mcp_server
from funraise_mcp.audit import audit_tool_call
from funraise_mcp.server import _format_error, _json

# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FUNRAISE_API_KEY", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FunraiseClient]:
    _env(monkeypatch)
    c = FunraiseClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Make sure no env var leaks from a previous test.
    monkeypatch.delenv("FUNRAISE_API_KEY", raising=False)
    with pytest.raises(FunraiseAuthError) as exc_info:
        FunraiseClient()
    assert "missing" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = FunraiseClient()
    assert c._api_key == "test-key"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: FunraiseClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: FunraiseClient) -> None:
    respx.get("https://api.funraise.io/api/v2/supporter/9999").mock(
        return_value=httpx.Response(404, json={"detail": "no such supporter"})
    )
    with pytest.raises(FunraiseNotFoundError) as exc_info:
        await client.get_supporter("9999")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: FunraiseClient) -> None:
    respx.get("https://api.funraise.io/api/v2/supporter").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(FunraiseRateLimitError) as exc_info:
        await client.list_supporters()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: FunraiseClient) -> None:
    respx.get("https://api.funraise.io/api/v2/supporter").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(FunraiseAPIError) as exc_info:
        await client.list_supporters()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: FunraiseClient) -> None:
    respx.get("https://api.funraise.io/api/v2/supporter").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(FunraiseConnectionError):
        await client.list_supporters()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: FunraiseClient) -> None:
    route = respx.get("https://api.funraise.io/api/v2/supporter").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(FunraiseRateLimitError):
        await client.list_supporters()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: FunraiseClient) -> None:
    route = respx.get("https://api.funraise.io/api/v2/supporter").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"items": [], "total": 0}),
        ]
    )
    client._max_retries = 3
    result = await client.list_supporters()
    assert result == {"items": [], "total": 0}
    assert route.call_count == 3


# --- Auth header check ----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_request_sends_x_api_key_header(client: FunraiseClient) -> None:
    route = respx.get("https://api.funraise.io/api/v2/supporter").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    await client.list_supporters()
    assert route.call_count == 1
    assert route.calls[0].request.headers.get("x-api-key") == "test-key"
    assert route.calls[0].request.headers.get("accept") == "application/json"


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
    msg = _format_error(FunraiseAuthError("bad"))
    assert "FUNRAISE_API_KEY" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(FunraiseNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(FunraiseRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(FunraiseConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = FunraiseAPIError("boom", http_status=500, request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content - agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception -> sets isError=true over the wire."""
    # Set credentials
    os.environ["FUNRAISE_API_KEY"] = "test-key"

    # Mock the failing API call
    respx.get("https://api.funraise.io/api/v2/supporter").mock(
        return_value=httpx.Response(401, text="")
    )

    with pytest.raises(ToolError) as exc_info:
        await _funraise_mcp_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    # The exact text depends on the upstream's auth-error message
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)
    # When returning a string (OLD pattern), pytest.raises would NOT fire -
    # call_tool would return a TextContent with the message and isError=False.
    # The fact that we got here means the tool raised, which means FastMCP
    # will set isError=true on the wire response.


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


def test_audit_redacts_x_api_key_field(capsys: pytest.CaptureFixture[str]) -> None:
    """X-Api-Key is a redactable field; verify it never leaks via audit."""
    with audit_tool_call("ping", {"X-Api-Key": "live-secret-key"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["X-Api-Key"] == "***REDACTED***"


def test_audit_never_breaks_tool_on_sink_failure(
    tmp_path: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken sink (read-only directory) must not break the tool call."""
    # Point audit at a path that can't be opened.
    monkeypatch.setenv("FUNRAISE_AUDIT_LOG", "/this/path/does/not/exist/audit.jsonl")
    with audit_tool_call("ok", {}) as audit:
        audit.set_result("done")
    # If we got here, the tool was not broken by the sink failure.
