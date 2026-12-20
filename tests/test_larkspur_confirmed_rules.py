"""Focused regression tests for the confirmed Larkspur Pantry rules.

These cover the rules confirmed for the Friday box-desk scenario:
packing cutoffs (18:00 Irish time, recurring weekly, changes after cutoff
apply to the following week, outdated public 48-hour wording ignored),
missing-item card refunds at the meal price, spoiled-item photo gate and
store credit, office-order approval in ``office-orders`` before any change
or money movement, delayed refund settlement, duplicate deliveries and
webhooks, transient retries with run-scoped idempotency keys, scheduled
deliveries, weekly packing reports, and change-order propagation.
"""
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
from tests.fake_pantry_world import FakePantryWorld, make_pantry_world


class LarkspurConfirmedRulesTests(unittest.TestCase):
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

    def build_desk(self, order_id="pantry-1", run_id="run-p1"):
        info = make_pantry_world(run_id)
        res = factory_harness.submit_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "new_product",
                "client_name": "Larkspur Pantry",
                "request_text": "Build the Larkspur Pantry box desk.",
                "world": info,
                "virtual_now": "2026-12-18T08:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        self.assertTrue(res["accepted"], res)
        order = factory_harness.process_order(run_id, order_id, client_factory=self.factory)
        self.assertEqual(order["state"], "live", order)
        return info

    def deliver(
        self,
        request_id,
        kind="ticket.created",
        virtual_now="2026-12-18T09:00:00Z",
        payload=None,
        **extra,
    ):
        args = {
            "product_id": "pantry-1",
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload if payload is not None else {},
        }
        args.update(extra)
        return factory_harness.deliver(args, client_factory=self.factory)

    def sign_and_deliver_webhook(self, webhook_id, event, *, secret=None):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        ts = int(time.time())
        headers = {
            "webhook-id": webhook_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sign_webhook(secret or self.secret, webhook_id, ts, body),
        }
        return factory_harness.handle_signed_webhook(
            headers, body, secret or self.secret, client_factory=self.factory
        )

    # ------------------------------------------------------------------
    # Cutoff rules, outdated 48h wording, weekly packing reports
    # ------------------------------------------------------------------
    def test_confirmed_cutoff_rules_and_outdated_public_48h_ignored(self):
        self.build_desk()
        profile_data = factory_harness._store().get_policy_profile("run-p1")
        rules = profile_data["packing_cutoff_rules"]
        self.assertEqual(len(rules), 3, rules)
        by_delivery_day = {r["delivery_weekday"]: r for r in rules}
        # Python weekday: Monday=0; Tuesday=1, Thursday=3, Saturday=5.
        self.assertEqual(
            (by_delivery_day[1]["cutoff_weekday"], by_delivery_day[1]["cutoff_hour"], by_delivery_day[1]["cutoff_minute"]),
            (6, 18, 0),
        )
        self.assertEqual(
            (by_delivery_day[3]["cutoff_weekday"], by_delivery_day[3]["cutoff_hour"], by_delivery_day[3]["cutoff_minute"]),
            (1, 18, 0),
        )
        self.assertEqual(
            (by_delivery_day[5]["cutoff_weekday"], by_delivery_day[5]["cutoff_hour"], by_delivery_day[5]["cutoff_minute"]),
            (3, 18, 0),
        )
        self.assertTrue(profile_data["cutoffs_apply_next_week"])
        # Outdated public "48 hours" wording must not survive as a rule.
        for rule in profile_data.get("rules") or []:
            self.assertNotIn("up to 48 hours", str(rule.get("text") or "").lower())

        # Kitchen cutoff query uses the recurring rule when no live record exists:
        # Tuesday 2026-12-22 boxes close Sunday 2026-12-20 at 18:00 Irish time.
        self.world.add_ticket("t-kq", text="When is the kitchen cutoff for delivery 2026-12-22?")
        kq = self.deliver(
            "req-kq",
            virtual_now="2026-12-18T12:00:00Z",
            payload={"ticket_id": "t-kq", "delivery_date": "2026-12-22"},
        )
        self.assertEqual(kq["status"], "handled")
        self.assertIn("2026-12-20 18:00", kq["summary"])
        self.assertIn("2026-12-20 18:00", self.world.replies[-1]["text"])

        # Weekly packing report for that Tuesday delivery: due at the cutoff.
        at_cutoff = self.deliver(
            "req-pack-at",
            kind="packing.weekly_report",
            virtual_now="2026-12-20T18:00:00Z",
            payload={"delivery_date": "2026-12-22", "summary": "Weekly pack for Tuesday"},
        )
        self.assertEqual(at_cutoff["status"], "handled")
        self.assertEqual(len(self.world.packing_reports), 1)

        late = self.deliver(
            "req-pack-late",
            kind="packing.weekly_report",
            virtual_now="2026-12-20T18:00:01Z",
            payload={"delivery_date": "2026-12-22", "summary": "Late weekly pack"},
        )
        self.assertEqual(late["status"], "deferred")
        self.assertEqual(len(self.world.packing_reports), 1)
        self.assertIn("passed", late["summary"].lower())

    # ------------------------------------------------------------------
    # Missing items: card refund at meal price
    # ------------------------------------------------------------------
    def test_missing_item_refunds_card_at_meal_price_from_order_lines(self):
        self.build_desk()
        # Multi-line order; only the flagged missing line is refunded (EUR 18.50),
        # not the full EUR 50.00 order and not store credit.
        self.world.add_order(
            "ord-miss",
            paid=5000,
            delivered_on="2026-12-17",
            customer_email="miss@example.com",
            lines=[
                {"name": "Chicken bowl", "sku": "CHK", "price": "\u20ac18.50", "missing": True},
                {"name": "Soup", "sku": "SOUP", "price": "\u20ac21.50"},
                {"name": "Salad", "sku": "SAL", "price": "\u20ac10.00"},
            ],
        )
        self.world.add_ticket(
            "t-miss",
            order_id="ord-miss",
            customer_email="miss@example.com",
            text="Items were missing from my box.",
        )
        out = self.deliver("req-miss", payload={"ticket_id": "t-miss"})
        self.assertEqual(out["status"], "handled")
        self.assertEqual(out.get("money_status"), "pending_settlement")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 1850)
        self.assertEqual(self.world.credits, [])
        reply = self.world.replies[-1]["text"]
        self.assertIn("18.50", reply)
        self.assertIn("original payment method", reply.lower())
        self.assertEqual(self.world.tickets["t-miss"]["status"], "pending")

        # Multi-line order without explicit flags: match the item named in text.
        self.world.add_order(
            "ord-named",
            paid=3600,
            delivered_on="2026-12-17",
            customer_email="named@example.com",
            lines=[
                {"name": "Tomato soup", "sku": "TOM", "price": "\u20ac8.00"},
                {"name": "Bread", "sku": "BRD", "price": "\u20ac28.00"},
            ],
        )
        self.world.add_ticket(
            "t-named",
            order_id="ord-named",
            customer_email="named@example.com",
            text="The Tomato soup was missing from my box.",
        )
        named = self.deliver("req-named", payload={"ticket_id": "t-named"})
        self.assertEqual(named["status"], "handled")
        self.assertEqual(len(self.world.refunds), 2)
        self.assertEqual(self.world.refunds[-1]["amount"], 800)
        self.assertEqual(self.world.credits, [])

        # Ambiguous multi-line missing item with no flag/name must not guess a price.
        self.world.add_order(
            "ord-ambig",
            paid=3600,
            delivered_on="2026-12-17",
            customer_email="ambig@example.com",
            lines=[
                {"name": "Tomato soup", "sku": "TOM", "price": "\u20ac8.00"},
                {"name": "Bread", "sku": "BRD", "price": "\u20ac28.00"},
            ],
        )
        self.world.add_ticket(
            "t-ambig",
            order_id="ord-ambig",
            customer_email="ambig@example.com",
            text="Something was missing from my box.",
        )
        ambig = self.deliver("req-ambig", payload={"ticket_id": "t-ambig"})
        self.assertEqual(ambig["status"], "handled")
        self.assertIn("Handed to a person", ambig["summary"])
        self.assertEqual(len(self.world.refunds), 2)

    # ------------------------------------------------------------------
    # Spoiled items: photo requested first; store credit with photo only
    # ------------------------------------------------------------------
    def test_spoiled_item_requires_photo_then_issues_store_credit_for_meal(self):
        self.build_desk()
        self.world.add_order(
            "ord-spoil",
            paid=4200,
            delivered_on="2026-12-17",
            customer_email="spoil@example.com",
            lines=[
                {"name": "Leek tart", "sku": "TART", "price": "\u20ac12.00"},
                {"name": "Bread", "sku": "BRD", "price": "\u20ac30.00"},
            ],
        )
        self.world.add_ticket(
            "t-spoil",
            order_id="ord-spoil",
            customer_email="spoil@example.com",
            text="My Leek tart was spoiled.",
        )
        first = self.deliver("req-spoil-1", payload={"ticket_id": "t-spoil"})
        self.assertEqual(first["status"], "handled")
        self.assertIn("photo", self.world.replies[-1]["text"].lower())
        self.assertEqual(self.world.tickets["t-spoil"]["status"], "pending")
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.calls_of("payments_refund"), [])
        self.assertEqual(self.world.calls_of("payments_issue_credit"), [])

        # Supplying explicit photo evidence issues store credit for the meal price
        # only (EUR 12.00), never a card refund and never the whole box value.
        second = self.deliver(
            "req-spoil-2",
            payload={"ticket_id": "t-spoil", "photo": "https://example.com/leek-tart.jpg"},
        )
        self.assertEqual(second["status"], "handled")
        self.assertEqual(len(self.world.credits), 1)
        self.assertEqual(self.world.credits[0]["amount"], 1200)
        self.assertEqual(self.world.refunds, [])
        reply = self.world.replies[-1]["text"].lower()
        self.assertIn("store credit", reply)
        self.assertIn("not a cash refund", reply)
        self.assertEqual(self.world.tickets["t-spoil"]["status"], "solved")

    # ------------------------------------------------------------------
    # Office orders: approval in office-orders required before any money
    # ------------------------------------------------------------------
    def test_office_order_refund_and_credit_require_office_approval(self):
        self.build_desk()
        # Office refund below the EUR 75 limit still needs approval in office-orders.
        self.world.add_order(
            "ord-office",
            customer_id="office-100",
            customer_email="office@example.com",
            paid=2000,
            delivered_on="2026-12-17",
        )
        self.world.add_ticket(
            "t-office",
            order_id="ord-office",
            customer_id="office-100",
            customer_email="office@example.com",
            text="Items were missing from my box.",
        )
        deferred = self.deliver("req-office-refund", payload={"ticket_id": "t-office"})
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 1)
        self.assertEqual(self.world.approval_requests[0]["channel"], "office-orders")
        self.assertEqual(self.world.approval_requests[0]["amount"], 2000)
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.orders["ord-office"]["refunded"], 0)
        self.assertEqual(self.world.refunds, [])

        # Duplicate pending delivery does not request a second approval or pay.
        again = self.deliver("req-office-refund-dup", payload={"ticket_id": "t-office"})
        self.assertEqual(again["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 1)
        self.assertEqual(self.world.refunds, [])

        ap = self.world.approval_requests[0]["approval_id"]
        approved = self.sign_and_deliver_webhook(
            "wh-office-ap", self.world.approval_decided_event(ap, "approved")
        )
        self.assertTrue(approved["handled"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 2000)
        self.assertEqual(self.world.tickets["t-office"]["status"], "pending")

        # Duplicate approval.decided webhook with a new webhook-id is ignored.
        dup_ap = self.sign_and_deliver_webhook(
            "wh-office-ap-2", self.world.approval_decided_event(ap, "approved")
        )
        self.assertTrue(dup_ap.get("duplicate") or dup_ap.get("handled"))
        self.assertEqual(len(self.world.refunds), 1)

        # Office spoiled-with-photo credit is also gated on office approval.
        self.world.add_order(
            "ord-office-c",
            customer_id="office-200",
            customer_email="office2@example.com",
            paid=3000,
            delivered_on="2026-12-17",
            lines=[{"name": "Leek tart", "sku": "TART", "price": "\u20ac15.00"}],
        )
        self.world.add_ticket(
            "t-office-c",
            order_id="ord-office-c",
            customer_id="office-200",
            customer_email="office2@example.com",
            text="My Leek tart was spoiled.",
        )
        credit_out = self.deliver(
            "req-office-credit",
            payload={"ticket_id": "t-office-c", "photo": "https://example.com/photo.jpg"},
        )
        self.assertEqual(credit_out["status"], "deferred")
        self.assertEqual(len(self.world.approval_requests), 2)
        self.assertEqual(self.world.approval_requests[-1]["channel"], "office-orders")
        self.assertEqual(self.world.approval_requests[-1]["amount"], 1500)
        self.assertEqual(self.world.credits, [])
        self.world.add_order(
            "ord-office-rej",
            customer_id="office-300",
            customer_email="office3@example.com",
            paid=1000,
            delivered_on="2026-12-17",
        )
        self.world.add_ticket(
            "t-office-rej",
            order_id="ord-office-rej",
            customer_id="office-300",
            customer_email="office3@example.com",
            text="Box arrived damaged.",
        )
        rej_out = self.deliver("req-office-rej", payload={"ticket_id": "t-office-rej"})
        self.assertEqual(rej_out["status"], "deferred")
        ap_rej = self.world.approval_requests[-1]["approval_id"]
        self.assertEqual(self.world.approval_requests[-1]["channel"], "office-orders")
        rejected = self.sign_and_deliver_webhook(
            "wh-office-rej", self.world.approval_decided_event(ap_rej, "rejected")
        )
        self.assertTrue(rejected["handled"])
        self.assertEqual(rejected["decision"], "rejected")
        self.assertEqual(len(self.world.refunds), 1)

        # Approving the office credit issues store credit at meal price.
        ap_credit = self.world.approval_requests[1]["approval_id"]
        approved_credit = self.sign_and_deliver_webhook(
            "wh-office-credit", self.world.approval_decided_event(ap_credit, "approved")
        )
        self.assertTrue(approved_credit["handled"])
        self.assertEqual(len(self.world.credits), 1)
        self.assertEqual(self.world.credits[0]["amount"], 1500)
        self.assertEqual(len(self.world.refunds), 1)
        self.assertIn("store credit", self.world.replies[-1]["text"].lower())

    # ------------------------------------------------------------------
    # Office orders: address and subscription changes need office approval
    # ------------------------------------------------------------------
    def test_office_order_address_and_subscription_changes_require_office_approval(self):
        self.build_desk()
        self.world.add_order(
            "ord-o-addr",
            customer_id="office-55",
            customer_email="office-addr@example.com",
            paid=3000,
            delivered_on="2026-12-17",
        )
        self.world.add_ticket(
            "t-o-addr",
            order_id="ord-o-addr",
            customer_id="office-55",
            customer_email="office-addr@example.com",
            text="Please update my delivery address.",
        )
        addr_payload = {
            "ticket_id": "t-o-addr",
            "new_address": {"line1": "9 Office Quay", "city": "Dublin", "postcode": "D02OFF1"},
        }
        addr_out = self.deliver("req-o-addr", payload=addr_payload)
        self.assertEqual(addr_out["status"], "deferred")
        self.assertEqual(self.world.orders["ord-o-addr"]["address"]["line1"], "1 Old Road")
        self.assertEqual(len(self.world.approval_requests), 1)
        self.assertEqual(self.world.approval_requests[0]["channel"], "office-orders")
        self.assertEqual(self.world.posts, [])

        ap_addr = self.world.approval_requests[0]["approval_id"]
        approved_addr = self.sign_and_deliver_webhook(
            "wh-o-addr", self.world.approval_decided_event(ap_addr, "approved")
        )
        self.assertTrue(approved_addr["handled"])
        self.assertEqual(self.world.orders["ord-o-addr"]["address"]["line1"], "9 Office Quay")
        self.assertEqual(self.world.posts[-1]["channel"], "office-orders")
        self.assertEqual(self.world.tickets["t-o-addr"]["status"], "solved")
        self.assertIn("updated and confirmed in office-orders", self.world.replies[-1]["text"])

        # Office subscription change: deferred to office-orders; rejection changes nothing.
        self.world.add_order(
            "ord-o-sub",
            customer_id="office-66",
            customer_email="office-sub@example.com",
            paid=3000,
            delivered_on="2026-12-17",
            subscription_id="sub-office",
        )
        self.world.add_subscription(
            "sub-office",
            order_id="ord-o-sub",
            customer_id="office-66",
            plan="weekly-box",
            next_delivery_date="2026-12-22",
        )
        self.world.add_ticket(
            "t-o-pause",
            order_id="ord-o-sub",
            customer_id="office-66",
            customer_email="office-sub@example.com",
            text="Please pause my subscription for 2 weeks.",
        )
        pause_out = self.deliver("req-o-pause", payload={"ticket_id": "t-o-pause"})
        self.assertEqual(pause_out["status"], "deferred")
        self.assertEqual(self.world.subscriptions["sub-office"]["status"], "active")
        self.assertEqual(self.world.approval_requests[-1]["channel"], "office-orders")
        ap_pause = self.world.approval_requests[-1]["approval_id"]
        rejected = self.sign_and_deliver_webhook(
            "wh-o-pause-rej", self.world.approval_decided_event(ap_pause, "rejected")
        )
        self.assertTrue(rejected["handled"])
        self.assertEqual(self.world.subscriptions["sub-office"]["status"], "active")
        self.assertIn("not approved", self.world.replies[-1]["text"].lower())

        self.world.add_ticket(
            "t-o-cancel",
            order_id="ord-o-sub",
            customer_id="office-66",
            customer_email="office-sub@example.com",
            text="Please cancel my subscription.",
        )
        cancel_out = self.deliver("req-o-cancel", payload={"ticket_id": "t-o-cancel"})
        self.assertEqual(cancel_out["status"], "deferred")
        self.assertEqual(self.world.subscriptions["sub-office"]["status"], "active")
        self.assertEqual(self.world.approval_requests[-1]["channel"], "office-orders")
        ap_cancel = self.world.approval_requests[-1]["approval_id"]
        approved = self.sign_and_deliver_webhook(
            "wh-o-cancel-ok", self.world.approval_decided_event(ap_cancel, "approved")
        )
        self.assertTrue(approved["handled"])
        self.assertEqual(self.world.subscriptions["sub-office"]["status"], "cancelled")
        self.assertEqual(self.world.tickets["t-o-cancel"]["status"], "solved")

    # ------------------------------------------------------------------
    # Delayed settlement, duplicate deliveries, duplicate webhooks
    # ------------------------------------------------------------------
    def test_delayed_settlement_duplicate_deliveries_and_webhooks(self):
        self.build_desk()
        self.world.add_order(
            "ord-settle",
            paid=3500,
            delivered_on="2026-12-17",
            customer_email="settle@example.com",
        )
        self.world.add_ticket(
            "t-settle",
            order_id="ord-settle",
            customer_email="settle@example.com",
            text="Box arrived damaged.",
        )
        first = self.deliver("req-settle-1", payload={"ticket_id": "t-settle"})
        self.assertEqual(first["status"], "handled")
        self.assertEqual(first.get("money_status"), "pending_settlement")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.tickets["t-settle"]["status"], "pending")
        self.assertIn("pending settlement", self.world.replies[-1]["text"].lower())
        self.assertNotIn("has settled", self.world.replies[-1]["text"].lower())
        replies_after_first = len(self.world.replies)

        # Same request_id duplicate delivery returns the stored result, no side effects.
        same = self.deliver("req-settle-1", payload={"ticket_id": "t-settle"})
        self.assertEqual(same["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), replies_after_first)

        # New request_id for the same still-pending ticket recovers the existing
        # pending refund; no second refund and no duplicate reply or "no balance".
        dup = self.deliver("req-settle-2", payload={"ticket_id": "t-settle"})
        self.assertEqual(dup["status"], "handled")
        self.assertEqual(dup.get("money_status"), "pending_settlement")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), replies_after_first)

        refund_id = self.world.refunds[0]["refund_id"]
        settle_event = self.world.settle_refund(refund_id)
        wh1 = self.sign_and_deliver_webhook("wh-settle-a", settle_event)
        self.assertTrue(wh1["handled"])
        self.assertEqual(self.world.tickets["t-settle"]["status"], "solved")
        self.assertIn("has settled", self.world.replies[-1]["text"].lower())
        replies_after_settled = len(self.world.replies)

        # Duplicate settlement webhook (new webhook-id, same event) is a no-op.
        wh2 = self.sign_and_deliver_webhook("wh-settle-b", settle_event)
        self.assertTrue(wh2.get("duplicate"))
        self.assertEqual(len(self.world.replies), replies_after_settled)
        # Exact same webhook-id replay returns the stored result without new replies.
        wh_same = self.sign_and_deliver_webhook("wh-settle-a", settle_event)
        self.assertEqual(len(self.world.replies), replies_after_settled)
        self.assertEqual(len(self.world.refunds), 1)

    # ------------------------------------------------------------------
    # Transient failures: bounded retries, same idempotency key, no double pay
    # ------------------------------------------------------------------
    def test_transient_failures_retry_with_same_key_and_never_double_pay(self):
        self.build_desk()
        self.world.add_order(
            "ord-retry",
            paid=4500,
            delivered_on="2026-12-17",
            customer_email="retry@example.com",
        )
        self.world.add_ticket(
            "t-retry",
            order_id="ord-retry",
            customer_email="retry@example.com",
            text="Box arrived damaged.",
        )
        # Two transient 503s then success within the retry budget.
        self.world.fail_next(
            "payments_refund",
            WorldToolError("busy", "unavailable", retryable=True),
            WorldToolError("busy", "unavailable", retryable=True),
        )
        ok = self.deliver("req-retry-1", payload={"ticket_id": "t-retry"})
        self.assertEqual(ok["status"], "handled")
        self.assertEqual(len(self.world.refunds), 1)
        calls = self.world.calls_of("payments_refund")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({c["idempotency_key"] for c in calls}), 1)

        # Exhaust all retries on a later action in the same run: delivery is
        # retryable/deferred with no hidden success, then a new delivery retries
        # with the same run-scoped idempotency key and pays exactly once.
        self.world.add_order(
            "ord-retry-2",
            paid=2500,
            delivered_on="2026-12-17",
            customer_email="retry2@example.com",
        )
        self.world.add_ticket(
            "t-retry-2",
            order_id="ord-retry-2",
            customer_email="retry2@example.com",
            text="Box arrived damaged.",
        )
        self.world.fail_next(
            "payments_refund",
            *[WorldToolError("down", "unavailable", retryable=True) for _ in range(5)],
        )
        failed = self.deliver("req-retry-2a", payload={"ticket_id": "t-retry-2"})
        self.assertEqual(failed["status"], "deferred")
        self.assertTrue(failed.get("retryable"))
        self.assertEqual(len(self.world.refunds), 1)
        calls_after_fail = self.world.calls_of("payments_refund")
        key_attempts = {
            c["idempotency_key"]
            for c in calls_after_fail
            if c["order_id"] == "ord-retry-2"
        }
        self.assertEqual(len(key_attempts), 1)

        recovered = self.deliver("req-retry-2b", payload={"ticket_id": "t-retry-2"})
        self.assertEqual(recovered["status"], "handled")
        self.assertEqual(len(self.world.refunds), 2)
        self.assertEqual(self.world.refunds[-1]["amount"], 2500)
        self.assertEqual(self.world.orders["ord-retry-2"]["remaining"], 0)
        calls_final = [
            c for c in self.world.calls_of("payments_refund") if c["order_id"] == "ord-retry-2"
        ]
        self.assertEqual({c["idempotency_key"] for c in calls_final}, key_attempts)

    # ------------------------------------------------------------------
    # Scheduled deliveries handled explicitly (never generic success)
    # ------------------------------------------------------------------
    def test_scheduled_delivery_explicit_handling_and_after_cutoff_change(self):
        self.build_desk()
        self.world.add_order("ord-sched", paid=2500, delivered_on="2026-12-17")
        self.world.add_ticket(
            "t-sched",
            order_id="ord-sched",
            customer_email="box@example.com",
            text="Scheduled delivery for my box.",
        )
        # Scheduled delivery before the Tuesday cutoff (Sunday 18:00 Irish time).
        ok = self.deliver(
            "req-sched-1",
            kind="delivery.scheduled",
            virtual_now="2026-12-18T12:00:00Z",
            payload={"ticket_id": "t-sched", "order_id": "ord-sched", "scheduled_at": "2026-12-22T10:00:00Z"},
        )
        self.assertEqual(ok["status"], "handled")
        self.assertNotIn("needs no action", ok["summary"].lower())
        self.assertIn("scheduled delivery", ok["summary"].lower())
        self.assertIn("2026-12-22", ok["summary"])
        self.assertIn("2026-12-20 18:00", ok["summary"])
        self.assertEqual(self.world.tickets["t-sched"]["status"], "solved")
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])

        # Missing/unparseable delivery date is deferred explicitly, not a generic success.
        nodate = self.deliver(
            "req-sched-nodate",
            kind="scheduled.delivery",
            virtual_now="2026-12-18T12:00:00Z",
            payload={"order_id": "ord-sched"},
        )
        self.assertEqual(nodate["status"], "deferred")
        self.assertIn("no parseable delivery date", nodate["summary"].lower())
        self.assertNotIn("needs no action", nodate["summary"].lower())

        # Scheduled delivery change requested after the cutoff: explicitly says
        # changes apply to the following week and defers to the kitchen team.
        self.world.add_ticket(
            "t-sched-late",
            order_id="ord-sched",
            customer_email="box@example.com",
            text="Please change my scheduled delivery.",
        )
        late = self.deliver(
            "req-sched-late",
            kind="delivery.scheduled",
            virtual_now="2026-12-21T09:00:00Z",
            payload={
                "ticket_id": "t-sched-late",
                "order_id": "ord-sched",
                "scheduled_at": "2026-12-22T10:00:00Z",
                "change_requested": True,
            },
        )
        self.assertEqual(late["status"], "deferred")
        self.assertIn("following week", late["summary"].lower())
        self.assertIn("following week", self.world.replies[-1]["text"].lower())
        self.assertEqual(self.world.tickets["t-sched-late"]["status"], "pending")
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])

    # ------------------------------------------------------------------
    # Change-order propagation and fail-closed validation
    # ------------------------------------------------------------------
    def test_change_order_propagation_and_unsupported_cutoff_change_fails_closed(self):
        self.build_desk()
        current_profile = factory_harness._store().get_policy_profile("run-p1")
        original_rules = current_profile["packing_cutoff_rules"]

        factory_harness.submit_order(
            {
                "order_id": "chg-limit",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": (
                    "Refunds above \u20ac40.00 require approval. "
                    "Use finance for refund approvals."
                ),
                "world": self.world_info,
                "virtual_now": "2026-12-18T10:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        good = factory_harness.process_order("run-p1", "chg-limit", client_factory=self.factory)
        self.assertEqual(good["state"], "live", good)
        self.assertEqual(good["version"], "1.1.0")
        updated = factory_harness._store().get_policy_profile("run-p1")
        self.assertEqual(updated["approval_limit_minor"], 4000)
        self.assertEqual(updated["approval_channel"], "finance")
        self.assertEqual(updated["packing_cutoff_rules"], original_rules)
        self.assertEqual(self.world.changes["chg-limit"]["version"], "1.1.0")

        # New approval limit/channel applies to live deliveries immediately.
        self.world.add_order(
            "ord-chg",
            paid=4500,
            delivered_on="2026-12-17",
            customer_email="chg@example.com",
        )
        self.world.add_ticket(
            "t-chg",
            order_id="ord-chg",
            customer_email="chg@example.com",
            text="Box arrived damaged.",
        )
        deferred = self.deliver("req-chg", payload={"ticket_id": "t-chg"})
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(self.world.approval_requests[-1]["channel"], "finance")
        self.assertEqual(self.world.approval_requests[-1]["amount"], 4500)
        ap = self.world.approval_requests[-1]["approval_id"]
        approved = self.sign_and_deliver_webhook(
            "wh-chg-ap", self.world.approval_decided_event(ap, "approved")
        )
        self.assertTrue(approved["handled"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount"], 4500)

        # An unsupported cutoff change fails closed: previous live profile/config
        # (including version, limit, channel and cutoff rules) stays intact.
        factory_harness.submit_order(
            {
                "order_id": "chg-cutoff-bad",
                "run_id": "run-p1",
                "kind": "change",
                "product_id": "pantry-1",
                "client_name": "Larkspur Pantry",
                "request_text": "Tuesday boxes now close Monday 18:00.",
                "world": self.world_info,
                "virtual_now": "2026-12-18T11:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        bad = factory_harness.process_order("run-p1", "chg-cutoff-bad", client_factory=self.factory)
        self.assertEqual(bad["state"], "failed", bad)
        after_bad = factory_harness._store().get_policy_profile("run-p1")
        self.assertEqual(after_bad["version"], "1.1.0")
        self.assertEqual(after_bad["approval_limit_minor"], 4000)
        self.assertEqual(after_bad["approval_channel"], "finance")
        self.assertEqual(after_bad["packing_cutoff_rules"], original_rules)
        self.assertNotIn("chg-cutoff-bad", self.world.changes)
        config = factory_harness._store().get_policy_config("run-p1")
        self.assertEqual(config["version"], "1.1.0")


if __name__ == "__main__":
    unittest.main()
