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
                assert len(catalog.tools) == 18
                assert "get_agent_events" in {tool.name for tool in catalog.tools}
                for item in catalog.tools:
                    if url.startswith("https:"):
                        await asyncio.sleep(1.1)
                    assert item.annotations.readOnlyHint
                    args = {
                        "get_cyberherd_member_state": {"pubkey": "0" * 64},
                        "get_interaction_result": {"event_id": "0" * 64},
                        "get_cyberherd_rewards": {"pubkey": "0" * 64},
                        "get_feeding_evidence": {"goal_id": "0" * 24},
                        "prepare_zap": {"event_id": "0" * 64, "amount_sats": 10},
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
                    if item.outputSchema:
                        import jsonschema

                        jsonschema.validate(data, item.outputSchema)
                        assert data["schema_version"] == "1.0"
                    if item.name == "get_agent_events" and url.startswith("https:"):
                        assert (
                            data["version"] == 1
                            and data["snapshot"] is not None
                            and not data["stale"]
                        )
                    if item.name == "prepare_zap":
                        assert data["event"] is None
                    if item.name == "prepare_feeding":
                        assert data.get("suggested_sats", 0) <= 1
                    if item.name == "check_feeding_confirmation":
                        assert data["result"] == "unknown"
                    print(item.name, "OK", data.get("state", ""))
        for path in [
            "status",
            "feedings",
            "stream",
            "cyberherd",
            "targets",
            "chat",
            "identities",
            "feedings/" + "0" * 24,
        ]:
            if url.startswith("https:"):
                await asyncio.sleep(1.1)
            r = await client.get(url + "/agents/v1/" + path)
            print(path, r.status_code, list(r.json()))
            assert r.status_code == 200
            if path == "feedings":
                print("Listening", bool(r.json()["connected_since"]))


if __name__ == "__main__":
    asyncio.run(check(sys.argv[1]))
