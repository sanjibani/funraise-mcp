"""funraise-mcp MCP server.

Exposes the Funraise nonprofit fundraising API as MCP tools so Claude /
Cursor / any MCP client can read and write a nonprofit's fundraising data
directly: supporters, donations, recurring subscriptions, campaign sites,
households, addresses, forms, and supporter interactions.

Quick start:

    pip install -e .
    export FUNRAISE_API_KEY=<your api key>
    funraise-mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import FunraiseClient
from .exceptions import (
    FunraiseAPIError,
    FunraiseAuthError,
    FunraiseConnectionError,
    FunraiseError,
    FunraiseNotFoundError,
    FunraiseRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Funraise error as a human-readable MCP tool response.

    Note: tools below ``raise`` instead of returning this - see
    ``health_check`` for the rationale (Blackwell audit / MCPTox).
    Kept for callers who genuinely want a string fallback (CLI use).
    """
    if isinstance(e, FunraiseAuthError):
        return (
            "Authentication failed against Funraise. "
            "Check FUNRAISE_API_KEY "
            "(regenerate in Funraise > Settings > API Keys). "
            f"Details: {e}"
        )
    if isinstance(e, FunraiseNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, FunraiseRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Funraise rate limit hit.{wait} Base plan is 1 req/sec."
    if isinstance(e, FunraiseConnectionError):
        return f"Network failure talking to Funraise: {e}"
    if isinstance(e, FunraiseAPIError):
        return f"Funraise API error (HTTP {e.http_status}): {e}"
    if isinstance(e, FunraiseError):
        return f"Funraise error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "funraise-mcp",
    instructions=(
        "Tools for the Funraise nonprofit fundraising platform. "
        "Read and write supporters, donations (one-time transactions), "
        "recurring subscriptions, campaign sites, forms, households, "
        "addresses, and supporter interactions (calls, emails, meetings). "
        "Auth: single X-Api-Key header. Set FUNRAISE_API_KEY before "
        "starting the server. Base plan: 3,000 req/month, 1 req/sec "
        "sustained, 5 req/sec burst."
    ),
)


def _client() -> FunraiseClient:
    return FunraiseClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work by listing one supporter.

    If this fails with 401, the API key is missing or invalid. The
    1-row supporter list is the lightest possible read - safe to call
    any time without worrying about rate limits.
    """
    try:
        await _client().ping()
        return _json({"status": "ok", "saas": "Funraise"})
    except FunraiseError:
        # Re-raise so FastMCP sets isError=true on the wire response.
        # Returning the error string (OLD pattern) makes the agent
        # retry indefinitely because it can't tell the tool failed.
        raise


# --- Supporters ------------------------------------------------------------


@mcp.tool()
async def list_supporters(
    limit: int | None = 50,
    offset: int | None = 0,
    email: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> str:
    """List supporters (donors) in the nonprofit's Funraise account.

    Use when: "show me the donor database", "find donors named Patel",
    "look up by email". Filters combine with AND - leave them all empty
    to scan the whole list (paginated).
    Pagination: ``limit`` up to 100 per page, ``offset`` is 0-indexed.
    """
    try:
        with audit_tool_call(
            "list_supporters",
            {
                "limit": limit,
                "offset": offset,
                "email": email,
                "first_name": first_name,
                "last_name": last_name,
            },
        ) as audit:
            out = _json(
                await _client().list_supporters(
                    limit=limit,
                    offset=offset,
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def create_supporter(supporter: dict[str, Any]) -> str:
    """Create a new supporter (donor / contact) record in Funraise.

    ``supporter`` follows the documented JSON shape. At minimum you
    need a way to identify the donor: ``email`` or phone, plus a name
    (first/last). Optional fields include tags, address, household
    membership, and custom questions.
    Use when: "log this new donor from our event".
    """
    try:
        with audit_tool_call("create_supporter", {"supporter": supporter}) as audit:
            out = _json(await _client().create_supporter(supporter=supporter))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_supporter(supporter_id: str) -> str:
    """Fetch a single supporter record by id.

    Use when: "show me everything we have on supporter <id>".
    Returns the full record including tags, household, and any custom
    field values.
    """
    try:
        with audit_tool_call("get_supporter", {"supporter_id": supporter_id}) as audit:
            out = _json(await _client().get_supporter(supporter_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def update_supporter(supporter_id: str, supporter: dict[str, Any]) -> str:
    """Update an existing supporter (PATCH - only the fields you send).

    ``supporter`` is the partial record - omit any field you don't want
    to change. Use this to fix typos, add tags, change household
    assignment, or update contact info.
    """
    try:
        with audit_tool_call(
            "update_supporter",
            {"supporter_id": supporter_id, "supporter": supporter},
        ) as audit:
            out = _json(await _client().update_supporter(supporter_id, supporter=supporter))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def print_yearly_summary(supporter_id: str) -> str:
    """Email the supporter a yearly giving summary.

    Use when: "send <donor name> their 2025 giving summary".
    The Funraise server enqueues the email; the response confirms the
    request was accepted.
    """
    try:
        with audit_tool_call("print_yearly_summary", {"supporter_id": supporter_id}) as audit:
            out = _json(await _client().print_yearly_summary(supporter_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def delete_supporter(supporter_id: str) -> str:
    """Soft-delete a supporter (Funraise keeps the record for audit).

    Use sparingly - prefer fixing the record via ``update_supporter``
    when possible. A delete here does NOT remove the donor's
    transaction history.
    """
    try:
        with audit_tool_call("delete_supporter", {"supporter_id": supporter_id}) as audit:
            out = _json(await _client().delete_supporter(supporter_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Transactions (one-time donations) ------------------------------------


@mcp.tool()
async def list_transactions(
    limit: int | None = 50,
    offset: int | None = 0,
    supporter_id: str | None = None,
    campaign_site_uuid: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """List one-time donation transactions (NOT recurring gifts).

    Use when: "show me all donations from last month",
    "what did this campaign site bring in?",
    "what has donor <id> given this year?".
    Date filters take ISO 8601 (``2026-01-01T00:00:00Z``).
    Pagination: ``limit`` up to 100, ``offset`` 0-indexed.
    """
    try:
        with audit_tool_call(
            "list_transactions",
            {
                "limit": limit,
                "offset": offset,
                "supporter_id": supporter_id,
                "campaign_site_uuid": campaign_site_uuid,
                "start_date": start_date,
                "end_date": end_date,
            },
        ) as audit:
            out = _json(
                await _client().list_transactions(
                    limit=limit,
                    offset=offset,
                    supporter_id=supporter_id,
                    campaign_site_uuid=campaign_site_uuid,
                    start_date=start_date,
                    end_date=end_date,
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_transaction(transaction_id: str) -> str:
    """Fetch a single donation transaction by id.

    Returns the full record including the supporter, allocation,
    payment details, and any dedication / memo text.
    """
    try:
        with audit_tool_call("get_transaction", {"transaction_id": transaction_id}) as audit:
            out = _json(await _client().get_transaction(transaction_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def create_transaction(transaction: dict[str, Any]) -> str:
    """Create a one-time donation record (manual entry / cash / check).

    ``transaction`` is the documented JSON payload. At minimum: an
    ``amount``, a ``supporter`` reference, and a designation /
    campaign site. Use for offline gifts (cash, check, stock) that
    arrived outside the online form.
    """
    try:
        with audit_tool_call("create_transaction", {"transaction": transaction}) as audit:
            out = _json(await _client().create_transaction(transaction=transaction))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def update_transaction(transaction_id: str, transaction: dict[str, Any]) -> str:
    """Update an existing transaction (PATCH).

    Use to fix amount typos, attach a missing dedication, reallocate
    to a different designation, or correct the supporter attribution
    (use ``move_transaction`` for clean re-attribution).
    """
    try:
        with audit_tool_call(
            "update_transaction",
            {"transaction_id": transaction_id, "transaction": transaction},
        ) as audit:
            out = _json(await _client().update_transaction(transaction_id, transaction=transaction))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def move_transaction(transaction_id: str, new_supporter_id: str) -> str:
    """Re-assign a transaction from one supporter to another.

    Use when a gift was logged under the wrong donor (e.g. a spouse's
    record) and you need to fix the attribution without re-issuing the
    donation.
    """
    try:
        with audit_tool_call(
            "move_transaction",
            {"transaction_id": transaction_id, "new_supporter_id": new_supporter_id},
        ) as audit:
            out = _json(
                await _client().move_transaction(transaction_id, new_supporter_id=new_supporter_id)
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Subscriptions (recurring gifts) ---------------------------------------


@mcp.tool()
async def list_subscriptions(
    limit: int | None = 50,
    offset: int | None = 0,
    supporter_id: str | None = None,
    status: str | None = None,
) -> str:
    """List recurring subscriptions (monthly / annual gifts).

    Use when: "show me all active recurring donors",
    "what recurring gifts came from this campaign site?".
    Status filter values depend on the Funraise schema (typically
    ``"ACTIVE"``, ``"CANCELED"``, ``"PAUSED"``).
    """
    try:
        with audit_tool_call(
            "list_subscriptions",
            {
                "limit": limit,
                "offset": offset,
                "supporter_id": supporter_id,
                "status": status,
            },
        ) as audit:
            out = _json(
                await _client().list_subscriptions(
                    limit=limit,
                    offset=offset,
                    supporter_id=supporter_id,
                    status=status,
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_subscription(subscription_id: str) -> str:
    """Fetch a single recurring subscription by id."""
    try:
        with audit_tool_call("get_subscription", {"subscription_id": subscription_id}) as audit:
            out = _json(await _client().get_subscription(subscription_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def create_subscription(subscription: dict[str, Any]) -> str:
    """Create a new recurring subscription on behalf of a donor.

    ``subscription`` is the documented payload. At minimum: a
    ``supporter`` reference, ``amount``, ``frequency`` (e.g.
    ``"MONTHLY"``), and a designation / campaign site. Use for
    offline recurring pledge signups (e.g. major-gift officer wrote
    down a check for 12 monthly payments).
    """
    try:
        with audit_tool_call("create_subscription", {"subscription": subscription}) as audit:
            out = _json(await _client().create_subscription(subscription=subscription))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def cancel_subscription(subscription_id: str) -> str:
    """Cancel an active recurring subscription.

    The cancellation is immediate - the donor's card will not be
    charged again. Use ``send_subscription_payment_update_email`` first
    if you want to give the donor a chance to update their card
    before cancelling.
    """
    try:
        with audit_tool_call("cancel_subscription", {"subscription_id": subscription_id}) as audit:
            out = _json(await _client().cancel_subscription(subscription_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def send_subscription_payment_update_email(subscription_id: str) -> str:
    """Email the donor a secure link to update their card on file.

    Use when a recurring gift fails (expired card, new card from
    bank) and the donor needs to update their payment method
    without you touching the card number.
    """
    try:
        with audit_tool_call(
            "send_subscription_payment_update_email",
            {"subscription_id": subscription_id},
        ) as audit:
            out = _json(await _client().send_subscription_payment_update_email(subscription_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Campaign Sites --------------------------------------------------------


@mcp.tool()
async def list_active_campaign_sites(limit: int | None = 50, offset: int | None = 0) -> str:
    """List active (not archived) campaign sites - the live donation pages."""
    try:
        with audit_tool_call(
            "list_active_campaign_sites",
            {"limit": limit, "offset": offset},
        ) as audit:
            out = _json(await _client().list_active_campaign_sites(limit=limit, offset=offset))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def list_archived_campaign_sites(limit: int | None = 50, offset: int | None = 0) -> str:
    """List archived campaign sites (ended campaigns)."""
    try:
        with audit_tool_call(
            "list_archived_campaign_sites",
            {"limit": limit, "offset": offset},
        ) as audit:
            out = _json(await _client().list_archived_campaign_sites(limit=limit, offset=offset))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_campaign_site(uuid: str) -> str:
    """Fetch a single campaign site by UUID.

    Returns the page configuration: branding, copy, form settings,
    designations, goal amounts.
    """
    try:
        with audit_tool_call("get_campaign_site", {"uuid": uuid}) as audit:
            out = _json(await _client().get_campaign_site(uuid))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def publish_campaign_site(uuid: str) -> str:
    """Publish a campaign site (transitions from draft to live)."""
    try:
        with audit_tool_call("publish_campaign_site", {"uuid": uuid}) as audit:
            out = _json(await _client().publish_campaign_site(uuid))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Forms -----------------------------------------------------------------


@mcp.tool()
async def list_forms(limit: int | None = 50, offset: int | None = 0) -> str:
    """List forms (donation forms attached to campaign sites).

    Use when: "what forms are configured?",
    "which form is on the year-end campaign?".
    """
    try:
        with audit_tool_call("list_forms", {"limit": limit, "offset": offset}) as audit:
            out = _json(await _client().list_forms(limit=limit, offset=offset))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Households ------------------------------------------------------------


@mcp.tool()
async def create_household(household: dict[str, Any]) -> str:
    """Create a new household (the address-level donor grouping)."""
    try:
        with audit_tool_call("create_household", {"household": household}) as audit:
            out = _json(await _client().create_household(household=household))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_household(household_id: str) -> str:
    """Fetch a single household by id (returns members + addresses)."""
    try:
        with audit_tool_call("get_household", {"household_id": household_id}) as audit:
            out = _json(await _client().get_household(household_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_household_member_by_supporter(supporter_id: str) -> str:
    """Find the household member record for a given supporter.

    Use when: "what household does supporter <id> belong to?".
    Returns the membership record (or 404 if the supporter isn't in
    a household).
    """
    try:
        with audit_tool_call(
            "get_household_member_by_supporter", {"supporter_id": supporter_id}
        ) as audit:
            out = _json(await _client().get_household_member_by_supporter(supporter_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def add_household_member(household_id: str, member: dict[str, Any]) -> str:
    """Add a supporter to a household (typically a spouse or family member).

    ``member`` is the documented payload - typically ``supporterId``
    plus a relationship tag (e.g. ``"spouse"``, ``"child"``).
    """
    try:
        with audit_tool_call(
            "add_household_member",
            {"household_id": household_id, "member": member},
        ) as audit:
            out = _json(await _client().add_household_member(household_id, member=member))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def remove_household_member(household_id: str, member_id: str) -> str:
    """Remove a supporter from a household.

    The supporter is NOT deleted - they remain in the database
    without a household assignment.
    """
    try:
        with audit_tool_call(
            "remove_household_member",
            {"household_id": household_id, "member_id": member_id},
        ) as audit:
            out = _json(await _client().remove_household_member(household_id, member_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def merge_households(primary_household_id: str, duplicate_household_id: str) -> str:
    """Merge two household records (Funraise keeps the primary).

    Use when two records were accidentally created for the same
    family and you need to consolidate the giving history under one
    household.
    """
    try:
        with audit_tool_call(
            "merge_households",
            {
                "primary_household_id": primary_household_id,
                "duplicate_household_id": duplicate_household_id,
            },
        ) as audit:
            out = _json(
                await _client().merge_households(
                    primary_household_id=primary_household_id,
                    duplicate_household_id=duplicate_household_id,
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def delete_household(household_id: str) -> str:
    """Delete a household record (members are NOT deleted)."""
    try:
        with audit_tool_call("delete_household", {"household_id": household_id}) as audit:
            out = _json(await _client().delete_household(household_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Addresses -------------------------------------------------------------


@mcp.tool()
async def get_address(address_id: str) -> str:
    """Fetch a single address by id."""
    try:
        with audit_tool_call("get_address", {"address_id": address_id}) as audit:
            out = _json(await _client().get_address(address_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def create_address(address: dict[str, Any]) -> str:
    """Create a new address (attaches to a household or supporter).

    ``address`` is the documented payload. At minimum: ``line1``,
    ``city``, ``state``, ``postalCode``, and either ``householdId`` or
    ``supporterId``.
    """
    try:
        with audit_tool_call("create_address", {"address": address}) as audit:
            out = _json(await _client().create_address(address=address))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def delete_address(address_id: str) -> str:
    """Delete an address record."""
    try:
        with audit_tool_call("delete_address", {"address_id": address_id}) as audit:
            out = _json(await _client().delete_address(address_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def list_addresses_by_household(
    household_id: str, limit: int | None = 50, offset: int | None = 0
) -> str:
    """List all addresses attached to a household (often just the one)."""
    try:
        with audit_tool_call(
            "list_addresses_by_household",
            {"household_id": household_id, "limit": limit, "offset": offset},
        ) as audit:
            out = _json(
                await _client().list_addresses_by_household(
                    household_id, limit=limit, offset=offset
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def list_addresses_by_supporter(
    supporter_id: str, limit: int | None = 50, offset: int | None = 0
) -> str:
    """List all addresses attached to a supporter."""
    try:
        with audit_tool_call(
            "list_addresses_by_supporter",
            {"supporter_id": supporter_id, "limit": limit, "offset": offset},
        ) as audit:
            out = _json(
                await _client().list_addresses_by_supporter(
                    supporter_id, limit=limit, offset=offset
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def merge_addresses(primary_address_id: str, duplicate_address_id: str) -> str:
    """Merge two address records into one (Funraise keeps the primary)."""
    try:
        with audit_tool_call(
            "merge_addresses",
            {
                "primary_address_id": primary_address_id,
                "duplicate_address_id": duplicate_address_id,
            },
        ) as audit:
            out = _json(
                await _client().merge_addresses(
                    primary_address_id=primary_address_id,
                    duplicate_address_id=duplicate_address_id,
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


# --- Interactions (supporter activity log) ---------------------------------


@mcp.tool()
async def create_interaction(interaction: dict[str, Any]) -> str:
    """Log a new supporter interaction (call, email, meeting, note).

    ``interaction`` follows the documented shape. At minimum:
    ``supporterId``, ``interactionType`` (e.g. ``"PHONE_CALL"``,
    ``"EMAIL"``, ``"MEETING"``, ``"NOTE"``), and a ``note`` or
    ``summary``.
    Use when: "log that I called Sarah about the year-end ask".
    """
    try:
        with audit_tool_call("create_interaction", {"interaction": interaction}) as audit:
            out = _json(await _client().create_interaction(interaction=interaction))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def get_interaction(interaction_id: str) -> str:
    """Fetch a single interaction by id."""
    try:
        with audit_tool_call("get_interaction", {"interaction_id": interaction_id}) as audit:
            out = _json(await _client().get_interaction(interaction_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def list_interactions_by_supporter(
    supporter_id: str, limit: int | None = 50, offset: int | None = 0
) -> str:
    """List all logged interactions (calls, emails, meetings) for a supporter.

    Use when: "what's the contact history for donor <id>?",
    "when did we last talk to <name>?".
    """
    try:
        with audit_tool_call(
            "list_interactions_by_supporter",
            {"supporter_id": supporter_id, "limit": limit, "offset": offset},
        ) as audit:
            out = _json(
                await _client().list_interactions_by_supporter(
                    supporter_id, limit=limit, offset=offset
                )
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def list_interactions_by_user(
    user_id: str, limit: int | None = 50, offset: int | None = 0
) -> str:
    """List all interactions assigned to a specific staff user.

    Use when: "what's on my todo list this week?",
    "show me the calls my major-gifts officer made last month".
    """
    try:
        with audit_tool_call(
            "list_interactions_by_user",
            {"user_id": user_id, "limit": limit, "offset": offset},
        ) as audit:
            out = _json(
                await _client().list_interactions_by_user(user_id, limit=limit, offset=offset)
            )
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


@mcp.tool()
async def delete_interaction(interaction_id: str) -> str:
    """Delete an interaction record."""
    try:
        with audit_tool_call("delete_interaction", {"interaction_id": interaction_id}) as audit:
            out = _json(await _client().delete_interaction(interaction_id))
            audit.set_result(out)
            return out
    except FunraiseError:
        raise


def main() -> None:
    try:
        mcp.run()
    except FunraiseAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
