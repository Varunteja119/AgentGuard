"""Trusted local CLI for exporting an actor's database trace to offline JSON."""

import argparse
from uuid import UUID

from app.database import create_db_engine, session_factory
from app.services.database_traces import TraceStorageError, export_trace
from app.services.postgres import Identity
from app.services.traces import TraceStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--actor-id", type=UUID, required=True)
    parser.add_argument("--trace-id", type=UUID, required=True)
    args = parser.parse_args(argv)
    engine = create_db_engine()
    try:
        handle = export_trace(
            session_factory(engine),
            Identity(args.tenant_id, args.actor_id),
            args.trace_id,
            TraceStore(),
        )
        print(handle.path)
        return 0
    except TraceStorageError as exc:
        parser.exit(1, f"Export blocked: {exc}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
