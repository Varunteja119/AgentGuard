"""Replay a recorded agent action offline; no LLM, provider or live gateway."""

import argparse
import json
from pathlib import Path

from app.services.traces import TraceError, replay_trace


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        report = replay_trace(args.trace_dir)
    except TraceError as exc:
        parser.exit(2, f"Invalid trace: {exc}\n")
    print(json.dumps(report, indent=2))
    return int(not report["matched"])


if __name__ == "__main__":
    raise SystemExit(main())
