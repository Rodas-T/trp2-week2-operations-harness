"""Factory contract v1 front-door logic for the Halden Trail and Larkspur Pantry
relay harness.

The relay process calls :func:`dispatch` for contract tools and
:func:`process_webhook_item` for webhook items. Every side effect is persisted
in SQLite and keyed idempotently before/after the world call.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from src.refund_workflow import RefundDesk, extract_webhook_item
from src.store import AmbiguousRunError, StateStore
from src.webhooks import WebhookVerificationError, verify_standard_webhook
from src.world_client import default_client_factory

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get(
    "HALDEN_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "factory_state.db"),
)

# Tests can disable automatic background processing and inject a fake world.
AUTOSTART_WORKERS = True
WORLD_CLIENT_FACTORY: Callable[[dict, str], Any] = default_client_factory
RETRY_DELAYS: tuple = (0.25, 0.5, 1.0, 2.0)

_ACTIVE_ORDERS: set[tuple[str, str]] = set()
_ACTIVE_LOCK = threading.Lock()


def _store() -> StateStore:
    return StateStore(DB_PATH)


def _desk(client_factory: Optional[Callable[[dict, str], Any]] = None) -> RefundDesk:
    return RefundDesk(
        _store(),
        client_factory or WORLD_CLIENT_FACTORY,
        retry_delays=RETRY_DELAYS,
    )


def db():
    """Backward-compatible helper returning a connection to the state DB."""
    _store()
    connection = sqlite3.connect(DB_PATH, timeout=30.0)
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def get_world(run_id: str) -> dict:
    return _store().get_world(run_id)


def saved_reply(message_id: str):
    return _store().saved_message(message_id)


def save_reply(message_id: str, output: dict):
    _store().save_message(message_id, output)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def describe() -> dict:
    return {
        "contract_version": "1",
        "name": "Halden Trail & Larkspur Pantry Relay Harness",
        "version": "1.0.0",
    }


def _start_order_worker(
    run_id: str,
    order_id: str,
    client_factory: Optional[Callable[[dict, str], Any]],
) -> None:
    identity = (run_id, order_id)
    with _ACTIVE_LOCK:
        if identity in _ACTIVE_ORDERS:
            return
        _ACTIVE_ORDERS.add(identity)

    def run() -> None:
        try:
            process_order(run_id, order_id, client_factory=client_factory)
        except Exception:
            logger.exception("Background order worker failed for %s/%s", run_id, order_id)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE_ORDERS.discard(identity)

    threading.Thread(target=run, name=f"order-{run_id}-{order_id}", daemon=True).start()


def _order_profile(args: dict) -> str:
    explicit = str(args.get("profile") or "").strip().lower()
    if explicit in ("halden", "dynamic"):
        return explicit
    client_name = str(args.get("client_name") or "").strip().lower()
    if client_name and "halden" in client_name:
        return "halden"
    return "dynamic"


def _is_resumable_order(order: dict) -> bool:
    state = str(order.get("state") or "")
    if state in ("queued", "discovering", "building", "testing", "deploying", "processing"):
        return True
    if state == "failed" and "retryable" in str(order.get("note") or "").lower():
        return True
    return False


def resume_pending_orders(
    *,
    client_factory: Optional[Callable[[dict, str], Any]] = None,
    run_id: Optional[str] = None,
    order_id: Optional[str] = None,
) -> list[dict]:
    """Restart workers for queued, partially processed or retryable orders.

    Called on relay start-up (and available to tests/operators) so a process
    restart resumes incomplete orders without repeating completed world
    effects (the workflows persist steps and idempotency keys).
    """
    store = _store()
    resumed: list[dict] = []
    for order in store.list_orders(
        states=("queued", "discovering", "building", "testing", "deploying", "processing", "failed")
    ):
        order_run_id = order["run_id"]
        if run_id is not None and order_run_id != str(run_id):
            continue
        if order_id is not None and order["order_id"] != str(order_id):
            continue
        # Never resume an order whose run has expired or missing credentials.
        # One run's recovery must never corrupt or block another run's state.
        if not store.is_run_credential_valid(order_run_id):
            info = store.get_run_credential_info(order_run_id)
            reason = (
                "missing world credentials"
                if info is None
                else f"credentials expired at {info['expires_at']}"
            )
            logger.info(
                "Skipping resumption of order %s/%s: %s",
                order_run_id,
                order["order_id"],
                reason,
            )
            continue
        if not _is_resumable_order(order):
            continue
        identity = (order_run_id, order["order_id"])
        with _ACTIVE_LOCK:
            if identity in _ACTIVE_ORDERS:
                continue
        _start_order_worker(order_run_id, order["order_id"], client_factory)
        resumed.append({"run_id": order_run_id, "order_id": order["order_id"]})
    return resumed


def submit_order(
    args: dict,
    *,
    client_factory: Optional[Callable[[dict, str], Any]] = None,
    autostart: Optional[bool] = None,
) -> dict:
    if not isinstance(args, dict):
        return {"accepted": False, "message": "Order arguments must be an object."}
    required = ["order_id", "run_id", "kind", "client_name", "request_text", "world", "virtual_now"]
    if any(key not in args or args.get(key) is None for key in required):
        return {"accepted": False, "message": "Missing required order fields."}

    kind = args.get("kind")
    if kind not in ("new_product", "change"):
        return {"accepted": False, "message": "Unsupported order kind."}
    if not isinstance(args.get("world"), dict) or not args["world"]:
        return {"accepted": False, "message": "World connection details are missing."}
    world = args["world"]
    mcp_url = str(world.get("mcp_url") or "").strip()
    factory_token = str(world.get("factory_token") or "").strip()
    if not mcp_url or not factory_token:
        return {"accepted": False, "message": "World connection details are incomplete."}
    if kind == "change" and not args.get("product_id"):
        return {"accepted": False, "message": "Missing product_id for change order."}

    order_id = str(args["order_id"])
    run_id = str(args["run_id"])
    product_id = str(args.get("product_id") or order_id)

    store = _store()
    store.save_run_world(run_id, world)
    profile = _order_profile(args)
    store.save_run_client(run_id, str(args.get("client_name") or ""), profile)
    stored_args = {key: value for key, value in args.items() if key != "world"}
    created, order = store.create_order(run_id, order_id, kind, product_id, stored_args)

    should_start = AUTOSTART_WORKERS if autostart is None else autostart
    if should_start and order and _is_resumable_order(order):
        # Duplicate delivery of the same queued/partial/retryable order in this
        # run: only start if no worker is already running for this run-scoped
        # identity. Completed (live) orders are never re-run.
        with _ACTIVE_LOCK:
            already = (run_id, order_id) in _ACTIVE_ORDERS
        if not already:
            _start_order_worker(run_id, order_id, client_factory)

    return {
        "accepted": True,
        "product_id": product_id,
        "message": "Order accepted for processing.",
    }


def process_order(
    run_id: str,
    order_id: str,
    *,
    client_factory: Optional[Callable[[dict, str], Any]] = None,
) -> Optional[dict]:
    return _desk(client_factory).process_order(str(run_id), str(order_id))


def order_status(args: dict) -> dict:
    order_id = args.get("order_id") if isinstance(args, dict) else None
    if not order_id:
        return {"state": "failed", "note": "Missing order_id."}

    store = _store()
    run_id = args.get("run_id") if isinstance(args, dict) else None
    if run_id:
        order = store.get_order(str(run_id), str(order_id))
    else:
        # The contract's order_status carries only order_id. Resolve the newest
        # run for it, then use run-scoped order identity for the lookup.
        resolved_run = store.find_order_run(str(order_id))
        order = store.get_order(resolved_run, str(order_id)) if resolved_run else None
    if not order:
        return {"state": "failed", "note": "Order not found."}

    result = {"state": order["state"]}
    if order.get("stage"):
        result["stage"] = order["stage"]
    if order.get("note"):
        result["note"] = order["note"]
    if order.get("version"):
        result["release"] = order["version"]
    return result


def deliver(args: dict, *, client_factory: Optional[Callable[[dict, str], Any]] = None) -> dict:
    return _desk(client_factory).deliver(args if isinstance(args, dict) else {})


def _resolve_run_for_event(store: StateStore, event: dict, hint: Optional[str] = None) -> Optional[str]:
    if hint:
        return hint
    if not isinstance(event, dict):
        return None
    data = event.get("data") if isinstance(event.get("data"), dict) else event
    if not isinstance(data, dict):
        data = {}
    explicit_run = event.get("run_id") or data.get("run_id")
    if explicit_run:
        return str(explicit_run)
    approval_id = data.get("approval_id")
    if approval_id:
        approval = store.get_approval(str(approval_id))
        if approval and approval.get("run_id"):
            return approval["run_id"]
    subject = data.get("subject")
    if subject:
        # Subject may be a ticket id; find its pending/processed approval.
        with store._connect() as conn:
            row = conn.execute(
                "SELECT run_id FROM approvals WHERE subject = ? OR ticket_id = ? ORDER BY created_at DESC LIMIT 1",
                (subject, subject),
            ).fetchone()
        if row:
            return row[0]
    refund_runs: set[str] = set()
    refund_id = data.get("refund_id") or data.get("id")
    if refund_id:
        refund_runs = {
            e["run_id"] for e in store.find_money_effects(provider_id=str(refund_id))
        }
        if len(refund_runs) == 1:
            return next(iter(refund_runs))
    order_id = data.get("order_id") or data.get("order")
    if order_id:
        effects = store.find_money_effects(order_id=str(order_id))
        if effects:
            runs = {e["run_id"] for e in effects}
            if len(refund_runs) > 1:
                runs &= refund_runs
            if len(runs) == 1:
                return next(iter(runs))
        try:
            run_id = store.find_run_for_product(str(order_id))
        except AmbiguousRunError:
            # Multiple live runs share this product_id and no run_id was given:
            # never apply the event to whichever run happens to be newest.
            run_id = None
        if run_id and (not refund_runs or refund_runs == {run_id}):
            return run_id
    # No cross-run fallback: an event with no resolvable run must never be
    # applied to whichever run happens to be newest in local state.
    return None


def process_webhook_item(
    item: dict,
    *,
    client_factory: Optional[Callable[[dict, str], Any]] = None,
    run_id: Optional[str] = None,
) -> dict:
    """Process a relay ``kind: webhook`` item.

    Relay items are not signed by Sim Hours, so signatures are verified only
    when the item carries Standard Webhooks headers.
    """
    extracted = extract_webhook_item(item)
    event = extracted.get("event") or {}
    headers = extracted.get("headers") or {}
    raw_body = extracted.get("raw_body")
    webhook_id = extracted.get("webhook_id")
    store = _store()
    resolved_run = _resolve_run_for_event(store, event, run_id or item.get("run_id"))

    if headers and not resolved_run:
        return {
            "received": False,
            "handled": False,
            "summary": "Signed webhook could not be matched to a known run; not processed.",
        }
    if headers and resolved_run:
        try:
            world = store.get_world(resolved_run)
        except ValueError:
            world = {}
        secret = world.get("webhook_secret")
        if not secret:
            return {"received": False, "handled": False, "summary": "Webhook signing secret is unavailable."}
        if raw_body is None:
            raw_body = json.dumps(event, separators=(",", ":"))
        try:
            verified = verify_standard_webhook(headers, raw_body, secret)
            webhook_id = webhook_id or verified.get("webhook_id")
        except WebhookVerificationError as exc:
            return {"received": False, "handled": False, "summary": f"Webhook verification failed: {exc.code}."}

    return _desk(client_factory).handle_event(
        event,
        webhook_id=webhook_id,
        run_id_hint=resolved_run,
    )


def handle_signed_webhook(
    headers: dict,
    raw_body: Any,
    secret: str,
    *,
    client_factory: Optional[Callable[[dict, str], Any]] = None,
) -> dict:
    """Verify a Standard Webhooks HTTP delivery and process the event once."""
    try:
        verified = verify_standard_webhook(headers, raw_body, secret)
    except WebhookVerificationError as exc:
        return {"received": False, "handled": False, "error": exc.code}
    body = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else raw_body
    try:
        event = json.loads(body) if isinstance(body, str) else body
    except (ValueError, TypeError):
        return {"received": False, "handled": False, "error": "invalid_json"}
    if not isinstance(event, dict):
        return {"received": False, "handled": False, "error": "invalid_body"}
    store = _store()
    run_id = _resolve_run_for_event(store, event)
    return _desk(client_factory).handle_event(
        event,
        webhook_id=verified.get("webhook_id"),
        run_id_hint=run_id,
    )


def dispatch(tool_name: str, args: dict) -> dict:
    if tool_name == "describe":
        return describe()
    if tool_name == "submit_order":
        return submit_order(args if isinstance(args, dict) else {})
    if tool_name == "order_status":
        return order_status(args if isinstance(args, dict) else {})
    if tool_name == "deliver":
        return deliver(args if isinstance(args, dict) else {})
    raise ValueError(f"Unknown Factory tool: {tool_name}")
