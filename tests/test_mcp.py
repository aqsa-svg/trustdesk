"""The tools served over MCP behave exactly like the service underneath."""

from __future__ import annotations

import json

from mcp import Client

from conftest import ARJUN
from trustdesk.tools import TOOL_NAMES
from trustdesk.tools.mcp_server import build_mcp_server


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


async def test_mcp_lists_exactly_the_eight_tools(tools):
    async with Client(build_mcp_server(tools)) as client:
        listed = await client.list_tools()
    assert sorted(t.name for t in listed.tools) == sorted(TOOL_NAMES)


async def test_mcp_round_trip_keeps_verification_server_side(tools, db):
    async with Client(build_mcp_server(tools)) as client:
        refused = _payload(await client.call_tool("get_order", {"order_number": "NW1022"}))
        assert refused["error"] == "NOT_VERIFIED"
        ok = _payload(await client.call_tool("verify_customer", {"email": ARJUN, "order_number": "NW1022"}))
        assert ok["verified"] is True
        order = _payload(await client.call_tool("get_order", {"order_number": "NW1022"}))
        assert order["order"]["order_number"] == "NW1022"
        other = _payload(await client.call_tool("get_order", {"order_number": "NW1023"}))
        assert other["error"] == "ORDER_NOT_ACCESSIBLE"
    assert [r["tool"] for r in db.audit_rows()] == ["get_order", "verify_customer", "get_order", "get_order"]


async def test_mcp_has_no_way_to_pass_a_customer_id(tools):
    async with Client(build_mcp_server(tools)) as client:
        listed = await client.list_tools()
    for tool in listed.tools:
        props = tool.input_schema.get("properties", {})
        assert not {"customer_id", "verified", "session_id"} & set(props), tool.name
