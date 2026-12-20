import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.world_client import McpWorldClient, WorldToolError, call_with_retry, is_retryable_error


class McpWorldClientDiagnosticsTests(unittest.TestCase):
    def test_unexpected_exception_message_includes_sanitized_detail(self):
        client = McpWorldClient("https://world.example/mcp", "tok-secret-123")
        failure = RuntimeError(
            "connect failed to https://world.example/mcp with Bearer tok-secret-123 "
            "and Authorization: Basic abc"
        )
        with patch("src.world_client._call_tool_async", new=AsyncMock(side_effect=failure)):
            with self.assertRaises(WorldToolError) as raised:
                client.call_tool("helpdesk_get_ticket", {"ticket_id": "ticket-secret"})

        error = raised.exception
        self.assertEqual(error.code, "transport_error")
        self.assertIn("helpdesk_get_ticket", error.message)
        self.assertIn("RuntimeError", error.message)
        self.assertIn("connect failed", error.message)
        self.assertNotIn("https://", error.message)
        self.assertNotIn("world.example", error.message)
        self.assertNotIn("tok-secret-123", error.message)
        self.assertNotIn("abc", error.message)
        self.assertNotIn("ticket-secret", error.message)

    def test_nested_exception_group_details_are_extracted_and_sanitized(self):
        client = McpWorldClient("https://world.example/mcp", "tok-secret-123")
        inner = RuntimeError(
            "mark_build_complete failed at https://world.example/mcp with Bearer tok-secret-123"
        )
        failure = ExceptionGroup(
            "outer task group",
            [ExceptionGroup("middle task group", [inner])],
        )
        with patch("src.world_client._call_tool_async", new=AsyncMock(side_effect=failure)):
            with self.assertRaises(WorldToolError) as raised:
                client.call_tool("mark_build_complete", {"order_id": "order-secret"})

        message = raised.exception.message
        self.assertEqual(raised.exception.code, "transport_error")
        self.assertIn("mark_build_complete", message)
        self.assertIn("ExceptionGroup", message)
        self.assertIn("outer task group", message)
        self.assertIn("middle task group", message)
        self.assertIn("RuntimeError", message)
        self.assertIn("mark_build_complete failed", message)
        self.assertNotIn("https://", message)
        self.assertNotIn("world.example", message)
        self.assertNotIn("tok-secret-123", message)
        self.assertNotIn("order-secret", message)

    def test_world_tool_error_is_not_wrapped(self):
        client = McpWorldClient("https://world.example/mcp", "tok-secret-123")
        original = WorldToolError("not allowed", "forbidden", retryable=False)
        with patch("src.world_client._call_tool_async", new=AsyncMock(side_effect=original)):
            with self.assertRaises(WorldToolError) as raised:
                client.call_tool("view", {})

        self.assertIs(raised.exception, original)
        self.assertEqual(raised.exception.code, "forbidden")


class CallWithRetryTests(unittest.TestCase):
    def test_world_mcp_401_is_not_retryable(self):
        exc = WorldToolError("unauthorized", "401", retryable=False)
        self.assertFalse(is_retryable_error(exc))

    def test_world_mcp_401_from_retryable_code_list_is_not_retried(self):
        exc = WorldToolError("unauthorized", "401")
        self.assertFalse(is_retryable_error(exc))

    def test_call_with_retry_does_not_retry_401(self):
        from src.world_client import call_with_retry

        attempts = []

        def on_attempt(attempt_number, error):
            attempts.append((attempt_number, error))

        class FailingClient:
            def call_tool(self, name, arguments=None, timeout=None):
                raise WorldToolError("unauthorized", "401", retryable=False)

        with self.assertRaises(WorldToolError) as raised:
            call_with_retry(FailingClient(), "view", {}, on_attempt=on_attempt, delays=(0, 0))

        self.assertEqual(raised.exception.code, "401")
        # Only one attempt: 401 is not retried.
        self.assertEqual(len(attempts), 1)


if __name__ == "__main__":
    unittest.main()
