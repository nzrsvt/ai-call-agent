from alembic import context
from sqlalchemy import create_engine

from call_agent.models import Base

url = context.config.get_main_option("sqlalchemy.url")
assert url
with create_engine(url).connect() as connection:
    context.configure(connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        # Two containers that start together must not migrate at the same time.
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(4242)")
        context.run_migrations()
