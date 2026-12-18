import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import factory_harness
import relay_runner
from src.store import AmbiguousRunError, StateStore
from tests.fake_world import FakeWorld, make_world


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "state.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_survives_new_store_instances(self):
        store = StateStore(self.db_path)
        world = make_world("run-1")
        store.save_run_world("run-1", world)
        assert store.create_order("run-1", "order-1", "new_product", "order-1", {"x": 1})[0]
        store.save_message("m-1", {"ok": True})
        store.save_delivery_if_absent("req-1", {"status": "handled"})
        store.save_idempotent("k-1", {"refund_id": "r-1"})
        store.save_policy_config("run-1", {"version": "1.1.0", "approval_limit": "150.00"})
        store.save_mold("run-1", {"answers": {"sam": "done"}})
        store.save_approval(
            {
                "approval_id": "ap-1",
                "run_id": "run-1",
                "order_id": "order-1",
                "ticket_id": "ticket-1",
                "subject": "ticket-1",
                "amount_cents": 100,
                "status": "pending",
                "context": {"clauses": ["R10"]},
            }
        )
        store.save_webhook("wh-1", "approval.decided", "approval:ap-1", {"handled": True})
        del store

        reopened = StateStore(self.db_path)
        self.assertEqual(reopened.get_world("run-1"), world)
        self.assertEqual(reopened.saved_message("m-1"), {"ok": True})
        self.assertEqual(reopened.get_order("run-1", "order-1")["state"], "queued")
        self.assertEqual(reopened.get_order_request("run-1", "order-1"), {"x": 1})
        self.assertEqual(reopened.get_delivery("req-1"), {"status": "handled"})
        self.assertEqual(reopened.get_idempotent("k-1"), {"refund_id": "r-1"})
        self.assertEqual(reopened.get_policy_config("run-1")["approval_limit"], "150.00")
        self.assertEqual(reopened.find_run_for_product("order-1"), "run-1")
        self.assertEqual(reopened.find_pending_approval("run-1", "ticket-1")["approval_id"], "ap-1")
        self.assertEqual(reopened.get_webhook("wh-1"), {"handled": True})

        # Second insert for a duplicate request id returns the stored output.
        self.assertEqual(
            reopened.save_delivery_if_absent("req-1", {"status": "rejected"}),
            {"status": "handled"},
        )

    def test_same_order_id_in_two_runs_creates_independent_records(self):
        store = StateStore(self.db_path)
        created_one, order_one = store.create_order(
            "run-1", "order-1", "new_product", "order-1", {"request": "first"}
        )
        created_two, order_two = store.create_order(
            "run-2", "order-1", "new_product", "order-1", {"request": "second"}
        )

        self.assertTrue(created_one)
        self.assertTrue(created_two)
        self.assertEqual(order_one["run_id"], "run-1")
        self.assertEqual(order_two["run_id"], "run-2")
        self.assertEqual(store.get_order_request("run-1", "order-1"), {"request": "first"})
        self.assertEqual(store.get_order_request("run-2", "order-1"), {"request": "second"})
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE order_id = 'order-1'"
            ).fetchone()[0]
            request_count = conn.execute(
                "SELECT COUNT(*) FROM order_requests WHERE order_id = 'order-1'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)
        self.assertEqual(request_count, 2)

    def test_repeating_order_id_in_same_run_is_idempotent(self):
        store = StateStore(self.db_path)
        created, _ = store.create_order(
            "run-1", "order-1", "new_product", "order-1", {"request": "first"}
        )
        duplicate, order = store.create_order(
            "run-1", "order-1", "new_product", "order-1", {"request": "changed"}
        )

        self.assertTrue(created)
        self.assertFalse(duplicate)
        self.assertEqual(order["state"], "queued")
        # The first request arguments are preserved for this run.
        self.assertEqual(store.get_order_request("run-1", "order-1"), {"request": "first"})
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE run_id = 'run-1' AND order_id = 'order-1'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def test_updating_one_runs_order_does_not_modify_the_other(self):
        store = StateStore(self.db_path)
        store.create_order("run-1", "order-1", "new_product", "order-1", {"run": 1})
        store.create_order("run-2", "order-1", "new_product", "order-1", {"run": 2})

        store.update_order("run-1", "order-1", state="live", note="first run live")
        first = store.get_order("run-1", "order-1")
        second = store.get_order("run-2", "order-1")

        self.assertEqual(first["state"], "live")
        self.assertEqual(first["note"], "first run live")
        self.assertEqual(second["state"], "queued")
        self.assertNotEqual(second["note"], "first run live")

    def test_legacy_single_key_database_is_migrated_without_data_loss(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("""
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT,
                    note TEXT,
                    product_id TEXT,
                    version TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE order_requests (
                    order_id TEXT PRIMARY KEY,
                    args_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("order-legacy", "run-legacy", "new_product", "live", "live", "old note", "order-legacy", "1.0.0"),
            )
            conn.execute(
                "INSERT INTO order_requests VALUES (?, ?, ?)",
                ("order-legacy", json.dumps({"request": "legacy"}), 123.0),
            )
            conn.commit()
        finally:
            conn.close()

        store = StateStore(self.db_path)
        legacy = store.get_order("run-legacy", "order-legacy")
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy["state"], "live")
        self.assertEqual(legacy["note"], "old note")
        self.assertEqual(store.get_order_request("run-legacy", "order-legacy"), {"request": "legacy"})

        # The migrated schema now allows the same order id in a new run.
        created, new_order = store.create_order(
            "run-new", "order-legacy", "new_product", "order-legacy", {"request": "new"}
        )
        self.assertTrue(created)
        self.assertEqual(new_order["run_id"], "run-new")
        self.assertEqual(store.get_order("run-legacy", "order-legacy")["state"], "live")
        self.assertEqual(store.get_order_request("run-new", "order-legacy"), {"request": "new"})

    def test_find_run_for_product_ambiguous_without_run_id(self):
        store = StateStore(self.db_path)
        store.create_order("run-a", "order-1", "new_product", "prod-1", {})
        store.create_order("run-b", "order-2", "new_product", "prod-1", {})
        store.update_order("run-a", "order-1", state="live")
        store.update_order("run-b", "order-2", state="live")
        with self.assertRaises(AmbiguousRunError):
            store.find_run_for_product("prod-1")

    def test_find_run_for_product_explicit_run_id_selects_correct_run(self):
        store = StateStore(self.db_path)
        store.create_order("run-a", "order-1", "new_product", "prod-1", {})
        store.create_order("run-b", "order-2", "new_product", "prod-1", {})
        store.update_order("run-a", "order-1", state="live")
        store.update_order("run-b", "order-2", state="live")
        self.assertEqual(store.find_run_for_product("prod-1", run_id="run-b"), "run-b")

    def test_find_run_for_product_exactly_one_match(self):
        store = StateStore(self.db_path)
        store.create_order("run-a", "order-1", "new_product", "prod-1", {})
        store.update_order("run-a", "order-1", state="live")
        self.assertEqual(store.find_run_for_product("prod-1"), "run-a")

    def test_find_run_for_product_ambiguous_rejection_leaves_runs_unchanged(self):
        store = StateStore(self.db_path)
        store.create_order("run-a", "order-1", "new_product", "prod-1", {})
        store.create_order("run-b", "order-2", "new_product", "prod-1", {})
        store.update_order("run-a", "order-1", state="live", note="run-a note")
        store.update_order("run-b", "order-2", state="live", note="run-b note")
        with self.assertRaises(AmbiguousRunError):
            store.find_run_for_product("prod-1")
        self.assertEqual(store.get_order("run-a", "order-1")["state"], "live")
        self.assertEqual(store.get_order("run-a", "order-1")["note"], "run-a note")
        self.assertEqual(store.get_order("run-b", "order-2")["state"], "live")
        self.assertEqual(store.get_order("run-b", "order-2")["note"], "run-b note")


class RelayRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = factory_harness.DB_PATH
        self._old_auto = factory_harness.AUTOSTART_WORKERS
        factory_harness.DB_PATH = os.path.join(self.tmp.name, "state.db")
        factory_harness.AUTOSTART_WORKERS = False
        self.world = FakeWorld()
        self.world_info = make_world("run-1")

    def tearDown(self):
        factory_harness.DB_PATH = self._old_db
        factory_harness.AUTOSTART_WORKERS = self._old_auto
        self.tmp.cleanup()

    def test_health_probe_invalid_and_contract_calls(self):
        health = relay_runner.make_output({"kind": "health"})
        self.assertEqual(health["contract_version"], "1")

        probe = relay_runner.make_output({"kind": "probe", "request": {"a": 1}})
        self.assertEqual(probe, {"status": "ok", "body": {"a": 1}})

        invalid = relay_runner.make_output({"kind": "call"})
        self.assertEqual(invalid["error"]["type"], "invalid")

        unknown = relay_runner.make_output({"kind": "call", "tool": "nope", "args": {}})
        self.assertEqual(unknown["error"]["type"], "invalid")

        submitted = relay_runner.make_output(
            {
                "kind": "call",
                "tool": "submit_order",
                "args": {
                    "order_id": "order-1",
                    "run_id": "run-1",
                    "kind": "new_product",
                    "client_name": "Halden Trail",
                    "request_text": "Build the refund desk.",
                    "world": self.world_info,
                    "virtual_now": "2026-12-16T09:00:00Z",
                },
            }
        )
        self.assertTrue(submitted["accepted"])
        status = relay_runner.make_output(
            {"kind": "call", "tool": "order_status", "args": {"order_id": "order-1"}}
        )
        self.assertEqual(status["state"], "queued")
        described = relay_runner.make_output(
            {"kind": "call", "tool": "describe", "args": {}}
        )
        self.assertEqual(described["contract_version"], "1")

    def test_webhook_kind_builds_output(self):
        out = relay_runner.make_output(
            {
                "kind": "webhook",
                "webhook_id": "wh-1",
                "payload": {"type": "refund.settled", "data": {"refund_id": "r-1"}},
            }
        )
        self.assertTrue(out["handled"])
        self.assertIn("refund.settled", out["summary"])


if __name__ == "__main__":
    unittest.main()
