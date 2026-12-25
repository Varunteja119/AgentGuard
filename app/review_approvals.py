"""Trusted local approval operator CLI; not an authenticated agent-facing API."""

import argparse
import json
import os
from dataclasses import asdict
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.database import create_db_engine, session_factory
from app.services.approvals import (
    ApprovalError,
    approve_approval,
    cancel_approval,
    expire_approval,
    list_pending_approvals,
    list_requested_approvals,
    reject_approval,
)
from app.services.postgres import Identity


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--actor-id", type=UUID, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pending", help="List the reviewer's pending queue")
    commands.add_parser("mine", help="List the requester's own approval history")
    for name in ("approve", "reject", "cancel", "expire"):
        command = commands.add_parser(name)
        command.add_argument("approval_id", type=UUID)
        if name in ("approve", "reject"):
            command.add_argument("--payload-hash", required=True)
        if name in ("reject", "cancel"):
            command.add_argument("--reason", required=True)
        if name == "approve":
            command.add_argument("--comments")
            command.add_argument(
                "--queued",
                action="store_true",
                help="Queue approved refund for the provider",
            )
    return parser


def execute(sessions, args):
    identity = Identity(args.tenant_id, args.actor_id)
    if args.command == "pending":
        return [asdict(row) for row in list_pending_approvals(sessions, identity)], 0
    if args.command == "mine":
        return [asdict(row) for row in list_requested_approvals(sessions, identity)], 0
    if args.command == "expire":
        status = expire_approval(sessions, identity, args.approval_id)
        return {"status": status}, int(status != "expired")
    if args.command == "approve":
        result = approve_approval(
            sessions,
            identity,
            args.approval_id,
            expected_payload_hash=args.payload_hash,
            comments=args.comments,
            queued=args.queued or os.getenv("AGENTGUARD_QUEUE_EXECUTION") == "1",
        )
        target = "approved"
    elif args.command == "reject":
        result = reject_approval(
            sessions,
            identity,
            args.approval_id,
            expected_payload_hash=args.payload_hash,
            reason=args.reason,
        )
        target = "rejected"
    elif args.command == "cancel":
        result = cancel_approval(
            sessions, identity, args.approval_id, reason=args.reason
        )
        target = "cancelled"
    else:
        raise ApprovalError("unsupported command")
    return asdict(result), int(result.status != target)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = None
    try:
        engine = create_db_engine()
        result, code = execute(session_factory(engine), args)
        print(json.dumps(result, default=str, indent=2))
        return code
    except ApprovalError as exc:
        parser.exit(1, f"Approval operation blocked: {exc}\n")
    except SQLAlchemyError:
        parser.exit(
            1,
            "Database error: operation could not be confirmed. Check status before retrying.\n",
        )
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
