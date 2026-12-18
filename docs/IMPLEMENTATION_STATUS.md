# Implementation status

## Implemented

### Halden Trail desk (`src/refund_workflow.py`, `src/policy.py`)
- Deterministic R1–R12 refund core retained intact and exercised by the original 62 tests.
- Factory contract v1 dispatch (`factory_harness.py`): `describe`, `submit_order`, `order_status`, `deliver`, plus `resume_pending_orders()` covering `queued`, `discovering`, `building`, `testing`, `deploying`, `processing`, and retryable `failed` orders.
- Standard Webhooks signing/verification (`src/webhooks.py`), SQLite persistence (`src/store.py`), MCP client (`src/world_client.py`), and Relay loop (`relay_runner.py`).

### Larkspur Pantry / dynamic desk (`src/pantry_workflow.py`, `src/policy_profile.py`, `src/timeutil.py`)
- **Runtime policy discovery**: Reads `view`, `policy_list`, `policy_read`, and `ask_person` (with role-aware follow-ups), persists step state (`order_steps`) and Q&A (`discovery_questions`), builds a versioned `PolicyProfile`, and fails closed if policy tools/pages are unavailable.
- **Generic change-order validation (`derive_dynamic_change`)**: Validates explicit approval limits (with currency checking), multi-channel routing (`#approval`, `#subscription`, `#address`), timezones, per-operation or global subscription review toggles, and reply signatures; fails closed on ambiguous or unsupported clauses.
- **Payments, refunds, balance rechecks & settlements**: Checks `payments_get` (with `orders_get` metadata merge when split), enforces discovered approval thresholds/channels, rechecks fresh remaining balance post-approval before executing `payments_refund` / `payments_issue_credit`, adjusts once on `exceeds_remaining` or handles zero remaining balance, tracks `dispatched` state for partial-failure recovery, and handles `refund.settled` (settled confirmation, failed settlement handoff, and transient reply retries via `settlement_notified`).
- **Helpdesk deduplication, merging & safe replies**: Searches `helpdesk_search` by `order_id` and `customer_id`, prefers already-handled/solved canonical tickets, merges duplicates via `helpdesk_merge`, enforces plain-text replies with discovered signature and policy citation, and escalates safety/legal issues immediately even without an `order_id`.
- **Order, address & subscription operations**: Handles `orders_update_address` (with team chat confirmation and partial-failure recovery) and `orders_get_subscription` + `skip` / `swap` / `pause` / `cancel` (with review deferral, short-alias fallback on `unknown_tool`, `invalid_state` handoff, and partial-failure recovery).
- **Kitchen schedule, cutoffs & timezones**: Built-in DST-aware `Europe/Dublin` / `Europe/London` fallback (`src/timeutil.py`), inclusive cutoff checks (`before_cutoff`), cutoff queries (without substituting wrong dates when a requested date is missing), and pre-cutoff `kitchen_file_packing_report` enforcement.
- **Cross-run isolation**: Run-scoped `(run_id, order_id)`, `(run_id, request_id)` in `run_deliveries`, `(run_id, effect_key)` in `money_effects`, and `run_id`-scoped `find_run_for_product` / `_resolve_run_for_event`.

## Offline tests

The complete local test suite passes: **97 tests passed**. The offline smoke test also passes against fake worlds only; no network calls were made.
Run from `halden-trail/`:

```powershell
python -m unittest discover -s tests -v
python complete_smoke_test.py
```

Test modules:
- Original 62 tests across `test_delivery.py`, `test_policy.py`, `test_policy_edge_cases.py`, `test_store_and_relay.py`, `test_webhooks.py`, `test_workflow.py`, `test_world_client.py`.
- Larkspur discovery & timezone tests: `test_pantry_discovery.py`, `test_timeutil.py`.
- Larkspur operational regression tests: `test_pantry_workflow.py` (payments/refunds, balance rechecks, settlement failures & retries, approvals & subscription reviews, duplicate search & ticket merging, address & subscription operations, kitchen cutoffs & packing reports, partial-failure recovery, generic change orders, and cross-run isolation).
- `complete_smoke_test.py` exercises both Halden Trail and Larkspur Pantry offline against `FakeWorld` and `FakePantryWorld`.

## Not yet verified / remaining work
1. **Live end-to-end validation has not been performed.** No live Sim Hours run, payment, approval request, deployment, or contract check was executed.
2. **Real Larkspur world tool schemas were not directly observed.** Payloads and field names for `policy_list`, `policy_read`, `orders_get`, `orders_search`, `orders_update_address`, `orders_get_subscription`, `orders_subscription_*`, `kitchen_get_cutoffs`, `kitchen_file_packing_report`, `helpdesk_search`, `helpdesk_merge`, `approval.decided`, and `refund.settled` are modeled in `tests/fake_pantry_world.py` from documented contracts and require live verification.
3. **Non-Dublin/London IANA timezones on Windows**: Without the optional `tzdata` package installed, `src/timeutil.py` supports `Europe/Dublin`, `Europe/London`, `UTC`, and fixed offsets (`UTC+02:00`); other IANA zone names require a resolvable timezone database. Unsupported zones raise `ValueError` rather than silently falling back to Dublin.
4. **Direct HTTP webhook endpoint**: `handle_signed_webhook` is implemented and tested as a function; if a live run delivers webhooks over HTTP rather than Relay `webhook` items, an HTTP server wrapper must expose it.


