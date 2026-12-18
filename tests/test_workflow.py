import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import factory_harness
from src.world_client import WorldToolError
from tests.fake_world import FakeWorld, make_world


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = factory_harness.DB_PATH
        self._old_auto = factory_harness.AUTOSTART_WORKERS
        self._old_delays = factory_harness.RETRY_DELAYS
        factory_harness.DB_PATH = os.path.join(self.tmp.name, "state.db")
        factory_harness.AUTOSTART_WORKERS = False
        factory_harness.RETRY_DELAYS = (0, 0, 0, 0)
        self.world = FakeWorld()
        self.factory = self.world.client_factory

    def tearDown(self):
        factory_harness.DB_PATH = self._old_db
        factory_harness.AUTOSTART_WORKERS = self._old_auto
        factory_harness.RETRY_DELAYS = self._old_delays
        self.tmp.cleanup()

    def submit_new(self, order_id="order-1", run_id="run-1"):
        world = make_world(run_id)
        result = factory_harness.submit_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Build a refund desk for our returns policy.",
                "world": world,
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        self.assertTrue(result["accepted"], result)
        return result, world

    def submit_change(self, order_id="change-1", product_id="order-1", run_id="run-1", text=None):
        world = make_world(run_id)
        text = text or (
            "Our holiday returns policy starts now. Orders delivered from November 15 to "
            "December 31 get 45 days for a full refund; other orders keep 30. Store credit "
            "for late returns gets a 10% bonus on the credit amount, after the label fee. "
            "And finance wants to see more of the refunds: the approval limit drops to $150. "
            "Everything else stays the same."
        )
        result = factory_harness.submit_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "change",
                "product_id": product_id,
                "client_name": "Halden Trail",
                "request_text": text,
                "world": world,
                "virtual_now": "2026-12-16T18:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        self.assertTrue(result["accepted"], result)
        return result, world

    def deliver_ticket(self, request_id, ticket_id, virtual_now, product_id="order-1", **payload_extra):
        payload = {"ticket_id": ticket_id}
        payload.update(payload_extra)
        return factory_harness.deliver(
            {
                "product_id": product_id,
                "request_id": request_id,
                "kind": "ticket.created",
                "virtual_now": virtual_now,
                "payload": payload,
            },
            client_factory=self.factory,
        )

    def webhook(self, webhook_id, data, event_type="approval.decided"):
        return factory_harness.process_webhook_item(
            {
                "kind": "webhook",
                "webhook_id": webhook_id,
                "payload": {
                    "type": event_type,
                    "timestamp": "2026-12-16T12:00:00Z",
                    "data": data,
                },
            },
            client_factory=self.factory,
        )

    # ------------------------------------------------------------------
    def test_submit_order_processes_in_background_state_to_live(self):
        result, world = self.submit_new()
        self.assertEqual(result["product_id"], "order-1")
        self.assertEqual(factory_harness.order_status({"order_id": "order-1"})["state"], "queued")

        order = factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.assertEqual(order["state"], "live")
        self.assertEqual(order["version"], "1.0.0")
        status = factory_harness.order_status({"order_id": "order-1"})
        self.assertEqual(status["state"], "live")
        self.assertEqual(status["release"], "1.0.0")

        self.assertEqual(self.world.view_calls, 1)
        self.assertEqual(len(self.world.calls_of("ask_person")), 4)
        marks = self.world.calls_of("mark_build_complete")
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["order_id"], "order-1")
        self.assertEqual(marks[0]["release"]["version"], "1.0.0")
        self.assertEqual(marks[0]["release"]["product_id"], "order-1")
        self.assertIn("factory", self.world.call_kinds("mark_build_complete"))

        # Re-processing a live order changes nothing.
        again = factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.assertEqual(again["state"], "live")
        self.assertEqual(len(self.world.calls_of("mark_build_complete")), 1)

    def test_submit_order_can_autostart_background_processing(self):
        world = make_world("run-bg")
        result = factory_harness.submit_order(
            {
                "order_id": "order-bg",
                "run_id": "run-bg",
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Build a refund desk.",
                "world": world,
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=self.factory,
            autostart=True,
        )
        self.assertTrue(result["accepted"])
        deadline = time.time() + 5.0
        status = {}
        while time.time() < deadline:
            status = factory_harness.order_status({"order_id": "order-bg"})
            if status.get("state") in ("live", "failed"):
                break
            time.sleep(0.01)
        self.assertEqual(status.get("state"), "live", status)
        self.assertEqual(len(self.world.calls_of("mark_build_complete")), 1)

    def test_change_order_before_build_complete_reports_failure(self):
        # No new_product has completed, so report_change_live returns build_not_complete.
        self.submit_change(order_id="change-early", product_id="order-missing")
        change = factory_harness.process_order("run-1", "change-early", client_factory=self.factory)
        self.assertEqual(change["state"], "failed")
        self.assertIn("build_not_complete", change["note"])
        self.assertEqual(self.world.changes, {})

    def test_pending_ticket_resend_does_not_duplicate_replies(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", delivered_on="2026-11-28", lines=[{"sku": "TENT", "paid": 42000}])
        self.world.add_ticket("ticket-2", order_id="order-1", text="Unused tent, wants a refund.")
        first = self.deliver_ticket("req-2", "ticket-2", "2026-12-14T15:00:00Z")
        self.assertEqual(first["status"], "deferred")
        again = self.deliver_ticket("req-2-other", "ticket-2", "2026-12-14T15:00:00Z")
        self.assertEqual(again["status"], "deferred")
        self.assertEqual(len(self.world.calls_of("teamchat_request_approval")), 1)
        self.assertEqual(self.world.replies, [])

    def test_unknown_event_webhook_is_ignored(self):
        out = self.webhook("wh-unknown", {"x": 1}, event_type="customer.replied")
        self.assertTrue(out["received"])
        self.assertFalse(out["handled"])
        self.assertIn("Ignored unsupported event", out["summary"])

    def test_duplicate_submit_order_is_one_order(self):
        self.submit_new()
        duplicate = factory_harness.submit_order(
            {
                "order_id": "order-1",
                "run_id": "run-1",
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Same order again.",
                "world": make_world("run-1"),
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        self.assertTrue(duplicate["accepted"])
        self.assertEqual(duplicate["product_id"], "order-1")
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.assertEqual(len(self.world.calls_of("mark_build_complete")), 1)

    def test_same_order_id_in_different_runs_creates_two_orders(self):
        self.submit_new(run_id="run-1")
        self.submit_new(run_id="run-2")

        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        first = factory_harness.order_status({"run_id": "run-1", "order_id": "order-1"})
        second = factory_harness.order_status({"run_id": "run-2", "order_id": "order-1"})
        self.assertEqual(first["state"], "live")
        self.assertEqual(second["state"], "queued")

        # The contract sends only order_id; the newest run is resolved first.
        fallback = factory_harness.order_status({"order_id": "order-1"})
        self.assertEqual(fallback["state"], "queued")

        store = factory_harness._store()
        self.assertEqual(
            store.get_order_request("run-1", "order-1")["request_text"],
            "Build a refund desk for our returns policy.",
        )
        self.assertEqual(
            store.get_order_request("run-2", "order-1")["request_text"],
            "Build a refund desk for our returns policy.",
        )
        self.assertIsNotNone(store.get_order("run-1", "order-1"))
        self.assertIsNotNone(store.get_order("run-2", "order-1"))

    def test_failed_build_marks_order_failed(self):
        self.world.fail_next(
            "mark_build_complete",
            *[WorldToolError("busy", "unavailable", retryable=True) for _ in range(10)],
        )
        self.submit_new()
        order = factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.assertEqual(order["state"], "failed")
        self.assertIn("failed", order["note"].lower())

    def test_routine_refund_under_limit_is_idempotent(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", lines=[{"sku": "JACKET", "paid": 18000}])
        self.world.add_ticket("ticket-1", order_id="order-1", text="Rain jacket, too big, wants money back.")

        args = {
            "product_id": "order-1",
            "request_id": "req-1",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T15:00:00Z",
            "payload": {"ticket_id": "ticket-1", "order_id": "order-1"},
        }
        first = factory_harness.deliver(args, client_factory=self.factory)
        self.assertEqual(first["status"], "handled")
        self.assertEqual(first["served_by_version"], "1.0.0")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 17200)
        self.assertEqual(self.world.calls_of("payments_refund")[0]["amount"], 17200)
        self.assertNotIn("approval_request", [c[1] for c in self.world.calls])
        self.assertEqual(len(self.world.replies), 1)
        reply = self.world.replies[0]["text"]
        self.assertIn("172.00", reply)
        self.assertIn("R1", reply)
        self.assertIn("R5", reply)
        self.assertIn("Halden Trail Support", reply)
        self.assertEqual(self.world.tickets["ticket-1"]["status"], "solved")

        # Same request_id returns the first output and changes nothing.
        calls_before = len(self.world.calls)
        second = factory_harness.deliver(args, client_factory=self.factory)
        self.assertEqual(first, second)
        self.assertEqual(len(self.world.calls), calls_before)

        # Same ticket re-sent under a new request_id does not pay twice.
        resend = dict(args, request_id="req-1-resend")
        third = factory_harness.deliver(resend, client_factory=self.factory)
        self.assertEqual(third["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), 1)

    def test_over_limit_approval_defers_then_approval_pays_once(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", delivered_on="2026-11-28", lines=[{"sku": "TENT", "paid": 42000}])
        self.world.add_ticket("ticket-2", order_id="order-1", text="Two-person tent, unused, wants a refund.")

        first = self.deliver_ticket("req-2", "ticket-2", "2026-12-14T15:00:00Z")
        self.assertEqual(first["status"], "deferred")
        self.assertIn("Approval", first["summary"])
        requests = self.world.calls_of("teamchat_request_approval")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["channel"], "#refund-approvals")
        self.assertEqual(requests[0]["amount"], 41200)
        self.assertEqual(requests[0]["subject"], "ticket-2")
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.replies), 0)
        self.assertEqual(self.world.tickets["ticket-2"]["status"], "open")

        # Duplicate delivery while pending does not request a second approval.
        again = factory_harness.deliver(
            {
                "product_id": "order-1",
                "request_id": "req-2-resend",
                "kind": "ticket.created",
                "virtual_now": "2026-12-14T15:00:00Z",
                "payload": {"ticket_id": "ticket-2", "order_id": "order-1"},
            },
            client_factory=self.factory,
        )
        self.assertEqual(again["status"], "deferred")
        self.assertEqual(len(self.world.calls_of("teamchat_request_approval")), 1)

        approval_id = next(iter(self.world.approvals))
        event = self.webhook(
            "wh-approval-1",
            {"approval_id": approval_id, "subject": "ticket-2", "amount": 41200, "decision": "approved", "by": "tomas"},
        )
        self.assertTrue(event["handled"])
        self.assertEqual(event["decision"], "approved")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 41200)
        self.assertEqual(len(self.world.replies), 1)
        reply = self.world.replies[0]["text"]
        self.assertIn("412.00", reply)
        self.assertIn("R1", reply)
        self.assertIn("R5", reply)
        self.assertIn("R10", reply)
        self.assertEqual(self.world.tickets["ticket-2"]["status"], "solved")

        # Same webhook-id is deduplicated from the receipt table.
        calls_before = len(self.world.calls)
        duplicate = self.webhook(
            "wh-approval-1",
            {"approval_id": approval_id, "subject": "ticket-2", "amount": 41200, "decision": "approved"},
        )
        self.assertEqual(event, duplicate)
        self.assertEqual(len(self.world.calls), calls_before)

        # Same approval event under a new webhook-id changes nothing.
        duplicate2 = self.webhook(
            "wh-approval-2",
            {"approval_id": approval_id, "subject": "ticket-2", "amount": 41200, "decision": "approved"},
        )
        self.assertTrue(duplicate2.get("duplicate"))
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), 1)

    def test_rejected_approval_does_not_pay(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", delivered_on="2026-11-28", lines=[{"sku": "TENT", "paid": 42000}])
        self.world.add_ticket("ticket-2", order_id="order-1", text="Two-person tent, unused, wants a refund.")
        deferred = self.deliver_ticket("req-2", "ticket-2", "2026-12-14T15:00:00Z")
        self.assertEqual(deferred["status"], "deferred")
        approval_id = next(iter(self.world.approvals))
        out = self.webhook(
            "wh-reject-1",
            {"approval_id": approval_id, "subject": "ticket-2", "amount": 41200, "decision": "rejected", "by": "tomas"},
        )
        self.assertTrue(out["handled"])
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.replies), 1)
        self.assertIn("not approved", self.world.replies[0]["text"])
        self.assertIn("R10", self.world.replies[0]["text"])
        self.assertEqual(self.world.tickets["ticket-2"]["status"], "solved")

    def test_transient_503_retries_reuse_the_same_idempotency_key(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", lines=[{"sku": "JACKET", "paid": 18000}])
        self.world.add_ticket("ticket-1", order_id="order-1", text="Rain jacket too big.")
        self.world.fail_next(
            "helpdesk_get_ticket",
            WorldToolError("service unavailable", "unavailable", retryable=True),
            WorldToolError("service unavailable", "unavailable", retryable=True),
        )
        self.world.fail_next(
            "payments_refund",
            WorldToolError("service unavailable", "unavailable", retryable=True),
        )
        out = self.deliver_ticket("req-retry", "ticket-1", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.calls_of("helpdesk_get_ticket")), 3)
        refund_calls = self.world.calls_of("payments_refund")
        self.assertEqual(len(refund_calls), 2)
        self.assertEqual(refund_calls[0]["idempotency_key"], refund_calls[1]["idempotency_key"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 17200)

    def test_gift_recipient_gets_store_credit(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", lines=[{"sku": "FLEECE", "paid": 9000}], gift=True)
        self.world.add_ticket("ticket-gift", order_id="order-1", text="Bought as a gift, I want cash back.")
        out = self.deliver_ticket("req-gift", "ticket-gift", "2026-12-11T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.credits), 1)
        self.assertEqual(self.world.credits[0]["amount"], 8200)
        reply = self.world.replies[0]["text"]
        self.assertIn("store credit", reply)
        self.assertIn("R8", reply)
        self.assertEqual(self.world.tickets["ticket-gift"]["status"], "solved")

    def test_final_sale_is_declined_without_payment(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order(
            "order-1",
            lines=[{"sku": "GLOVES", "paid": 2000, "final_sale": True}],
            delivered_on="2026-12-01",
        )
        self.world.add_ticket("ticket-fs", order_id="order-1", text="Clearance gloves, changed my mind.")
        out = self.deliver_ticket("req-fs", "ticket-fs", "2026-12-06T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.credits), 0)
        self.assertEqual(len(self.world.calls_of("payments_refund")), 0)
        self.assertIn("R4", self.world.replies[0]["text"])
        self.assertEqual(self.world.tickets["ticket-fs"]["status"], "solved")

    def test_missing_parts_deduction_is_applied(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order(
            "order-1",
            lines=[{"sku": "COOKKIT", "paid": 10000, "missing_parts": True}],
        )
        self.world.add_ticket("ticket-parts", order_id="order-1", text="Returning the kit with parts missing.")
        out = self.deliver_ticket("req-parts", "ticket-parts", "2026-12-11T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 7700)
        self.assertIn("R7", self.world.replies[0]["text"])

    def test_missing_identity_asks_customer_and_takes_no_money_action(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_ticket("ticket-r9", order_id=None, text="I want to return the stove I bought last month.")
        out = self.deliver_ticket("req-r9", "ticket-r9", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.calls_of("payments_get")), 0)
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.credits), 0)
        reply = self.world.replies[0]["text"]
        self.assertIn("order number", reply)
        self.assertIn("email", reply)
        self.assertIn("R9", reply)
        self.assertEqual(self.world.tickets["ticket-r9"]["status"], "pending")

    def test_safety_incident_is_handed_to_a_person_without_payment(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", lines=[{"sku": "STOVE", "paid": 11000}])
        self.world.add_ticket(
            "ticket-r11",
            order_id="order-1",
            text="The camp stove leaked fuel and flared up. I burned my hand.",
        )
        out = self.deliver_ticket("req-r11", "ticket-r11", "2026-12-21T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 0)
        self.assertEqual(len(self.world.credits), 0)
        self.assertIn("R11", self.world.replies[0]["text"])
        self.assertEqual(self.world.tickets["ticket-r11"]["status"], "pending")

    def test_defect_offers_replacement_first(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order(
            "order-1",
            delivered_on="2026-12-10",
            lines=[{"sku": "HEADLAMP", "paid": 4500, "defective": True}],
            shipping_paid=695,
            company_error=True,
        )
        self.world.add_ticket("ticket-defect", order_id="order-1", text="Headlamp arrived cracked.")
        out = self.deliver_ticket("req-defect", "ticket-defect", "2026-12-11T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 0)
        self.assertIn("replacement", self.world.replies[0]["text"].lower())
        self.assertIn("R3", self.world.replies[0]["text"])
        self.assertIn("R5", self.world.replies[0]["text"])
        self.assertEqual(self.world.tickets["ticket-defect"]["status"], "pending")

    def test_change_order_bumps_policy_and_reports_live(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.submit_change()
        change = factory_harness.process_order("run-1", "change-1", client_factory=self.factory)
        self.assertEqual(change["state"], "live")
        self.assertEqual(change["version"], "1.1.0")
        self.assertEqual(change["product_id"], "order-1")
        reports = self.world.calls_of("report_change_live")
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["order_id"], "change-1")
        self.assertEqual(reports[0]["version"], "1.1.0")
        self.assertIn("factory", self.world.call_kinds("report_change_live"))

        # After the change, a $172 refund is above the new $150 limit.
        self.world.add_order("order-e1", lines=[{"sku": "JACKET", "paid": 18000}], delivered_on="2026-12-01")
        self.world.add_ticket("ticket-e1", order_id="order-e1", text="Rain jacket, too big.")
        out = self.deliver_ticket("req-e1", "ticket-e1", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "deferred")
        self.assertEqual(out["served_by_version"], "1.1.0")
        approvals = self.world.calls_of("teamchat_request_approval")
        self.assertEqual(approvals[-1]["amount"], 17200)

    def test_change_order_credit_bonus_and_credit_offer(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.submit_change()
        factory_harness.process_order("run-1", "change-1", client_factory=self.factory)

        # E3-like late return: $160 paid, delivered Oct 20, returned Dec 14 (day 55).
        # Base credit 160 - 8 = 152; with 10% bonus = 167.20. This is an offer
        # of credit or exchange (no credit issued), so it goes out immediately
        # even though 167.20 is above the new $150 approval limit.
        self.world.add_order("order-e3", delivered_on="2026-10-20", lines=[{"sku": "BOOTS", "paid": 16000}])
        self.world.add_ticket("ticket-e3", order_id="order-e3", text="Unworn boots, would like a refund.")
        out = self.deliver_ticket("req-e3", "ticket-e3", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(out["served_by_version"], "1.1.0")
        self.assertEqual(len(self.world.calls_of("teamchat_request_approval")), 0)
        self.assertEqual(len(self.world.credits), 0)
        self.assertEqual(len(self.world.refunds), 0)
        reply = self.world.replies[-1]["text"]
        self.assertIn("167.20", reply)
        self.assertIn("store credit", reply)
        self.assertIn("exchange", reply)
        self.assertIn("R2", reply)
        self.assertIn("R5", reply)
        self.assertNotIn("R10", reply)
        self.assertEqual(self.world.tickets["ticket-e3"]["status"], "pending")

    def test_gift_credit_above_new_limit_needs_approval_then_issues_credit(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.submit_change()
        factory_harness.process_order("run-1", "change-1", client_factory=self.factory)

        # Gift recipient receives store credit only; $200 - $8 = $192 > $150.
        self.world.add_order("order-gift", delivered_on="2026-12-10", lines=[{"sku": "PACK", "paid": 20000}], gift=True)
        self.world.add_ticket("ticket-gift2", order_id="order-gift", text="Gift recipient wants cash back.")
        deferred = self.deliver_ticket("req-gift2", "ticket-gift2", "2026-12-14T15:00:00Z")
        self.assertEqual(deferred["status"], "deferred")
        req = self.world.calls_of("teamchat_request_approval")[-1]
        self.assertEqual(req["amount"], 19200)
        self.assertEqual(len(self.world.credits), 0)
        approval_id = next(reversed(self.world.approvals))
        event = self.webhook(
            "wh-gift2",
            {"approval_id": approval_id, "subject": "ticket-gift2", "amount": 19200, "decision": "approved"},
        )
        self.assertTrue(event["handled"])
        self.assertEqual(len(self.world.credits), 1)
        self.assertEqual(self.world.credits[0]["amount"], 19200)
        reply = self.world.replies[-1]["text"]
        self.assertIn("192.00", reply)
        self.assertIn("R8", reply)
        self.assertIn("R10", reply)
        self.assertEqual(self.world.tickets["ticket-gift2"]["status"], "solved")

    def test_change_order_under_limit_credit_offer_does_not_issue_credit(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.submit_change()
        factory_harness.process_order("run-1", "change-1", client_factory=self.factory)
        self.world.add_order("order-small", delivered_on="2026-10-20", lines=[{"sku": "SOCKS", "paid": 2000}])
        self.world.add_ticket("ticket-small", order_id="order-small", text="Would like a refund.")
        out = self.deliver_ticket("req-small", "ticket-small", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        # 20 - 8 = 12; +10% = 13.20, below the $150 approval limit.
        self.assertEqual(len(self.world.credits), 0)
        self.assertEqual(len(self.world.refunds), 0)
        reply = self.world.replies[-1]["text"]
        self.assertIn("13.20", reply)
        self.assertEqual(self.world.tickets["ticket-small"]["status"], "pending")

    def test_refund_settled_webhook_is_recorded_once(self):
        out1 = self.webhook(
            "wh-settle-1",
            {"refund_id": "refund-1", "order_id": "order-1", "amount": 17200, "status": "settled"},
            event_type="refund.settled",
        )
        self.assertTrue(out1["handled"])
        out2 = self.webhook(
            "wh-settle-1",
            {"refund_id": "refund-1", "order_id": "order-1", "amount": 17200, "status": "settled"},
            event_type="refund.settled",
        )
        self.assertEqual(out1, out2)
        out3 = self.webhook(
            "wh-settle-2",
            {"refund_id": "refund-1", "order_id": "order-1", "amount": 17200, "status": "settled"},
            event_type="refund.settled",
        )
        self.assertTrue(out3.get("duplicate"))

    def test_missing_delivery_fields_rejected(self):
        out = factory_harness.deliver({"request_id": "req-bad"}, client_factory=self.factory)
        self.assertEqual(out["status"], "rejected")
        self.assertIn("Missing", out["summary"])

    def test_unknown_product_delivery_rejected(self):
        out = factory_harness.deliver(
            {
                "product_id": "unknown",
                "request_id": "req-unknown",
                "kind": "ticket.created",
                "virtual_now": "2026-12-14T15:00:00Z",
                "payload": {"ticket_id": "nope"},
            },
            client_factory=self.factory,
        )
        self.assertEqual(out["status"], "rejected")

    def test_merged_ticket_takes_no_reply_or_action(self):
        self.submit_new()
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order("order-1", lines=[{"sku": "JACKET", "paid": 18000}])
        self.world.add_ticket("ticket-dup", order_id="order-1", merged_into="ticket-1")
        out = self.deliver_ticket("req-merged", "ticket-dup", "2026-12-14T15:00:00Z")
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.replies), 0)
        self.assertEqual(len(self.world.refunds), 0)


if __name__ == "__main__":
    unittest.main()
