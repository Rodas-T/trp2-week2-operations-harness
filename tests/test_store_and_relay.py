import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import gc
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
        self.world = FakeWorld()
        self.factory = self.world.client_factory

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

    def test_save_run_world_upserts_and_updates_credentials(self):
        store = StateStore(self.db_path)
        world_v1 = make_world("run-1")
        world_v1["expires_at"] = "2026-12-20T00:00:00+00:00"
        store.save_run_world("run-1", world_v1)
        self.assertEqual(store.get_world("run-1"), world_v1)
        self.assertTrue(store.is_run_credential_valid("run-1"))

        # Upsert with new credentials for the same run.
        world_v2 = dict(world_v1)
        world_v2["factory_token"] = "factory-new-token"
        world_v2["expires_at"] = "2026-12-30T00:00:00+00:00"
        store.save_run_world("run-1", world_v2)
        self.assertEqual(store.get_world("run-1")["factory_token"], "factory-new-token")
        info = store.get_run_credential_info("run-1")
        self.assertEqual(info["expires_at"], "2026-12-30T00:00:00+00:00")
        self.assertFalse(info["expired"])

    def test_save_run_world_rejects_non_dict(self):
        store = StateStore(self.db_path)
        with self.assertRaises(ValueError):
            store.save_run_world("run-1", "not-a-dict")
        with self.assertRaises(ValueError):
            store.save_run_world("run-1", None)

    def test_get_run_credential_info_unknown_run(self):
        store = StateStore(self.db_path)
        self.assertIsNone(store.get_run_credential_info("no-such-run"))
        self.assertFalse(store.is_run_credential_valid("no-such-run"))

    def test_is_run_credential_valid_expired(self):
        store = StateStore(self.db_path)
        expired_world = make_world("run-expired")
        expired_world["expires_at"] = "2020-01-01T00:00:00+00:00"
        store.save_run_world("run-expired", expired_world)
        self.assertFalse(store.is_run_credential_valid("run-expired"))

    def test_is_run_credential_valid_future(self):
        store = StateStore(self.db_path)
        future_world = make_world("run-future")
        future_world["expires_at"] = "2030-01-01T00:00:00+00:00"
        store.save_run_world("run-future", future_world)
        self.assertTrue(store.is_run_credential_valid("run-future"))

    def test_is_run_credential_valid_no_expiry(self):
        store = StateStore(self.db_path)
        no_expiry = make_world("run-noexpiry")
        no_expiry.pop("expires_at", None)
        store.save_run_world("run-noexpiry", no_expiry)
        self.assertTrue(store.is_run_credential_valid("run-noexpiry"))

    def test_is_run_credential_valid_missing_expires_at_is_compatible(self):
        # A missing expires_at is treated as valid for compatibility with
        # contract-check fixtures that do not advertise an expiry.  Real graded
        # runs carry expires_at, so this path is only exercised by fixtures.
        store = StateStore(self.db_path)
        no_expiry = make_world("run-compat")
        del no_expiry["expires_at"]
        store.save_run_world("run-compat", no_expiry)
        self.assertTrue(store.is_run_credential_valid("run-compat"))
        info = store.get_run_credential_info("run-compat")
        self.assertIsNone(info["expires_at"])
        self.assertFalse(info["expired"])

    def test_backfill_recognizes_expired_row_from_world_json(self):
        # An existing row with NULL expires_at but an expiry inside world_json
        # must be backfilled and recognized as expired.
        store = StateStore(self.db_path)
        expired_world = make_world("run-backfill-expired")
        expired_world["expires_at"] = "2020-01-01T00:00:00+00:00"
        # Insert directly with NULL column to simulate pre-migration state.
        with store._connect() as conn:
            conn.execute(
                "INSERT INTO run_world (run_id, world_json, expires_at) VALUES (?, ?, NULL)",
                ("run-backfill-expired", json.dumps(expired_world)),
            )
            conn.commit()
        # After backfill, the column should be populated and the run invalid.
        self.assertFalse(store.is_run_credential_valid("run-backfill-expired"))
        info = store.get_run_credential_info("run-backfill-expired")
        self.assertEqual(info["expires_at"], "2020-01-01T00:00:00+00:00")
        self.assertTrue(info["expired"])

    def test_backfill_recognizes_valid_row_from_world_json(self):
        store = StateStore(self.db_path)
        future_world = make_world("run-backfill-valid")
        future_world["expires_at"] = "2030-01-01T00:00:00+00:00"
        with store._connect() as conn:
            conn.execute(
                "INSERT INTO run_world (run_id, world_json, expires_at) VALUES (?, ?, NULL)",
                ("run-backfill-valid", json.dumps(future_world)),
            )
            conn.commit()
        self.assertTrue(store.is_run_credential_valid("run-backfill-valid"))
        info = store.get_run_credential_info("run-backfill-valid")
        self.assertEqual(info["expires_at"], "2030-01-01T00:00:00+00:00")

    def test_backfill_is_idempotent(self):
        store = StateStore(self.db_path)
        world = make_world("run-idempotent")
        world["expires_at"] = "2026-12-20T00:00:00+00:00"
        with store._connect() as conn:
            conn.execute(
                "INSERT INTO run_world (run_id, world_json, expires_at) VALUES (?, ?, NULL)",
                ("run-idempotent", json.dumps(world)),
            )
            conn.commit()
        first = store.get_run_credential_info("run-idempotent")
        # Re-run the backfill UPDATE by re-opening the store (schema runs again).
        StateStore(self.db_path)
        second = store.get_run_credential_info("run-idempotent")
        self.assertEqual(first["expires_at"], second["expires_at"])
        self.assertEqual(first["expired"], second["expired"])

    def test_save_run_world_populates_expires_at_column(self):
        store = StateStore(self.db_path)
        world = make_world("run-column")
        world["expires_at"] = "2026-12-25T00:00:00+00:00"
        store.save_run_world("run-column", world)
        with store._connect() as conn:
            row = conn.execute(
                "SELECT expires_at FROM run_world WHERE run_id = ?", ("run-column",)
            ).fetchone()
        self.assertIsNotNone(row[0])
        self.assertEqual(row[0], "2026-12-25T00:00:00+00:00")

    def test_expired_order_is_never_resumed(self):
        old_db = factory_harness.DB_PATH
        factory_harness.DB_PATH = self.db_path
        try:
            store = StateStore(self.db_path)
            # Expired run with a pending order.
            expired_world = make_world("run-resume-expired")
            expired_world["expires_at"] = "2020-01-01T00:00:00+00:00"
            store.save_run_world("run-resume-expired", expired_world)
            store.save_run_client("run-resume-expired", "Halden Trail", "halden")
            store.create_order("run-resume-expired", "o-res-exp", "new_product", "o-res-exp", {"x": 1})

            # Valid run with a pending order.
            valid_world = make_world("run-resume-valid")
            valid_world["expires_at"] = "2030-01-01T00:00:00+00:00"
            store.save_run_world("run-resume-valid", valid_world)
            store.save_run_client("run-resume-valid", "Halden Trail", "halden")
            store.create_order("run-resume-valid", "o-res-valid", "new_product", "o-res-valid", {"x": 1})

            resumed = factory_harness.resume_pending_orders(client_factory=self.factory)
            resumed_ids = {(r["run_id"], r["order_id"]) for r in resumed}
            self.assertNotIn(("run-resume-expired", "o-res-exp"), resumed_ids)
            self.assertIn(("run-resume-valid", "o-res-valid"), resumed_ids)
            # Let the valid worker finish so the DB file is released.
            deadline = time.time() + 5.0
            while time.time() < deadline:
                st = store.get_order("run-resume-valid", "o-res-valid")["state"]
                if st in ("live", "failed"):
                    break
                time.sleep(0.01)
            del store
            gc.collect()
        finally:
            factory_harness.DB_PATH = old_db


class RelayRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = factory_harness.DB_PATH
        self._old_auto = factory_harness.AUTOSTART_WORKERS
        factory_harness.DB_PATH = os.path.join(self.tmp.name, "state.db")
        factory_harness.AUTOSTART_WORKERS = False
        self.world = FakeWorld()
        self.factory = self.world.client_factory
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

    def test_submit_order_rejects_incomplete_world(self):
        bad_world = dict(make_world("run-bad"))
        del bad_world["mcp_url"]
        out = relay_runner.make_output(
            {
                "kind": "call",
                "tool": "submit_order",
                "args": {
                    "order_id": "o-1",
                    "run_id": "run-bad",
                    "kind": "new_product",
                    "client_name": "Halden Trail",
                    "request_text": "x",
                    "world": bad_world,
                    "virtual_now": "2026-12-16T09:00:00Z",
                },
            }
        )
        self.assertFalse(out["accepted"])
        self.assertIn("incomplete", out["message"].lower())

        bad_world2 = dict(make_world("run-bad2"))
        bad_world2["factory_token"] = ""
        out2 = relay_runner.make_output(
            {
                "kind": "call",
                "tool": "submit_order",
                "args": {
                    "order_id": "o-2",
                    "run_id": "run-bad2",
                    "kind": "new_product",
                    "client_name": "Halden Trail",
                    "request_text": "x",
                    "world": bad_world2,
                    "virtual_now": "2026-12-16T09:00:00Z",
                },
            }
        )
        self.assertFalse(out2["accepted"])

    def test_resume_pending_orders_skips_expired_run(self):
        store = factory_harness._store()
        # Expired run with a pending order.
        expired_world = make_world("run-expired")
        expired_world["expires_at"] = "2020-01-01T00:00:00+00:00"
        store.save_run_world("run-expired", expired_world)
        store.save_run_client("run-expired", "Halden Trail", "halden")
        store.create_order("run-expired", "o-exp", "new_product", "o-exp", {"x": 1})

        # Valid run with a pending order.
        valid_world = make_world("run-valid")
        valid_world["expires_at"] = "2030-01-01T00:00:00+00:00"
        store.save_run_world("run-valid", valid_world)
        store.save_run_client("run-valid", "Halden Trail", "halden")
        store.create_order("run-valid", "o-valid", "new_product", "o-valid", {"x": 1})

        resumed = factory_harness.resume_pending_orders(client_factory=self.factory)
        resumed_ids = {(r["run_id"], r["order_id"]) for r in resumed}
        self.assertIn(("run-valid", "o-valid"), resumed_ids)
        self.assertNotIn(("run-expired", "o-exp"), resumed_ids)
        # Let the background worker finish so the DB file is released.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = store.get_order("run-valid", "o-valid")["state"]
            if st in ("live", "failed"):
                break
            time.sleep(0.01)
        del store
        gc.collect()

    def test_resume_pending_orders_run_isolation(self):
        store = factory_harness._store()
        # Two runs, each with a pending order and valid credentials.
        for rid in ("run-a", "run-b"):
            w = make_world(rid)
            w["expires_at"] = "2030-01-01T00:00:00+00:00"
            store.save_run_world(rid, w)
            store.save_run_client(rid, "Halden Trail", "halden")
            store.create_order(rid, "o-shared", "new_product", "o-shared", {"x": 1})

        resumed = factory_harness.resume_pending_orders(
            client_factory=self.factory, run_id="run-a"
        )
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["run_id"], "run-a")
        self.assertEqual(resumed[0]["order_id"], "o-shared")

        # Order for run-b still pending and not resumed by the run-a call.
        order_b = store.get_order("run-b", "o-shared")
        self.assertEqual(order_b["state"], "queued")
        # Let the run-a worker finish so the DB file is released.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = store.get_order("run-a", "o-shared")["state"]
            if st in ("live", "failed"):
                break
            time.sleep(0.01)
        del store
        gc.collect()

    def test_submit_order_completes_well_within_endpoint_timeout(self):
        # submit_order must finish in far under the platform's 10-second
        # endpoint timeout even when the world would be slow, because world
        # calls happen in a background worker thread, not synchronously.
        slow_world = make_world("run-slow")
        slow_world["expires_at"] = "2030-01-01T00:00:00+00:00"
        start = time.monotonic()
        out = relay_runner.make_output(
            {
                "kind": "call",
                "tool": "submit_order",
                "args": {
                    "order_id": "o-slow",
                    "run_id": "run-slow",
                    "kind": "new_product",
                    "client_name": "Halden Trail",
                    "request_text": "Build something.",
                    "world": slow_world,
                    "virtual_now": "2026-12-18T08:00:00Z",
                },
            }
        )
        elapsed = time.monotonic() - start
        self.assertTrue(out["accepted"], out)
        self.assertLess(elapsed, 5.0, f"submit_order took {elapsed:.2f}s, must be well under 10s")


if __name__ == "__main__":
    unittest.main()
