"""One-time recovery: retry only mark_build_complete for an existing run.

This script is intentionally narrow:
- Run/order identity and failed state are validated before any world call.
- It calls only the Factory ``mark_build_complete`` tool, with the same
  release payload constructed by ``src/refund_workflow.py``.
- The local order is updated only after the Factory call succeeds, and only
  for the exact run-scoped failed order row.
- Credentials and URLs are never printed; results/errors are sanitized.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.world_client import McpWorldClient, WorldToolError, call_with_retry

RUN_ID = "01a2801c-a7ec-7612-b0cc-102c4b694ef8"
ORDER_ID = "halden-order-1"
EXPECTED_KIND = "new_product"
EXPECTED_STATE = "failed"
EXPECTED_STAGE = "failed"
EXPECTED_NOTE = "Order processing failed: transport_error."
EXPECTED_VERSION = "1.0.0"
RELEASE_NOTES = "Halden Trail deterministic refund desk (policy R1-R12)."

DB_PATH = ROOT / "factory_state.db"

_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s,'\"]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*[:=]\s*)[^\r\n]+", re.IGNORECASE)


class Refusal(Exception):
    """Validation refused to run the recovery."""


def _sanitize_text(value: str, secrets: list[str]) -> str:
    text = value
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[redacted]")
    text = _URL_RE.sub("[redacted-url]", text)
    text = _BEARER_RE.sub(r"\1[redacted-token]", text)
    text = _AUTH_HEADER_RE.sub(r"\1[redacted-token]", text)
    return text


def _sanitize_value(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value, secrets)
    if isinstance(value, dict):
        return {
            _sanitize_text(str(key), secrets): _sanitize_value(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, secrets) for item in value]
    return value


def _read_existing_state(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        raise Refusal(f"Database not found: {db_path}")

    # Read-only connection: validation must not mutate any records.
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        order = conn.execute(
            """SELECT run_id, order_id, kind, state, stage, note, product_id, version
               FROM orders WHERE run_id = ? AND order_id = ?""",
            (RUN_ID, ORDER_ID),
        ).fetchone()
        if order is None:
            raise Refusal(f"Order {ORDER_ID} in run {RUN_ID} was not found.")
        if order["run_id"] != RUN_ID or order["order_id"] != ORDER_ID:
            raise Refusal("Stored order identity does not match the expected run/order.")
        if order["kind"] != EXPECTED_KIND:
            raise Refusal(f"Order kind is {order['kind']!r}, expected {EXPECTED_KIND!r}.")
        if order["state"] != EXPECTED_STATE or order["stage"] != EXPECTED_STAGE:
            raise Refusal(
                f"Order state/stage is {order['state']!r}/{order['stage']!r}; "
                f"expected {EXPECTED_STATE!r}/{EXPECTED_STAGE!r}."
            )
        if order["note"] != EXPECTED_NOTE:
            raise Refusal(f"Order note is {order['note']!r}; expected {EXPECTED_NOTE!r}.")
        if order["product_id"] != ORDER_ID:
            raise Refusal(
                f"Order product_id is {order['product_id']!r}; expected {ORDER_ID!r}."
            )

        request_row = conn.execute(
            "SELECT args_json FROM order_requests WHERE run_id = ? AND order_id = ?",
            (RUN_ID, ORDER_ID),
        ).fetchone()
        if request_row is None:
            raise Refusal("Order request arguments are missing.")
        request_args = json.loads(request_row["args_json"])
        if (
            request_args.get("run_id") != RUN_ID
            or request_args.get("order_id") != ORDER_ID
            or request_args.get("kind") != EXPECTED_KIND
        ):
            raise Refusal("Order request arguments do not match the expected run/order.")

        config_row = conn.execute(
            "SELECT config_json FROM policy_configs WHERE run_id = ?",
            (RUN_ID,),
        ).fetchone()
        config = json.loads(config_row["config_json"]) if config_row else {}
        version = str(config.get("version") or EXPECTED_VERSION)
        if version != EXPECTED_VERSION:
            raise Refusal(
                f"Policy version is {version!r}; expected original release version "
                f"{EXPECTED_VERSION!r}."
            )

        world_row = conn.execute(
            "SELECT world_json FROM run_world WHERE run_id = ?",
            (RUN_ID,),
        ).fetchone()
        if world_row is None:
            raise Refusal("Run world connection details are missing.")
        world = json.loads(world_row["world_json"])
        mcp_url = world.get("mcp_url")
        factory_token = world.get("factory_token")
        if not mcp_url or not factory_token:
            raise Refusal("Run world Factory URL/token are missing.")

        expires_at = world.get("expires_at")
        if expires_at:
            try:
                expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= expiry:
                    raise Refusal(f"World credentials expired at {expires_at}.")
            except ValueError as exc:
                raise Refusal(f"Could not parse world expiry: {exc}") from exc

        return {
            "mcp_url": mcp_url,
            "factory_token": factory_token,
            "version": version,
            "product_id": order["product_id"],
            "secrets": [
                str(value)
                for key, value in world.items()
                if key in {"mcp_url", "factory_token", "app_token", "webhook_secret", "inbound_secret", "inbound_url"}
                and value
            ],
        }
    finally:
        conn.close()


def _result_version(result: Any, fallback: str) -> str:
    if isinstance(result, dict):
        for key, value in result.items():
            if str(key).lower() == "version" and isinstance(value, str) and value:
                return value
    return fallback


def _mark_local_order_live(db_path: Path, release_version: str) -> None:
    note = f"Build complete; release {release_version} is live."
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        cursor = conn.execute(
            """UPDATE orders
               SET state = ?, stage = ?, note = ?, product_id = ?, version = ?
               WHERE run_id = ? AND order_id = ?
                 AND kind = ? AND state = ? AND stage = ? AND note = ?""",
            (
                "live",
                "live",
                note,
                ORDER_ID,
                release_version,
                RUN_ID,
                ORDER_ID,
                EXPECTED_KIND,
                EXPECTED_STATE,
                EXPECTED_STAGE,
                EXPECTED_NOTE,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                "Local order changed before update; refusing to modify unexpected rows."
            )
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    secrets: list[str] = []
    try:
        state = _read_existing_state(DB_PATH)
        secrets = state["secrets"]

        release = {
            "version": state["version"],
            "product_id": state["product_id"],
            "notes": RELEASE_NOTES,
        }
        arguments = {"order_id": ORDER_ID, "release": release}

        client = McpWorldClient(state["mcp_url"], state["factory_token"])
        try:
            result = call_with_retry(client, "mark_build_complete", arguments)
        except WorldToolError as exc:
            detail = str(exc)
            print(
                "Factory mark_build_complete failed: "
                + _sanitize_text(f"{type(exc).__name__} [{exc.code}]: {detail}", secrets),
                file=sys.stderr,
            )
            return 1
        except Exception as exc:  # defensive; do not print traceback with secrets
            print(
                "Factory mark_build_complete failed: "
                + _sanitize_text(f"{type(exc).__name__}: {exc}", secrets),
                file=sys.stderr,
            )
            return 1

        sanitized_result = _sanitize_value(result, secrets)
        rendered_result = json.dumps(sanitized_result, indent=2, sort_keys=True, default=str)
        print("Sanitized mark_build_complete result:")
        print(_sanitize_text(rendered_result, secrets))

        release_version = _result_version(result, state["version"])
        _mark_local_order_live(DB_PATH, release_version)
        print(
            f"Local order updated: run_id={RUN_ID} order_id={ORDER_ID} "
            f"state=live version={_sanitize_text(release_version, secrets)}"
        )
        return 0
    except Refusal as exc:
        print("Refusing to run recovery: " + _sanitize_text(str(exc), secrets), file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            "Recovery error: " + _sanitize_text(f"{type(exc).__name__}: {exc}", secrets),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
