"""Drain or reconcile refunds with the durable local simulator (trusted operator only)."""

import argparse
from uuid import UUID

from app.database import create_db_engine, session_factory
from app.services.durable_provider import DurableMockPaymentProvider
from app.services.execution import ExecutionError, execute_next, reconcile_execution


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("drain")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--tenant-id", required=True, type=UUID)
    reconcile.add_argument("--request-id", required=True)
    reconcile.add_argument(
        "--retry-if-missing",
        action="store_true",
        help="Explicitly authorize a bounded same-key retry",
    )
    args = parser.parse_args(argv)
    engine = create_db_engine()
    try:
        sessions = session_factory(engine)
        provider = DurableMockPaymentProvider()
        if args.command == "reconcile":
            result = reconcile_execution(
                sessions,
                provider,
                args.tenant_id,
                args.request_id,
                retry_if_missing=args.retry_if_missing,
            )
            print(f"{result.tenant_id} {result.request_id}: {result.status}")
            return int(result.status == "uncertain")
        while (result := execute_next(sessions, provider)) is not None:
            print(f"{result.tenant_id} {result.request_id}: {result.status}")
        return 0
    except ExecutionError as exc:
        parser.exit(1, f"Execution blocked: {exc}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
