"""Local administrator command; not an agent-facing endpoint."""

import argparse
from pathlib import Path
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.database import create_db_engine, session_factory
from app.services.policies import publish_policy
from app.services.policy_loader import PolicyError, load_policy
from app.services.postgres import Identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--tenant-id", required=True, type=UUID)
    parser.add_argument("--actor-id", required=True, type=UUID)
    args = parser.parse_args()
    engine = create_db_engine()
    try:
        policy = load_policy(args.path)
        with session_factory(engine).begin() as db:
            result = publish_policy(db, Identity(args.tenant_id, args.actor_id), policy)
        print(
            f"Active policy version {result.config.version}: {result.policy_version_id}"
        )
    except PolicyError as exc:
        parser.exit(1, f"Policy rejected: {exc}\n")
    except SQLAlchemyError:
        parser.exit(1, "Database error: policy publication could not be confirmed.\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
