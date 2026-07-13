"""Async HTTP client for the Funraise nonprofit fundraising API.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and
  transport-level retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
- **API-key auth** via the ``X-Api-Key`` header. No OAuth dance - one key,
  one header, every request.
- **Versioned base URL** - all helpers prepend ``/api/v2/`` so a future v3
  rollout is one constant change.

Funraise API quirks worth knowing:

- Auth is a single ``X-Api-Key`` header. Generate keys in
  Funraise > Settings > API Keys. There is no separate authorization
  endpoint and no token rotation - one key per integration is the norm.
- All resources live under ``https://api.funraise.io/api/v2/...`` and use
  UUIDs (campaign sites, auction items) or numeric ids (supporters,
  transactions, subscriptions).
- Date-time fields are ISO 8601 strings (e.g. ``"2026-07-13T00:00:00Z"``).
- The Base plan ships with **3,000 requests/month, 1 req/sec sustained,
  5 req/sec burst**. The 1 req/sec cap means calls can take ~1s on
  average; we add retries with backoff for 429s. ``API Plus`` plan
  (10,000 req/mo) is the next tier.
- 401 means the key is missing/invalid; 404 means the resource doesn't
  exist (or was deleted). Funraise returns JSON bodies with a top-level
  ``detail`` or ``message`` field for errors; we surface that on the
  typed exception.
- "Supporter" in Funraise's vocabulary = an individual donor or contact.
  "Household" = the address-level grouping (spouses, family). One
  supporter lives at one primary address but can belong to one household.
- "Transaction" is the canonical term for a donation record - the
  ``/transaction`` endpoints cover one-time donations; the
  ``/subscription`` endpoints cover recurring gifts.
- All write endpoints (POST/PATCH) require the JSON body, not
  form-encoded - the API does not consume ``application/x-www-form-urlencoded``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    FunraiseAPIError,
    FunraiseAuthError,
    FunraiseConnectionError,
    FunraiseError,
    FunraiseNotFoundError,
    FunraiseRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.funraise.io"
DEFAULT_TIMEOUT = 30.0
API_VERSION = "v2"

# Connection pool sizing - httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status -> exception dispatch ---------------------------------------


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("x-correlation-id")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_error_message(body: Any) -> str | None:
    """Pull the human-readable error message from a Funraise error body.

    Funraise returns error JSON in a few shapes:

    - ``{"detail": "..."}`` (DRF-style)
    - ``{"message": "..."}``
    - ``{"errors": {"field": ["msg", ...]}}`` (validation)
    - bare string (rare)
    """
    if isinstance(body, dict):
        for key in ("detail", "message", "error", "title"):
            val = body.get(key)
            if isinstance(val, str) and val:
                return val
        errors = body.get("errors")
        if isinstance(errors, dict):
            for k, v in errors.items():
                if isinstance(v, list) and v:
                    return f"{k}: {v[0]}"
                if isinstance(v, str):
                    return f"{k}: {v}"
    if isinstance(body, str) and body:
        return body[:300]
    return None


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"Funraise resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"Funraise rejected the request (HTTP {r.status_code}). "
        "Check FUNRAISE_API_KEY (regenerate in Funraise > Settings > API Keys)."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "Funraise rate limit hit (HTTP 429). Base plan is 1 req/sec."


def _msg_bad_request(r: httpx.Response) -> str:
    body = _safe_json_or_text(r)
    err = _parse_error_message(body)
    if err:
        return f"Funraise bad request: {err}"
    return f"Funraise bad request (HTTP 400) at {r.url}"


def _msg_server_error(r: httpx.Response) -> str:
    return f"Funraise server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[Callable[[int], bool], type[FunraiseError], Callable[[httpx.Response], str]]
] = [
    (lambda c: c == 404, FunraiseNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), FunraiseAuthError, _msg_auth),
    (lambda c: c == 429, FunraiseRateLimitError, _msg_rate_limit),
    (lambda c: c == 400, FunraiseAPIError, _msg_bad_request),
    (lambda c: 500 <= c < 600, FunraiseAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class FunraiseClient:
    """Async client for the Funraise nonprofit fundraising REST API.

    Authentication: a single ``X-Api-Key`` header. Generate the key in
    Funraise > Settings > API Keys. Every URL is versioned under
    ``/api/v2/...``; helpers below pass the resource path (e.g.
    ``/supporter``) and the client prepends the version prefix.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_key = api_key or os.environ.get("FUNRAISE_API_KEY")

        if not api_key:
            raise FunraiseAuthError(
                "Funraise API key missing. Set FUNRAISE_API_KEY "
                "(generate it in Funraise > Settings > API Keys).",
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
                "User-Agent": f"funraise-mcp/{__version__}",
                "X-Api-Key": self._api_key,
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> FunraiseClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _build_url(self, path: str, params: dict[str, Any] | None) -> str:
        """Compose full URL (with ``/api/v2`` prefix) + optional query string.

        ``path`` is the resource path (e.g. ``/supporter``); the version
        prefix is prepended here. ``params`` is cleaned of ``None`` values
        so ``?foo=bar`` is never sent with empty strings.
        """
        if not params:
            return f"/api/{API_VERSION}{path}"
        clean = {k: str(v) for k, v in params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"/api/{API_VERSION}{path}?{query}" if query else f"/api/{API_VERSION}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors.

        Returns the parsed JSON body (or ``None`` for empty success bodies).
        Raises a typed ``FunraiseError`` subclass on non-2xx.
        """
        url_path = self._build_url(path, params)
        full_url = f"{self._base_url}{url_path}"

        last_exc: FunraiseError | None = None
        for attempt in range(self._max_retries + 1):
            headers = {"Accept": "application/json"}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info(
                "request.start",
                method=method,
                path=url_path,
                attempt=attempt,
            )
            t0 = time.monotonic()
            try:
                response = await self._client.request(
                    method,
                    full_url,
                    json=json,
                    headers=headers,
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
                raise FunraiseConnectionError(
                    f"Network failure calling Funraise {method} {url_path}: {exc}",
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
            except FunraiseRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (FunraiseAPIError, FunraiseAuthError, FunraiseNotFoundError):
                raise
            except FunraiseError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table. Adding a new status code =
        one row, no new branches.
        """
        body = _safe_json_or_text(response)
        request_id = _extract_request_id(response)
        err_msg = _parse_error_message(body)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                # If we extracted a more specific error message, use it.
                if exc_cls in (FunraiseAuthError, FunraiseAPIError) and err_msg:
                    message = f"{msg_fn(response)} ({err_msg})"
                else:
                    message = msg_fn(response)
                if exc_cls is FunraiseRateLimitError:
                    raise exc_cls(
                        message,
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    message,
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise FunraiseAPIError(
            f"Funraise returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Health-check helper ------------------------------------------------

    async def ping(self) -> Any:
        """Hit ``GET /api/v2/supporter?limit=1`` as a credential check.

        Cheap endpoint that requires auth - if the API key is bad, this
        fails fast with 401. Also useful for "is the rate limit reset
        yet?" since the supporter list is paginated and a 1-row call is
        the lightest possible read.
        """
        return await self._request("GET", "/supporter", params={"limit": 1})

    # ===== Supporter resource ================================================
    #
    # GET    /api/v2/supporter                          -> list
    # POST   /api/v2/supporter                          -> create
    # GET    /api/v2/supporter/{id}                     -> get
    # PATCH  /api/v2/supporter/{id}                     -> update
    # POST   /api/v2/supporter/{id}/printYearlySummary  -> yearly summary
    # DELETE /api/v2/supporter/{id}                     -> delete

    async def list_supporters(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
        email: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> Any:
        """List supporters (paginated, filterable).

        Use this to search the donor database by name or email. Default
        ordering is newest-first; pass ``limit`` to bound the page size.
        """
        params: dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "email": email,
            "firstName": first_name,
            "lastName": last_name,
        }
        return await self._request("GET", "/supporter", params=params)

    async def create_supporter(
        self,
        *,
        supporter: dict[str, Any],
    ) -> Any:
        """Create a new supporter (donor / contact) record.

        ``supporter`` is the JSON shape documented at
        https://funraise.stoplight.io/docs/funraise. At minimum: an
        ``email`` or phone number plus a name.  Useful for "this person
        just gave at an event" conversational flows.
        """
        return await self._request("POST", "/supporter", json={"supporter": supporter})

    async def get_supporter(self, supporter_id: str) -> Any:
        """Fetch a single supporter by id (UUID or numeric)."""
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for get_supporter")
        return await self._request("GET", f"/supporter/{supporter_id}")

    async def update_supporter(
        self,
        supporter_id: str,
        *,
        supporter: dict[str, Any],
    ) -> Any:
        """Partial update of a supporter record (PATCH)."""
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for update_supporter")
        return await self._request(
            "PATCH",
            f"/supporter/{supporter_id}",
            json={"supporter": supporter},
        )

    async def print_yearly_summary(self, supporter_id: str) -> Any:
        """Trigger a yearly giving summary email to the supporter.

        The Funraise server enqueues the email; the response confirms
        the request was accepted.
        """
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for print_yearly_summary")
        return await self._request("POST", f"/supporter/{supporter_id}/printYearlySummary")

    async def delete_supporter(self, supporter_id: str) -> Any:
        """Soft-delete a supporter (Funraise keeps the record for audit)."""
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for delete_supporter")
        return await self._request("DELETE", f"/supporter/{supporter_id}")

    # ===== Transaction (donation) resource ===================================
    #
    # GET    /api/v2/transaction                          -> list
    # GET    /api/v2/transaction/{id}                     -> get
    # PATCH  /api/v2/transaction/{id}/supporter           -> move to another supporter
    # POST   /api/v2/transaction                          -> create
    # PATCH  /api/v2/transaction/{id}                     -> update

    async def list_transactions(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
        supporter_id: str | None = None,
        campaign_site_uuid: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> Any:
        """List donation transactions (one-time gifts, not subscriptions).

        Filter by date range (``start_date``/``end_date``, ISO 8601), by
        the originating campaign site UUID, or by the supporting donor.
        """
        params: dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "supporterId": supporter_id,
            "campaignSiteUuid": campaign_site_uuid,
            "startDate": start_date,
            "endDate": end_date,
        }
        return await self._request("GET", "/transaction", params=params)

    async def get_transaction(self, transaction_id: str) -> Any:
        """Fetch a single donation transaction by id."""
        if not transaction_id:
            raise FunraiseAPIError("transaction_id is required for get_transaction")
        return await self._request("GET", f"/transaction/{transaction_id}")

    async def create_transaction(
        self,
        *,
        transaction: dict[str, Any],
    ) -> Any:
        """Create a new one-time donation record (manual entry).

        ``transaction`` is the JSON shape documented at the Funraise
        developer docs. At minimum: ``amount``, ``supporter`` (the
        donor), and a designation or campaign site. Useful for "log a
        cash/check gift" conversational flows.
        """
        return await self._request("POST", "/transaction", json={"transaction": transaction})

    async def update_transaction(
        self,
        transaction_id: str,
        *,
        transaction: dict[str, Any],
    ) -> Any:
        """Update an existing transaction (PATCH)."""
        if not transaction_id:
            raise FunraiseAPIError("transaction_id is required for update_transaction")
        return await self._request(
            "PATCH",
            f"/transaction/{transaction_id}",
            json={"transaction": transaction},
        )

    async def move_transaction(
        self,
        transaction_id: str,
        *,
        new_supporter_id: str,
    ) -> Any:
        """Re-assign a transaction from one supporter to another.

        Use when a gift was logged under the wrong donor (e.g. the
        donor gave under a spouse's name) and you need to fix the
        attribution without re-issuing the donation.
        """
        if not transaction_id:
            raise FunraiseAPIError("transaction_id is required for move_transaction")
        if not new_supporter_id:
            raise FunraiseAPIError("new_supporter_id is required for move_transaction")
        return await self._request(
            "PATCH",
            f"/transaction/{transaction_id}/supporter",
            json={"supporterId": new_supporter_id},
        )

    # ===== Subscription (recurring gift) resource ============================
    #
    # GET    /api/v2/subscription                                    -> list
    # GET    /api/v2/subscription/{id}                               -> get
    # POST   /api/v2/subscription                                    -> create
    # DELETE /api/v2/subscription/{id}                               -> cancel
    # POST   /api/v2/subscription/{id}/updatePaymentMethodEmail     -> send update link

    async def list_subscriptions(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
        supporter_id: str | None = None,
        status: str | None = None,
    ) -> Any:
        """List recurring subscriptions (monthly gifts).

        Filter by status: ``"active"``, ``"canceled"``, ``"paused"`` -
        exact strings depend on the Funraise schema.
        """
        params: dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "supporterId": supporter_id,
            "status": status,
        }
        return await self._request("GET", "/subscription", params=params)

    async def get_subscription(self, subscription_id: str) -> Any:
        """Fetch a single subscription by id."""
        if not subscription_id:
            raise FunraiseAPIError("subscription_id is required for get_subscription")
        return await self._request("GET", f"/subscription/{subscription_id}")

    async def create_subscription(
        self,
        *,
        subscription: dict[str, Any],
    ) -> Any:
        """Create a new recurring subscription.

        ``subscription`` is the documented payload. At minimum: a
        ``supporter`` reference, ``amount``, ``frequency`` (e.g.
        ``"MONTHLY"``), and a payment method or campaign designation.
        """
        return await self._request("POST", "/subscription", json={"subscription": subscription})

    async def cancel_subscription(self, subscription_id: str) -> Any:
        """Cancel an active recurring subscription (DELETE semantics)."""
        if not subscription_id:
            raise FunraiseAPIError("subscription_id is required for cancel_subscription")
        return await self._request("DELETE", f"/subscription/{subscription_id}")

    async def send_subscription_payment_update_email(self, subscription_id: str) -> Any:
        """Email the supporter a secure link to update their card.

        Use when a recurring gift fails and the donor needs to update
        their payment method without you touching the card number.
        """
        if not subscription_id:
            raise FunraiseAPIError(
                "subscription_id is required for send_subscription_payment_update_email"
            )
        return await self._request(
            "POST", f"/subscription/{subscription_id}/updatePaymentMethodEmail"
        )

    # ===== Campaign Site resource ============================================
    #
    # GET  /api/v2/campaignSite/active      -> active sites
    # GET  /api/v2/campaignSite/archived    -> archived sites
    # GET  /api/v2/campaignSite/{uuid}      -> get
    # POST /api/v2/campaignSite/{uuid}/publish -> publish

    async def list_active_campaign_sites(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List active (not archived) campaign sites."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", "/campaignSite/active", params=params)

    async def list_archived_campaign_sites(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List archived campaign sites."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", "/campaignSite/archived", params=params)

    async def get_campaign_site(self, uuid: str) -> Any:
        """Fetch a single campaign site by UUID."""
        if not uuid:
            raise FunraiseAPIError("uuid is required for get_campaign_site")
        return await self._request("GET", f"/campaignSite/{uuid}")

    async def publish_campaign_site(self, uuid: str) -> Any:
        """Publish a campaign site (transitions from draft to live)."""
        if not uuid:
            raise FunraiseAPIError("uuid is required for publish_campaign_site")
        return await self._request("POST", f"/campaignSite/{uuid}/publish")

    # ===== Form resource =====================================================
    #
    # GET /api/v2/form -> paginated list of forms

    async def list_forms(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List forms (donation forms attached to campaign sites)."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", "/form", params=params)

    # ===== Household resource ================================================
    #
    # POST   /api/v2/household                              -> create
    # GET    /api/v2/household/{supporterId}/member         -> get member by supporter
    # DELETE /api/v2/household/{id}/member/{memberId}       -> remove member
    # POST   /api/v2/household/merge                        -> merge two households
    # GET    /api/v2/household/{id}                         -> get
    # DELETE /api/v2/household/{id}                         -> delete
    # POST   /api/v2/household/{id}/member                  -> add member

    async def create_household(
        self,
        *,
        household: dict[str, Any],
    ) -> Any:
        """Create a new household (the address-level donor grouping)."""
        return await self._request("POST", "/household", json={"household": household})

    async def get_household(self, household_id: str) -> Any:
        """Fetch a single household by id."""
        if not household_id:
            raise FunraiseAPIError("household_id is required for get_household")
        return await self._request("GET", f"/household/{household_id}")

    async def get_household_member_by_supporter(self, supporter_id: str) -> Any:
        """Find the household member record for a given supporter.

        Useful when you have a supporter id and want to know which
        household they belong to (so you can pull the spouse's record
        or the shared address).
        """
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for get_household_member_by_supporter")
        return await self._request("GET", f"/household/{supporter_id}/member")

    async def add_household_member(
        self,
        household_id: str,
        *,
        member: dict[str, Any],
    ) -> Any:
        """Add a supporter to a household (typically a spouse or family)."""
        if not household_id:
            raise FunraiseAPIError("household_id is required for add_household_member")
        return await self._request(
            "POST", f"/household/{household_id}/member", json={"member": member}
        )

    async def remove_household_member(
        self,
        household_id: str,
        member_id: str,
    ) -> Any:
        """Remove a supporter from a household.

        Does NOT delete the supporter - they remain in the database
        without a household assignment.
        """
        if not household_id or not member_id:
            raise FunraiseAPIError(
                "household_id and member_id are required for remove_household_member"
            )
        return await self._request("DELETE", f"/household/{household_id}/member/{member_id}")

    async def merge_households(
        self,
        *,
        primary_household_id: str,
        duplicate_household_id: str,
    ) -> Any:
        """Merge two household records (Funraise keeps the primary).

        Use when two records were accidentally created for the same
        family and you need to consolidate the giving history under one
        household.
        """
        if not primary_household_id or not duplicate_household_id:
            raise FunraiseAPIError("primary_household_id and duplicate_household_id are required")
        return await self._request(
            "POST",
            "/household/merge",
            json={
                "primaryHouseholdId": primary_household_id,
                "duplicateHouseholdId": duplicate_household_id,
            },
        )

    async def delete_household(self, household_id: str) -> Any:
        """Delete a household record (members are NOT deleted)."""
        if not household_id:
            raise FunraiseAPIError("household_id is required for delete_household")
        return await self._request("DELETE", f"/household/{household_id}")

    # ===== Address resource ==================================================
    #
    # GET    /api/v2/address/{id}                          -> get
    # DELETE /api/v2/address/{id}                          -> delete
    # GET    /api/v2/household/{id}/address                -> by household
    # POST   /api/v2/address/merge                         -> merge
    # GET    /api/v2/supporter/{id}/address                -> by supporter
    # POST   /api/v2/address                               -> create

    async def get_address(self, address_id: str) -> Any:
        """Fetch a single address by id."""
        if not address_id:
            raise FunraiseAPIError("address_id is required for get_address")
        return await self._request("GET", f"/address/{address_id}")

    async def create_address(
        self,
        *,
        address: dict[str, Any],
    ) -> Any:
        """Create a new address (attaches to a household or supporter)."""
        return await self._request("POST", "/address", json={"address": address})

    async def delete_address(self, address_id: str) -> Any:
        """Delete an address."""
        if not address_id:
            raise FunraiseAPIError("address_id is required for delete_address")
        return await self._request("DELETE", f"/address/{address_id}")

    async def list_addresses_by_household(
        self,
        household_id: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List all addresses attached to a household."""
        if not household_id:
            raise FunraiseAPIError("household_id is required for list_addresses_by_household")
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", f"/household/{household_id}/address", params=params)

    async def list_addresses_by_supporter(
        self,
        supporter_id: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List all addresses attached to a supporter."""
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for list_addresses_by_supporter")
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", f"/supporter/{supporter_id}/address", params=params)

    async def merge_addresses(
        self,
        *,
        primary_address_id: str,
        duplicate_address_id: str,
    ) -> Any:
        """Merge two address records into one (Funraise keeps the primary)."""
        if not primary_address_id or not duplicate_address_id:
            raise FunraiseAPIError("primary_address_id and duplicate_address_id are required")
        return await self._request(
            "POST",
            "/address/merge",
            json={
                "primaryAddressId": primary_address_id,
                "duplicateAddressId": duplicate_address_id,
            },
        )

    # ===== Interaction (task / activity) resource ============================
    #
    # POST   /api/v2/interaction                        -> create
    # GET    /api/v2/supporter/{id}/interaction         -> by supporter
    # GET    /api/v2/user/{id}/interaction              -> by user
    # GET    /api/v2/interaction/{id}                   -> get
    # DELETE /api/v2/interaction/{id}                   -> delete

    async def create_interaction(
        self,
        *,
        interaction: dict[str, Any],
    ) -> Any:
        """Log a new supporter interaction (call, email, meeting, etc.).

        ``interaction`` follows the documented shape. At minimum:
        ``supporterId``, ``interactionType`` (e.g. ``"PHONE_CALL"``,
        ``"EMAIL"``, ``"MEETING"``), and a ``note`` or ``summary``.
        """
        return await self._request("POST", "/interaction", json={"interaction": interaction})

    async def get_interaction(self, interaction_id: str) -> Any:
        """Fetch a single interaction by id."""
        if not interaction_id:
            raise FunraiseAPIError("interaction_id is required for get_interaction")
        return await self._request("GET", f"/interaction/{interaction_id}")

    async def list_interactions_by_supporter(
        self,
        supporter_id: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List all interactions (calls, emails, meetings) for a supporter."""
        if not supporter_id:
            raise FunraiseAPIError("supporter_id is required for list_interactions_by_supporter")
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", f"/supporter/{supporter_id}/interaction", params=params)

    async def list_interactions_by_user(
        self,
        user_id: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List all interactions assigned to a specific staff user."""
        if not user_id:
            raise FunraiseAPIError("user_id is required for list_interactions_by_user")
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        return await self._request("GET", f"/user/{user_id}/interaction", params=params)

    async def delete_interaction(self, interaction_id: str) -> Any:
        """Delete an interaction record."""
        if not interaction_id:
            raise FunraiseAPIError("interaction_id is required for delete_interaction")
        return await self._request("DELETE", f"/interaction/{interaction_id}")
