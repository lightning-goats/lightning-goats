import asyncio
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(url):
    async with httpx.AsyncClient(
        headers={"Host": "lightning-goats.com"}, timeout=12, trust_env=False
    ) as client:
        async with streamable_http_client(url + "/mcp", http_client=client) as (
            reader,
            writer,
            _,
        ):
            async with ClientSession(reader, writer) as session:
                info = await session.initialize()
                print(info.serverInfo.name, info.protocolVersion)
                catalog = await session.list_tools()
                assert len(catalog.tools) >= 13
                assert "get_agent_events" in {t.name for t in catalog.tools}
                for item in catalog.tools:
                    assert item.annotations.readOnlyHint
                    args = {
                        "prepare_chat_message": {
                            "content": "Unsigned connectivity check"
                        },
                        "prepare_reaction": {"event_id": "0" * 64, "action": "like"},
                        "get_agent_identity": {"pubkey": "0" * 64},
                        "prepare_feeding": {"max_sats": 1},
                        "check_feeding_confirmation": {"goal_id": "0" * 24},
                    }.get(item.name, {})
                    result = await session.call_tool(item.name, args)
                    assert not result.isError
                    data = result.structuredContent
                    assert json.loads(result.content[0].text) == data
                    if item.name == "prepare_feeding":
                        assert data.get("suggested_sats", 0) <= 1
                    if item.name == "check_feeding_confirmation":
                        assert data["result"] == "unknown"
                    print(item.name, "OK", data.get("state", ""))
        for path in ["status", "feedings", "stream", "feedings/" + "0" * 24]:
            r = await client.get(url + "/agents/v1/" + path)
            print(path, r.status_code, list(r.json()))
            assert r.status_code == 200
            if path == "feedings":
                print("Listening", bool(r.json()["connected_since"]))


if __name__ == "__main__":
    asyncio.run(check(sys.argv[1]))
