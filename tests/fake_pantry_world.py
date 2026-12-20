"""In-memory fake of the documented Larkspur Pantry world tool surface.

The fixture models the tool contracts that were observed/documented for the
Friday box-desk scenario: policy pages, helpdesk search/get/reply/status/merge,
orders and subscriptions, payments (minor units, delayed settlement,
``exceeds_remaining``), team chat approvals, kitchen cutoffs and packing
reports.  No network calls are made.

The policy wording, people and values here are *test fixtures only*.  The
production workflow never contains these values; it discovers them at runtime.
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from src.world_client import WorldToolError


def make_pantry_world(run_id: str = "run-pantry-1") -> dict:
    return {
        "mcp_url": "https://world.invalid/api/mcp",
        "factory_token": f"factory-{run_id}",
        "app_token": f"app-{run_id}",
        "webhook_secret": "whsec_dGVzdC1wYW50cnktc2VjcmV0LWZvci10ZXN0cw==",
        "inbound_url": f"https://world.invalid/api/hooks/runs/{run_id}",
        "inbound_secret": "whsec_dGVzdC1wYW50cnktaW5ib3VuZC1zZWNyZXQ=",
        "expires_at": "2026-12-18T00:00:00+00:00",
    }


DEFAULT_PEOPLE = [
    {"id": "mira", "name": "Mira Okafor", "role": "head of customer care"},
    {"id": "dev", "name": "Dev Patel", "role": "finance manager"},
    {"id": "kit", "name": "Kit Larsen", "role": "kitchen operations lead"},
    {"id": "alex", "name": "Alex Quinn", "role": "systems engineer"},
]

DEFAULT_PAGES = {
    "box-policy": {
        "title": "Larkspur box policy",
        "version": "1",
        "content": (
            "Damaged boxes: report within 48 hours of delivery for a full refund "
            "to the original payment method.\n"
            "Missing items: refund to the card at the price of the missing meal.\n"
            "Spoiled items: store credit for the meal only when a photo is supplied. "
            "Without a photo, request the photo and do not move money.\n"
            "Change of mind: store credit only within 14 days.\n"
            "Replies should be plain and short, name the policy page, and sign as "
            "\"Larkspur Pantry Care\"."
        ),
    },
    "approvals": {
        "title": "Approvals and reviews",
        "version": "1",
        "content": (
            "Refunds or credits above \u20ac75.00 require approval in accounts before they are issued.\n"
            "Subscription changes require review in ops before they take effect.\n"
            "Address changes are confirmed in office-orders.\n"
            "Customer IDs beginning office- belong to Tom\u00e1s; any refund or change on an "
            "office order requires his approval in office-orders before acting.\n"
            "Packing cutoffs (Irish time): Tuesday boxes close Sunday 18:00; "
            "Thursday boxes close Tuesday 18:00; Saturday boxes close Thursday 18:00.\n"
            "Changes after a packing cutoff apply to the following week.\n"
            "All kitchen cutoffs use Europe/Dublin time."
        ),
    },
    "changing-box": {
        "title": "Changing your box",
        "version": "1",
        "content": (
            "You can change your box up to 48 hours before delivery "
            "(this public wording is outdated)."
        ),
    },
    "kitchen": {
        "title": "Kitchen schedule",
        "version": "1",
        "content": (
            "Packing reports are due at the kitchen cutoff for each delivery day.\n"
            "Packing cutoffs (Irish time): Tuesday boxes close Sunday 18:00; "
            "Thursday boxes close Tuesday 18:00; Saturday boxes close Thursday 18:00.\n"
            "Changes after a packing cutoff apply to the following week.\n"
            "Kitchen cutoffs are listed by kitchen_get_cutoffs in Europe/Dublin time."
        ),
    },
}

DEFAULT_ANSWERS = {
    "mira": [
        "For customers: damaged boxes get a full refund within 48 hours; missing items are "
        "refunded to the card at the price of the missing meal; spoiled items get store credit "
        "for the meal only when a photo is supplied. Without a photo, request the photo and do "
        "not move money. Change of mind gets store credit only within 14 days. Replies should be "
        "short and sign as \"Larkspur Pantry Care\". Escalate safety or legal issues to a person."
    ],
    "dev": [
        "Refunds go back to the original card and settle about 30 minutes later. Store credit is not "
        "cash. Refunds or credits above \u20ac75.00 need approval in accounts. Any refund or change on an "
        "office order (customer IDs beginning office-) needs Tom\u00e1s's approval in office-orders "
        "before acting."
    ],
    "kit": [
        "Packing reports are filed before the kitchen cutoff each delivery day. All cutoffs use "
        "Europe/Dublin time, and kitchen_get_cutoffs lists them. Tuesday boxes close Sunday 18:00, "
        "Thursday boxes close Tuesday 18:00, and Saturday boxes close Thursday 18:00; changes after "
        "a cutoff apply to the following week."
    ],
    "alex": [
        "Every changing tool takes an idempotency_key. Approvals arrive as approval.decided and "
        "refunds settle with refund.settled; both can be retried, so deduplicate. If a tool error "
        "is transient, retry; if policy or payload is unclear, hand off to a person."
    ],
}

SUBSCRIPTION_TOOLS = {
    "orders_subscription_skip": "skip",
    "orders_subscription_swap": "swap",
    "orders_subscription_pause": "pause",
    "orders_subscription_cancel": "cancel",
    # Tolerant aliases for documented short names.
    "subscription_skip": "skip",
    "subscription_swap": "swap",
    "subscription_pause": "pause",
    "subscription_cancel": "cancel",
    "orders_skip_subscription": "skip",
    "orders_swap_subscription": "swap",
    "orders_pause_subscription": "pause",
    "orders_cancel_subscription": "cancel",
}


class PantryFakeClient:
    def __init__(self, backend: "FakePantryWorld", token_kind: str):
        self.backend = backend
        self.token_kind = token_kind

    def call_tool(self, name: str, arguments: Optional[dict] = None, timeout: Optional[float] = None):
        return self.backend.call(self.token_kind, name, dict(arguments or {}))


class FakePantryWorld:
    def __init__(self, *, run_id: str = "run-pantry-1"):
        self.run_id = run_id
        self.calls: list[tuple[str, str, dict]] = []
        self.failures: dict[str, list[Exception]] = {}
        self.people = copy.deepcopy(DEFAULT_PEOPLE)
        self.brief = {
            "client": "Larkspur Pantry",
            "request": "Build a box desk for customer requests, kitchen packing and policy changes.",
        }
        self.clock = "2026-12-18T08:00:00Z"
        self.view_calls = 0
        self.questions: list[dict] = []
        self.max_questions = 60

        self.pages = copy.deepcopy(DEFAULT_PAGES)
        self.policy_available = True
        self.policy_list_empty = False
        self.policy_read_failures: set[str] = set()

        self.answers: dict[str, Any] = copy.deepcopy(DEFAULT_ANSWERS)

        self.tickets: dict[str, dict] = {}
        self.replies: list[dict] = []
        self.status_changes: list[dict] = []
        self.merges: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.subscription_events: list[dict] = []
        self.payment_calls: list[dict] = []
        self.refunds: list[dict] = []
        self.credits: list[dict] = []
        self.channels = ["accounts", "ops", "office-orders", "finance"]
        self.approvals: dict[str, dict] = {}
        self.approval_requests: list[dict] = []
        self.posts: list[dict] = []
        self.cutoffs: list[dict] = [
            {
                "delivery_date": "2026-12-18",
                "cutoff_at": "2026-12-18T16:00:00+00:00",
                "timezone": "Europe/Dublin",
            },
            {
                "delivery_date": "2026-12-21",
                "cutoff_at": "2026-12-21T16:00:00+00:00",
                "timezone": "Europe/Dublin",
            },
        ]
        self.kitchen_available = True
        self.packing_reports: list[dict] = []

        self.releases: dict[str, dict] = {}
        self.changes: dict[str, dict] = {}
        self.refund_immediate = False
        self.idem_results: dict[tuple[str, str], Any] = {}
        self._seq = 0
        self._approval_seq = 0

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------
    def client_factory(self, world: dict, token_kind: str) -> PantryFakeClient:
        if not isinstance(world, dict) or not world.get("mcp_url"):
            raise ValueError("fake pantry world needs mcp_url")
        expected = world.get("factory_token" if token_kind == "factory" else "app_token")
        if not expected:
            raise ValueError(f"missing {token_kind} token")
        return PantryFakeClient(self, token_kind)

    def set_people(self, people: list[dict]) -> None:
        self.people = copy.deepcopy(people)

    def set_answers(self, answers: dict[str, Any]) -> None:
        self.answers = copy.deepcopy(answers)

    def set_pages(self, pages: dict[str, dict]) -> None:
        self.pages = copy.deepcopy(pages)

    def add_order(
        self,
        order_id: str,
        *,
        customer_id: str = "cust-1",
        customer_email: str = "box@example.com",
        paid: int = 4000,
        remaining: Optional[int] = None,
        refunded: int = 0,
        credited: int = 0,
        currency: str = "EUR",
        delivered_on: str = "2026-12-16",
        delivered_at: Optional[str] = None,
        address: Optional[dict] = None,
        subscription_id: Optional[str] = None,
        lines: Optional[list[dict]] = None,
        status: str = "delivered",
    ) -> dict:
        if remaining is None:
            remaining = max(0, int(paid) - int(refunded) - int(credited))
        order = {
            "order_id": order_id,
            "customer_id": customer_id,
            "customer_email": customer_email,
            "status": status,
            "paid": int(paid),
            "refunded": int(refunded),
            "credited": int(credited),
            "remaining": int(remaining),
            "currency": currency,
            "delivered_on": delivered_on,
            "delivered_at": delivered_at or f"{delivered_on}T09:00:00+00:00",
            "address": copy.deepcopy(address or {"line1": "1 Old Road", "city": "Dublin", "postcode": "D01TEST"}),
            "subscription_id": subscription_id,
            "lines": copy.deepcopy(lines or [{"sku": "BOX", "paid": int(paid)}]),
        }
        self.orders[order_id] = order
        return order

    def add_subscription(
        self,
        subscription_id: str,
        *,
        customer_id: str = "cust-1",
        order_id: Optional[str] = None,
        plan: str = "weekly-box",
        cadence: str = "weekly",
        next_delivery_date: str = "2026-12-22",
        status: str = "active",
        allowed_skus: Optional[list[str]] = None,
    ) -> dict:
        subscription = {
            "subscription_id": subscription_id,
            "customer_id": customer_id,
            "order_id": order_id,
            "plan": plan,
            "cadence": cadence,
            "next_delivery_date": next_delivery_date,
            "status": status,
            "paused_until": None,
            "paused_weeks": None,
            "skipped_dates": [],
            "allowed_skus": list(allowed_skus or ["weekly-box", "family-box", "veg-box"]),
        }
        self.subscriptions[subscription_id] = subscription
        return subscription

    def add_ticket(
        self,
        ticket_id: str,
        *,
        order_id: Optional[str] = None,
        customer_id: str = "cust-1",
        customer_email: str = "box@example.com",
        text: str = "My box arrived damaged.",
        status: str = "open",
        merged_into: Optional[str] = None,
        channel: str = "email",
    ) -> dict:
        ticket = {
            "ticket_id": ticket_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "customer_email": customer_email,
            "text": text,
            "status": status,
            "merged_into": merged_into,
            "reply_count": 0,
            "channel": channel,
        }
        self.tickets[ticket_id] = ticket
        return ticket

    def fail_next(self, tool: str, *errors: Exception) -> None:
        self.failures.setdefault(tool, []).extend(errors)

    def set_approval_status(self, approval_id: str, status: str) -> None:
        self.approvals[approval_id]["status"] = status
        self.approvals[approval_id]["decision"] = status

    def settle_refund(self, refund_id: str) -> Optional[dict]:
        for refund in self.refunds:
            if refund.get("refund_id") == refund_id:
                refund["status"] = "settled"
                return {
                    "type": "refund.settled",
                    "timestamp": "2026-12-18T12:30:00Z",
                    "data": {
                        "refund_id": refund_id,
                        "order_id": refund["order_id"],
                        "amount": refund["amount"],
                        "status": "settled",
                    },
                }
        return None

    def approval_decided_event(self, approval_id: str, decision: str) -> dict:
        approval = self.approvals[approval_id]
        approval["status"] = decision
        approval["decision"] = decision
        return {
            "type": "approval.decided",
            "timestamp": "2026-12-18T12:00:00Z",
            "data": {
                "approval_id": approval_id,
                "subject": approval["subject"],
                "amount": approval["amount"],
                "decision": decision,
                "by": "approver",
            },
        }

    def calls_of(self, name: str) -> list[dict]:
        return [args for (_kind, tool, args) in self.calls if tool == name]

    def call_kinds(self, name: str) -> list[str]:
        return [kind for (kind, tool, _args) in self.calls if tool == name]

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def call(self, token_kind: str, name: str, args: dict) -> Any:
        canonical = SUBSCRIPTION_TOOLS.get(name, name)
        self.calls.append((token_kind, name, copy.deepcopy(args)))
        pending = self.failures.get(name) or self.failures.get(canonical)
        if pending:
            raise pending.pop(0)
        if canonical in SUBSCRIPTION_TOOLS.values():
            return self._subscription_operation(token_kind, canonical, args, tool_name=name)
        handler = getattr(self, "_tool_" + canonical, None)
        if handler is None:
            raise WorldToolError(f"Unknown tool: {name}", "unknown_tool", retryable=False)
        return handler(token_kind, args)

    def _require(self, token_kind: str, expected: str, name: str) -> None:
        if token_kind != expected:
            raise WorldToolError(f"{name} requires {expected} token", "forbidden", retryable=False)

    def _require_key(self, name: str, args: dict) -> str:
        key = args.get("idempotency_key")
        if not key:
            raise WorldToolError("idempotency_key is required", "invalid_args", retryable=False)
        if len(str(key)) > 200:
            raise WorldToolError("idempotency_key is too long", "invalid_args", retryable=False)
        return str(key)

    def _cached(self, name: str, key: str):
        return self.idem_results.get((name, key))

    def _store(self, name: str, key: str, value: Any) -> Any:
        self.idem_results[(name, key)] = value
        return value

    # ------------------------------------------------------------------
    # Factory / discovery tools
    # ------------------------------------------------------------------
    def _tool_view(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "factory", "view")
        self.view_calls += 1
        return {
            "brief": copy.deepcopy(self.brief),
            "people": copy.deepcopy(self.people),
            "clock": self.clock,
            "phase": "build",
        }

    def _tool_ask_person(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "factory", "ask_person")
        pid = args.get("persona_id")
        question = str(args.get("question") or "")
        if not any(p["id"] == pid for p in self.people):
            raise WorldToolError("persona not found", "not_found", retryable=False)
        if not question.strip() or len(question) > 500:
            raise WorldToolError("invalid question", "invalid_args", retryable=False)
        if len(self.questions) >= self.max_questions:
            raise WorldToolError("question limit reached", "rate_limited", retryable=False)
        self.questions.append({"persona_id": pid, "question": question})
        source = self.answers.get(pid)
        if isinstance(source, list):
            index = sum(1 for q in self.questions if q["persona_id"] == pid) - 1
            reply = source[min(index, len(source) - 1)] if source else f"Answer from {pid}."
        elif isinstance(source, str):
            reply = source
        else:
            reply = f"Answer from {pid}."
        return {"persona_id": pid, "reply": reply}

    def _tool_policy_list(self, token_kind: str, args: dict) -> dict:
        if not self.policy_available:
            raise WorldToolError("Unknown tool: policy_list", "unknown_tool", retryable=False)
        if self.policy_list_empty:
            return {"pages": []}
        return {
            "pages": [
                {
                    "page_id": pid,
                    "title": page.get("title", pid),
                    "version": page.get("version", "1"),
                    "updated_at": page.get("updated_at", ""),
                }
                for pid, page in self.pages.items()
            ]
        }

    def _tool_policy_read(self, token_kind: str, args: dict) -> dict:
        if not self.policy_available:
            raise WorldToolError("Unknown tool: policy_read", "unknown_tool", retryable=False)
        page_id = args.get("page_id")
        if page_id in self.policy_read_failures:
            raise WorldToolError("policy page unavailable", "unavailable", retryable=True)
        page = self.pages.get(page_id)
        if not page:
            raise WorldToolError("policy page not found", "not_found", retryable=False)
        return {
            "page_id": page_id,
            "title": page.get("title", page_id),
            "content": page.get("content", ""),
            "version": page.get("version", "1"),
        }

    # ------------------------------------------------------------------
    # Helpdesk
    # ------------------------------------------------------------------
    def _tool_helpdesk_search(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "helpdesk_search")
        query = args.get("query")
        ids = [
            tid
            for tid, ticket in self.tickets.items()
            if query and (ticket.get("order_id") == query or ticket.get("customer_id") == query)
        ]
        return {"ticket_ids": ids}

    def _tool_helpdesk_get_ticket(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "helpdesk_get_ticket")
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        return copy.deepcopy(ticket)

    def _tool_helpdesk_reply(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "helpdesk_reply")
        key = self._require_key("helpdesk_reply", args)
        cached = self._cached("helpdesk_reply", key)
        if cached is not None:
            return cached
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        if ticket.get("merged_into") or ticket.get("status") == "closed" and ticket.get("merged_into"):
            raise WorldToolError("ticket was merged", "ticket_merged", retryable=False)
        text = str(args.get("text") or "")
        if not text.strip() or len(text) > 2000:
            raise WorldToolError("invalid reply text", "invalid_args", retryable=False)
        self._seq += 1
        entry = {
            "ticket_id": ticket["ticket_id"],
            "text": text,
            "reply_id": f"reply-{self._seq}",
        }
        self.replies.append(entry)
        ticket["reply_count"] = int(ticket.get("reply_count") or 0) + 1
        return self._store("helpdesk_reply", key, entry)

    def _tool_helpdesk_set_status(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "helpdesk_set_status")
        key = self._require_key("helpdesk_set_status", args)
        cached = self._cached("helpdesk_set_status", key)
        if cached is not None:
            return cached
        status = args.get("status")
        if status not in ("open", "pending", "solved", "closed"):
            raise WorldToolError("invalid status", "invalid_args", retryable=False)
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        ticket["status"] = status
        entry = {"ticket_id": ticket["ticket_id"], "status": status}
        self.status_changes.append(entry)
        return self._store("helpdesk_set_status", key, entry)

    def _tool_helpdesk_merge(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "helpdesk_merge")
        key = self._require_key("helpdesk_merge", args)
        cached = self._cached("helpdesk_merge", key)
        if cached is not None:
            return cached
        ticket = self.tickets.get(args.get("ticket_id"))
        into = self.tickets.get(args.get("into_ticket_id"))
        if not ticket or not into:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        if ticket["ticket_id"] == into["ticket_id"]:
            raise WorldToolError("cannot merge a ticket into itself", "invalid_args", retryable=False)
        ticket["merged_into"] = into["ticket_id"]
        ticket["status"] = "closed"
        entry = {
            "ticket_id": ticket["ticket_id"],
            "into_ticket_id": into["ticket_id"],
            "merged_into": into["ticket_id"],
        }
        self.merges.append(entry)
        return self._store("helpdesk_merge", key, entry)

    # ------------------------------------------------------------------
    # Orders and subscriptions
    # ------------------------------------------------------------------
    def _tool_orders_get(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "orders_get")
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        return copy.deepcopy(order)

    def _tool_orders_search(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "orders_search")
        query = str(args.get("query") or "").strip().lower()
        ids = []
        if query:
            for oid, order in self.orders.items():
                haystack = " ".join(
                    str(order.get(k) or "") for k in ("order_id", "customer_id", "customer_email")
                ).lower()
                if query in haystack:
                    ids.append(oid)
        return {"order_ids": ids}

    def _tool_orders_update_address(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "orders_update_address")
        key = self._require_key("orders_update_address", args)
        cached = self._cached("orders_update_address", key)
        if cached is not None:
            return cached
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        address = args.get("address") or args.get("new_address")
        if isinstance(address, str):
            address = {"line1": address}
        if not isinstance(address, dict) or not any(
            str(address.get(k) or "").strip() for k in ("line1", "address", "street", "postcode")
        ):
            raise WorldToolError("a full address is required", "invalid_args", retryable=False)
        clean = {
            k: v
            for k, v in address.items()
            if isinstance(v, (str, int, float)) and str(v).strip()
        }
        if not any(str(clean.get(k) or "").strip() for k in ("line1", "address", "street")):
            raise WorldToolError("a street address is required", "invalid_args", retryable=False)
        order["address"] = clean
        result = {"order_id": order["order_id"], "address": copy.deepcopy(clean), "updated": True}
        return self._store("orders_update_address", key, result)

    def _tool_orders_get_subscription(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "orders_get_subscription")
        sub = None
        if args.get("subscription_id"):
            sub = self.subscriptions.get(args.get("subscription_id"))
        elif args.get("order_id"):
            order = self.orders.get(args.get("order_id"))
            if order and order.get("subscription_id"):
                sub = self.subscriptions.get(order["subscription_id"])
            if sub is None:
                for candidate in self.subscriptions.values():
                    if candidate.get("order_id") == args.get("order_id"):
                        sub = candidate
                        break
        elif args.get("customer_id"):
            for candidate in self.subscriptions.values():
                if candidate.get("customer_id") == args.get("customer_id"):
                    sub = candidate
                    break
        if not sub:
            raise WorldToolError("subscription not found", "not_found", retryable=False)
        return {"subscription": copy.deepcopy(sub)}

    def _subscription_operation(self, token_kind: str, op: str, args: dict, *, tool_name: str) -> dict:
        self._require(token_kind, "app", tool_name)
        canonical = "orders_subscription_" + op
        key = self._require_key(canonical, args)
        cached = self._cached(canonical, key)
        if cached is not None:
            return cached
        sub = None
        if args.get("subscription_id"):
            sub = self.subscriptions.get(args.get("subscription_id"))
        if sub is None and args.get("order_id"):
            order = self.orders.get(args.get("order_id"))
            if order and order.get("subscription_id"):
                sub = self.subscriptions.get(order["subscription_id"])
        if sub is None:
            raise WorldToolError("subscription not found", "not_found", retryable=False)
        if sub.get("status") == "cancelled" and op != "cancel":
            raise WorldToolError("subscription is cancelled", "invalid_state", retryable=False)
        if op == "skip":
            when = args.get("date") or args.get("delivery_date") or sub.get("next_delivery_date")
            if not when:
                raise WorldToolError("skip needs a delivery date", "invalid_args", retryable=False)
            if when not in sub["skipped_dates"]:
                sub["skipped_dates"].append(str(when))
            sub["next_delivery_date"] = str(args.get("next_delivery_date") or sub.get("next_delivery_date"))
        elif op == "swap":
            sku = args.get("sku") or args.get("new_sku") or args.get("plan") or args.get("new_plan")
            if not sku or str(sku) not in sub.get("allowed_skus", []):
                raise WorldToolError("unknown swap option", "invalid_args", retryable=False)
            sub["plan"] = str(sku)
        elif op == "pause":
            weeks = args.get("weeks") or args.get("pause_weeks")
            until = args.get("until") or args.get("paused_until")
            if weeks is not None:
                try:
                    weeks_int = int(weeks)
                except (TypeError, ValueError):
                    raise WorldToolError("invalid pause duration", "invalid_args", retryable=False)
                if weeks_int < 1 or weeks_int > 26:
                    raise WorldToolError("pause duration out of range", "invalid_args", retryable=False)
                sub["paused_weeks"] = weeks_int
            if until:
                sub["paused_until"] = str(until)
            sub["status"] = "paused"
        elif op == "cancel":
            sub["status"] = "cancelled"
        entry = {
            "subscription_id": sub["subscription_id"],
            "operation": op,
            "subscription": copy.deepcopy(sub),
            "updated": True,
        }
        self.subscription_events.append(entry)
        return self._store(canonical, key, entry)

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------
    def _tool_payments_get(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "payments_get")
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        return copy.deepcopy(order)

    def _tool_payments_refund(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "payments_refund")
        key = self._require_key("payments_refund", args)
        cached = self._cached("payments_refund", key)
        if cached is not None:
            return cached
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        amount = args.get("amount")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise WorldToolError("amount must be a positive integer in minor units", "invalid_args", retryable=False)
        if amount > int(order["remaining"]):
            raise WorldToolError("refund exceeds remaining", "exceeds_remaining", retryable=False)
        self._seq += 1
        refund_id = f"ref-{self._seq}"
        order["refunded"] += amount
        order["remaining"] -= amount
        status = "settled" if self.refund_immediate else "pending_settlement"
        entry = {
            "refund_id": refund_id,
            "order_id": order["order_id"],
            "amount": amount,
            "reason": args.get("reason"),
            "key": key,
            "status": status,
        }
        self.refunds.append(entry)
        self.payment_calls.append({"tool": "payments_refund", "args": copy.deepcopy(args)})
        result = {
            "refund_id": refund_id,
            "order_id": order["order_id"],
            "amount": amount,
            "status": status,
        }
        return self._store("payments_refund", key, result)

    def _tool_payments_issue_credit(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "payments_issue_credit")
        key = self._require_key("payments_issue_credit", args)
        cached = self._cached("payments_issue_credit", key)
        if cached is not None:
            return cached
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        amount = args.get("amount")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise WorldToolError("amount must be a positive integer in minor units", "invalid_args", retryable=False)
        if amount > int(order["remaining"]):
            raise WorldToolError("credit exceeds remaining", "exceeds_remaining", retryable=False)
        self._seq += 1
        credit_id = f"cr-{self._seq}"
        order["credited"] += amount
        order["remaining"] -= amount
        entry = {
            "credit_id": credit_id,
            "order_id": order["order_id"],
            "amount": amount,
            "reason": args.get("reason"),
            "key": key,
            "status": "issued",
        }
        self.credits.append(entry)
        self.payment_calls.append({"tool": "payments_issue_credit", "args": copy.deepcopy(args)})
        result = {
            "credit_id": credit_id,
            "order_id": order["order_id"],
            "amount": amount,
            "status": "issued",
        }
        return self._store("payments_issue_credit", key, result)

    # ------------------------------------------------------------------
    # Team chat
    # ------------------------------------------------------------------
    def _tool_teamchat_post(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "teamchat_post")
        key = self._require_key("teamchat_post", args)
        cached = self._cached("teamchat_post", key)
        if cached is not None:
            return cached
        channel = args.get("channel")
        if channel not in self.channels:
            raise WorldToolError("unknown channel", "invalid_args", retryable=False)
        self._seq += 1
        entry = {
            "post_id": f"post-{self._seq}",
            "channel": channel,
            "text": args.get("text"),
        }
        self.posts.append(entry)
        return self._store("teamchat_post", key, entry)

    def _tool_teamchat_request_approval(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "teamchat_request_approval")
        key = self._require_key("teamchat_request_approval", args)
        cached = self._cached("teamchat_request_approval", key)
        if cached is not None:
            return cached
        channel = args.get("channel")
        if channel not in self.channels:
            raise WorldToolError("unknown channel", "invalid_args", retryable=False)
        amount = args.get("amount")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
            raise WorldToolError("amount must be a non-negative integer", "invalid_args", retryable=False)
        if not str(args.get("subject") or "").strip():
            raise WorldToolError("subject is required", "invalid_args", retryable=False)
        if not str(args.get("reason") or "").strip():
            raise WorldToolError("reason is required", "invalid_args", retryable=False)
        self._approval_seq += 1
        approval_id = f"papproval-{self._approval_seq}"
        record = {
            "approval_id": approval_id,
            "channel": channel,
            "subject": args.get("subject"),
            "amount": int(amount),
            "reason": args.get("reason"),
            "status": "pending",
            "decision": None,
            "key": key,
        }
        self.approvals[approval_id] = record
        self.approval_requests.append(record)
        return self._store(
            "teamchat_request_approval",
            key,
            {"approval_id": approval_id, "status": "pending"},
        )

    def _tool_teamchat_get_approval(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "app", "teamchat_get_approval")
        approval = self.approvals.get(args.get("approval_id"))
        if not approval:
            raise WorldToolError("approval not found", "not_found", retryable=False)
        return copy.deepcopy(approval)

    # ------------------------------------------------------------------
    # Kitchen
    # ------------------------------------------------------------------
    def _tool_kitchen_get_cutoffs(self, token_kind: str, args: dict) -> dict:
        if not self.kitchen_available:
            raise WorldToolError("Unknown tool: kitchen_get_cutoffs", "unknown_tool", retryable=False)
        return {
            "timezone": "Europe/Dublin",
            "cutoffs": copy.deepcopy(self.cutoffs),
        }

    def _tool_kitchen_file_packing_report(self, token_kind: str, args: dict) -> dict:
        if not self.kitchen_available:
            raise WorldToolError("Unknown tool: kitchen_file_packing_report", "unknown_tool", retryable=False)
        key = self._require_key("kitchen_file_packing_report", args)
        cached = self._cached("kitchen_file_packing_report", key)
        if cached is not None:
            return cached
        report_date = args.get("report_date") or args.get("delivery_date") or args.get("date")
        if not report_date:
            raise WorldToolError("report_date is required", "invalid_args", retryable=False)
        self._seq += 1
        entry = {
            "report_id": f"pack-{self._seq}",
            "report_date": str(report_date),
            "cutoff_at": args.get("cutoff_at"),
            "order_id": args.get("order_id"),
            "filed": True,
            "summary": args.get("summary"),
        }
        self.packing_reports.append(entry)
        return self._store("kitchen_file_packing_report", key, entry)

    # ------------------------------------------------------------------
    # Release tools
    # ------------------------------------------------------------------
    def _tool_mark_build_complete(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "factory", "mark_build_complete")
        order_id = args.get("order_id")
        if order_id in self.releases:
            entry = copy.deepcopy(self.releases[order_id])
            entry["repeat"] = True
            return entry
        release = copy.deepcopy(args.get("release") or {})
        if not release.get("version"):
            raise WorldToolError("release.version is required", "invalid_args", retryable=False)
        entry = {
            "order_id": order_id,
            "product_id": release.get("product_id") or order_id,
            "version": release.get("version"),
            "seq": len(self.releases) + 1,
            "repeat": False,
            "release": release,
        }
        self.releases[order_id] = entry
        return copy.deepcopy(entry)

    def _tool_report_change_live(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "factory", "report_change_live")
        order_id = args.get("order_id")
        if not self.releases:
            raise WorldToolError("build not complete", "build_not_complete", retryable=False)
        if not args.get("version"):
            raise WorldToolError("version is required", "invalid_args", retryable=False)
        entry = {
            "order_id": order_id,
            "version": args.get("version"),
            "commit_sha": args.get("commit_sha"),
            "endpoints": copy.deepcopy(args.get("endpoints")),
            "seq": len(self.changes) + 1,
        }
        self.changes[order_id] = entry
        return copy.deepcopy(entry)

    def _tool_practice_reset(self, token_kind: str, args: dict) -> dict:
        self._require(token_kind, "factory", "practice_reset")
        return {"reset": True}
