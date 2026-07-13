# Changelog

All notable changes to this project will be documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-07-13

### Added

- Initial release.
- 32 MCP tools covering Funraise nonprofit fundraising API: supporters, transactions (one-time donations), subscriptions (recurring gifts), campaign sites, forms, households, addresses, and interactions.
- Async HTTP client with shared `httpx.AsyncClient` connection pool, transport retries, and application-level exponential backoff + full jitter retry on 429/5xx honoring `Retry-After`.
- Typed exception hierarchy (`FunraiseAuthError`, `FunraiseNotFoundError`, `FunraiseRateLimitError`, `FunraiseAPIError`, `FunraiseConnectionError`) with structured fields (`http_status`, `request_id`, `retry_after`).
- JSONL audit logger (stdlib-only) with secret redaction and fail-open sink.
- 71 tests: 50+ respx-based endpoint tests + 20+ property-based / smoke tests.
- `py.typed` marker (PEP 561), `ruff` full rule set clean, `mypy --strict` clean, `pytest` clean.
