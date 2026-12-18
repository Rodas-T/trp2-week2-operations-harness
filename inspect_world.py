"""Read-only helper: print the current run's world brief with ``view``."""
from __future__ import annotations

import argparse
import json
import sys

from src.world_client import McpWorldClient
from world_discovery import load_world


def main() -> int:
    parser = argparse.ArgumentParser(description="View a saved run's world brief (read-only).")
    parser.add_argument("--run-id", help="Run id to inspect; defaults to the latest non-check run.")
    args = parser.parse_args()
    try:
        run_id, world = load_world(args.run_id)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    client = McpWorldClient(world["mcp_url"], world["factory_token"])
    result = client.call_tool("view", {})
    print(json.dumps({"run_id": run_id, "view": result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
