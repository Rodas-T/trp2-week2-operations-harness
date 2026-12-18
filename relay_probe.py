import asyncio
import os
import json
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay")

async def main():
    key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()
    if not key:
        print("Relay key is not set.")
        return

    async with streamablehttp_client(
        URL,
        headers={"Authorization": f"Bearer {key}"}
    ) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.list_tools()

            for tool in result.tools:
                print("\nTOOL:", tool.name)
                print("DESCRIPTION:", tool.description)
                print("INPUT SCHEMA:")
                print(json.dumps(tool.inputSchema, indent=2))

if __name__ == "__main__":
    asyncio.run(main())