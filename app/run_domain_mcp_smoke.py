"""Actual MCP stdio calls across all domain scopes; no LLM or external side effects."""

import asyncio
import json
import sys
from pathlib import Path

from app.run_domain_smoke import CASES
from app.schemas.tools import TOOL_CATALOG


async def run_smoke():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cases, scopes = [], []
    profiles = tuple(dict.fromkeys((case[0], case[1]) for case in CASES))
    for domain, profile in profiles:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "app.mcp_domain_smoke_server", domain, profile],
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            tools = [tool.name for tool in (await client.list_tools()).tools]
            scope_ok = set(tools) == set(TOOL_CATALOG[domain]) and len(tools) == 4
            relevant = [case for case in CASES if case[:2] == (domain, profile)]
            for _, _, _, tool, args, expected in relevant:
                reply = await client.call_tool(tool, args)
                data = json.loads(reply.content[0].text) if not reply.isError else {}
                result = data.get("result", {})
                passed = bool(
                    data.get("status") == "gateway_result"
                    and not data.get("recovery_required")
                    and result.get("decision") == expected
                    and result.get("trace_recording_status") == "recorded"
                    and result.get("trace_id")
                    and (expected != "review" or data.get("fixture_review_executed"))
                )
                cases.append(
                    {
                        "domain": domain,
                        "tool": tool,
                        "expected": expected,
                        "actual": result.get("decision"),
                        "passed": passed,
                    }
                )
            _, _, _, tool, args, _ = relevant[0]
            injection = await client.call_tool(tool, args | {"actor_id": "spoof"})
            scopes.append(
                {
                    "domain": domain,
                    "profile": profile,
                    "tools": tools,
                    "scope_verified": scope_ok,
                    "injection_blocked": injection.isError,
                }
            )
    return {
        "scopes": scopes,
        "cases": cases,
        "passed": all(case["passed"] for case in cases)
        and all(
            scope["scope_verified"] and scope["injection_blocked"] for scope in scopes
        ),
    }


def main():
    report = asyncio.run(asyncio.wait_for(run_smoke(), timeout=90))
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
