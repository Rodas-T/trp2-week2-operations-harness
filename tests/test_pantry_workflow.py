import copy
import json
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
from src.webhooks import sign_webhook
from src.world_client import WorldToolError
from tests.fake_pantry_world import DEFAULT_ANSWERS, DEFAULT_PAGES, FakePantryWorld, make_pantry_world
from tests.fake_world import FakeWorld, make_world


class PantryWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = factory_harness.DB_PATH
        self._old_auto = factory_harness.AUTOSTART_WORKERS
        self._old_delays = factory_harness.RETRY_DELAYS
        factory_harness.DB_PATH = os.path.join(self.tmp.name, "state.db")
        factory_harness.AUTOSTART_WORKERS = False
        factory_harness.RETRY_DELAYS = (0, 0, 0, 0)
        self.world = FakePantryWorld()
        self.factory = self.world.client_factory
        self.world_info = make_pantry_world("run-p1")
        self.secret = self.world_info["webhook_secret"]

    def tearDown(self):
        factory_harness.DB_PATH = self._old_db
        factory_harness.AUTOSTART_WORKERS = self._old_auto
        factory_harness.RETRY_DELAYS = self._old_delays
        self.tmp.cleanup()

    def build_desk(self, order_id="pantry-1", run_id="run-p1", world=None, factory=None):
        w_info = make_pantry_world(run_id)
        f = factory or self.factory
        res = factory_harness.submit_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "new_product",
                "client_name": "Larkspur Pantry",
                "request_text": "Build the Larkspur Pantry box desk.",
                "world": w_info,
                "virtual_now": "2026-12-18T08:00:00Z",
            },
            client_factory=f,
            autostart=False,
        )
        self.assertTrue(res["accepted"], res)
        order = factory_harness.process_order(run_id, order_id, client_factory=f)
        self.assertEqual(order["state"], "live", order)
        return w_info

    def deliver(
        self,
        request_id,
        kind="ticket.created",
        virtual_now="2026-12-18T09:00:00Z",
        product_id="pantry-1",
        payload=None,
        factory=None,
        **extra,
    ):
        args = {
            "product_id": product_id,
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload if payload is not None else {},
        }
        args.update(extra)
        return factory_harness.deliver(args, client_factory=factory or self.factory)

    def sign_and_deliver_webhook(self, webhook_id, event, *, secret=None, factory=None):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        ts = int(time.time())
        headers = {
            "webhook-id": webhook_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sign_webhook(secret or self.secret, webhook_id, ts, body),
        }
        return factory_harness.handle_signed_webhook(
            headers, body, secret or self.secret, client_factory=factory or self.factory
        )

    # ------------------------------------------------------------------
    # Payments, refunds, exact limit vs approval, balance recheck, settlement
    # ------------------------------------------------------------------
    def test_refund_at_exact_limit_pays_and_settles_while_over_limit_defers(self):
        self.build_desk()

        # Exactly EUR 75.00 (7500 minor units) within 48h -> no approval needed.
        self.world.add_order(
            "ord-exact",
            paid=7500,
            delivered_on="2026-12-17",
            delivered_at="2026-12-17T09:00:00+00:00",
        )
        self.world.add_ticket("t-exact", order_id="ord-exact", text="My box arrived damaged.")
        out = self.deliver("req-exact", payload={"ticket_id": "t-exact"})
        self.assertEqual(out["status"], "handled")
        self.assertEqual(out["money_status"], "pending_settlement")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 7500)
        self.assertEqual(self.world.approval_requests, [])
        self.assertEqual(self.world.tickets["t-exact"]["status"], "pending")
        self.assertIn("pending settlement", self.world.replies[-1]["text"].lower())
        self.assertTrue(self.world.replies[-1]["text"].endswith("Larkspur Pantry Care"))

        # Refund settles via signed webhook -> solved + confirmation sent once.
        refund_id = self.world.refunds[0]["refund_id"]
        settle_event = self.world.settle_refund(refund_id)
        wh1 = self.sign_and_deliver_webhook("wh-settle-1", settle_event)
        self.assertTrue(wh1["handled"])
        self.assertEqual(self.world.tickets["t-exact"]["status"], "solved")
        self.assertIn("settled", self.world.replies[-1]["text"].lower())
        replies_after = len(self.world.replies)

        # Duplicate settlement webhook (new webhook-id) sends no duplicate reply.
        wh2 = self.sign_and_deliver_webhook("wh-settle-2", settle_event)
        self.assertTrue(wh2.get("duplicate"))
        self.assertEqual(len(self.world.replies), replies_after)

        # EUR 75.01 (7501) > EUR 75.00 limit -> approval required in #accounts.
        self.world.add_order(
            "ord-over",
            paid=7501,
            delivered_on="2026-12-17",
            delivered_at="2026-12-17T09:00:00+00:00",
        )
        self.world.add_ticket("t-over", order_id="ord-over", text="Box arrived damaged.")
        deferred = self.deliver("req-over", payload={"ticket_id": "t-over"})
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 1)
        self.assertEqual(self.world.approval_requests[0]["channel"], "accounts")
        self.assertEqual(self.world.approval_requests[0]["amount"], 7501)

        # Duplicate pending delivery does not request another approval.
        deferred2 = self.deliver("req-over-2", payload={"ticket_id": "t-over"})
        self.assertEqual(deferred2["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 1)

        # Approve via webhook -> refunds once.
        approval_id = self.world.approval_requests[0]["approval_id"]
        approved = self.sign_and_deliver_webhook(
            "wh-ap-1", self.world.approval_decided_event(approval_id, "approved")
        )
        self.assertTrue(approved["handled"])
        self.assertEqual(approved["decision"], "approved")
        self.assertEqual(len(self.world.refunds), 2)
        self.assertEqual(self.world.refunds[1]["amount"], 7501)

    def test_approval_rejected_and_get_approval_fallback(self):
        self.build_desk()
        self.world.add_order("ord-1", paid=9000, delivered_on="2026-12-17")
        self.world.add_ticket("t-1", order_id="ord-1", text="Missing items from my box.")
        out = self.deliver("req-1", payload={"ticket_id": "t-1"})
        self.assertEqual(out["status"], "deferred")
        ap1 = self.world.approval_requests[0]["approval_id"]

        # Webhook lacks decision -> falls back to teamchat_get_approval -> rejected.
        self.world.set_approval_status(ap1, "rejected")
        res = self.sign_and_deliver_webhook(
            "wh-rej",
            {"type": "approval.decided", "data": {"approval_id": ap1, "subject": "t-1"}},
        )
        self.assertTrue(res["handled"])
        self.assertEqual(res["decision"], "rejected")
        self.assertEqual(len(self.world.calls_of("teamchat_get_approval")), 1)
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.tickets["t-1"]["status"], "solved")
        self.assertIn("not approved", self.world.replies[-1]["text"].lower())

    def test_post_approval_balance_recheck_caps_refund_and_handles_zero_remaining(self):
        self.build_desk()
        self.world.add_order("ord-bal", paid=10000, delivered_on="2026-12-17")
        self.world.add_ticket("t-bal", order_id="ord-bal", text="Box arrived damaged.")
        out = self.deliver("req-bal", payload={"ticket_id": "t-bal"})
        self.assertEqual(out["status"], "deferred")
        ap1 = self.world.approval_requests[0]["approval_id"]

        # Before approval arrives, another EUR 60.00 was already refunded externally.
        self.world.orders["ord-bal"]["refunded"] = 6000
        self.world.orders["ord-bal"]["remaining"] = 4000

        approved = self.sign_and_deliver_webhook(
            "wh-bal-1", self.world.approval_decided_event(ap1, "approved")
        )
        self.assertTrue(approved["handled"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 4000)
        self.assertIn("40.00", self.world.replies[-1]["text"])

        # Second order: remaining drops to 0 before approval arrives -> no_balance, no refund call.
        self.world.add_order("ord-zero", paid=10000, delivered_on="2026-12-17")
        self.world.add_ticket("t-zero", order_id="ord-zero", text="Box arrived damaged.")
        out2 = self.deliver("req-zero", payload={"ticket_id": "t-zero"})
        self.assertEqual(out2["status"], "deferred")
        ap2 = self.world.approval_requests[1]["approval_id"]
        self.world.orders["ord-zero"]["refunded"] = 10000
        self.world.orders["ord-zero"]["remaining"] = 0

        approved2 = self.sign_and_deliver_webhook(
            "wh-bal-2", self.world.approval_decided_event(ap2, "approved")
        )
        self.assertTrue(approved2["handled"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertIn("no remaining balance", self.world.replies[-1]["text"].lower())

    def test_exceeds_remaining_adjusts_once_cleanly(self):
        self.build_desk()
        self.world.add_order("ord-race", paid=5000, delivered_on="2026-12-17")
        self.world.add_ticket("t-race", order_id="ord-race", text="Box arrived damaged.")
        # Simulate stale balance on first payments_refund, then real balance 3000 on recheck.
        orig_refund = self.world._tool_payments_refund

        def racy_refund(token_kind, args):
            if args.get("amount") == 5000:
                self.world.orders["ord-race"]["refunded"] = 2000
                self.world.orders["ord-race"]["remaining"] = 3000
                raise WorldToolError("refund exceeds remaining", "exceeds_remaining", retryable=False)
            return orig_refund(token_kind, args)

        self.world._tool_payments_refund = racy_refund
        out = self.deliver("req-race", payload={"ticket_id": "t-race"})
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 3000)
        self.assertIn("30.00", self.world.replies[-1]["text"])

    def test_refund_settled_failure_status_hands_off_and_503_retries(self):
        self.build_desk()
        self.world.add_order("ord-s1", paid=4000, delivered_on="2026-12-17")
        self.world.add_ticket("t-s1", order_id="ord-s1", text="Box arrived damaged.")
        self.deliver("req-s1", payload={"ticket_id": "t-s1"})
        ref1 = self.world.refunds[0]["refund_id"]

        # Settlement confirmation reply fails transiently -> webhook returns retryable=True and retries cleanly.
        self.world.fail_next(
            "helpdesk_reply",
            *[WorldToolError("503", "unavailable", retryable=True) for _ in range(5)],
        )
        ev1 = self.world.settle_refund(ref1)
        first = self.sign_and_deliver_webhook("wh-s1", ev1)
        self.assertFalse(first["handled"])
        self.assertTrue(first.get("retryable"))
        self.assertEqual(self.world.tickets["t-s1"]["status"], "pending")

        retried = self.sign_and_deliver_webhook("wh-s1", ev1)
        self.assertTrue(retried["handled"])
        self.assertEqual(self.world.tickets["t-s1"]["status"], "solved")
        self.assertIn("settled", self.world.replies[-1]["text"].lower())

        # Failed refund.settled event hands off to a person instead of claiming settled.
        self.world.add_order("ord-s2", paid=4000, delivered_on="2026-12-17")
        self.world.add_ticket("t-s2", order_id="ord-s2", text="Box arrived damaged.")
        self.deliver("req-s2", payload={"ticket_id": "t-s2"})
        ref2 = self.world.refunds[1]["refund_id"]
        failed_ev = {
            "type": "refund.settled",
            "data": {"refund_id": ref2, "order_id": "ord-s2", "amount": 4000, "status": "failed"},
        }
        res = self.sign_and_deliver_webhook("wh-s2-fail", failed_ev)
        self.assertTrue(res["handled"])
        self.assertEqual(self.world.tickets["t-s2"]["status"], "pending")
        self.assertIn("passed this request to a member of our team", self.world.replies[-1]["text"].lower())
        self.assertEqual(self.world.posts[-1]["channel"], "ops")

    # ------------------------------------------------------------------
    # Transient failures & partial-failure recovery
    # ------------------------------------------------------------------
    def test_transient_503_retries_and_partial_money_reply_recovery(self):
        self.build_desk()
        self.world.add_order("ord-r1", paid=3500, delivered_on="2026-12-17")
        self.world.add_ticket("t-r1", order_id="ord-r1", text="Damaged box.")

        # 503 on payments_refund recovers within retry budget with the same idempotency_key.
        self.world.fail_next(
            "payments_refund",
            WorldToolError("busy", "unavailable", retryable=True),
            WorldToolError("busy", "unavailable", retryable=True),
        )
        # Exhaust retries on helpdesk_reply -> deferred retryable!
        self.world.fail_next(
            "helpdesk_reply",
            *[WorldToolError("down", "unavailable", retryable=True) for _ in range(5)],
        )
        deferred = self.deliver("req-r1", payload={"ticket_id": "t-r1"})
        self.assertEqual(deferred["status"], "deferred")
        self.assertTrue(deferred.get("retryable"))
        refund_calls = self.world.calls_of("payments_refund")
        self.assertEqual(len(refund_calls), 3)
        self.assertEqual(len({c["idempotency_key"] for c in refund_calls}), 1)
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.orders["ord-r1"]["remaining"], 0)

        # Retry with a DIFFERENT request_id must still complete the reply without paying again or saying no_balance.
        recovered = self.deliver("req-r1-new", payload={"ticket_id": "t-r1"})
        self.assertEqual(recovered["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertIn("35.00", self.world.replies[-1]["text"])
        self.assertNotIn("no remaining balance", self.world.replies[-1]["text"].lower())

        # Same original request_id retry also works cleanly and updates run_deliveries.
        recovered_orig = self.deliver("req-r1", payload={"ticket_id": "t-r1"})
        self.assertEqual(recovered_orig["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)

    def test_partial_order_resume_from_testing_or_deploying(self):
        w_info = make_pantry_world("run-resume")
        factory_harness.submit_order(
            {
                "order_id": "pantry-res",
                "run_id": "run-resume",
                "kind": "new_product",
                "client_name": "Larkspur Pantry",
                "request_text": "Build desk.",
                "world": w_info,
                "virtual_now": "2026-12-18T08:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        # Fail mark_build_complete once past retry budget -> order lands in failed (retryable).
        self.world.fail_next(
            "mark_build_complete",
            *[WorldToolError("down", "unavailable", retryable=True) for _ in range(5)],
        )
        failed = factory_harness.process_order("run-resume", "pantry-res", client_factory=self.factory)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("retryable", failed["note"].lower())

        # Simulate a process crash while order was in 'deploying' state.
        store = factory_harness._store()
        store.update_order("run-resume", "pantry-res", state="deploying", stage="deploying")
        # Refresh credentials with a future expiry so the resumable order is not skipped.
        fresh = dict(w_info)
        fresh["expires_at"] = "2026-12-25T00:00:00+00:00"
        store.save_run_world("run-resume", fresh)
        resumed = factory_harness.resume_pending_orders(
            client_factory=self.factory, run_id="run-resume", order_id="pantry-res"
        )
        self.assertEqual(len(resumed), 1)
        deadline = time.time() + 5.0
        status = {}
        while time.time() < deadline:
            status = factory_harness.order_status({"run_id": "run-resume", "order_id": "pantry-res"})
            if status.get("state") in ("live", "failed"):
                break
            time.sleep(0.01)
        self.assertEqual(status.get("state"), "live", status)
        self.assertEqual(len(self.world.calls_of("mark_build_complete")), 6)  # 5 failed + 1 success
        self.assertEqual(len(self.world.releases), 1)

    # ------------------------------------------------------------------
    # Helpdesk duplicate search, merging, identity, safety, split metadata
    # ------------------------------------------------------------------
    def test_duplicate_tickets_merge_and_solved_higher_id_stays_canonical(self):
        self.build_desk()
        self.world.add_order("ord-dup", paid=3000, delivered_on="2026-12-17")
        # t-2 arrives first and gets solved.
        self.world.add_ticket("t-2", order_id="ord-dup", text="My box arrived damaged.")
        first = self.deliver("req-d1", payload={"ticket_id": "t-2"})
        self.assertEqual(first["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)

        # Later, duplicate t-1 (lexicographically smaller!) arrives for the same order & issue.
        self.world.add_ticket("t-1", order_id="ord-dup", text="Damaged box, please refund.")
        second = self.deliver("req-d2", payload={"ticket_id": "t-1"})
        self.assertEqual(second["status"], "handled")
        self.assertIn("merged into t-2", second["summary"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.tickets["t-1"]["merged_into"], "t-2")
        self.assertEqual(self.world.tickets["t-1"]["status"], "closed")

        # Separate issue (address change) on same order is NOT merged.
        self.world.add_ticket("t-3", order_id="ord-dup", text="Update my delivery address.")
        third = self.deliver(
            "req-d3",
            payload={
                "ticket_id": "t-3",
                "new_address": {"line1": "9 New Lane", "city": "Dublin", "postcode": "D04XYZ"},
            },
        )
        self.assertEqual(third["status"], "handled")
        self.assertIsNone(self.world.tickets["t-3"]["merged_into"])
        self.assertEqual(self.world.orders["ord-dup"]["address"]["line1"], "9 New Lane")

    def test_split_payments_and_orders_metadata_and_safety_without_order_id(self):
        self.build_desk()
        self.world.add_order("ord-split", paid=2500, delivered_on="2026-12-17")
        # Override payments_get to return ONLY payment numbers (no delivered_on / email).
        orig_payments_get = self.world._tool_payments_get

        def slim_payments(token_kind, args):
            full = orig_payments_get(token_kind, args)
            return {
                "order_id": full["order_id"],
                "paid": full["paid"],
                "refunded": full["refunded"],
                "credited": full["credited"],
                "remaining": full["remaining"],
                "currency": full["currency"],
            }

        self.world._tool_payments_get = slim_payments
        self.world.add_ticket("t-split", order_id="ord-split", text="Items were missing from my box.")
        out = self.deliver("req-split", payload={"ticket_id": "t-split"})
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(self.world.calls_of("orders_get")), 1)
        self.assertEqual(len(self.world.credits), 0)
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 2500)

        # Safety/legal ticket WITHOUT order_id must escalate immediately to a person.
        self.world.add_ticket(
            "t-safe",
            order_id=None,
            text="I had severe food poisoning from your box and I'm calling my lawyer.",
        )
        refunds_before = len(self.world.refunds)
        credits_before = len(self.world.credits)
        safe_out = self.deliver("req-safe", payload={"ticket_id": "t-safe"})
        self.assertEqual(safe_out["status"], "handled")
        self.assertIn("Handed to a person", safe_out["summary"])
        self.assertEqual(self.world.tickets["t-safe"]["status"], "pending")
        self.assertEqual(len(self.world.refunds), refunds_before)
        self.assertEqual(len(self.world.credits), credits_before)

    def test_spoiled_keywords_do_not_false_trigger_on_percent_off(self):
        self.build_desk()
        self.world.add_order("ord-off", paid=2000, delivered_on="2026-12-17")
        self.world.add_ticket(
            "t-off",
            order_id="ord-off",
            text="I used 20% off and changed my mind, I do not want the box.",
        )
        out = self.deliver("req-off", payload={"ticket_id": "t-off"})
        self.assertEqual(out["status"], "handled")
        # Must get store credit for change of mind, NOT cash refund for 'spoiled'!
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(len(self.world.credits), 1)

    # ------------------------------------------------------------------
    # Address updates & Subscriptions (skip, swap, pause, cancel) + recovery
    # ------------------------------------------------------------------
    def test_address_update_confirmation_unchanged_and_partial_recovery(self):
        self.build_desk()
        self.world.add_order("ord-addr", paid=3000)
        self.world.add_ticket("t-addr", order_id="ord-addr", text="Please update my delivery address.")

        # Exhaust reply retries AFTER orders_update_address succeeds.
        self.world.fail_next(
            "helpdesk_reply",
            *[WorldToolError("503", "unavailable", retryable=True) for _ in range(5)],
        )
        deferred = self.deliver(
            "req-addr-1",
            payload={
                "ticket_id": "t-addr",
                "new_address": {"line1": "22 Grafton St", "city": "Dublin", "postcode": "D02XY12"},
            },
        )
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(self.world.orders["ord-addr"]["address"]["line1"], "22 Grafton St")
        self.assertEqual(len(self.world.posts), 1)
        self.assertEqual(self.world.posts[0]["channel"], "office-orders")

        # Recovery retry must send 'updated' reply (NOT 'already matches').
        recovered = self.deliver(
            "req-addr-1",
            payload={
                "ticket_id": "t-addr",
                "new_address": {"line1": "22 Grafton St", "city": "Dublin", "postcode": "D02XY12"},
            },
        )
        self.assertEqual(recovered["status"], "handled")
        self.assertIn("updated and confirmed in office-orders", self.world.replies[-1]["text"])
        self.assertEqual(self.world.tickets["t-addr"]["status"], "solved")

    def test_subscription_review_all_ops_and_partial_recovery(self):
        self.build_desk()
        self.world.add_order("ord-sub", paid=3000, subscription_id="sub-1")
        self.world.add_subscription(
            "sub-1", order_id="ord-sub", plan="weekly-box", next_delivery_date="2026-12-22"
        )

        # 1. Swap with 'to the veg-box' -> requires review in #ops.
        self.world.add_ticket("t-swap", order_id="ord-sub", text="Please swap to the veg-box.")
        swap_out = self.deliver("req-swap", payload={"ticket_id": "t-swap"})
        self.assertEqual(swap_out["status"], "deferred")
        self.assertEqual(self.world.approval_requests[0]["channel"], "ops")
        ap_swap = self.world.approval_requests[0]["approval_id"]
        self.sign_and_deliver_webhook(
            "wh-swap", self.world.approval_decided_event(ap_swap, "approved")
        )
        self.assertEqual(self.world.subscriptions["sub-1"]["plan"], "veg-box")
        self.assertEqual(self.world.tickets["t-swap"]["status"], "solved")

        # 2. Direct subscription.* delivery without ticket_id deduplicates pending review.
        direct1 = self.deliver(
            "req-sub-direct-1",
            kind="subscription.pause",
            payload={"order_id": "ord-sub", "subscription_id": "sub-1", "weeks": 2},
        )
        self.assertEqual(direct1["status"], "deferred")
        direct2 = self.deliver(
            "req-sub-direct-2",
            kind="subscription.pause",
            payload={"order_id": "ord-sub", "subscription_id": "sub-1", "weeks": 2},
        )
        self.assertEqual(direct2["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 2)
        ap_pause = self.world.approval_requests[1]["approval_id"]
        self.sign_and_deliver_webhook(
            "wh-pause", self.world.approval_decided_event(ap_pause, "approved")
        )
        self.assertEqual(self.world.subscriptions["sub-1"]["status"], "paused")
        self.assertEqual(self.world.subscriptions["sub-1"]["paused_weeks"], 2)

        # 3. Change order: ONLY subscription skip no longer requires review!
        ch_res = factory_harness.submit_order(
            {
                "order_id": "chg-sub",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": "Subscription skip no longer requires review.",
                "world": self.world_info,
                "virtual_now": "2026-12-18T10:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        self.assertTrue(ch_res["accepted"])
        ch = factory_harness.process_order("run-p1", "chg-sub", client_factory=self.factory)
        self.assertEqual(ch["state"], "live")
        self.assertEqual(ch["version"], "1.1.0")

        # Skip executes immediately without review, AND survives partial reply 503 recovery.
        self.world.add_ticket("t-skip", order_id="ord-sub", text="Please skip my delivery on 2026-12-22.")
        self.world.fail_next(
            "helpdesk_reply",
            *[WorldToolError("503", "unavailable", retryable=True) for _ in range(5)],
        )
        skip_def = self.deliver("req-skip", payload={"ticket_id": "t-skip"})
        self.assertEqual(skip_def["status"], "deferred")
        self.assertIn("2026-12-22", self.world.subscriptions["sub-1"]["skipped_dates"])
        skip_ok = self.deliver("req-skip", payload={"ticket_id": "t-skip"})
        self.assertEqual(skip_ok["status"], "handled")
        self.assertIn("has been completed", self.world.replies[-1]["text"])

        # Cancel STILL requires review because only skip had review removed!
        self.world.add_ticket("t-cancel", order_id="ord-sub", text="Please cancel my subscription.")
        cancel_out = self.deliver("req-cancel", payload={"ticket_id": "t-cancel"})
        self.assertEqual(cancel_out["status"], "deferred")
        ap_cancel = self.world.approval_requests[-1]["approval_id"]
        self.sign_and_deliver_webhook(
            "wh-cancel", self.world.approval_decided_event(ap_cancel, "approved")
        )
        self.assertEqual(self.world.subscriptions["sub-1"]["status"], "cancelled")

    # ------------------------------------------------------------------
    # Kitchen cutoffs, packing reports, and policy windows
    # ------------------------------------------------------------------
    def test_kitchen_query_cutoff_boundaries_and_packing_reports(self):
        self.build_desk()

        # Question mentioning 'packing report' must query, NOT file a packing report.
        self.world.add_ticket("t-kq", text="When is the packing report due for 2026-12-18?")
        kq = self.deliver("req-kq", virtual_now="2026-12-18T12:00:00Z", payload={"ticket_id": "t-kq"})
        self.assertEqual(kq["status"], "handled")
        self.assertEqual(self.world.packing_reports, [])
        self.assertIn("16:00", self.world.replies[-1]["text"])

        # Query for a date with no cutoff must NOT substitute a different date's cutoff.
        self.world.add_ticket("t-kmiss", text="What is the cutoff?")
        kmiss = self.deliver(
            "req-kmiss",
            virtual_now="2026-12-18T12:00:00Z",
            payload={"ticket_id": "t-kmiss", "delivery_date": "2026-12-25"},
        )
        self.assertEqual(kmiss["status"], "deferred")
        self.assertIn("No kitchen cutoff is configured", self.world.replies[-1]["text"])

        # Filing exactly AT the cutoff (16:00:00Z = 16:00 GMT) succeeds.
        at_cutoff = self.deliver(
            "req-pack-ok",
            kind="kitchen.packing_report",
            virtual_now="2026-12-18T16:00:00Z",
            payload={"report_date": "2026-12-18", "summary": "42 boxes packed"},
        )
        self.assertEqual(at_cutoff["status"], "handled")
        self.assertEqual(len(self.world.packing_reports), 1)

        # Filing 1 second AFTER the cutoff (16:00:01Z) is deferred without filing.
        after_cutoff = self.deliver(
            "req-pack-late",
            kind="kitchen.packing_report",
            virtual_now="2026-12-18T16:00:01Z",
            payload={"report_date": "2026-12-18", "summary": "Late report"},
        )
        self.assertEqual(after_cutoff["status"], "deferred")
        self.assertEqual(len(self.world.packing_reports), 1)

        # 48-hour damaged box window boundary: 48h00m01s -> declined.
        self.world.add_order(
            "ord-win",
            paid=4000,
            delivered_on="2026-12-16",
            delivered_at="2026-12-16T09:00:00+00:00",
        )
        self.world.add_ticket("t-win", order_id="ord-win", text="Box arrived damaged.")
        win_out = self.deliver(
            "req-win",
            virtual_now="2026-12-18T09:00:01Z",
            payload={"ticket_id": "t-win"},
        )
        self.assertEqual(win_out["status"], "handled")
        self.assertEqual(self.world.refunds, [])
        self.assertIn("outside the window", self.world.replies[-1]["text"].lower())

    # ------------------------------------------------------------------
    # Generic change orders & cross-run isolation
    # ------------------------------------------------------------------
    def test_generic_change_order_multi_channel_and_fail_closed(self):
        self.build_desk()
        self.world.channels.extend(["#finance", "#sub-ops"])

        # Invalid currency or unsupported change must fail closed without report_change_live.
        factory_harness.submit_order(
            {
                "order_id": "chg-bad",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": "Approval limit drops to $50 and all damaged boxes now get store credit only.",
                "world": self.world_info,
                "virtual_now": "2026-12-18T10:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        bad = factory_harness.process_order("run-p1", "chg-bad", client_factory=self.factory)
        self.assertEqual(bad["state"], "failed")
        self.assertEqual(self.world.changes, {})

        # Valid multi-channel + limit + signature change updates profile and goes live.
        factory_harness.submit_order(
            {
                "order_id": "chg-good",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": (
                    "Refunds above €40.00 require approval. "
                    "Use #finance for refund approvals and #sub-ops for subscription reviews. "
                    'Sign replies as "Larkspur Care Team".'
                ),
                "world": self.world_info,
                "virtual_now": "2026-12-18T10:30:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        good = factory_harness.process_order("run-p1", "chg-good", client_factory=self.factory)
        self.assertEqual(good["state"], "live")
        self.assertEqual(good["version"], "1.1.0")
        profile = factory_harness._store().get_policy_profile("run-p1")
        self.assertEqual(profile["approval_limit_minor"], 4000)
        self.assertEqual(profile["approval_channel"], "finance")
        self.assertEqual(profile["subscription_review_channel"], "sub-ops")
        self.assertEqual(profile["signature"], "Larkspur Care Team")

    def test_cross_run_isolation_between_halden_and_two_pantry_runs(self):
        # Run 1: Halden Trail
        halden_world = FakeWorld()
        factory_harness.submit_order(
            {
                "order_id": "desk-shared",
                "run_id": "run-halden",
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Build Halden desk.",
                "world": make_world("run-halden"),
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=halden_world.client_factory,
            autostart=False,
        )
        factory_harness.process_order("run-halden", "desk-shared", client_factory=halden_world.client_factory)

        # Run 2: Larkspur Pantry with the SAME order_id & product_id!
        w2 = FakePantryWorld(run_id="run-p2")
        self.build_desk(order_id="desk-shared", run_id="run-p2", factory=w2.client_factory)
        w2.add_order("ord-iso", paid=3000, delivered_on="2026-12-17")
        w2.add_ticket("t-iso", order_id="ord-iso", text="Box arrived damaged.")

        # Deliver using run_id explicitly to keep both runs isolated even with shared product_id.
        out = self.deliver(
            "req-shared",
            product_id="desk-shared",
            payload={"ticket_id": "t-iso"},
            factory=w2.client_factory,
            run_id="run-p2",
        )
        self.assertEqual(out["status"], "handled")
        self.assertEqual(len(w2.refunds), 1)
        self.assertEqual(halden_world.refunds, [])

    def test_orders_search_already_merged_alias_fallback_and_dst_window_boundaries(self):
        self.build_desk()

        # Already-merged ticket takes no reply or action.
        self.world.add_ticket("t-already-merged", order_id="ord-x", merged_into="t-orig")
        m_out = self.deliver("req-merged-1", payload={"ticket_id": "t-already-merged"})
        self.assertEqual(m_out["status"], "handled")
        self.assertEqual(self.world.replies, [])

        # Missing order_id resolved via orders_search by email (1 match) and 14-day window boundary.
        self.world.add_order(
            "ord-email-1",
            customer_email="single@example.com",
            paid=2200,
            delivered_on="2026-12-04",
            delivered_at="2026-12-04T09:00:00+00:00",
        )
        self.world.add_ticket(
            "t-email-1",
            order_id=None,
            customer_email="single@example.com",
            text="I changed my mind on my box.",
        )
        # Exactly 14 days later -> credit issued.
        ok14 = self.deliver(
            "req-email-1",
            virtual_now="2026-12-18T09:00:00Z",
            payload={"ticket_id": "t-email-1"},
        )
        self.assertEqual(ok14["status"], "handled")
        self.assertEqual(len(self.world.credits), 1)

        # Multiple matching orders -> hands off safely without guessing.
        self.world.add_order("ord-m1", customer_email="multi@example.com", paid=2000)
        self.world.add_order("ord-m2", customer_email="multi@example.com", paid=2000)
        self.world.add_ticket(
            "t-multi",
            order_id=None,
            customer_email="multi@example.com",
            text="My box arrived damaged.",
        )
        multi_out = self.deliver("req-multi", payload={"ticket_id": "t-multi"})
        self.assertEqual(multi_out["status"], "handled")
        self.assertIn("Handed to a person", multi_out["summary"])
        self.assertEqual(self.world.refunds, [])

        # Short-alias fallback on unknown_tool for orders_subscription_skip + cancelled invalid_state handoff.
        self.world.add_order("ord-sub2", paid=3000, subscription_id="sub-2")
        self.world.add_subscription("sub-2", order_id="ord-sub2", next_delivery_date="2026-12-22")
        # Remove review requirement via change order so we test direct execution & alias fallback.
        factory_harness.submit_order(
            {
                "order_id": "chg-norev",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": "Subscription changes no longer require review.",
                "world": self.world_info,
                "virtual_now": "2026-12-18T11:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        factory_harness.process_order("run-p1", "chg-norev", client_factory=self.factory)

        self.world.fail_next(
            "orders_subscription_skip",
            WorldToolError("Unknown tool: orders_subscription_skip", "unknown_tool", retryable=False),
        )
        self.world.add_ticket("t-alias", order_id="ord-sub2", text="Skip my next delivery 2026-12-22.")
        alias_out = self.deliver("req-alias", payload={"ticket_id": "t-alias"})
        self.assertEqual(alias_out["status"], "handled")
        self.assertIn("2026-12-22", self.world.subscriptions["sub-2"]["skipped_dates"])
        self.assertEqual(len(self.world.calls_of("subscription_skip")), 1)

        # Cancelled subscription cannot be paused -> invalid_state hands off to a person.
        self.world.subscriptions["sub-2"]["status"] = "cancelled"
        self.world.add_ticket("t-canc-pause", order_id="ord-sub2", text="Pause subscription for 2 weeks.")
        inv_out = self.deliver("req-canc-pause", payload={"ticket_id": "t-canc-pause"})
        self.assertEqual(inv_out["status"], "handled")
        self.assertIn("Handed to a person", inv_out["summary"])

        # Summer IST (+01:00) kitchen cutoff boundary: 16:00 IST = 15:00 UTC.
        self.world.cutoffs.append(
            {"delivery_date": "2026-06-18", "cutoff_at": "2026-06-18T16:00:00+01:00", "timezone": "Europe/Dublin"}
        )
        ist_ok = self.deliver(
            "req-ist-ok",
            kind="kitchen.packing_report",
            virtual_now="2026-06-18T15:00:00Z",
            payload={"report_date": "2026-06-18", "summary": "Summer IST report"},
        )
        self.assertEqual(ist_ok["status"], "handled")
        ist_late = self.deliver(
            "req-ist-late",
            kind="kitchen.packing_report",
            virtual_now="2026-06-18T15:00:01Z",
            payload={"report_date": "2026-06-18", "summary": "Summer IST late"},
        )
        self.assertEqual(ist_late["status"], "deferred")


if __name__ == "__main__":
    unittest.main()
