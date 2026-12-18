import os
import tempfile
import unittest

import factory_harness


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db = factory_harness.DB_PATH
        factory_harness.DB_PATH = os.path.join(self.tmp.name, "state.db")

    def tearDown(self):
        factory_harness.DB_PATH = self._old_db
        self.tmp.cleanup()

    def test_duplicate_request_returns_same_response(self):
        args = {
            "product_id": "test",
            "request_id": "unit-test-dedupe-001",
            "kind": "webhook",
            "virtual_now": "2026-12-16T15:00:00Z",
            "payload": {},
        }

        first = factory_harness.deliver(args)
        second = factory_harness.deliver(args)

        self.assertEqual(first, second)
        # Unknown product ids are rejected rather than silently deferred.
        self.assertEqual(first["status"], "rejected")
        self.assertEqual(first["request_id"], "unit-test-dedupe-001")


if __name__ == "__main__":
    unittest.main()
