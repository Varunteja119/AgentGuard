"""Send a synthetic refund request through Groq and the local AgentGuard gateway."""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from app.agent import RefundAgent
from app.domain_agent import DomainAgent
from app.host_intent import add_intent_arguments, intent_from_args
from app.schemas.catalog import DOMAINS
from app.sdk import AgentGuardClient, LoopbackToolTransport, ToolClient
from app.services.groq_model import DEFAULT_MODEL, GroqToolModel
from app.services.traces import (
    DEFAULT_TRACE_DIR,
    RecordingClient,
    RecordingToolClient,
    TraceError,
    TraceStore,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt")
    parser.add_argument("--request-id")
    add_intent_arguments(parser)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--domain", choices=DOMAINS)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--tenant-id", type=UUID, default=UUID(int=101))
    parser.add_argument("--actor-id", type=UUID, default=UUID(int=102))
    parser.add_argument(
        "--record", action="store_true", help="Record local action trace"
    )
    args = parser.parse_args(argv)
    try:
        intent = intent_from_args(args)
        key = os.environ.get("GROQ_API_KEY") or dotenv_values(
            Path(__file__).resolve().parents[1] / ".env"
        ).get("GROQ_API_KEY", "")
        model = GroqToolModel(key, args.model)
        if args.domain:
            gateway = ToolClient(
                LoopbackToolTransport(
                    port=args.port, tenant_id=args.tenant_id, actor_id=args.actor_id
                )
            )
            if args.record:
                gateway = RecordingToolClient(gateway, TraceStore(DEFAULT_TRACE_DIR))
            agent = DomainAgent(args.domain, model, gateway)
        else:
            if (
                args.port != 8000
                or args.tenant_id != UUID(int=101)
                or args.actor_id != UUID(int=102)
            ):
                raise ValueError("custom identity or port requires --domain")
            gateway = AgentGuardClient()
            if args.record:
                gateway = RecordingClient(gateway, TraceStore(DEFAULT_TRACE_DIR))
            agent = RefundAgent(model, gateway)
        outcome = agent.run(args.prompt, request_id=args.request_id, intent=intent)
    except (ValueError, TypeError) as exc:
        parser.exit(2, f"Invalid configuration or request: {exc}\n")
    except TraceError as exc:
        parser.exit(2, f"Trace preparation failed; action not submitted: {exc}\n")
    output = outcome.model_dump(mode="json", exclude_none=True)
    if isinstance(gateway, RecordingClient) and gateway.last_trace:
        output["trace_dir"] = str(gateway.last_trace.path)
        output["recording_error"] = gateway.recording_error
    print(json.dumps(output, indent=2))
    return int(outcome.status not in ("gateway_result", "no_action"))


if __name__ == "__main__":
    raise SystemExit(main())
