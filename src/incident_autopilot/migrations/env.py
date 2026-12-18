"""Alembic environment. The database URL comes from the Alembic config or AUTOPILOT_DATABASE_URL."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import Connection

from incident_autopilot import models  # noqa: F401 - registers tables on Base.metadata
from incident_autopilot.db import Base, make_engine

config = context.config
MIGRATION_LOCK_ID = 7_420_011  # arbitrary, fixed key for pg_advisory_lock
target_metadata = Base.metadata


def _url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    env_url = os.environ.get("AUTOPILOT_DATABASE_URL")
    if not env_url:
        raise RuntimeError("set AUTOPILOT_DATABASE_URL or sqlalchemy.url")
    return env_url


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
    )


def run_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    connectable = config.attributes.get("connection")
    if connectable is not None:
        _configure(connectable)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = make_engine(_url())
    try:
        with engine.connect() as connection:
            if connection.dialect.name == "postgresql":
                # Several replicas may start at once (init containers); only one migrates
                # at a time, the others wait and then find nothing to do.
                connection.exec_driver_sql(f"SELECT pg_advisory_lock({MIGRATION_LOCK_ID})")
                connection.commit()
            _configure(connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
