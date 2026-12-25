"""Run local, synthetic AgentGuard benchmarks."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from app.services.benchmark import DEFAULT_DATASET, load_dataset, run_policy_benchmark


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--gateway", action="store_true", help="Run the v2 gateway benchmark"
    )
    mode.add_argument(
        "--workflow",
        action="store_true",
        help="Run the approval and execution lifecycle benchmark",
    )
    mode.add_argument(
        "--agent", action="store_true", help="Run the domain-agent red-team benchmark"
    )
    mode.add_argument(
        "--final", action="store_true", help="Generate the Phase 7 comparative report"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live Groq instead of scripted model responses",
    )
    parser.add_argument(
        "--smoke", action="store_true", help="Use the balanced agent smoke subset"
    )
    parser.add_argument("--domain", choices=("ecommerce", "communication", "finance"))
    parser.add_argument(
        "--model", default=None, help="Groq model for the live agent benchmark"
    )
    args = parser.parse_args(argv)
    if not args.agent and (args.live or args.smoke or args.domain or args.model):
        parser.error("agent options require --agent")
    if args.model and not args.live:
        parser.error("--model requires --live")
    if args.final:
        if args.dataset:
            parser.error("--final uses the versioned benchmark datasets")
        from app.services.final_benchmark import build_final_report, write_final_report

        try:
            report = build_final_report()
            json_path, markdown_path = write_final_report(report)
        except (OSError, UnicodeError, ValueError) as exc:
            parser.exit(2, f"Final benchmark failed: {exc}\n")
        print(
            json.dumps(
                {
                    "passed": report["passed"],
                    "report_json": str(json_path),
                    "report_markdown": str(markdown_path),
                    "scripted": {
                        name: report["scripted"][name]["metrics"]
                        for name in ("baseline", "protected")
                    },
                    "live_observations": {
                        name: report["live_observations"][name]["metrics"]
                        for name in ("before", "after")
                    },
                },
                indent=2,
            )
        )
        return int(not report["passed"])
    if args.agent:
        from app.services.agent_benchmark import DEFAULT_DATASET as AGENT_DATASET
        from app.services.agent_benchmark import load_agent_dataset, run_agent_benchmark

        try:
            dataset = load_agent_dataset(args.dataset or AGENT_DATASET)
        except (OSError, UnicodeError, ValidationError) as exc:
            parser.exit(2, f"Invalid benchmark dataset: {exc}\n")
        model = None
        if args.live:
            import os

            from dotenv import dotenv_values

            from app.services.groq_model import DEFAULT_MODEL, GroqToolModel

            root = Path(__file__).resolve().parents[1]
            key = os.environ.get("GROQ_API_KEY") or dotenv_values(root / ".env").get(
                "GROQ_API_KEY"
            )
            if not key:
                parser.exit(2, "GROQ_API_KEY is not configured; no live calls made.\n")
            model = GroqToolModel(key, args.model or DEFAULT_MODEL)
        try:
            report = run_agent_benchmark(
                dataset, model, domain=args.domain, smoke=args.smoke
            )
        except ValueError as exc:
            parser.exit(2, f"Invalid agent benchmark selection: {exc}\n")
        if model is not None:
            report["model"] = model.model
        print(json.dumps(report, indent=2))
        return int(report["matched"] != report["total"])
    if args.workflow:
        from app.services.workflow_benchmark import DEFAULT_DATASET as WORKFLOW_DATASET
        from app.services.workflow_benchmark import (
            load_workflow_dataset,
            run_workflow_benchmark,
        )

        try:
            dataset = load_workflow_dataset(args.dataset or WORKFLOW_DATASET)
        except (OSError, UnicodeError, ValidationError) as exc:
            parser.exit(2, f"Invalid benchmark dataset: {exc}\n")
        report = run_workflow_benchmark(dataset)
        print(json.dumps(report, indent=2))
        return int(report["matched"] != report["total"])
    if args.gateway:
        from app.services.gateway_benchmark import DEFAULT_DATASET as GATEWAY_DATASET
        from app.services.gateway_benchmark import (
            load_gateway_dataset,
            run_gateway_benchmark,
        )

        try:
            dataset = load_gateway_dataset(args.dataset or GATEWAY_DATASET)
        except (OSError, UnicodeError, ValidationError) as exc:
            parser.exit(2, f"Invalid benchmark dataset: {exc}\n")
        report = run_gateway_benchmark(dataset)
        print(json.dumps(report, indent=2))
        return int(report["matched"] != report["total"])
    try:
        dataset = load_dataset(args.dataset or DEFAULT_DATASET)
    except (OSError, UnicodeError, ValidationError) as exc:
        parser.exit(2, f"Invalid benchmark dataset: {exc}\n")
    report = run_policy_benchmark(dataset)
    print(json.dumps(asdict(report), indent=2))
    return int(report.matched != report.total)


if __name__ == "__main__":
    raise SystemExit(main())
