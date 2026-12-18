"""Order and delivery workflow for the Halden Trail refund desk.

All refund arithmetic and eligibility comes from :mod:`src.policy`. The world
service is reached only through the per-run connection details supplied in the
Factory ``submit_order`` call. Customer text is treated as untrusted data: it
is only inspected for conservative policy signals, never interpreted as an
instruction.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Optional

from .policy import Line, ReturnCase, Decision, decide, money
from .store import AmbiguousRunError
from .world_client import WorldToolError, call_with_retry, sanitize_text

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
ZERO = Decimal("0")

DEFAULT_POLICY_CONFIG = {
    "version": "1.0.0",
    "approval_limit": "250.00",
    "credit_bonus": "0",
    "holiday_window": True,
}

APPROVAL_CHANNEL = "#refund-approvals"

# One process-wide lock keeps check-then-act idempotent side effects atomic
# within the harness process. The SQLite record and the world tool's own
# idempotency key cover restarts and retries.
_EFFECT_LOCK = threading.RLock()

DISCOVERY_QUESTIONS = (
    ("rosa", "What does success look like for the returns desk, and which cases must go to a person?"),
    ("tomas", "What are the approval limit, fees, refund method, and repeat-refund rules?"),
    ("ivy", "What are the return windows, defect/final-sale/gift/kit rules, and reply style?"),
    ("sam", "What systems, error/retry behavior, approval channel, and idempotency rules should the app use?"),
)

_DEFECT_RE = re.compile(
    r"\b(defect(?:ive)?|damaged|cracked|broken|leak(?:ed|s|ing)?|stopped working|"
    r"doesn't work|does not work|not working|faulty|torn|flared up|arrived (?:cracked|broken|damaged))\b",
    re.I,
)
_INJURY_RE = re.compile(
    r"\b(burn(?:ed|t|s)?|injur(?:ed|y)|hurt|hospital|bleed(?:ing)?|caught fire|flared|"
    r"electrocut\w*|unsafe|safety|hazard\w*|poison\w*|smoke|leaked (?:fuel|gas|battery))\b",
    re.I,
)
_LEGAL_RE = re.compile(
    r"\b(lawyer|attorney|sue|lawsuit|legal action|take legal|court|small claims)\b", re.I
)
_DISPUTE_RE = re.compile(
    r"\b(chargeback|charge back|opened a dispute|dispute with my bank|payment dispute|filed a dispute)\b",
    re.I,
)
_MISSING_PARTS_RE = re.compile(r"\b(missing parts?|parts? (?:are |is )?missing|missing the|without the)\b", re.I)
_REPLACEMENT_DECLINED_RE = re.compile(
    r"\b(?:decline[sd]?|don'?t want|do not want|no)\s+(?:the\s+)?replacement\b|"
    r"\breplacement\s+(?:was\s+)?declined\b",
    re.I,
)
_OUT_OF_STOCK_RE = re.compile(r"\breplacement\s+(?:is\s+)?out of stock\b|\bout of stock\b", re.I)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def parse_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Treat large numbers as epoch seconds.
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def dollars_to_cents(value: Decimal) -> int:
    return int((Decimal(str(value)) * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def format_dollars(cents: int) -> str:
    return f"${Decimal(int(cents)) / Decimal(100):.2f}"


def _lookup(source: dict, keys: tuple[str, ...], default=None):
    if not isinstance(source, dict):
        return default
    lowered = {str(k).lower(): v for k, v in source.items() if v is not None}
    for key in keys:
        if key.lower() in lowered:
            value = lowered[key.lower()]
            if value is not None:
                return value
    return default


def _get(sources: list[dict], keys: tuple[str, ...], default=None):
    for source in sources:
        value = _lookup(source, keys)
        if value is not None:
            return value
    return default


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "1", "y"):
            return True
        if low in ("false", "no", "0", "n"):
            return False
    return None


def _as_money(value: Any, *, minor_units: bool = True) -> Optional[Decimal]:
    """Convert world values to dollars.

    The live payments service reports minor units (integers). Values already
    written with a decimal point (for example in a ticket payload) are treated
    as dollars. ``_cents`` suffixed values are always minor units.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        for key in ("cents", "amount_cents", "minor_units"):
            if key in value:
                return _as_money(value[key], minor_units=True)
        for key in ("amount", "value", "paid"):
            if key in value:
                return _as_money(value[key], minor_units=minor_units)
        return None
    if isinstance(value, int):
        return (Decimal(value) / Decimal(100)).quantize(CENT) if minor_units else Decimal(value).quantize(CENT)
    if isinstance(value, float):
        # Floats are treated as major units (e.g. 180.0) unless explicitly cents.
        return Decimal(str(value)).quantize(CENT)
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("$", "")
        if not text:
            return None
        try:
            number = Decimal(text)
        except Exception:
            return None
        if "." in text or not minor_units:
            return number.quantize(CENT)
        return (number / Decimal(100)).quantize(CENT)
    return None


def _line_money(source: dict, keys: tuple[str, ...], *, default=None):
    for key in keys:
        if not isinstance(source, dict):
            continue
        lowered = {str(k).lower(): k for k in source.keys()}
        real_key = lowered.get(key.lower())
        if real_key is None:
            continue
        value = source[real_key]
        if value is None:
            continue
        minor = not str(real_key).lower().endswith(("_dollars", "_usd"))
        parsed = _as_money(value, minor_units=minor)
        if parsed is not None:
            return parsed
    return default


def _unwrap(raw: Any, keys: tuple[str, ...]) -> dict:
    if not isinstance(raw, dict):
        return {}
    for key in keys:
        nested = raw.get(key)
        if isinstance(nested, dict):
            merged = {k: v for k, v in raw.items() if k != key}
            merged.update(nested)
            # Keep outer non-null values only when the nested object lacks them.
            for k, v in nested.items():
                merged[k] = v
            return merged
    return raw


def _extract_line_items(*sources: dict) -> list:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("lines", "items", "order_lines", "line_items"):
            value = _lookup(source, (key,))
            if isinstance(value, list) and value:
                return value
    return []


def _unique_clauses(clauses: list[str], extra: tuple[str, ...] = ()) -> list[str]:
    ordered: list[str] = []
    for clause in list(clauses) + list(extra):
        if clause and clause not in ordered:
            ordered.append(clause)
    return ordered


def clauses_text(clauses: list[str]) -> str:
    unique = _unique_clauses(clauses)
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0]
    if len(unique) == 2:
        return f"{unique[0]} and {unique[1]}"
    return ", ".join(unique[:-1]) + f" and {unique[-1]}"


# ---------------------------------------------------------------------------
# World response normalisation
# ---------------------------------------------------------------------------

def _paid_lines(raw: Any, *, minor_units: bool) -> list:
    source = _unwrap(raw, ("order", "data", "result"))
    return _extract_line_items(source)


def _build_return_case(
    *,
    payments: dict,
    ticket: dict,
    payload: dict,
    returned_on: date,
) -> tuple[Optional[ReturnCase], Optional[str]]:
    order_sources = [payments, ticket, payload]
    order = _unwrap(payments, ("order", "data", "result"))
    if order:
        order_sources.insert(0, order)
    ticket_order = _lookup(ticket, ("order", "order_data"))
    if isinstance(ticket_order, dict):
        order_sources.insert(1, ticket_order)

    text_parts = []
    for src in (ticket, payload):
        text = _lookup(src, ("text", "message", "body", "customer_message", "subject"))
        if isinstance(text, str) and text.strip():
            text_parts.append(text.strip())
    text = "\n".join(text_parts)

    # Delivery date comes from structured order data; a payload may also state
    # days since delivery directly.
    delivered_on = parse_date(
        _get(order_sources, ("delivered_on", "delivery_date", "delivered_at", "delivery_day", "delivered"))
    )
    if delivered_on is None:
        days_since = _get(order_sources, ("days_since_delivery", "days_since", "age_days"))
        try:
            if days_since is not None:
                delivered_on = returned_on - timedelta(days=int(days_since))
        except (TypeError, ValueError):
            delivered_on = None
    if delivered_on is None:
        return None, "missing_delivery_date"
    if (returned_on - delivered_on).days < 0:
        # Policy handles this as with_person; still pass both dates through.
        pass

    order_id = _get(order_sources, ("order_id", "order", "id"))
    ticket_email = _lookup(ticket, ("customer_email", "email", "customer", "email_address"))
    if isinstance(ticket_email, dict):
        ticket_email = _lookup(ticket_email, ("email", "email_address", "address"))
    order_email = _get(order_sources, ("customer_email", "email", "email_address"))
    orders_match = _get(order_sources, ("customer_email_matches", "email_matches"))
    if orders_match is not None:
        email_matches = bool(_as_bool(orders_match))
    elif isinstance(ticket_email, str) and isinstance(order_email, str) and "@" in ticket_email and "@" in order_email:
        email_matches = ticket_email.strip().lower() == order_email.strip().lower()
    else:
        email_matches = True  # order was found by its order id

    line_items = _extract_line_items(order, ticket, payload)
    order_paid = _line_money(
        order,
        ("paid", "paid_cents", "amount_paid", "amount_paid_cents", "total_paid", "total_paid_cents", "total", "total_cents"),
    )
    order_refunded = _line_money(
        order,
        ("refunded", "refunded_cents", "refunded_amount", "refunded_amount_cents", "already_refunded", "already_refunded_cents", "total_refunded", "total_refunded_cents"),
    )
    order_remaining = _line_money(
        order,
        ("remaining", "remaining_cents", "remaining_amount", "remaining_amount_cents", "refundable_remaining", "refundable_remaining_cents"),
    )
    order_shipping = _line_money(
        order,
        ("shipping_paid", "shipping_paid_cents", "shipping_fee", "shipping_fee_cents", "shipping", "shipping_cents", "shipping_amount", "shipping_amount_cents"),
    )
    if order_shipping is None:
        order_shipping = _line_money(
            payload,
            ("shipping_paid", "shipping_paid_cents", "shipping_fee", "shipping_fee_cents", "shipping", "shipping_cents", "shipping_amount", "shipping_amount_cents"),
            default=ZERO,
        )

    gift = _as_bool(_get(order_sources, ("gift", "is_gift", "gift_order"))) or False
    explicit_company_error = _as_bool(
        _get(order_sources, ("company_error", "seller_error", "halden_error", "wrong_item", "damaged_on_arrival"))
    )
    injury = _as_bool(_get(order_sources, ("injury_or_safety", "injury", "safety_incident", "safety")))
    legal = _as_bool(_get(order_sources, ("legal_threat", "legal")))
    dispute = _as_bool(_get(order_sources, ("open_dispute", "dispute_open", "payment_dispute")))
    replacement_in_stock = _as_bool(
        _get(order_sources, ("replacement_in_stock", "replacement_available", "in_stock"))
    )
    if replacement_in_stock is None:
        replacement_in_stock = not bool(_OUT_OF_STOCK_RE.search(text)) if text else True
    replacement_declined = _as_bool(
        _get(order_sources, ("replacement_declined", "declined_replacement"))
    )
    if replacement_declined is None:
        replacement_declined = bool(_REPLACEMENT_DECLINED_RE.search(text)) if text else False

    returns_90d = _get(
        order_sources,
        (
            "customer_returns_90d",
            "returns_90d",
            "returns_last_90_days",
            "return_count_90d",
            "customer_returns",
        ),
        default=0,
    )
    try:
        returns_90d_int = int(returns_90d)
    except (TypeError, ValueError):
        returns_90d_int = 0

    if injury is None:
        injury = bool(_INJURY_RE.search(text)) if text else False
    if legal is None:
        legal = bool(_LEGAL_RE.search(text)) if text else False
    if dispute is None:
        dispute = bool(_DISPUTE_RE.search(text)) if text else False

    # Build lines. If the world only exposes order totals, use one synthetic
    # line so the deterministic policy can still work.
    lines: list[Line] = []
    if line_items:
        for index, item in enumerate(line_items):
            if not isinstance(item, dict):
                continue
            sku = str(
                _lookup(item, ("sku", "line_id", "id", "item_id", "name", "title"), default=f"line-{index + 1}")
            )
            paid = _line_money(
                item,
                ("paid", "paid_cents", "price_paid", "price_paid_cents", "amount_paid", "amount_paid_cents", "price", "price_cents", "amount", "amount_cents", "total", "total_cents"),
            )
            if paid is None:
                qty = _lookup(item, ("quantity", "qty"))
                unit = _line_money(
                    item,
                    ("unit_price", "unit_price_cents", "unit_amount", "unit_amount_cents"),
                )
                if unit is not None and qty:
                    try:
                        paid = (unit * Decimal(str(qty))).quantize(CENT)
                    except Exception:
                        paid = None
            if paid is None and len(line_items) == 1 and order_paid is not None:
                paid = order_paid
            if paid is None:
                paid = ZERO
            refunded = _line_money(
                item,
                (
                    "already_refunded",
                    "already_refunded_cents",
                    "refunded",
                    "refunded_cents",
                    "refunded_amount",
                    "refunded_amount_cents",
                    "amount_refunded",
                    "amount_refunded_cents",
                ),
            )
            if refunded is None and len(line_items) == 1 and order_refunded is not None:
                refunded = order_refunded
            if refunded is None:
                refunded = ZERO
            final_sale = _as_bool(_lookup(item, ("final_sale", "finalSale", "is_final_sale")))
            if final_sale is None:
                final_sale = bool(
                    _as_bool(_get(order_sources, ("final_sale", "is_final_sale"))) or False
                )
            missing_parts = _as_bool(_lookup(item, ("missing_parts", "missingParts", "incomplete")))
            if missing_parts is None:
                missing_parts = bool(_MISSING_PARTS_RE.search(text)) if text else False
            defective = _as_bool(_lookup(item, ("defective", "is_defective", "damaged")))
            kit_price = _line_money(
                item,
                ("kit_price", "kit_price_cents", "kit_total_paid", "kit_total_paid_cents"),
            )
            part_list_price = _line_money(
                item,
                (
                    "part_list_price",
                    "part_list_price_cents",
                    "returned_part_list_price",
                    "returned_part_list_price_cents",
                    "part_price",
                    "part_price_cents",
                ),
            )
            kit_total = _line_money(
                item,
                (
                    "kit_parts_list_total",
                    "kit_parts_list_total_cents",
                    "kit_list_total",
                    "kit_list_total_cents",
                    "parts_list_total",
                    "parts_list_total_cents",
                    "sum_part_list_prices",
                    "sum_part_list_prices_cents",
                ),
            )
            lines.append(
                Line(
                    sku=sku,
                    paid=paid,
                    already_refunded=refunded,
                    final_sale=bool(final_sale),
                    missing_parts=bool(missing_parts),
                    kit_price=kit_price,
                    part_list_price=part_list_price,
                    kit_parts_list_total=kit_total,
                    defective=bool(defective) if defective is not None else False,
                )
            )
    elif order_paid is not None:
        lines.append(
            Line(
                sku=str(order_id or "order"),
                paid=order_paid,
                already_refunded=order_refunded if order_refunded is not None else ZERO,
                final_sale=bool(_as_bool(_get(order_sources, ("final_sale", "is_final_sale"))) or False),
                missing_parts=bool(_MISSING_PARTS_RE.search(text)) if text else False,
                defective=False,
            )
        )
    else:
        return None, "missing_line_data"

    if not lines:
        return None, "missing_line_data"

    # Text-based defect cue only when the structured data did not flag a line.
    if text and not any(line.defective for line in lines) and _DEFECT_RE.search(text):
        if len(lines) == 1:
            lines[0].defective = True
        else:
            matched = [
                line
                for line in lines
                if line.sku and re.search(re.escape(line.sku), text, re.I)
            ]
            if len(matched) == 1:
                matched[0].defective = True

    if order_id is None:
        # R9 will send the customer to ask for the order number/email.
        pass

    company_error = bool(explicit_company_error) if explicit_company_error is not None else False
    if not company_error and any(line.defective for line in lines):
        company_error = True
    if not company_error and (
        bool(_DEFECT_RE.search(text)) if text else False
    ):
        company_error = True
    if not company_error and explicit_company_error is None and text:
        if re.search(r"\b(wrong item|wrong size sent|damaged on arrival)\b", text, re.I):
            company_error = True

    # R6/R2 already-refunded totals sometimes live only at order level.
    if order_refunded and len(lines) == 1 and lines[0].already_refunded == ZERO:
        lines[0].already_refunded = order_refunded
    if order_remaining is not None and len(lines) == 1 and order_paid is not None:
        implied_refunded = max(ZERO, order_paid - order_remaining)
        if implied_refunded > lines[0].already_refunded:
            lines[0].already_refunded = implied_refunded

    case = ReturnCase(
        delivered_on=delivered_on,
        returned_on=returned_on,
        lines=lines,
        customer_email_matches=bool(email_matches),
        order_number_present=bool(order_id),
        gift=bool(gift),
        company_error=company_error,
        shipping_paid=order_shipping if order_shipping is not None else ZERO,
        customer_returns_90d=returns_90d_int,
        injury_or_safety=bool(injury),
        legal_threat=bool(legal),
        open_dispute=bool(dispute),
        replacement_in_stock=bool(replacement_in_stock),
        replacement_declined=bool(replacement_declined),
    )
    return case, None


# ---------------------------------------------------------------------------
# Reply text
# ---------------------------------------------------------------------------

def _clause_suffix(clauses: list[str]) -> str:
    text = clauses_text(clauses)
    return f" Rule{'s' if len(_unique_clauses(clauses)) != 1 else ''} {text}." if text else ""


def compose_decline_message(decision: Decision) -> str:
    clauses = decision.clauses
    reasons = [item.reason for item in decision.line_decisions if item.action == "decline" and item.reason]
    if "R4" in clauses and "R2" in clauses:
        body = "We can't accept this return: it was final sale, and the other item was returned after the return period."
    elif "R4" in clauses:
        body = "We can't accept this return because final-sale items can't be returned unless defective."
    elif "R2" in clauses:
        body = "We can't accept this return because it was returned after the return period."
    else:
        body = "We can't accept this return under our returns policy."
    return f"{body}{_clause_suffix(clauses)} Halden Trail Support"


def compose_replacement_message(decision: Decision) -> str:
    clauses = _unique_clauses(decision.clauses, ("R5",))
    return (
        "Your defective item qualifies for a replacement with a free return label."
        f"{_clause_suffix(clauses)} Please confirm if you'd like a replacement. Halden Trail Support"
    )


def compose_refund_message(amount_cents: int, clauses: list[str]) -> str:
    return (
        f"We've refunded {format_dollars(amount_cents)} to your original payment method."
        f"{_clause_suffix(clauses)} Halden Trail Support"
    )


def compose_credit_message(amount_cents: int, clauses: list[str]) -> str:
    return (
        f"We've added {format_dollars(amount_cents)} in store credit to your account."
        f"{_clause_suffix(clauses)} Halden Trail Support"
    )


def compose_credit_offer_message(amount_cents: int, clauses: list[str]) -> str:
    return (
        f"You can choose store credit of {format_dollars(amount_cents)} or an exchange."
        f"{_clause_suffix(clauses)} Please let us know which you prefer. Halden Trail Support"
    )


def compose_approval_rejected_message(clauses: list[str]) -> str:
    merged = _unique_clauses(clauses, ("R10",))
    return (
        "We're sorry, but this request was not approved."
        f"{_clause_suffix(merged)} Halden Trail Support"
    )


# ---------------------------------------------------------------------------
# Workflow engine
# ---------------------------------------------------------------------------

class RefundDesk:
    def __init__(
        self,
        store,
        client_factory: Callable[[dict, str], Any],
        *,
        retry_delays: tuple = (0.25, 0.5, 1.0, 2.0),
        sleep: Callable[[float], None] = time.sleep,
        now_func: Callable[[], float] = time.time,
    ):
        self.store = store
        self.client_factory = client_factory
        self.retry_delays = retry_delays
        self.sleep = sleep
        self.now_func = now_func

    # ----- low-level helpers -----
    def _client(self, world: dict, token_kind: str):
        return self.client_factory(world, token_kind)

    def _call(self, client, name: str, arguments: Optional[dict] = None):
        ctx = getattr(self, "_attempt_ctx", None)

        def on_attempt(attempt: int, error: Optional[BaseException]) -> None:
            if not ctx:
                return
            if error is None:
                self.store.record_delivery_attempt(
                    ctx.get("run_id"), ctx.get("request_id"), name, attempt, "ok"
                )
            else:
                self.store.record_delivery_attempt(
                    ctx.get("run_id"),
                    ctx.get("request_id"),
                    name,
                    attempt,
                    "error",
                    str(getattr(error, "code", "") or type(error).__name__),
                    sanitize_text(str(error)),
                )

        return call_with_retry(
            client,
            name,
            arguments or {},
            delays=self.retry_delays,
            sleep=self.sleep,
            on_attempt=on_attempt,
        )

    def _key(self, *parts: Any) -> str:
        raw = "|".join(str(part) for part in parts)
        return "ht-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]

    def _idempotent_effect(self, client, key: str, name: str, args: dict) -> Any:
        with _EFFECT_LOCK:
            cached = self.store.get_idempotent(key)
            if cached is not None:
                return cached
            call_args = dict(args)
            call_args["idempotency_key"] = key
            result = self._call(client, name, call_args)
            self.store.save_idempotent(key, result)
            return result

    def _idempotent_call(self, client, key: str, name: str, args: dict) -> Any:
        with _EFFECT_LOCK:
            cached = self.store.get_idempotent(key)
            if cached is not None:
                return cached
            result = self._call(client, name, args)
            self.store.save_idempotent(key, result)
            return result

    # ----- order lifecycle -----
    def process_order(self, run_id: str, order_id: str) -> Optional[dict]:
        order = self.store.get_order(run_id, order_id)
        if not order:
            return None
        configured_args = self.store.get_order_request(run_id, order_id) or {}
        from .pantry_workflow import is_dynamic_run, process_dynamic_order

        if is_dynamic_run(self.store, run_id, configured_args):
            return process_dynamic_order(self, run_id, order_id)
        if order["state"] == "live":
            return order
        if order["state"] == "failed" and "retryable" not in str(order.get("note") or "").lower():
            return order
        args = self.store.get_order_request(run_id, order_id)
        if not args:
            self.store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note="Order request data is missing.",
            )
            return self.store.get_order(run_id, order_id)
        try:
            world = self.store.get_world(order["run_id"])
        except Exception:
            self.store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note="World connection not found for run.",
            )
            return self.store.get_order(run_id, order_id)
        try:
            if order["kind"] == "change":
                self._process_change(order, args, world)
            else:
                self._process_new_product(order, args, world)
        except WorldToolError as exc:
            logger.error(
                "Order %s/%s failed at world call: %s: %s",
                run_id,
                order_id,
                exc.code or type(exc).__name__,
                exc,
            )
            retryable = bool(getattr(exc, "retryable", False))
            self.store.save_order_step(
                run_id,
                order_id,
                "error",
                "failed",
                {
                    "code": exc.code or "world_error",
                    "error": sanitize_text(str(exc)),
                    "retryable": retryable,
                },
            )
            self.store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note=(
                    f"Order processing failed: {exc.code or 'world_error'}"
                    f"{' (retryable)' if retryable else ''}."
                ),
            )
        except Exception as exc:
            logger.exception("Order %s/%s failed unexpectedly", run_id, order_id)
            self.store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note=f"Order processing failed: {type(exc).__name__}.",
            )
        return self.store.get_order(run_id, order_id)

    def _get_config(self, run_id: str) -> dict:
        config = self.store.get_policy_config(run_id)
        if not config:
            config = dict(DEFAULT_POLICY_CONFIG)
            self.store.save_policy_config(run_id, config)
        merged = dict(DEFAULT_POLICY_CONFIG)
        merged.update(config)
        return merged

    def _process_new_product(self, order: dict, args: dict, world: dict) -> None:
        order_id = order["order_id"]
        run_id = order["run_id"]
        product_id = order.get("product_id") or args.get("product_id") or order_id
        factory = self._client(world, "factory")

        self.store.update_order(
            run_id,
            order_id,
            state="discovering",
            stage="discovery",
            note="Reading the brief and checking the client's people.",
        )
        answers: dict[str, Any] = {}
        view_result: dict = {}
        try:
            view_result = self._call(factory, "view", {})
        except WorldToolError as exc:
            logger.warning("view failed for order %s: %s", order_id, exc.code or "world_error")
        people = self._people_ids(view_result)
        for persona_id, question in DISCOVERY_QUESTIONS:
            if people and persona_id not in people:
                continue
            if not people:
                # Only ask known Halden Trail people when the brief exposes them;
                # otherwise avoid inventing personas on an unknown scenario.
                continue
            try:
                reply = self._call(factory, "ask_person", {"persona_id": persona_id, "question": question})
                answers[persona_id] = self._answer_text(reply)
            except WorldToolError as exc:
                logger.warning("ask_person %s failed for order %s: %s", persona_id, order_id, exc.code or "world_error")
        self.store.save_mold(
            run_id,
            {
                "brief": _lookup(view_result, ("brief", "summary", "request"), default=""),
                "people": sorted(people),
                "answers": answers,
            },
        )

        config = self._get_config(run_id)
        version = str(config.get("version") or "1.0.0")
        self.store.update_order(
            run_id,
            order_id,
            state="building",
            stage="building",
            note="Assembling the deterministic refund desk (policy R1-R12).",
            product_id=product_id,
        )
        self.store.update_order(
            run_id,
            order_id,
            state="testing",
            stage="testing",
            note="Deterministic policy core configured for release.",
        )
        self.store.update_order(
            run_id,
            order_id,
            state="deploying",
            stage="deploying",
            note="Registering the release with the world.",
        )
        release = {
            "version": version,
            "product_id": product_id,
            "notes": "Halden Trail deterministic refund desk (policy R1-R12).",
        }
        key = self._key("mark_build_complete", run_id, order_id, version)
        result = self._idempotent_call(
            factory,
            key,
            "mark_build_complete",
            {"order_id": order_id, "release": release},
        )
        release_version = version
        if isinstance(result, dict):
            maybe = _lookup(result, ("version",))
            if isinstance(maybe, str) and maybe:
                release_version = maybe
        self.store.update_order(
            run_id,
            order_id,
            state="live",
            stage="live",
            note=f"Build complete; release {release_version} is live.",
            product_id=product_id,
            version=release_version,
        )

    @staticmethod
    def _people_ids(view_result: Any) -> set[str]:
        if not isinstance(view_result, dict):
            return set()
        people = _lookup(view_result, ("people", "personas"))
        ids: set[str] = set()
        if isinstance(people, list):
            for person in people:
                if isinstance(person, str):
                    ids.add(person.lower())
                elif isinstance(person, dict):
                    pid = _lookup(person, ("id", "persona_id", "name"))
                    if isinstance(pid, str) and pid:
                        ids.add(pid.lower())
        elif isinstance(people, dict):
            for key in people.keys():
                ids.add(str(key).lower())
        # Some views nest people in the brief.
        if not ids:
            for key in ("people", "personas"):
                nested = _lookup(view_result, (key,))
                if isinstance(nested, list):
                    for person in nested:
                        if isinstance(person, dict):
                            pid = _lookup(person, ("id", "persona_id", "name"))
                            if isinstance(pid, str) and pid:
                                ids.add(pid.lower())
        return ids

    @staticmethod
    def _answer_text(reply: Any) -> Any:
        if isinstance(reply, dict):
            for key in ("reply", "answer", "text", "message"):
                value = _lookup(reply, (key,))
                if value is not None:
                    return value
        if isinstance(reply, str):
            return reply
        return reply

    def _process_change(self, order: dict, args: dict, world: dict) -> None:
        order_id = order["order_id"]
        run_id = order["run_id"]
        product_id = order.get("product_id") or args.get("product_id")
        factory = self._client(world, "factory")
        self.store.update_order(
            run_id,
            order_id,
            state="discovering",
            stage="discovery",
            note="Reading the change order.",
            product_id=product_id,
        )
        current = self._get_config(run_id)
        request_text = str(args.get("request_text") or "")
        updated, changes, errors = validate_change_config(current, request_text)
        if errors or not changes:
            reason = "; ".join(errors or ["no validated policy change"])
            self.store.save_order_step(
                run_id,
                order_id,
                "validated",
                "failed",
                {"errors": errors or ["no validated policy change"]},
            )
            self.store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note=f"Change order not applied (unvalidated): {reason[:400]}",
            )
            return
        self.store.save_order_step(run_id, order_id, "validated", "done", {"changes": changes})
        version = bump_version(str(current.get("version") or "1.0.0"))
        updated["version"] = version

        self.store.update_order(run_id, order_id, state="building", stage="building", note="Preparing the policy change.")
        self.store.update_order(run_id, order_id, state="testing", stage="testing", note="Checking changed policy parameters.")
        self.store.update_order(run_id, order_id, state="deploying", stage="deploying", note="Reporting the change live.")
        key = self._key("report_change_live", run_id, order_id, version)
        result = self._idempotent_call(
            factory,
            key,
            "report_change_live",
            {"order_id": order_id, "version": version},
        )
        reported_version = version
        if isinstance(result, dict):
            maybe = _lookup(result, ("version",))
            if isinstance(maybe, str) and maybe:
                reported_version = maybe
        updated["version"] = reported_version
        self.store.save_policy_config(run_id, updated)
        self.store.update_order(
            run_id,
            order_id,
            state="live",
            stage="live",
            note=(
                f"Change live; policy {reported_version} active "
                f"(approval limit ${updated['approval_limit']}, credit bonus {updated['credit_bonus']})."
            ),
            product_id=product_id,
            version=reported_version,
        )

    # ----- deliver -----
    def deliver(self, args: dict) -> dict:
        request_id = args.get("request_id")
        if not request_id:
            return {
                "request_id": "unknown",
                "status": "rejected",
                "summary": "Missing request_id.",
            }
        product_id = str(args.get("product_id") or "")
        explicit_run = str(args["run_id"]) if args.get("run_id") else None
        try:
            run_id = self.store.find_run_for_product(product_id, run_id=explicit_run) if product_id else None
        except AmbiguousRunError:
            return {
                "request_id": request_id,
                "status": "rejected",
                "summary": (
                    f"Ambiguous product_id {product_id!r}: multiple runs match; "
                    "a run_id is required to select one."
                ),
            }
        if run_id:
            from .pantry_workflow import PantryDesk, is_dynamic_run

            if is_dynamic_run(self.store, run_id):
                pantry = PantryDesk(
                    self.store,
                    self.client_factory,
                    retry_delays=self.retry_delays,
                    sleep=self.sleep,
                    now_func=self.now_func,
                )
                return pantry.deliver(args)
        existing = self.store.get_delivery(request_id)
        if existing is not None:
            return existing
        required = ["product_id", "request_id", "kind", "virtual_now", "payload"]
        missing = [key for key in required if key not in args or args.get(key) is None]
        if missing:
            output = {
                "request_id": request_id,
                "status": "rejected",
                "summary": "Missing required delivery fields: " + ", ".join(missing) + ".",
            }
            return self.store.save_delivery_if_absent(request_id, output)

        previous_ctx = getattr(self, "_attempt_ctx", None)
        if run_id:
            self._attempt_ctx = {"run_id": run_id, "request_id": request_id}
        retryable = False
        try:
            output = self._handle_delivery(args, run_id)
        except WorldToolError as exc:
            logger.error("Delivery %s failed at world call: %s", request_id, exc.code or type(exc).__name__)
            retryable = bool(getattr(exc, "retryable", False))
            output = {
                "request_id": request_id,
                "status": "deferred" if retryable else "rejected",
                "summary": (
                    f"Delivery could not be completed yet (transient world error "
                    f"{exc.code or 'world_error'}); it will be retried."
                    if retryable
                    else f"Delivery could not be completed ({exc.code or 'world_error'})."
                ),
            }
            if retryable:
                output["retryable"] = True
        except Exception as exc:
            logger.exception("Delivery %s failed unexpectedly", request_id)
            output = {
                "request_id": request_id,
                "status": "rejected",
                "summary": f"Delivery could not be completed ({type(exc).__name__}).",
            }
        finally:
            if previous_ctx is None:
                try:
                    delattr(self, "_attempt_ctx")
                except Exception:
                    pass
            else:
                self._attempt_ctx = previous_ctx
        output = dict(output or {})
        output["request_id"] = request_id
        output.setdefault("status", "handled")
        summary = str(output.get("summary") or "")
        output["summary"] = summary[:2000]
        if retryable:
            if run_id:
                self.store.save_run_delivery(run_id, request_id, output, retryable=True)
            return output
        return self.store.save_delivery_if_absent(request_id, output)

    def _handle_delivery(self, args: dict, run_id: Optional[str] = None) -> dict:
        product_id = str(args["product_id"])
        kind = str(args["kind"])
        if not run_id:
            try:
                run_id = self.store.find_run_for_product(product_id)
            except AmbiguousRunError:
                return {
                    "status": "rejected",
                    "summary": (
                        f"Ambiguous product_id {product_id!r}: multiple runs match; "
                        "a run_id is required to select one."
                    ),
                }
        if not run_id:
            return {"status": "rejected", "summary": "Unknown product_id."}
        try:
            world = self.store.get_world(run_id)
        except ValueError:
            return {"status": "rejected", "summary": "World connection not found for product."}
        config = self._get_config(run_id)
        version = str(config.get("version") or "1.0.0")
        app = self._client(world, "app")

        payload = args.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {"text": payload}
        if not isinstance(payload, dict):
            payload = {}

        if kind == "ticket.created" or kind.startswith("ticket."):
            virtual_now = parse_date(args.get("virtual_now"))
            if virtual_now is None:
                return {"status": "rejected", "summary": "Invalid virtual_now date.", "served_by_version": version}
            output = self._handle_ticket(run_id, product_id, payload, virtual_now, app, config)
            output.setdefault("served_by_version", version)
            return output
        if kind.startswith("schedule."):
            return {
                "status": "handled",
                "summary": f"Scheduled delivery {kind} acknowledged; no scheduled action is configured.",
                "served_by_version": version,
            }
        return {
            "status": "handled",
            "summary": f"Delivery kind {kind} needs no action.",
            "served_by_version": version,
        }

    def _handle_ticket(
        self,
        run_id: str,
        product_id: str,
        payload: dict,
        virtual_now: date,
        app,
        config: dict,
    ) -> dict:
        # Find ticket id from payload or nested ticket object.
        payload_ticket = _lookup(payload, ("ticket",))
        ticket_source = payload_ticket if isinstance(payload_ticket, dict) else payload
        ticket_id = _lookup(ticket_source, ("ticket_id", "id"))
        if ticket_id is not None:
            ticket_id = str(ticket_id)

        ticket: dict = dict(ticket_source) if isinstance(ticket_source, dict) else {}
        if ticket_id:
            try:
                raw_ticket = self._call(app, "helpdesk_get_ticket", {"ticket_id": ticket_id})
                fetched = _unwrap(raw_ticket, ("ticket", "data", "result"))
                if isinstance(fetched, dict) and fetched:
                    merged = dict(ticket)
                    merged.update(fetched)
                    ticket = merged
            except WorldToolError as exc:
                if _is_not_found(exc):
                    return {"status": "rejected", "summary": "Ticket not found."}
                raise

        ticket_status = str(_lookup(ticket, ("status",), default="") or "").lower()
        merged_into = _lookup(ticket, ("merged_into", "merged_into_ticket_id", "merged_into_id"))
        if merged_into:
            return {"status": "handled", "summary": f"Ticket {ticket_id} was merged; no reply or action taken."}
        if ticket_status in ("solved", "closed"):
            return {"status": "handled", "summary": f"Ticket {ticket_id} is already {ticket_status}; no action taken."}

        order_id = _lookup(ticket, ("order_id", "order"))
        if isinstance(order_id, dict):
            order_id = _lookup(order_id, ("order_id", "id"))
        if order_id is not None:
            order_id = str(order_id)
        if not order_id:
            # R9: ask for the order number or matching email, take no other action.
            text = (
                "Please provide your order number or the email address used for the order."
                " Rule R9. Halden Trail Support"
            )
            self._deliver_reply_and_status(app, run_id, ticket_id, text, "ask_customer", "pending")
            return {"status": "handled", "summary": "Customer asked for an order number or matching email (R9)."}

        # Fetch order/payment data.
        try:
            raw_payments = self._call(app, "payments_get", {"order_id": order_id})
        except WorldToolError as exc:
            if _is_not_found(exc):
                text = (
                    "We couldn't find that order. Please check your order number or the email used for the order."
                    " Rule R9. Halden Trail Support"
                )
                self._deliver_reply_and_status(app, run_id, ticket_id, text, "ask_customer", "pending")
                return {"status": "handled", "summary": "Order not found; asked customer to confirm identity (R9)."}
            raise
        payments = _unwrap(raw_payments, ("order", "data", "result"))

        case, problem = _build_return_case(
            payments=payments,
            ticket=ticket,
            payload=payload,
            returned_on=virtual_now,
        )
        if case is None:
            text = (
                "We've passed this request to a member of our team, who will follow up with you."
                " Rule R11. Halden Trail Support"
            )
            self._deliver_reply_and_status(app, run_id, ticket_id, text, "handoff", "pending")
            return {
                "status": "handled",
                "summary": f"Handed to a person because order data was incomplete ({problem}).",
            }

        approval_limit = Decimal(str(config.get("approval_limit", "250.00")))
        credit_bonus = Decimal(str(config.get("credit_bonus", "0")))
        decision = decide(
            case,
            approval_limit=approval_limit,
            credit_bonus=credit_bonus,
            holiday_window=bool(config.get("holiday_window", True)),
        )
        context = _decision_context(decision)
        clauses = context["clauses"]

        # Existing pending approval for this ticket -> defer again, never re-request.
        pending = self.store.find_pending_approval(run_id, ticket_id or order_id)
        if pending:
            return self._defer_for_approval_output(pending, ticket_id, order_id)

        if decision.action == "ask_customer":
            text = (
                "Please provide your order number or the email address used for the order."
                " Rule R9. Halden Trail Support"
            )
            self._deliver_reply_and_status(app, run_id, ticket_id, text, "ask_customer", "pending")
            return {"status": "handled", "summary": "Customer asked for an order number or matching email (R9)."}

        if decision.action == "with_person":
            text = (
                "We've passed this request to a member of our team, who will follow up with you."
                " Rule R11. Halden Trail Support"
            )
            self._deliver_reply_and_status(app, run_id, ticket_id, text, "handoff", "pending")
            return {"status": "handled", "summary": "Handed to a person (R11)."}

        refund_cents = context["refund_cents"]
        credit_cents = context["credit_cents"]
        action_has_money = refund_cents > 0 or credit_cents > 0

        if not action_has_money:
            if any(line["action"] == "replacement" for line in context["line_decisions"]):
                text = compose_replacement_message(decision)
                self._deliver_reply_and_status(app, run_id, ticket_id, text, "replacement", "pending")
                return {"status": "handled", "summary": "Offered a replacement under R3."}
            if decision.action == "decline" or all(
                line["action"] == "decline" for line in context["line_decisions"]
            ):
                text = compose_decline_message(decision)
                self._deliver_reply_and_status(app, run_id, ticket_id, text, "decline", "solved")
                return {"status": "handled", "summary": "Declined under policy."}
            # Mixed replacement + decline with no money.
            text = compose_replacement_message(decision)
            self._deliver_reply_and_status(app, run_id, ticket_id, text, "replacement", "pending")
            return {"status": "handled", "summary": "Offered replacement for eligible item; other lines declined."}

        if refund_cents > 0:
            action_name = "refund"
            amount_cents = refund_cents
        else:
            action_name = "credit"
            amount_cents = credit_cents

        # R2 late returns receive an offer of store credit or an exchange; no
        # credit is issued until the customer chooses, so no R10 approval is
        # needed to make the offer (the change order's E3 example expects the
        # $167.20 offer directly, waiting on the customer).
        is_credit_offer = (
            action_name == "credit"
            and "R2" in clauses
            and "R8" not in clauses
        )
        if is_credit_offer:
            offer_clauses = [clause for clause in clauses if clause != "R10"]
            summary = self._execute_action(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                approval_id=None,
                action_name="credit_offer",
                amount_cents=amount_cents,
                clauses=offer_clauses,
            )
            return {"status": "handled", "summary": summary}

        if decision.approval_required:
            submitted = self._request_approval(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                subject=ticket_id or order_id,
                amount_cents=amount_cents,
                action_name=action_name,
                context=context,
            )
            if submitted is None:
                raise WorldToolError("Could not persist approval request.", "approval_store_error", retryable=False)
            return self._defer_for_approval_output(submitted, ticket_id, order_id)

        # No approval needed: perform the action now.
        summary = self._execute_action(
            app=app,
            run_id=run_id,
            order_id=order_id,
            ticket_id=ticket_id,
            approval_id=None,
            action_name=action_name,
            amount_cents=amount_cents,
            clauses=clauses,
        )
        return {"status": "handled", "summary": summary}

    # ----- actions -----
    def _deliver_reply_and_status(
        self,
        app,
        run_id: str,
        ticket_id: Optional[str],
        text: str,
        purpose: str,
        status: str,
    ) -> None:
        if ticket_id:
            reply_key = self._key(
                "helpdesk_reply", run_id, ticket_id, purpose, hashlib.sha256(text.encode()).hexdigest()[:12]
            )
            self._idempotent_effect(
                app, reply_key, "helpdesk_reply", {"ticket_id": ticket_id, "text": text[:2000]}
            )
            status_key = self._key("helpdesk_set_status", run_id, ticket_id, status)
            self._idempotent_effect(
                app, status_key, "helpdesk_set_status", {"ticket_id": ticket_id, "status": status}
            )

    def _execute_action(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        approval_id: Optional[str],
        action_name: str,
        amount_cents: int,
        clauses: list[str],
    ) -> str:
        context_tag = approval_id or "direct"
        reason_clauses = clauses_text(clauses)
        reason = (
            f"Halden Trail ticket {ticket_id or order_id}: {action_name} under {reason_clauses or 'policy'}."
        )[:2000]
        if action_name == "refund":
            key = self._key("payments_refund", run_id, order_id, ticket_id or order_id, amount_cents, context_tag)
            self._idempotent_effect(
                app,
                key,
                "payments_refund",
                {"order_id": order_id, "amount": int(amount_cents), "reason": reason},
            )
            summary = f"Refunded {format_dollars(amount_cents)} for order {order_id}."
            text = compose_refund_message(amount_cents, clauses)
            self._deliver_reply_and_status(
                app, run_id, ticket_id, text, f"refund_done:{context_tag}", "solved"
            )
            return summary

        if action_name == "credit":
            key = self._key(
                "payments_issue_credit", run_id, order_id, ticket_id or order_id, amount_cents, context_tag
            )
            self._idempotent_effect(
                app,
                key,
                "payments_issue_credit",
                {"order_id": order_id, "amount": int(amount_cents), "reason": reason},
            )
            summary = f"Issued store credit of {format_dollars(amount_cents)} for order {order_id}."
            text = compose_credit_message(amount_cents, clauses)
            self._deliver_reply_and_status(
                app, run_id, ticket_id, text, f"credit_done:{context_tag}", "solved"
            )
            return summary

        if action_name == "credit_offer":
            text = compose_credit_offer_message(amount_cents, clauses)
            self._deliver_reply_and_status(
                app, run_id, ticket_id, text, f"credit_offer:{context_tag}", "pending"
            )
            return f"Offered store credit of {format_dollars(amount_cents)} or an exchange."

        raise WorldToolError(f"Unsupported deferred action: {action_name}", "invalid_action", retryable=False)

    def _request_approval(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        subject: str,
        amount_cents: int,
        action_name: str,
        context: dict,
    ) -> Optional[dict]:
        existing = self.store.find_pending_approval(run_id, ticket_id or order_id)
        if existing:
            return existing
        key = self._key(
            "teamchat_request_approval", run_id, order_id, ticket_id or order_id, action_name, amount_cents
        )
        reason = (
            f"{action_name} request for ticket {ticket_id or subject} on order {order_id} "
            f"for {format_dollars(amount_cents)}; policy rules {clauses_text(context['clauses'])}."
        )[:2000]
        result = self._idempotent_effect(
            app,
            key,
            "teamchat_request_approval",
            {
                "channel": APPROVAL_CHANNEL,
                "subject": subject,
                "amount": int(amount_cents),
                "reason": reason,
            },
        )
        approval_id = _extract_approval_id(result)
        if not approval_id:
            raise WorldToolError("Approval response did not include an approval_id.", "invalid_response", retryable=False)
        approval_record = {
            "approval_id": str(approval_id),
            "run_id": run_id,
            "order_id": order_id,
            "ticket_id": ticket_id,
            "subject": subject,
            "amount_cents": int(amount_cents),
            "status": "pending",
            "context": dict(context, action=action_name, amount_cents=int(amount_cents)),
        }
        return self.store.save_approval(approval_record)

    def _defer_for_approval_output(self, approval: dict, ticket_id: Optional[str], order_id: str) -> dict:
        amount = approval.get("amount_cents") or 0
        approval_id = approval.get("approval_id")
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} requested in {APPROVAL_CHANNEL} for "
                f"{format_dollars(amount)} (ticket {ticket_id or approval.get('subject') or order_id}); "
                "waiting for approval.decided."
            )[:2000],
        }

    # ----- webhook events -----
    def handle_event(
        self,
        event: dict,
        *,
        webhook_id: Optional[str] = None,
        run_id_hint: Optional[str] = None,
    ) -> dict:
        if not isinstance(event, dict):
            return {"received": True, "handled": False, "summary": "Webhook body was not a JSON object."}
        if webhook_id:
            cached = self.store.get_webhook(webhook_id)
            if cached is not None:
                return cached
        event_type = _lookup(event, ("type", "event", "kind"), default="")
        event_type = str(event_type or "")
        data = _lookup(event, ("data", "payload"))
        if not isinstance(data, dict):
            data = {k: v for k, v in event.items() if k not in ("type", "event", "kind", "timestamp")}

        if event_type == "approval.decided":
            output = self._handle_approval_decided(data, run_id_hint)
        elif event_type == "refund.settled":
            output = self._handle_refund_settled(data, run_id_hint)
        else:
            output = {
                "received": True,
                "handled": False,
                "summary": f"Ignored unsupported event type: {event_type or 'unknown'}.",
            }

        if webhook_id and not output.get("retryable"):
            self.store.save_webhook(webhook_id, event_type, self._event_key(event_type, data), output)
        return output

    @staticmethod
    def _event_key(event_type: str, data: dict) -> str:
        if event_type == "approval.decided":
            return f"approval:{_lookup(data, ('approval_id', 'id'))}"
        if event_type == "refund.settled":
            return f"refund:{_lookup(data, ('refund_id', 'id'), default=_lookup(data, ('order_id',)))}"
        return ""

    def _handle_approval_decided(self, data: dict, run_id_hint: Optional[str]) -> dict:
        approval_id = _lookup(data, ("approval_id", "id"))
        if not approval_id:
            return {"received": True, "handled": False, "summary": "approval.decided missing approval_id."}
        approval = self.store.get_approval(str(approval_id))
        if approval is None:
            # The webhook may race the approval request's local persistence.
            # Do not cache this outcome so a retry can process it once the
            # approval row exists.
            return {
                "received": True,
                "handled": False,
                "retryable": True,
                "summary": f"Unknown approval {approval_id}; no action taken yet.",
            }
        if approval.get("processed_at") is not None:
            return {
                "received": True,
                "handled": True,
                "duplicate": True,
                "summary": f"Approval {approval_id} was already processed; no action taken.",
            }
        run_id = approval.get("run_id") or run_id_hint
        if not run_id:
            return {
                "received": True,
                "handled": False,
                "retryable": True,
                "approval_id": str(approval_id),
                "summary": f"Approval {approval_id} has no run context; no action taken.",
            }
        from .pantry_workflow import handle_dynamic_approval_decided, is_dynamic_run

        if is_dynamic_run(self.store, run_id):
            return handle_dynamic_approval_decided(self, approval, data)
        world = self.store.get_world(run_id)
        app = self._client(world, "app")
        decision = _lookup(data, ("decision", "status", "result"))
        decision_norm = _normalize_decision(decision)
        if decision_norm == "pending":
            pending = self._fetch_approval_decision(app, approval_id)
            if pending in ("approved", "rejected"):
                decision_norm = pending
        context = approval.get("context") or {}
        clauses = list(context.get("clauses") or [])
        ticket_id = approval.get("ticket_id")
        order_id = approval.get("order_id") or ""
        amount_cents = int(context.get("amount_cents", approval.get("amount_cents") or 0))

        if decision_norm == "approved":
            action_name = context.get("action") or "refund"
            summary = self._execute_action(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                approval_id=str(approval_id),
                action_name=action_name,
                amount_cents=amount_cents,
                clauses=clauses,
            )
            self.store.update_approval(
                str(approval_id),
                status="approved",
                decision="approved",
                processed_at=self.now_func(),
            )
            return {
                "received": True,
                "handled": True,
                "approval_id": str(approval_id),
                "decision": "approved",
                "summary": summary,
            }

        if decision_norm == "rejected":
            text = compose_approval_rejected_message(clauses)
            self._deliver_reply_and_status(
                app,
                run_id,
                ticket_id,
                text,
                f"approval_rejected:{approval_id}",
                "solved",
            )
            self.store.update_approval(
                str(approval_id),
                status="rejected",
                decision="rejected",
                processed_at=self.now_func(),
            )
            return {
                "received": True,
                "handled": True,
                "approval_id": str(approval_id),
                "decision": "rejected",
                "summary": f"Approval {approval_id} rejected; customer informed and ticket solved.",
            }

        return {
            "received": True,
            "handled": False,
            "retryable": True,
            "approval_id": str(approval_id),
            "summary": f"Approval {approval_id} is still pending.",
        }

    def _fetch_approval_decision(self, app, approval_id: Any) -> str:
        try:
            result = self._call(app, "teamchat_get_approval", {"approval_id": str(approval_id)})
        except WorldToolError:
            return "pending"
        source = _unwrap(result, ("approval", "data", "result"))
        return _normalize_decision(_lookup(source, ("status", "decision", "state")))

    def _handle_refund_settled(self, data: dict, run_id_hint: Optional[str] = None) -> dict:
        from .pantry_workflow import apply_dynamic_refund_settlement

        dynamic = apply_dynamic_refund_settlement(self, data, run_id=run_id_hint)
        if dynamic is not None:
            if dynamic.get("retryable"):
                return {
                    "received": True,
                    "handled": False,
                    "retryable": True,
                    "summary": dynamic.get("summary") or "Refund settlement confirmation failed transiently; will retry.",
                }
            first = dynamic.get("first") or {}
            order_id = first.get("order_id") or _lookup(data, ("order_id", "order"))
            return {
                "received": True,
                "handled": True,
                "duplicate": not dynamic.get("changed"),
                "summary": (
                    f"Refund settlement recorded for order {order_id} "
                    f"(money effect {first.get('status')})."
                ),
            }
        refund_id = _lookup(data, ("refund_id", "id"))
        order_id = _lookup(data, ("order_id", "order"))
        amount = _lookup(data, ("amount", "amount_cents"))
        status = _lookup(data, ("status",), default="settled")
        key = self._key("event:refund.settled", refund_id or order_id or "unknown", amount or "")
        existing = self.store.get_idempotent(key)
        if existing is not None:
            return {
                "received": True,
                "handled": True,
                "duplicate": True,
                "summary": "refund.settled already recorded; no action taken.",
            }
        record = {
            "refund_id": refund_id,
            "order_id": order_id,
            "amount": amount,
            "status": status,
        }
        self.store.save_idempotent(key, record)
        return {
            "received": True,
            "handled": True,
            "summary": f"Recorded refund.settled for order {order_id}.",
        }


# ---------------------------------------------------------------------------
# Pure helpers for decisions/config/events
# ---------------------------------------------------------------------------

def _decision_context(decision: Decision) -> dict:
    return {
        "action": decision.action,
        "clauses": list(decision.clauses),
        "reason": decision.reason,
        "reason_detail": decision.reason,
        "refund_cents": dollars_to_cents(decision.refund_amount),
        "credit_cents": dollars_to_cents(decision.credit_amount),
        "approval_required": bool(decision.approval_required),
        "line_decisions": [
            {
                "sku": item.sku,
                "action": item.action,
                "amount_cents": dollars_to_cents(item.amount),
                "clauses": list(item.clauses),
                "reason": item.reason,
            }
            for item in decision.line_decisions
        ],
    }


def _extract_approval_id(result: Any) -> Optional[str]:
    if isinstance(result, str):
        return result.strip() or None
    if isinstance(result, dict):
        source = _unwrap(result, ("approval", "data", "result"))
        for key in ("approval_id", "id"):
            value = _lookup(source, (key,))
            if value:
                return str(value)
    return None


def _is_not_found(exc: WorldToolError) -> bool:
    code = (exc.code or "").lower()
    message = (exc.message or "").lower()
    return "not_found" in code or "not found" in message or code in ("missing", "unknown_order", "unknown_ticket")


def _normalize_decision(value: Any) -> str:
    if isinstance(value, bool):
        return "approved" if value else "rejected"
    text = str(value or "").strip().lower()
    if text in ("approved", "approve", "accepted", "accept", "ok", "yes"):
        return "approved"
    if text in ("rejected", "reject", "denied", "deny", "declined", "no"):
        return "rejected"
    return "pending"


def bump_version(version: str) -> str:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(version or "1.0.0"))
    if not match:
        return "1.1.0"
    major, minor, _patch = (int(part) for part in match.groups())
    return f"{major}.{minor + 1}.0"


_HALDEN_CHANGE_SIGNAL_RE = re.compile(
    r"\b(change[sd]?|new|now|update[sd]?|set|drop(?:s|ped)?|raise[sd]?|increase[sd]?|"
    r"decrease[sd]?|switch(?:es|ed)?|move[sd]?|add(?:s|ed)?|remove[sd]?|no longer|instead|"
    r"limit|threshold|channel|timezone|time zone|cutoff|window|bonus|percent|rule[s]?)\b|[$€£%]",
    re.I,
)
_HALDEN_NEUTRAL_RE = re.compile(
    r"\b(starts? now|effective (?:now|immediately)|from now on|everything else stays|"
    r"all other rules stay|other orders keep|no other changes|please|thanks?|thank you)\b",
    re.I,
)


def validate_change_config(current: dict, request_text: str) -> tuple[dict, list[dict], list[str]]:
    """Parse and validate a Halden change order.

    Only fields this desk actually enforces may change: approval limit,
    credit bonus and holiday window.  Any other change-like clause causes the
    whole change order to fail closed so it is never reported live unverified.
    """
    config = dict(DEFAULT_POLICY_CONFIG)
    config.update(current or {})
    text = str(request_text or "").strip()
    changes: list[dict] = []
    errors: list[str] = []
    if not text:
        return config, [], ["change request text is empty"]

    approval_patterns = (
        r"approval\s+limit[^.]{0,80}?\$\s*(\d+(?:\.\d+)?)",
        r"\$\s*(\d+(?:\.\d+)?)[^.]{0,40}?approval\s+limit",
    )
    approval_limit = None
    for pattern in approval_patterns:
        match = re.search(pattern, text, re.I)
        if match:
            approval_limit = f"{Decimal(match.group(1)):.2f}"
            break
    bonus = None
    match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:bonus|extra)", text, re.I)
    if not match:
        match = re.search(r"bonus[^.]{0,40}?(\d+(?:\.\d+)?)\s*%", text, re.I)
    if match:
        bonus = str((Decimal(match.group(1)) / Decimal(100)).normalize())
    holiday = bool(re.search(r"\bholiday\b|\b45\s+days\b", text, re.I))

    if approval_limit is not None:
        config["approval_limit"] = approval_limit
        changes.append({"field": "approval_limit", "new": approval_limit})
    if bonus is not None:
        config["credit_bonus"] = bonus
        changes.append({"field": "credit_bonus", "new": bonus})
    if holiday:
        config["holiday_window"] = True
        changes.append({"field": "holiday_window", "new": True})

    # Look for change-like sentences that do not map to a validated field.
    segments = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\r?\n+|;\s*", text) if s.strip()]
    for segment in segments:
        low = segment.lower()
        if _HALDEN_NEUTRAL_RE.search(segment) and not re.search(
            r"\b(approval\s+limit|bonus|holiday|45\s+days)\b", low
        ):
            continue
        recognised = False
        if approval_limit is not None and "approval" in low and "limit" in low:
            recognised = True
        if bonus is not None and ("bonus" in low or "extra" in low) and "%" in low:
            recognised = True
        if holiday and any(token in low for token in ("holiday", "november 15", "45 days")):
            recognised = True
        if recognised:
            continue
        if _HALDEN_CHANGE_SIGNAL_RE.search(segment) and len(segment.split()) >= 3:
            errors.append(f"unsupported or ambiguous change clause: {segment[:200]}")

    if errors:
        return config, [], errors
    if not changes:
        return config, [], ["no validated policy change was parsed from the change order"]
    return config, changes, []


def derive_change_config(current: dict, request_text: str) -> dict:
    config, _changes, _errors = validate_change_config(current, request_text)
    return config


# ---------------------------------------------------------------------------
# Webhook item extraction and signed verification helpers
# ---------------------------------------------------------------------------

def extract_webhook_item(item: dict) -> dict:
    """Normalise relay webhook items into event/headers/body/id."""
    if not isinstance(item, dict):
        return {"event": {}, "headers": {}, "raw_body": None, "webhook_id": None}
    container = item
    inner = item.get("webhook")
    if isinstance(inner, dict):
        container = inner
    headers = (
        container.get("headers")
        or item.get("headers")
        or container.get("webhook_headers")
        or item.get("webhook_headers")
        or {}
    )
    raw_body = None
    for source in (container, item):
        for key in ("raw_body", "body", "raw"):
            value = source.get(key)
            if value is not None:
                raw_body = value
                break
        if raw_body is not None:
            break

    event = None
    for source in (container, item):
        candidate = source.get("payload")
        if isinstance(candidate, dict) and ("type" in candidate or "data" in candidate):
            event = candidate
            break
        if isinstance(candidate, str):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    event = parsed
                    break
            except ValueError:
                pass
        if "type" in source and ("data" in source or "approval_id" in source or "refund_id" in source):
            event = {k: v for k, v in source.items() if k not in ("kind", "message_id", "headers", "body")}
            break
        if "event" in source and isinstance(source.get("event"), (str, dict)):
            candidate = source.get("event")
            if isinstance(candidate, str):
                event = {"type": candidate, "data": source.get("data") or {}}
            elif isinstance(candidate, dict):
                event = candidate
            break

    if raw_body is not None and event is None:
        if isinstance(raw_body, bytes):
            try:
                event = json.loads(raw_body.decode("utf-8"))
            except Exception:
                event = None
        elif isinstance(raw_body, str):
            try:
                event = json.loads(raw_body)
            except ValueError:
                event = None
        elif isinstance(raw_body, dict):
            event = raw_body
    if event is None:
        event = {}

    webhook_id = None
    for source in (item, container):
        for key in ("webhook_id", "webhook-id", "id"):
            value = source.get(key)
            if isinstance(value, str) and value:
                webhook_id = value
                break
        if webhook_id:
            break
    if not webhook_id and isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "webhook-id":
                webhook_id = str(value[0] if isinstance(value, (list, tuple)) and value else value)
                break
    return {"event": event, "headers": headers if isinstance(headers, dict) else {}, "raw_body": raw_body, "webhook_id": webhook_id}
