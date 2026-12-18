import asyncio
import json
import logging
import os
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from factory_harness import (
    describe,
    dispatch,
    process_webhook_item,
    resume_pending_orders,
    save_reply,
    saved_reply,
)

URL = os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay")

# Bounded concurrency and per-item deadline for Relay work. The processing
# itself runs in worker threads (world tool calls are synchronous); a slow
# item cannot block polling or starve other items beyond these bounds.
MAX_CONCURRENT_ITEMS = max(1, int(os.environ.get("RELAY_MAX_CONCURRENCY", "4") or "4"))
ITEM_TIMEOUT_S = max(1.0, float(os.environ.get("RELAY_ITEM_TIMEOUT_S", "60") or "60"))
_POLL_WAIT_S = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

METRICS = {
    "received": 0,
    "completed": 0,
    "cached": 0,
    "failed": 0,
    "timed_out": 0,
    "ack_failed": 0,
}


def make_output(item):
    if not isinstance(item, dict):
        return {"error": {"type": "invalid", "message": "Invalid Relay item."}}
    kind = item.get("kind")

    if kind == "health":
        return describe()

    if kind == "call":
        tool = item.get("tool")
        args = item.get("args") or {}
        if not tool:
            return {"error": {"type": "invalid", "message": "Missing tool name."}}
        try:
            result = dispatch(tool, args)
        except ValueError as exc:
            return {"error": {"type": "invalid", "message": str(exc)}}
        return result if isinstance(result, dict) else {}

    if kind == "probe":
        return {"status": "ok", "body": item.get("request", {})}

    if kind == "webhook":
        return process_webhook_item(item)

    return {}


async def handle(item, session, *, timeout: float = None):
    message_id = item.get("message_id") if isinstance(item, dict) else None
    kind = item.get("kind") if isinstance(item, dict) else None

    if not message_id:
        logger.error("Message missing message_id")
        return

    started = time.monotonic()
    METRICS["received"] += 1

    try:
        # Acknowledge before processing, as required by Relay.
        ack = await session.call_tool(
            "endpoint_inbox_ack",
            {"message_id": message_id},
        )
        if ack.isError:
            METRICS["ack_failed"] += 1
            logger.error("Acknowledgement failed")
            return

        cached = saved_reply(message_id)
        succeeded = True
        if cached is not None:
            output = cached
            METRICS["cached"] += 1
        else:
            try:
                # Run synchronous world calls off the event loop so Relay polling
                # stays responsive. Bound the wait so a stuck world call cannot
                # wedge an item forever.
                limit = ITEM_TIMEOUT_S if timeout is None else timeout
                output = await asyncio.wait_for(
                    asyncio.to_thread(make_output, item),
                    timeout=limit,
                )
            except asyncio.TimeoutError:
                succeeded = False
                METRICS["timed_out"] += 1
                logger.error("Timed out processing %s message %s", kind, message_id)
                output = {
                    "error": {
                        "type": "processing_timeout",
                        "message": "Item processing exceeded the time limit.",
                    }
                }
            except Exception as exc:
                succeeded = False
                METRICS["failed"] += 1
                logger.exception("Failed to process %s message %s", kind, message_id)
                output = {
                    "error": {
                        "type": "processing_failed",
                        "message": type(exc).__name__,
                    }
                }
            if succeeded:
                save_reply(message_id, output)

        reply = await session.call_tool(
            "endpoint_reply",
            {
                "message_id": message_id,
                "output": output,
            },
        )
        METRICS["completed"] += 1

        logger.info(
            "%s %s completed in %.3fs: %s",
            kind,
            message_id,
            time.monotonic() - started,
            reply.structuredContent,
        )

    except Exception:
        METRICS["failed"] += 1
        logger.exception("Failed to handle %s message %s", kind, message_id)


async def _handle_and_release(item, session, semaphore):
    try:
        await handle(item, session)
    finally:
        semaphore.release()


async def _reap(tasks):
    if not tasks:
        return
    done = {task for task in tasks if task.done()}
    for task in done:
        tasks.discard(task)
        try:
            task.result()
        except Exception:
            logger.exception("Background Relay handler crashed")


async def main():
    key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()

    if not key:
        print("Relay key is not set.")
        return

    print("Halden Trail Factory harness starting...")

    try:
        resumed = resume_pending_orders()
        if resumed:
            logger.info("Resumed %d pending order(s) from persisted state", len(resumed))
    except Exception:
        logger.exception("Could not resume pending orders at start-up")

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_ITEMS)
    tasks = set()

    async with streamablehttp_client(
        URL,
        headers={"Authorization": f"Bearer {key}"},
    ) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print("Connected. Waiting for Sim Hours messages...")

            while True:
                try:
                    await _reap(tasks)
                    result = await session.call_tool(
                        "endpoint_inbox_next",
                        {"wait_s": _POLL_WAIT_S},
                    )

                    if result.isError or not result.content:
                        continue

                    data = json.loads(result.content[0].text)
                    item = data.get("item")

                    if item:
                        await semaphore.acquire()
                        task = asyncio.create_task(
                            _handle_and_release(item, session, semaphore)
                        )
                        tasks.add(task)

                except json.JSONDecodeError:
                    logger.exception("Invalid Relay message")
                except Exception:
                    logger.exception("Relay polling error")
                    await asyncio.sleep(1)
                finally:
                    await _reap(tasks)


if __name__ == "__main__":
    asyncio.run(main())
