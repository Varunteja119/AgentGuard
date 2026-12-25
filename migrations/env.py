from alembic import context

from app.database import create_db_engine
from app.models import Base


def migrate(connection=None):
    context.configure(
        connection=connection,
        dialect_name="postgresql",
        target_metadata=Base.metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    migrate()
elif context.config.attributes.get("connection") is not None:
    migrate(context.config.attributes["connection"])
else:
    engine = create_db_engine()
    try:
        with engine.connect() as conn:
            migrate(conn)
    finally:
        engine.dispose()
