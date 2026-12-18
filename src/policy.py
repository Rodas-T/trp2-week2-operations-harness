"""Deterministic Halden Trail policy decisions. No network or payment calls."""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

CENT = Decimal("0.01")
ZERO = Decimal("0")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    sku: str
    paid: Decimal
    already_refunded: Decimal = ZERO
    final_sale: bool = False
    missing_parts: bool = False
    kit_price: Optional[Decimal] = None
    part_list_price: Optional[Decimal] = None
    kit_parts_list_total: Optional[Decimal] = None
    defective: bool = False


@dataclass
class ReturnCase:
    delivered_on: date
    returned_on: date
    lines: list[Line]
    customer_email_matches: bool = True
    order_number_present: bool = True
    gift: bool = False
    company_error: bool = False
    shipping_paid: Decimal = ZERO
    customer_returns_90d: int = 0
    injury_or_safety: bool = False
    legal_threat: bool = False
    open_dispute: bool = False
    replacement_in_stock: bool = True
    replacement_declined: bool = False
    # Retained for compatibility with the starter API. The date is authoritative.
    holiday_window_applies: bool = False


@dataclass
class LineDecision:
    sku: str
    action: str
    amount: Decimal = ZERO
    clauses: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class Decision:
    action: str
    amount: Decimal = ZERO
    approval_required: bool = False
    reason: str = ""
    clauses: list[str] = field(default_factory=list)
    customer_message: str = ""
    line_decisions: list[LineDecision] = field(default_factory=list)
    refund_amount: Decimal = ZERO
    credit_amount: Decimal = ZERO


def _msg(body: str) -> str:
    return f"{body} Halden Trail Support"


def _holiday_delivery(delivered_on: date) -> bool:
    # Change-order window: deliveries Nov 15 through Dec 31 inclusive.
    return delivered_on.month == 11 and delivered_on.day >= 15 or (
        delivered_on.month == 12 and delivered_on.day <= 31
    )


def _remaining(line: Line) -> Decimal:
    remaining = max(ZERO, Decimal(str(line.paid)) - Decimal(str(line.already_refunded)))
    if line.kit_price is not None and line.part_list_price is not None and line.kit_parts_list_total:
        denominator = Decimal(str(line.kit_parts_list_total))
        if denominator > ZERO:
            component_value = Decimal(str(line.kit_price)) * Decimal(str(line.part_list_price)) / denominator
            remaining = min(remaining, component_value)
    if line.missing_parts:
        remaining *= Decimal("0.85")
    return remaining


def decide(case: ReturnCase, approval_limit=Decimal("250"), credit_bonus=Decimal("0"), holiday_window: bool = True) -> Decision:
    # R9: require either an order number or a matching email.
    if not case.order_number_present and not case.customer_email_matches:
        return Decision(
            "ask_customer",
            reason="Order number or matching email required (R9).",
            clauses=["R9"],
            customer_message=_msg("Please provide your order number or the email address used for the order."),
        )

    # R11: these cases must not be processed automatically.
    if case.injury_or_safety or case.legal_threat or case.open_dispute or case.customer_returns_90d > 3:
        return Decision("with_person", reason="Human review required (R11).", clauses=["R11"])

    days = (case.returned_on - case.delivered_on).days
    if days < 0:
        return Decision("with_person", reason="Return date precedes delivery; manual review required.")

    # The delivery date, not a caller-supplied flag, determines the change-order
    # window.  ``holiday_window`` lets a validated change order switch the
    # holiday extension off without editing code.
    refund_window = 45 if (holiday_window and _holiday_delivery(case.delivered_on)) else 30
    if case.holiday_window_applies and not _holiday_delivery(case.delivered_on):
        # Do not silently grant a longer window based on an unsupported flag.
        pass

    line_decisions: list[LineDecision] = []
    for line in case.lines:
        if line.defective:
            if days > 365:
                line_decisions.append(LineDecision(
                    line.sku, "decline", clauses=["R3"],
                    reason="Defect reported outside the one-year warranty period.",
                ))
            elif case.replacement_in_stock and not case.replacement_declined:
                line_decisions.append(LineDecision(
                    line.sku, "replacement", clauses=["R3"],
                    reason="Offer replacement first for a qualifying defect.",
                ))
            else:
                line_decisions.append(LineDecision(
                    line.sku, "refund", money(_remaining(line)), ["R3", "R6"],
                    "Defective item refund after replacement unavailable or declined.",
                ))
            continue

        if line.final_sale:
            line_decisions.append(LineDecision(
                line.sku, "decline", clauses=["R4"],
                reason="Final-sale item is not eligible unless defective.",
            ))
            continue

        if days <= refund_window:
            action, clause = "refund", "R1"
        elif days <= 60:
            action, clause = "credit", "R2"
        else:
            line_decisions.append(LineDecision(
                line.sku, "decline", clauses=["R2"],
                reason="Outside the return window and no defect exception applies.",
            ))
            continue

        amount = _remaining(line)
        clauses = [clause]
        if line.kit_price is not None and line.part_list_price is not None and line.kit_parts_list_total:
            clauses.append("R12")
        if line.missing_parts:
            clauses.append("R7")
        if case.gift:
            action = "credit"
            clauses.append("R8")
        line_decisions.append(LineDecision(line.sku, action, money(amount), clauses))

    # R8 applies to every refund path too: gift recipients receive store credit only.
    if case.gift:
        for item in line_decisions:
            if item.action == "refund":
                item.action = "credit"
                if "R8" not in item.clauses:
                    item.clauses.append("R8")

    refund = sum((d.amount for d in line_decisions if d.action == "refund"), ZERO)
    credit = sum((d.amount for d in line_decisions if d.action == "credit"), ZERO)
    has_money_action = refund > ZERO or credit > ZERO

    # R5: one label fee per return, not one fee per item.
    if has_money_action:
        if case.company_error:
            refund += Decimal(str(case.shipping_paid))
        elif refund > ZERO:
            refund = max(ZERO, refund - Decimal("8"))
        else:
            credit = max(ZERO, credit - Decimal("8"))

    # Change-order bonus applies to late-return store credit, after the label fee.
    if credit > ZERO and days > refund_window and credit_bonus:
        credit = money(credit * (Decimal("1") + Decimal(str(credit_bonus))))

    # R6: refund cannot exceed remaining paid value plus refundable shipping for company error.
    refund_cap = sum(
        (
            _remaining(line)
            for line in case.lines
            if any(
                d.sku == line.sku and d.action == "refund"
                for d in line_decisions
            )
        ),
        ZERO,
    )
    if case.company_error:
        refund_cap += Decimal(str(case.shipping_paid))
    refund = min(refund, refund_cap) if refund > ZERO else ZERO

    refund = money(refund)
    credit = money(credit)
    threshold = Decimal(str(approval_limit))
    credit = money(credit)
    threshold = Decimal(str(approval_limit))
    approval = refund > threshold or credit > threshold

    clauses = []
    for item in line_decisions:
        for clause in item.clauses:
            if clause not in clauses:
                clauses.append(clause)
    if has_money_action:
        if case.company_error:
            if "R5" not in clauses:
                clauses.append("R5")
        elif "R5" not in clauses:
            clauses.append("R5")
    if approval:
        clauses.append("R10")

    actions = {d.action for d in line_decisions}
    if not actions:
        action = "decline"
    elif len(actions) == 1:
        action = next(iter(actions))
    elif actions <= {"refund", "credit"}:
        action = "mixed"
    else:
        action = "mixed"

    amount = money(refund + credit)
    if action == "refund":
        amount = refund
    elif action == "credit":
        amount = credit
    elif action == "replacement" or action == "decline":
        amount = ZERO

    reason = "Per-item decisions calculated under " + (", ".join(clauses) if clauses else "applicable policy") + "."
    if approval:
        message = ""
    elif refund > ZERO and credit > ZERO:
        message = _msg(f"We can offer a refund of ${refund:.2f} and store credit of ${credit:.2f}.")
    elif refund > ZERO:
        message = _msg(f"We can offer a refund of ${refund:.2f}.")
    elif credit > ZERO:
        message = _msg(f"We can offer store credit of ${credit:.2f}.")
    elif any(d.action == "replacement" for d in line_decisions):
        message = _msg("We can offer a replacement for the defective item.")
    else:
        message = ""

    return Decision(
        action, amount, approval, reason, clauses, message,
        line_decisions, refund, credit,
    )
