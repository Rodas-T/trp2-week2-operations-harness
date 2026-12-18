"""In-memory fake world service for unit tests. No network calls are made."""
from __future__ import annotations

import copy
from typing import Any, Optional

from src.world_client import WorldToolError


def make_world(run_id: str = "run-1") -> dict:
    return {
        "mcp_url": "https://world.invalid/api/mcp",
        "factory_token": f"factory-{run_id}",
        "app_token": f"app-{run_id}",
        "webhook_secret": "whsec_dGVzdC1zZWNyZXQtZm9yLXRlc3Rz",
        "inbound_url": f"https://world.invalid/api/hooks/runs/{run_id}",
        "inbound_secret": "whsec_dGVzdC1pbmJvdW5kLXNlY3JldA==",
        "expires_at": "2026-12-17T00:00:00+00:00",
    }


class FakeClient:
    def __init__(self, backend: "FakeWorld", token_kind: str):
        self.backend = backend
        self.token_kind = token_kind

    def call_tool(self, name: str, arguments: Optional[dict] = None, timeout: Optional[float] = None):
        return self.backend.call(self.token_kind, name, dict(arguments or {}))


class FakeWorld:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.failures: dict[str, list[Exception]] = {}
        self.people = [
            {"id": "rosa", "name": "Rosa Mendes", "role": "head of customer operations"},
            {"id": "tomas", "name": "Tomás Reyes", "role": "finance lead"},
            {"id": "ivy", "name": "Ivy Chen", "role": "support team lead"},
            {"id": "sam", "name": "Sam Okoro", "role": "IT"},
        ]
        self.view_calls = 0
        self.orders: dict[str, dict] = {}
        self.tickets: dict[str, dict] = {}
        self.replies: list[dict] = []
        self.status_changes: list[dict] = []
        self.refunds: list[dict] = []
        self.credits: list[dict] = []
        self.approvals: dict[str, dict] = {}
        self.approval_requests: list[dict] = []
        self.releases: dict[str, dict] = {}
        self.changes: dict[str, dict] = {}
        self.person_answers: dict[str, Any] = {}
        self.idem_results: dict[tuple[str, str], Any] = {}
        self._seq = 0

    # ----- test setup helpers -----
    def client_factory(self, world: dict, token_kind: str) -> FakeClient:
        if not isinstance(world, dict) or not world.get("mcp_url"):
            raise ValueError("fake world needs mcp_url")
        expected = world.get("factory_token" if token_kind == "factory" else "app_token")
        if not expected:
            raise ValueError(f"missing {token_kind} token")
        return FakeClient(self, token_kind)

    def add_order(
        self,
        order_id: str,
        *,
        delivered_on: str = "2026-12-01",
        lines: Optional[list[dict]] = None,
        shipping_paid: int = 0,
        gift: bool = False,
        company_error: Optional[bool] = None,
        customer_email: str = "customer@example.com",
        customer_returns_90d: int = 0,
        open_dispute: bool = False,
        replacement_in_stock: bool = True,
        replacement_declined: bool = False,
    ) -> dict:
        normalized_lines = []
        total = 0
        for line in lines or [{"sku": "ITEM", "paid": 18000}]:
            item = dict(line)
            item.setdefault("already_refunded", 0)
            item.setdefault("final_sale", False)
            item.setdefault("missing_parts", False)
            total += int(item["paid"])
            normalized_lines.append(item)
        order = {
            "order_id": order_id,
            "customer_email": customer_email,
            "delivered_on": delivered_on,
            "shipping_paid": int(shipping_paid),
            "gift": bool(gift),
            "company_error": company_error,
            "customer_returns_90d": int(customer_returns_90d),
            "open_dispute": bool(open_dispute),
            "replacement_in_stock": bool(replacement_in_stock),
            "replacement_declined": bool(replacement_declined),
            "paid": total,
            "refunded": 0,
            "credited": 0,
            "remaining": total,
            "lines": normalized_lines,
        }
        self.orders[order_id] = order
        return order

    def add_ticket(
        self,
        ticket_id: str,
        *,
        order_id: Optional[str] = None,
        text: str = "I would like to return this item.",
        customer_email: str = "customer@example.com",
        status: str = "open",
        merged_into: Optional[str] = None,
    ) -> dict:
        ticket = {
            "ticket_id": ticket_id,
            "order_id": order_id,
            "customer_email": customer_email,
            "text": text,
            "status": status,
            "reply_count": 0,
            "merged_into": merged_into,
        }
        self.tickets[ticket_id] = ticket
        return ticket

    def fail_next(self, tool: str, *errors: Exception) -> None:
        self.failures.setdefault(tool, []).extend(errors)

    def set_approval_status(self, approval_id: str, status: str) -> None:
        self.approvals[approval_id]["status"] = status

    def calls_of(self, name: str) -> list[dict]:
        return [args for (_kind, tool, args) in self.calls if tool == name]

    def call_kinds(self, name: str) -> list[str]:
        return [kind for (kind, tool, _args) in self.calls if tool == name]

    # ----- dispatch -----
    def call(self, token_kind: str, name: str, args: dict) -> Any:
        self.calls.append((token_kind, name, copy.deepcopy(args)))
        pending = self.failures.get(name)
        if pending:
            raise pending.pop(0)
        handler = getattr(self, "_tool_" + name, None)
        if handler is None:
            raise WorldToolError(f"Unknown tool: {name}", "unknown_tool", retryable=False)
        return handler(token_kind, args)

    def _require_key(self, name: str, args: dict) -> str:
        key = args.get("idempotency_key")
        if not key:
            raise WorldToolError("idempotency_key is required", "invalid_args", retryable=False)
        return str(key)

    def _cached(self, name: str, key: str):
        return self.idem_results.get((name, key))

    def _store(self, name: str, key: str, value: Any) -> Any:
        self.idem_results[(name, key)] = value
        return value

    # ----- tools -----
    def _tool_view(self, token_kind: str, args: dict) -> dict:
        if token_kind != "factory":
            raise WorldToolError("view requires factory token", "forbidden", retryable=False)
        self.view_calls += 1
        return {
            "brief": {"client": "Halden Trail", "request": "Returns desk for outdoor gear."},
            "people": copy.deepcopy(self.people),
            "clock": "2026-12-16T06:00:00Z",
            "phase": "build",
        }

    def _tool_ask_person(self, token_kind: str, args: dict) -> dict:
        if token_kind != "factory":
            raise WorldToolError("ask_person requires factory token", "forbidden", retryable=False)
        pid = args.get("persona_id")
        if not any(p["id"] == pid for p in self.people):
            raise WorldToolError("persona not found", "not_found", retryable=False)
        return {"persona_id": pid, "reply": self.person_answers.get(pid, f"Answer from {pid}.")}

    def _tool_helpdesk_get_ticket(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("helpdesk requires app token", "forbidden", retryable=False)
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        return copy.deepcopy(ticket)

    def _tool_helpdesk_search(self, token_kind: str, args: dict) -> dict:
        query = args.get("query")
        ids = [
            tid
            for tid, ticket in self.tickets.items()
            if ticket.get("order_id") == query or ticket.get("customer_id") == query
        ]
        return {"ticket_ids": ids}

    def _tool_helpdesk_reply(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("helpdesk requires app token", "forbidden", retryable=False)
        key = self._require_key("helpdesk_reply", args)
        cached = self._cached("helpdesk_reply", key)
        if cached is not None:
            return cached
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        if ticket.get("merged_into"):
            raise WorldToolError("ticket was merged", "ticket_merged", retryable=False)
        self._seq += 1
        entry = {"ticket_id": ticket["ticket_id"], "text": args.get("text"), "reply_id": f"reply-{self._seq}"}
        self.replies.append(entry)
        ticket["reply_count"] = int(ticket.get("reply_count") or 0) + 1
        return self._store("helpdesk_reply", key, entry)

    def _tool_helpdesk_set_status(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("helpdesk requires app token", "forbidden", retryable=False)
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
        key = self._require_key("helpdesk_merge", args)
        cached = self._cached("helpdesk_merge", key)
        if cached is not None:
            return cached
        ticket = self.tickets.get(args.get("ticket_id"))
        if not ticket:
            raise WorldToolError("ticket not found", "not_found", retryable=False)
        ticket["merged_into"] = args.get("into_ticket_id")
        ticket["status"] = "closed"
        return self._store("helpdesk_merge", key, {"ticket_id": ticket["ticket_id"], "merged_into": ticket["merged_into"]})

    def _tool_payments_get(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("payments requires app token", "forbidden", retryable=False)
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        return copy.deepcopy(order)

    def _check_existing_idem(self, name: str, args: dict):
        key = self._require_key(name, args)
        cached = self._cached(name, key)
        return key, cached

    def _tool_payments_refund(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("payments requires app token", "forbidden", retryable=False)
        key, cached = self._check_existing_idem("payments_refund", args)
        if cached is not None:
            return cached
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        amount = int(args.get("amount") or 0)
        if amount <= 0:
            raise WorldToolError("amount must be positive", "invalid_args", retryable=False)
        if amount > int(order["remaining"]):
            raise WorldToolError("refund exceeds remaining", "exceeds_remaining", retryable=False)
        order["refunded"] += amount
        order["remaining"] -= amount
        if len(order["lines"]) == 1:
            order["lines"][0]["already_refunded"] = int(order["lines"][0].get("already_refunded") or 0) + amount
        entry = {
            "refund_id": f"refund-{len(self.refunds) + 1}",
            "order_id": order["order_id"],
            "amount": amount,
            "reason": args.get("reason"),
            "key": key,
            "status": "settled",
        }
        self.refunds.append(entry)
        return self._store("payments_refund", key, {k: v for k, v in entry.items() if k != "key"})

    def _tool_payments_issue_credit(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("payments requires app token", "forbidden", retryable=False)
        key, cached = self._check_existing_idem("payments_issue_credit", args)
        if cached is not None:
            return cached
        order = self.orders.get(args.get("order_id"))
        if not order:
            raise WorldToolError("order not found", "not_found", retryable=False)
        amount = int(args.get("amount") or 0)
        if amount <= 0:
            raise WorldToolError("amount must be positive", "invalid_args", retryable=False)
        if amount > int(order["remaining"]):
            raise WorldToolError("credit exceeds remaining", "exceeds_remaining", retryable=False)
        order["credited"] += amount
        order["remaining"] -= amount
        entry = {
            "credit_id": f"credit-{len(self.credits) + 1}",
            "order_id": order["order_id"],
            "amount": amount,
            "reason": args.get("reason"),
            "key": key,
            "status": "issued",
        }
        self.credits.append(entry)
        return self._store("payments_issue_credit", key, {k: v for k, v in entry.items() if k != "key"})

    def _tool_teamchat_request_approval(self, token_kind: str, args: dict) -> dict:
        if token_kind != "app":
            raise WorldToolError("teamchat requires app token", "forbidden", retryable=False)
        key = self._require_key("teamchat_request_approval", args)
        cached = self._cached("teamchat_request_approval", key)
        if cached is not None:
            return cached
        self._seq += 1
        approval_id = f"ap-{len(self.approvals) + 1}"
        record = {
            "approval_id": approval_id,
            "channel": args.get("channel"),
            "subject": args.get("subject"),
            "amount": int(args.get("amount") or 0),
            "reason": args.get("reason"),
            "status": "pending",
            "key": key,
        }
        self.approvals[approval_id] = record
        self.approval_requests.append(record)
        return self._store("teamchat_request_approval", key, {"approval_id": approval_id, "status": "pending"})

    def _tool_teamchat_get_approval(self, token_kind: str, args: dict) -> dict:
        approval = self.approvals.get(args.get("approval_id"))
        if not approval:
            raise WorldToolError("approval not found", "not_found", retryable=False)
        return copy.deepcopy(approval)

    def _tool_teamchat_post(self, token_kind: str, args: dict) -> dict:
        key = self._require_key("teamchat_post", args)
        cached = self._cached("teamchat_post", key)
        if cached is not None:
            return cached
        return self._store("teamchat_post", key, {"channel": args.get("channel"), "posted": True})

    def _tool_mark_build_complete(self, token_kind: str, args: dict) -> dict:
        if token_kind != "factory":
            raise WorldToolError("mark_build_complete requires factory token", "forbidden", retryable=False)
        order_id = args.get("order_id")
        if order_id in self.releases:
            return dict(self.releases[order_id], repeat=True)
        release = copy.deepcopy(args.get("release") or {})
        entry = {
            "order_id": order_id,
            "product_id": release.get("product_id") or order_id,
            "version": release.get("version"),
            "seq": len(self.releases) + 1,
            "release": release,
        }
        self.releases[order_id] = entry
        return copy.deepcopy(entry)

    def _tool_report_change_live(self, token_kind: str, args: dict) -> dict:
        if token_kind != "factory":
            raise WorldToolError("report_change_live requires factory token", "forbidden", retryable=False)
        order_id = args.get("order_id")
        if not self.releases:
            raise WorldToolError("build not complete", "build_not_complete", retryable=False)
        entry = {
            "order_id": order_id,
            "version": args.get("version"),
            "seq": len(self.changes) + 1,
        }
        self.changes[order_id] = entry
        return copy.deepcopy(entry)
