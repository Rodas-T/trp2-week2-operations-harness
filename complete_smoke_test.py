"""Offline end-to-end smoke test of the harness.

This script uses the in-memory fake world and a temporary SQLite database. It
never contacts Sim Hours, never uses saved tokens, and never calls
``mark_build_complete`` or money tools against a live service.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import factory_harness
from src.webhooks import sign_webhook
from tests.fake_pantry_world import FakePantryWorld, make_pantry_world
from tests.fake_world import FakeWorld, make_world


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        factory_harness.DB_PATH = os.path.join(tmp, "state.db")
        factory_harness.AUTOSTART_WORKERS = False
        factory_harness.RETRY_DELAYS = (0, 0, 0, 0)
        world = FakeWorld()
        world_info = make_world("offline-smoke-run")

        accepted = factory_harness.submit_order(
            {
                "order_id": "smoke-order",
                "run_id": "offline-smoke-run",
                "kind": "new_product",
                "client_name": "Halden Trail",
                "request_text": "Build the deterministic refund desk.",
                "world": world_info,
                "virtual_now": "2026-12-16T09:00:00Z",
            },
            client_factory=world.client_factory,
            autostart=False,
        )
        assert accepted["accepted"], accepted
        order = factory_harness.process_order(
            "offline-smoke-run", "smoke-order", client_factory=world.client_factory
        )
        assert order and order["state"] == "live", order

        world.add_order(
            "smoke-order",
            delivered_on="2026-12-10",
            lines=[{"sku": "JACKET", "paid": 18000}],
            shipping_paid=695,
        )
        world.add_ticket(
            "smoke-ticket",
            order_id="smoke-order",
            text="Rain jacket, too big, I would like a refund.",
        )
        delivered = factory_harness.deliver(
            {
                "product_id": "smoke-order",
                "request_id": "smoke-request",
                "kind": "ticket.created",
                "virtual_now": "2026-12-14T15:00:00Z",
                "payload": {"ticket_id": "smoke-ticket"},
            },
            client_factory=world.client_factory,
        )
        assert delivered["status"] == "handled", delivered
        assert len(world.refunds) == 1, world.refunds
        assert world.refunds[0]["amount"] == 17200, world.refunds[0]
        assert world.tickets["smoke-ticket"]["status"] == "solved"

        repeated = factory_harness.deliver(
            {
                "product_id": "smoke-order",
                "request_id": "smoke-request",
                "kind": "ticket.created",
                "virtual_now": "2026-12-14T15:00:00Z",
                "payload": {"ticket_id": "smoke-ticket"},
            },
            client_factory=world.client_factory,
        )
        assert repeated == delivered, (repeated, delivered)
        assert len(world.refunds) == 1

    with tempfile.TemporaryDirectory() as tmp:
        factory_harness.DB_PATH = os.path.join(tmp, "pantry_state.db")
        factory_harness.AUTOSTART_WORKERS = False
        factory_harness.RETRY_DELAYS = (0, 0, 0, 0)
        pantry = FakePantryWorld()
        pantry_info = make_pantry_world("offline-pantry-smoke")

        accepted = factory_harness.submit_order(
            {
                "order_id": "pantry-smoke-order",
                "run_id": "offline-pantry-smoke",
                "kind": "new_product",
                "client_name": "Larkspur Pantry",
                "request_text": "Build the dynamic Larkspur Pantry box desk.",
                "world": pantry_info,
                "virtual_now": "2026-12-18T08:00:00Z",
            },
            client_factory=pantry.client_factory,
            autostart=False,
        )
        assert accepted["accepted"], accepted
        order = factory_harness.process_order(
            "offline-pantry-smoke", "pantry-smoke-order", client_factory=pantry.client_factory
        )
        assert order and order["state"] == "live", order

        pantry.add_order("ord-p1", paid=4000, delivered_on="2026-12-17")
        pantry.add_ticket("t-p1", order_id="ord-p1", text="My box arrived damaged.")
        delivered = factory_harness.deliver(
            {
                "product_id": "pantry-smoke-order",
                "request_id": "pantry-smoke-req-1",
                "kind": "ticket.created",
                "virtual_now": "2026-12-18T09:00:00Z",
                "payload": {"ticket_id": "t-p1"},
            },
            client_factory=pantry.client_factory,
        )
        assert delivered["status"] == "handled", delivered
        assert len(pantry.refunds) == 1, pantry.refunds
        assert pantry.refunds[0]["amount"] == 4000, pantry.refunds[0]

        settle_event = pantry.settle_refund(pantry.refunds[0]["refund_id"])
        body = json.dumps(settle_event, separators=(",", ":")).encode("utf-8")
        ts = int(time.time())
        headers = {
            "webhook-id": "pantry-smoke-wh-1",
            "webhook-timestamp": str(ts),
            "webhook-signature": sign_webhook(pantry_info["webhook_secret"], "pantry-smoke-wh-1", ts, body),
        }
        settled = factory_harness.handle_signed_webhook(
            headers, body, pantry_info["webhook_secret"], client_factory=pantry.client_factory
        )
        assert settled["handled"], settled
        assert pantry.tickets["t-p1"]["status"] == "solved", pantry.tickets["t-p1"]

        pack = factory_harness.deliver(
            {
                "product_id": "pantry-smoke-order",
                "request_id": "pantry-smoke-req-2",
                "kind": "kitchen.packing_report",
                "virtual_now": "2026-12-18T15:00:00Z",
                "payload": {"report_date": "2026-12-18", "summary": "Smoke test packing report"},
            },
            client_factory=pantry.client_factory,
        )
        assert pack["status"] == "handled", pack
        assert len(pantry.packing_reports) == 1, pantry.packing_reports

    print("Offline smoke test passed (fake world only; no network calls).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
