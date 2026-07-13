"""End-to-end tests for funraise-mcp - exercises every public tool via respx.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, params, body) and the parsed response.

Each endpoint gets one happy-path test (verifies URL + params + response
shape) and, where applicable, a test for the typed-exception mapping when
the upstream returns a non-2xx.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from mcp.server.fastmcp.exceptions import ToolError

from funraise_mcp import (
    FunraiseAPIError,
    FunraiseAuthError,
    FunraiseClient,
    FunraiseNotFoundError,
)
from funraise_mcp import server as _funraise_server

# Test fixtures - UUIDs / numeric IDs per Funraise's id style
SUPPORTER = "sup-uuid-1"
SUPPORTER_2 = "sup-uuid-2"
TRANSACTION = "txn-uuid-1"
SUBSCRIPTION = "sub-uuid-1"
CAMPAIGN_UUID = "11111111-2222-3333-4444-555555555555"
HOUSEHOLD = "hh-uuid-1"
MEMBER = "mem-uuid-1"
ADDRESS = "addr-uuid-1"
INTERACTION = "int-uuid-1"
USER = "user-uuid-1"


def _setup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FUNRAISE_API_KEY", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FunraiseClient]:
    _setup_env(monkeypatch)
    c = FunraiseClient()
    try:
        yield c
    finally:
        await c.aclose()


BASE = "https://api.funraise.io/api/v2"


# --- health / ping ---------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_ping_hits_supporter_with_limit_1(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )
    out = await client.ping()
    assert out["items"] == []
    assert route.call_count == 1
    assert "limit=1" in str(route.calls[0].request.url)


@pytest.mark.asyncio
@respx.mock
async def test_ping_401_surfaces_auth_error(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/supporter").mock(
        return_value=httpx.Response(401, json={"detail": "Invalid API key"})
    )
    with pytest.raises(FunraiseAuthError) as exc_info:
        await client.ping()
    assert exc_info.value.http_status == 401


# --- Supporters ------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_supporters_passes_pagination(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"id": SUPPORTER, "firstName": "Alex"}], "total": 1},
        )
    )
    out = await client.list_supporters(limit=25, offset=50)
    assert out["items"][0]["id"] == SUPPORTER
    req = route.calls[0].request
    assert "limit=25" in str(req.url)
    assert "offset=50" in str(req.url)


@pytest.mark.asyncio
@respx.mock
async def test_list_supporters_filter_by_email(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    await client.list_supporters(email="alex@example.com")
    assert "email=alex%40example.com" in str(
        route.calls[0].request.url
    ) or "email=alex@example.com" in str(route.calls[0].request.url)


@pytest.mark.asyncio
@respx.mock
async def test_create_supporter_uses_post(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/supporter").mock(
        return_value=httpx.Response(201, json={"supporter": {"id": "new-sup", "email": "x@y.com"}})
    )
    out = await client.create_supporter(supporter={"email": "x@y.com", "firstName": "X"})
    assert out["supporter"]["id"] == "new-sup"
    assert route.call_count == 1
    body = route.calls[0].request.content
    assert b'"firstName":"X"' in body


@pytest.mark.asyncio
@respx.mock
async def test_get_supporter(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter/{SUPPORTER}").mock(
        return_value=httpx.Response(200, json={"supporter": {"id": SUPPORTER, "firstName": "Alex"}})
    )
    out = await client.get_supporter(SUPPORTER)
    assert out["supporter"]["id"] == SUPPORTER
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_get_supporter_404_raises_not_found(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/supporter/{SUPPORTER}").mock(
        return_value=httpx.Response(404, json={"detail": "supporter not found"})
    )
    with pytest.raises(FunraiseNotFoundError) as exc_info:
        await client.get_supporter(SUPPORTER)
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_get_supporter_empty_id_raises(client: FunraiseClient) -> None:
    with pytest.raises(FunraiseAPIError):
        await client.get_supporter("")


@pytest.mark.asyncio
@respx.mock
async def test_update_supporter_uses_patch(client: FunraiseClient) -> None:
    route = respx.patch(f"{BASE}/supporter/{SUPPORTER}").mock(
        return_value=httpx.Response(200, json={"supporter": {"id": SUPPORTER}})
    )
    await client.update_supporter(SUPPORTER, supporter={"firstName": "New"})
    assert route.call_count == 1
    body = route.calls[0].request.content
    assert b'"firstName":"New"' in body


@pytest.mark.asyncio
@respx.mock
async def test_print_yearly_summary(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/supporter/{SUPPORTER}/printYearlySummary").mock(
        return_value=httpx.Response(202, json={"status": "queued"})
    )
    out = await client.print_yearly_summary(SUPPORTER)
    assert out["status"] == "queued"
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_delete_supporter(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/supporter/{SUPPORTER}").mock(return_value=httpx.Response(204))
    out = await client.delete_supporter(SUPPORTER)
    assert out is None  # 204 has no body
    assert route.call_count == 1


# --- Transactions (one-time donations) ------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_transactions_passes_filters(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/transaction").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    await client.list_transactions(
        limit=10, supporter_id=SUPPORTER, start_date="2026-01-01T00:00:00Z"
    )
    url = str(route.calls[0].request.url)
    assert "limit=10" in url
    assert f"supporterId={SUPPORTER}" in url
    assert "startDate=2026-01-01" in url


@pytest.mark.asyncio
@respx.mock
async def test_get_transaction(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/transaction/{TRANSACTION}").mock(
        return_value=httpx.Response(200, json={"transaction": {"id": TRANSACTION, "amount": 5000}})
    )
    out = await client.get_transaction(TRANSACTION)
    assert out["transaction"]["amount"] == 5000


@pytest.mark.asyncio
@respx.mock
async def test_create_transaction(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/transaction").mock(
        return_value=httpx.Response(201, json={"transaction": {"id": "new-txn", "amount": 5000}})
    )
    out = await client.create_transaction(
        transaction={"amount": 5000, "supporter": {"id": SUPPORTER}}
    )
    assert out["transaction"]["id"] == "new-txn"
    body = route.calls[0].request.content
    assert b'"amount":5000' in body


@pytest.mark.asyncio
@respx.mock
async def test_update_transaction_uses_patch(client: FunraiseClient) -> None:
    route = respx.patch(f"{BASE}/transaction/{TRANSACTION}").mock(
        return_value=httpx.Response(200, json={"transaction": {"id": TRANSACTION, "amount": 6000}})
    )
    await client.update_transaction(TRANSACTION, transaction={"amount": 6000})
    body = route.calls[0].request.content
    assert b'"amount":6000' in body


@pytest.mark.asyncio
@respx.mock
async def test_move_transaction_uses_patch_on_supporter(
    client: FunraiseClient,
) -> None:
    route = respx.patch(f"{BASE}/transaction/{TRANSACTION}/supporter").mock(
        return_value=httpx.Response(200, json={"status": "moved"})
    )
    await client.move_transaction(TRANSACTION, new_supporter_id=SUPPORTER_2)
    assert route.call_count == 1
    body = route.calls[0].request.content
    assert f'"supporterId":"{SUPPORTER_2}"'.encode() in body


@pytest.mark.asyncio
async def test_move_transaction_rejects_empty_inputs(
    client: FunraiseClient,
) -> None:
    with pytest.raises(FunraiseAPIError):
        await client.move_transaction("", new_supporter_id=SUPPORTER_2)
    with pytest.raises(FunraiseAPIError):
        await client.move_transaction(TRANSACTION, new_supporter_id="")


# --- Subscriptions (recurring gifts) ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_subscriptions(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/subscription").mock(
        return_value=httpx.Response(200, json={"items": [{"id": SUBSCRIPTION, "status": "ACTIVE"}]})
    )
    out = await client.list_subscriptions(status="ACTIVE")
    assert out["items"][0]["id"] == SUBSCRIPTION
    assert "status=ACTIVE" in str(route.calls[0].request.url)


@pytest.mark.asyncio
@respx.mock
async def test_get_subscription(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/subscription/{SUBSCRIPTION}").mock(
        return_value=httpx.Response(
            200, json={"subscription": {"id": SUBSCRIPTION, "amount": 2500}}
        )
    )
    out = await client.get_subscription(SUBSCRIPTION)
    assert out["subscription"]["amount"] == 2500


@pytest.mark.asyncio
@respx.mock
async def test_create_subscription(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/subscription").mock(
        return_value=httpx.Response(201, json={"subscription": {"id": "new-sub"}})
    )
    await client.create_subscription(
        subscription={
            "amount": 2500,
            "frequency": "MONTHLY",
            "supporter": {"id": SUPPORTER},
        }
    )
    body = route.calls[0].request.content
    assert b'"frequency":"MONTHLY"' in body


@pytest.mark.asyncio
@respx.mock
async def test_cancel_subscription_uses_delete(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/subscription/{SUBSCRIPTION}").mock(
        return_value=httpx.Response(200, json={"status": "canceled"})
    )
    out = await client.cancel_subscription(SUBSCRIPTION)
    assert out["status"] == "canceled"
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_send_subscription_payment_update_email(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/subscription/{SUBSCRIPTION}/updatePaymentMethodEmail").mock(
        return_value=httpx.Response(202, json={"status": "email_queued"})
    )
    out = await client.send_subscription_payment_update_email(SUBSCRIPTION)
    assert out["status"] == "email_queued"
    assert route.call_count == 1


# --- Campaign Sites --------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_active_campaign_sites(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/campaignSite/active").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_active_campaign_sites()
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_archived_campaign_sites(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/campaignSite/archived").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_archived_campaign_sites()
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_get_campaign_site(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/campaignSite/{CAMPAIGN_UUID}").mock(
        return_value=httpx.Response(
            200, json={"campaignSite": {"uuid": CAMPAIGN_UUID, "name": "Year End"}}
        )
    )
    out = await client.get_campaign_site(CAMPAIGN_UUID)
    assert out["campaignSite"]["name"] == "Year End"


@pytest.mark.asyncio
@respx.mock
async def test_publish_campaign_site(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/campaignSite/{CAMPAIGN_UUID}/publish").mock(
        return_value=httpx.Response(200, json={"status": "published"})
    )
    out = await client.publish_campaign_site(CAMPAIGN_UUID)
    assert out["status"] == "published"
    assert route.call_count == 1


# --- Forms -----------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_forms(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/form").mock(return_value=httpx.Response(200, json={"items": []}))
    out = await client.list_forms()
    assert out["items"] == []
    assert route.call_count == 1


# --- Households ------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_create_household(client: FunraiseClient) -> None:
    respx.post(f"{BASE}/household").mock(
        return_value=httpx.Response(201, json={"household": {"id": "new-hh"}})
    )
    out = await client.create_household(household={"name": "Patel Family"})
    assert out["household"]["id"] == "new-hh"


@pytest.mark.asyncio
@respx.mock
async def test_get_household(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/household/{HOUSEHOLD}").mock(
        return_value=httpx.Response(200, json={"household": {"id": HOUSEHOLD}})
    )
    out = await client.get_household(HOUSEHOLD)
    assert out["household"]["id"] == HOUSEHOLD


@pytest.mark.asyncio
@respx.mock
async def test_get_household_member_by_supporter(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/household/{SUPPORTER}/member").mock(
        return_value=httpx.Response(200, json={"member": {"id": MEMBER}})
    )
    out = await client.get_household_member_by_supporter(SUPPORTER)
    assert out["member"]["id"] == MEMBER
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_add_household_member(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/household/{HOUSEHOLD}/member").mock(
        return_value=httpx.Response(201, json={"member": {"id": "new-mem"}})
    )
    await client.add_household_member(
        HOUSEHOLD, member={"supporterId": SUPPORTER_2, "relationship": "spouse"}
    )
    body = route.calls[0].request.content
    assert b'"relationship":"spouse"' in body


@pytest.mark.asyncio
@respx.mock
async def test_remove_household_member(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/household/{HOUSEHOLD}/member/{MEMBER}").mock(
        return_value=httpx.Response(204)
    )
    out = await client.remove_household_member(HOUSEHOLD, MEMBER)
    assert out is None
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_merge_households(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/household/merge").mock(
        return_value=httpx.Response(200, json={"status": "merged"})
    )
    await client.merge_households(primary_household_id=HOUSEHOLD, duplicate_household_id="dup-hh")
    body = route.calls[0].request.content
    assert f'"primaryHouseholdId":"{HOUSEHOLD}"'.encode() in body
    assert b'"duplicateHouseholdId":"dup-hh"' in body


@pytest.mark.asyncio
@respx.mock
async def test_delete_household(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/household/{HOUSEHOLD}").mock(return_value=httpx.Response(204))
    out = await client.delete_household(HOUSEHOLD)
    assert out is None
    assert route.call_count == 1


# --- Addresses -------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_get_address(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/address/{ADDRESS}").mock(
        return_value=httpx.Response(200, json={"address": {"id": ADDRESS}})
    )
    out = await client.get_address(ADDRESS)
    assert out["address"]["id"] == ADDRESS


@pytest.mark.asyncio
@respx.mock
async def test_create_address(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/address").mock(
        return_value=httpx.Response(201, json={"address": {"id": "new-addr"}})
    )
    out = await client.create_address(
        address={"line1": "123 Main", "city": "Boston", "supporterId": SUPPORTER}
    )
    assert out["address"]["id"] == "new-addr"
    body = route.calls[0].request.content
    assert b'"line1":"123 Main"' in body


@pytest.mark.asyncio
@respx.mock
async def test_delete_address(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/address/{ADDRESS}").mock(return_value=httpx.Response(204))
    out = await client.delete_address(ADDRESS)
    assert out is None
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_addresses_by_household(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/household/{HOUSEHOLD}/address").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_addresses_by_household(HOUSEHOLD)
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_addresses_by_supporter(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter/{SUPPORTER}/address").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_addresses_by_supporter(SUPPORTER)
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_merge_addresses(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/address/merge").mock(
        return_value=httpx.Response(200, json={"status": "merged"})
    )
    await client.merge_addresses(primary_address_id=ADDRESS, duplicate_address_id="dup-addr")
    body = route.calls[0].request.content
    assert f'"primaryAddressId":"{ADDRESS}"'.encode() in body
    assert b'"duplicateAddressId":"dup-addr"' in body


# --- Interactions ----------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_create_interaction(client: FunraiseClient) -> None:
    route = respx.post(f"{BASE}/interaction").mock(
        return_value=httpx.Response(201, json={"interaction": {"id": "new-int"}})
    )
    out = await client.create_interaction(
        interaction={
            "supporterId": SUPPORTER,
            "interactionType": "PHONE_CALL",
            "note": "Discussed year-end ask",
        }
    )
    assert out["interaction"]["id"] == "new-int"
    body = route.calls[0].request.content
    assert b'"interactionType":"PHONE_CALL"' in body


@pytest.mark.asyncio
@respx.mock
async def test_get_interaction(client: FunraiseClient) -> None:
    respx.get(f"{BASE}/interaction/{INTERACTION}").mock(
        return_value=httpx.Response(200, json={"interaction": {"id": INTERACTION}})
    )
    out = await client.get_interaction(INTERACTION)
    assert out["interaction"]["id"] == INTERACTION


@pytest.mark.asyncio
@respx.mock
async def test_list_interactions_by_supporter(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/supporter/{SUPPORTER}/interaction").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_interactions_by_supporter(SUPPORTER)
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_interactions_by_user(client: FunraiseClient) -> None:
    route = respx.get(f"{BASE}/user/{USER}/interaction").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    out = await client.list_interactions_by_user(USER)
    assert out["items"] == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_delete_interaction(client: FunraiseClient) -> None:
    route = respx.delete(f"{BASE}/interaction/{INTERACTION}").mock(return_value=httpx.Response(204))
    out = await client.delete_interaction(INTERACTION)
    assert out is None
    assert route.call_count == 1


# --- Server-level: each tool accepts args and surfaces ToolError ----------


@pytest.mark.asyncio
@respx.mock
async def test_health_check_raises_so_iserror_true() -> None:
    """FastMCP must wrap the raised exception -> isError=true on the wire."""
    os.environ["FUNRAISE_API_KEY"] = "test-key"
    respx.get(f"{BASE}/supporter").mock(
        return_value=httpx.Response(401, json={"detail": "Invalid API key"})
    )
    with pytest.raises(ToolError) as exc_info:
        await _funraise_server.mcp.call_tool("health_check", {})
    assert str(exc_info.value)  # proves we raised (not returned a string)


@pytest.mark.asyncio
@respx.mock
async def test_get_supporter_tool_calls_client() -> None:
    os.environ["FUNRAISE_API_KEY"] = "test-key"
    route = respx.get(f"{BASE}/supporter/{SUPPORTER}").mock(
        return_value=httpx.Response(200, json={"supporter": {"id": SUPPORTER, "firstName": "Alex"}})
    )
    out = await _funraise_server.mcp.call_tool("get_supporter", {"supporter_id": SUPPORTER})
    # FastMCP returns Sequence[ContentBlock] on success
    if isinstance(out, dict):
        text = json.dumps(out)
    else:
        first = out[0]
        text = first.text if hasattr(first, "text") else str(first)
    assert SUPPORTER in text
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_active_campaign_sites_tool() -> None:
    os.environ["FUNRAISE_API_KEY"] = "test-key"
    route = respx.get(f"{BASE}/campaignSite/active").mock(
        return_value=httpx.Response(200, json={"items": [{"uuid": CAMPAIGN_UUID}]})
    )
    out = await _funraise_server.mcp.call_tool("list_active_campaign_sites", {"limit": 10})
    if isinstance(out, dict):
        text = json.dumps(out)
    else:
        first = out[0]
        text = first.text if hasattr(first, "text") else str(first)
    assert CAMPAIGN_UUID in text
    assert route.call_count == 1
