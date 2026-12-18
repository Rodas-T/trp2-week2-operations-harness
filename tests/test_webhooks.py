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
from src.webhooks import (
    WebhookVerificationError,
    compute_signature,
    sign_webhook,
    verify_standard_webhook,
)
from tests.fake_world import FakeWorld, make_world


class WebhookTests(unittest.TestCase):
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
        self.world_info = make_world("run-1")
        self.secret = self.world_info["webhook_secret"]

    def tearDown(self):
        factory_harness.DB_PATH = self._old_db
        factory_harness.AUTOSTART_WORKERS = self._old_auto
        factory_harness.RETRY_DELAYS = self._old_delays
        self.tmp.cleanup()

    def _sign(self, body: bytes, webhook_id: str = "msg-1", timestamp=None, secret=None):
        ts = int(time.time()) if timestamp is None else timestamp
        headers = {
            "webhook-id": webhook_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sign_webhook(secret or self.secret, webhook_id, ts, body),
        }
        return headers

    def test_signature_roundtrip_and_verification_failures(self):
        body = b'{"type":"refund.settled","data":{"refund_id":"r1"}}'
        ts = int(time.time())
        headers = self._sign(body, timestamp=ts)
        verified = verify_standard_webhook(headers, body, self.secret, now=ts)
        self.assertEqual(verified["webhook_id"], "msg-1")
        self.assertEqual(verified["timestamp"], ts)

        bad_sig = dict(headers)
        bad_sig["webhook-signature"] = "v1,AAAA"
        with self.assertRaises(WebhookVerificationError) as ctx:
            verify_standard_webhook(bad_sig, body, self.secret, now=ts)
        self.assertEqual(ctx.exception.code, "invalid_signature")

        tampered = body + b" "
        with self.assertRaises(WebhookVerificationError) as ctx:
            verify_standard_webhook(headers, tampered, self.secret, now=ts)
        self.assertEqual(ctx.exception.code, "invalid_signature")

        wrong_secret = b"whsec_" + __import__("base64").b64encode(b"another-secret")
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(headers, body, wrong_secret.decode(), now=ts)

        old_ts = ts - 301
        old_headers = self._sign(body, timestamp=old_ts)
        with self.assertRaises(WebhookVerificationError) as ctx:
            verify_standard_webhook(old_headers, body, self.secret, now=ts)
        self.assertEqual(ctx.exception.code, "timestamp_out_of_tolerance")

        missing = {"webhook-id": "msg-1"}
        with self.assertRaises(WebhookVerificationError) as ctx:
            verify_standard_webhook(missing, body, self.secret, now=ts)
        self.assertEqual(ctx.exception.code, "missing_timestamp")

        # Multiple signatures are allowed; the valid one may be first or last.
        headers_multi = dict(headers)
        headers_multi["webhook-signature"] = "v1,bad " + headers["webhook-signature"]
        self.assertEqual(
            verify_standard_webhook(headers_multi, body, self.secret, now=ts)["webhook_id"],
            "msg-1",
        )

    def test_secret_without_whsec_prefix_still_works(self):
        body = b'{"ok":true}'
        ts = int(time.time())
        raw_secret = "plain-shared-secret"
        headers = self._sign(body, timestamp=ts, secret=raw_secret)
        self.assertTrue(verify_standard_webhook(headers, body, raw_secret, now=ts)["webhook_id"])
        self.assertGreater(len(compute_signature(raw_secret, "msg-1", ts, body)), 20)

    def _make_pending_approval(self, paid_cents=42000):
        factory_harness.submit_order(
            {
                "order_id": "order-1",
                "run_id": "run-1",
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Build a refund desk.",
                "world": self.world_info,
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=self.factory,
            autostart=False,
        )
        factory_harness.process_order("run-1", "order-1", client_factory=self.factory)
        self.world.add_order(
            "order-1", delivered_on="2026-11-28", lines=[{"sku": "TENT", "paid": paid_cents}]
        )
        self.world.add_ticket("ticket-2", order_id="order-1", text="Unused tent, wants a refund.")
        out = factory_harness.deliver(
            {
                "product_id": "order-1",
                "request_id": "req-2",
                "kind": "ticket.created",
                "virtual_now": "2026-12-14T15:00:00Z",
                "payload": {"ticket_id": "ticket-2"},
            },
            client_factory=self.factory,
        )
        self.assertEqual(out["status"], "deferred", out)
        approval_id = next(iter(self.world.approvals))
        return approval_id

    def test_signed_webhook_decides_approval_once_and_rejects_replay_tampering(self):
        approval_id = self._make_pending_approval()
        body = json.dumps(
            {
                "type": "approval.decided",
                "timestamp": "2026-12-16T12:00:00Z",
                "data": {
                    "approval_id": approval_id,
                    "subject": "ticket-2",
                    "amount": 41200,
                    "decision": "approved",
                    "by": "tomas",
                },
            },
            separators=(",", ":"),
        ).encode("utf-8")
        headers = self._sign(body, webhook_id="msg-approval-1")

        first = factory_harness.handle_signed_webhook(
            headers, body, self.secret, client_factory=self.factory
        )
        self.assertTrue(first["handled"])
        self.assertEqual(first["decision"], "approved")
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), 1)
        self.assertEqual(self.world.tickets["ticket-2"]["status"], "solved")

        calls_before = len(self.world.calls)
        replay = factory_harness.handle_signed_webhook(
            headers, body, self.secret, client_factory=self.factory
        )
        self.assertEqual(first, replay)
        self.assertEqual(len(self.world.calls), calls_before)
        self.assertEqual(len(self.world.refunds), 1)

        # New webhook-id, same approval -> approval row already processed.
        headers2 = self._sign(body, webhook_id="msg-approval-2")
        again = factory_harness.handle_signed_webhook(
            headers2, body, self.secret, client_factory=self.factory
        )
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(len(self.world.replies), 1)

        # Tampering with the body after signing is rejected before any action.
        tampered = body.replace(b"approved", b"rejected")
        calls_before = len(self.world.calls)
        bad = factory_harness.handle_signed_webhook(
            headers, tampered, self.secret, client_factory=self.factory
        )
        self.assertFalse(bad["received"])
        self.assertEqual(bad["error"], "invalid_signature")
        self.assertEqual(len(self.world.calls), calls_before)

    def test_approval_event_without_decision_fetches_teamchat_status(self):
        approval_id = self._make_pending_approval()
        self.world.set_approval_status(approval_id, "approved")
        body = json.dumps(
            {
                "type": "approval.decided",
                "data": {"approval_id": approval_id, "subject": "ticket-2"},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        headers = self._sign(body, webhook_id="msg-fetch-1")
        out = factory_harness.handle_signed_webhook(
            headers, body, self.secret, client_factory=self.factory
        )
        self.assertTrue(out["handled"])
        self.assertEqual(out["decision"], "approved")
        self.assertEqual(len(self.world.calls_of("teamchat_get_approval")), 1)
        self.assertEqual(len(self.world.refunds), 1)

    def test_unknown_approval_event_takes_no_world_action(self):
        out = factory_harness.handle_signed_webhook(
            self._sign(b'{"type":"approval.decided","data":{"approval_id":"missing"}}'),
            b'{"type":"approval.decided","data":{"approval_id":"missing"}}',
            self.secret,
            client_factory=self.factory,
        )
        self.assertTrue(out["received"])
        self.assertFalse(out["handled"])
        self.assertEqual(self.world.calls, [])


if __name__ == "__main__":
    unittest.main()
