"""Load a saved run's world connection from ``factory_state.db``.

Run ids and tokens are never hardcoded. Scripts use whichever run the user
explicitly names (``--run-id``) or the most recently saved non-check run.
Expired credentials are rejected before any network request is attempted.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

DB_PATH = os.environ.get(
    "HALDEN_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "factory_state.db"),
)

CHECK_RUN_ID = "check-run_id"


def _is_expired(expires_at: str) -> bool:
    try:
        when = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= datetime.now(timezone.utc)


def load_world(run_id: Optional[str] = None, *, db_path: Optional[str] = None) -> tuple[str, dict]:
    path = db_path or DB_PATH
    if not os.path.exists(path):
        raise RuntimeError(f"State database not found: {path}")
    with sqlite3.connect(path) as conn:
        if run_id:
            row = conn.execute(
                "SELECT run_id, world_json FROM run_world WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT run_id, world_json FROM run_world WHERE run_id != ? ORDER BY rowid DESC LIMIT 1",
                (CHECK_RUN_ID,),
            ).fetchone()
    if row is None:
        raise RuntimeError(
            "No real run is saved yet. Submit an order through the harness first."
        )
    saved_run_id, world_json = row
    if saved_run_id == CHECK_RUN_ID:
        raise RuntimeError("Only the contract-check world is saved; start a real Halden Trail run first.")
    world = json.loads(world_json)
    if not world.get("mcp_url") or not world.get("factory_token"):
        raise RuntimeError("Saved world connection is incomplete.")
    expires_at = world.get("expires_at")
    if expires_at and _is_expired(expires_at):
        raise RuntimeError(
            f"Saved world credentials for run {saved_run_id} expired at {expires_at}. "
            "Start/submit a new run and use its supplied world connection."
        )
    return saved_run_id, world


def load_latest_world(run_id: Optional[str] = None, *, db_path: Optional[str] = None) -> tuple[str, str, str]:
    """Backward-compatible helper returning ``(run_id, mcp_url, factory_token)``."""
    saved_run_id, world = load_world(run_id, db_path=db_path)
    return saved_run_id, world["mcp_url"], world["factory_token"]
