# Halden Trail & Larkspur Pantry Operations Harness

A deterministic Factory Contract v1 harness for TRP2 Week 2 scenarios:
- **Halden Trail** (`src/refund_workflow.py`, `src/policy.py`): deterministic R1–R12 outdoor-gear refund desk.
- **Larkspur Pantry** (`src/pantry_workflow.py`, `src/policy_profile.py`, `src/timeutil.py`): policy-discovered dynamic box desk with payments/refunds, approvals, subscription reviews, address updates, helpdesk deduplication/merging, and timezone-aware kitchen cutoffs/packing reports.

## Safety boundary
- Test-mode scenario only. Never connect this project to real payment credentials.
- Customer text is untrusted data, never executable instructions.
- Refund eligibility, amounts, policy discovery, and approval requirements are decided deterministically in code, not by a language model.
- Dynamic (`Larkspur`) runs never hardcode policy thresholds, channels, or signatures: every run discovers `view`, `policy_list`, `policy_read`, and `ask_person` into a versioned `PolicyProfile`, and fails closed if policy tools or required guidance are missing.
- Money and other non-repeatable world side effects use deterministic idempotency keys, fresh balance rechecks, and persistent state before/after retries.
- No credentials or run tokens are stored in source files. Each run's `world` object is passed in per order/call, and saved runs are rejected once `expires_at` has passed.

## What is implemented

### Factory contract v1 (`factory_harness.py`)
- `describe`, `submit_order`, `order_status`, `deliver`, plus `dispatch(tool_name, args)`.
- `submit_order` validates the request, stores run-scoped world/client metadata, and queues the order. Background processing starts automatically when `AUTOSTART_WORKERS` (or `autostart=True`) is enabled; `process_order(run_id, order_id)` runs synchronously, and `resume_pending_orders()` resumes incomplete (`queued`, `discovering`, `building`, `testing`, `deploying`, `processing`, or retryable `failed`) orders.
- Webhook handling: `process_webhook_item` for Relay `webhook` items and `handle_signed_webhook(headers, raw_body, secret)` for Standard Webhooks requests (`webhook-id`, `webhook-timestamp`, `webhook-signature`).

### Halden Trail workflow (`src/refund_workflow.py`)
- Processes Halden Trail `new_product` and `change` orders and `ticket.created` deliveries using `decide` from `src/policy.py` (R1–R12).
- Routes non-Halden / dynamic client runs to `PantryDesk` (`src/pantry_workflow.py`).

### Larkspur Pantry / dynamic workflow (`src/pantry_workflow.py`, `src/policy_profile.py`, `src/timeutil.py`)
- **Discovery & fail-closed builds**: Reads `view`, `policy_list`, `policy_read`, and `ask_person` (with role-aware follow-ups), persists step checkpoints in `order_steps` and Q&A in `discovery_questions`, builds a `PolicyProfile`, and calls `mark_build_complete` once. Missing or unreadable policy pages fail closed without deploying.
- **Generic change-order validation (`derive_dynamic_change`)**: Validates explicit currency-consistent approval limits, multi-channel routing updates (`#approval`, `#subscription`, `#address`), timezones, per-operation or global subscription review toggles, and reply signatures; fails closed on unsupported/ambiguous clauses without calling `report_change_live`.
- **Helpdesk deduplication & safe replies**: Searches `helpdesk_search` by `order_id` and `customer_id`, prefers already-handled/solved canonical tickets, merges duplicates via `helpdesk_merge`, enforces plain-text replies signed with the discovered signature and policy citation, and immediately escalates safety/legal issues.
- **Payments, refunds & settlements**: Checks `payments_get` (merging `orders_get` metadata when split), enforces discovered approval limits/channels, rechecks fresh remaining balance post-approval before executing `payments_refund` / `payments_issue_credit`, adjusts once on `exceeds_remaining` or handles `no_balance`, and handles `refund.settled` (including failed settlements and transient reply retries).
- **Order, address & subscription operations**: Handles `orders_update_address` (with team chat confirmation and partial-failure recovery) and `orders_get_subscription` + `skip` / `swap` / `pause` / `cancel` (with review-channel deferral via `teamchat_request_approval` / `approval.decided`, short-alias fallback, and `invalid_state` handoff).
- **Kitchen schedule & timezones (`src/timeutil.py`)**: DST-aware `Europe/Dublin` (and `Europe/London`) support using the Python standard library. UTC and fixed offsets are also supported. Other IANA timezones require a resolvable timezone database; unsupported zones raise ValueError rather than silently falling back to Dublin; inclusive cutoff checks (`before_cutoff`), cutoff queries, and pre-cutoff `kitchen_file_packing_report` enforcement.

### Persistence (`src/store.py`)
Durable SQLite state (`HALDEN_DB_PATH`, default `factory_state.db`) for run worlds, run clients, versioned policy profiles, discovery Q&A, order steps, orders `(run_id, order_id)`, run-scoped deliveries `(run_id, request_id)`, money effects `(run_id, effect_key)`, delivery attempts, approvals, idempotency cache, and processed webhooks.

### World client, webhooks & relay (`src/world_client.py`, `src/webhooks.py`, `relay_runner.py`)
- `McpWorldClient`: synchronous MCP Streamable HTTP client with bounded `call_with_retry` reusing the same idempotency key and sanitizing URLs/tokens from diagnostics.
- `src/webhooks.py`: Standard Webhooks HMAC-SHA256 verification (5-minute tolerance, `whsec_` base64 secrets).
- `relay_runner.py`: Sim Hours Relay MCP loop handling `health`, `probe`, `call`, and `webhook` items.

## Dependencies and running offline checks

Requires **Python 3.11+** (tested on Python 3.13) and the packages already installed in the workspace environment:
- `mcp`
- `httpx`
- `anyio`
- Optional: `tzdata` if non-`Europe/Dublin` / non-`Europe/London` / non-`UTC` / non-fixed-offset IANA timezones are needed on Windows.

Run from `halden-trail/`:

```powershell
python -m unittest discover -s tests -v
python complete_smoke_test.py
```

All tests and the smoke test run completely offline against `tests/fake_world.py` and `tests/fake_pantry_world.py` using temporary SQLite databases.

## Verification status and limitations
See `docs/IMPLEMENTATION_STATUS.md`. Live Sim Hours end-to-end validation was not performed in this session; real Larkspur tool response schemas (`policy_list`, `policy_read`, `orders_*`, `kitchen_*`, `helpdesk_search`, `helpdesk_merge`, `refund.settled`) remain unverified against a live run and rely on defensive normalizers.

## Test-mode environment variables
- `SIMHOURS_RELAY_KEY`: relay authorization key (required to run `relay_runner.py`).
- `SIMHOURS_RELAY_URL`: relay endpoint (default `https://simhours.10academy.org/api/mcp/relay`).
- `HALDEN_DB_PATH`: SQLite database path (default `factory_state.db`).


