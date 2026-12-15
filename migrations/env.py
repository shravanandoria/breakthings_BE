from alembic import context
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

import settings


if not settings.DATABASE_URL:
    raise RuntimeError("Configure DATABASE_URL before running migrations.")

url = make_url(settings.DATABASE_URL).set(drivername="postgresql+psycopg")
if context.is_offline_mode():
    context.configure(url=url, literal_binds=True, version_table_schema="breakthings")
    with context.begin_transaction():
        context.execute("CREATE SCHEMA IF NOT EXISTS breakthings")
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=NullPool)
    with engine.connect() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS breakthings"))
        connection.commit()
        context.configure(connection=connection, version_table_schema="breakthings")
        with context.begin_transaction():
            context.run_migrations()
