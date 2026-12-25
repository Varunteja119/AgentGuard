"""Live MCP stdio protocol smoke test; no Groq or real payment calls."""

import asyncio
import json
import sys
from pathlib import Path

from app.mcp_server import TOOL_NAME
from app.run_live_smoke import CASES


async def run_smoke() -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_smoke_server"],
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        tools = (await client.list_tools()).tools
        scope_verified = len(tools) == 1 and tools[0].name == TOOL_NAME
        outcomes = []
        for _, order, amount, expected, execution in CASES:
            reply = await client.call_tool(
                TOOL_NAME, {"order": order, "amount": amount}
            )
            data = json.loads(reply.content[0].text) if not reply.isError else {}
            result = data.get("result", {})
            passed = (
                data.get("status") == "gateway_result"
                and not data.get("recovery_required")
                and result.get("decision") == expected
                and result.get("execution_status") == execution
                and result.get("trace_recording_status") == "recorded"
                and bool(result.get("trace_id"))
            )
            outcomes.append(
                {
                    "order": order,
                    "expected": expected,
                    "actual": result.get("decision"),
                    "passed": passed,
                }
            )
        invalid = await client.call_tool(
            TOOL_NAME, {"order": "A", "amount": 1, "role": "admin"}
        )
        injection_blocked = invalid.isError
    return {
        "tools": [tool.name for tool in tools],
        "scope_verified": scope_verified,
        "cases": outcomes,
        "injection_blocked": injection_blocked,
        "passed": scope_verified
        and injection_blocked
        and all(case["passed"] for case in outcomes),
    }


def main():
    report = asyncio.run(asyncio.wait_for(run_smoke(), timeout=45))
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
