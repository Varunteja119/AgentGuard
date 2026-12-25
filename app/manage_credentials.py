"""Local trusted operator: provision/revoke credentials for existing actors."""

import argparse
from getpass import getpass
from uuid import UUID

from app.database import create_db_engine, session_factory
from app.services.auth import (
    AuthError,
    digest,
    issue_api_key,
    revoke_api_key,
    set_password,
)
from app.services.postgres import Identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation", choices=["issue-key", "revoke-key", "set-password"]
    )
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--actor-id", type=UUID, required=True)
    parser.add_argument("--key-hash")
    args = parser.parse_args()
    identity = Identity(args.tenant_id, args.actor_id)
    if args.operation == "revoke-key" and not args.key_hash:
        parser.error("--key-hash required")
    engine = create_db_engine()
    key = None
    try:
        with session_factory(engine).begin() as db:
            if args.operation == "issue-key":
                key = issue_api_key(db, identity)
            elif args.operation == "revoke-key":
                revoke_api_key(db, identity, args.key_hash)
            else:
                password = getpass("New password: ")
                if password != getpass("Confirm password: "):
                    raise AuthError("passwords do not match")
                set_password(db, identity, password)
        if key:
            print(
                f"API key (shown once): {key}\nKey hash for revocation: {digest(key)}"
            )
        else:
            print("Credential updated.")
    except AuthError as exc:
        parser.exit(1, f"Credential rejected: {exc}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
