"""Read-only helper: ask a persona a question in the current run's world."""
from __future__ import annotations

import argparse
import json
import sys

from src.world_client import McpWorldClient
from world_discovery import load_world

DEFAULT_QUESTION = (
    "What does your shop need the new product to do, and what must it handle "
    "for orders and deliveries?"
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask a world persona a question (read-only).")
    parser.add_argument("--run-id", help="Run id to use; defaults to the latest non-check run.")
    parser.add_argument("--persona", default="sam", help="Persona id (for example sam, rosa, tomas, ivy).")
    parser.add_argument("--question", default=DEFAULT_QUESTION, help="Question to ask.")
    args = parser.parse_args()
    try:
        run_id, world = load_world(args.run_id)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    client = McpWorldClient(world["mcp_url"], world["factory_token"])
    result = client.call_tool(
        "ask_person",
        {"persona_id": args.persona, "question": args.question},
    )
    print(json.dumps({"run_id": run_id, "persona_id": args.persona, "reply": result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
