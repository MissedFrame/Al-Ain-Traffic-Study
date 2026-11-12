"""Isolated PostgreSQL schemas for opt-in persistence and registry tests.

Tests require TEST_DATABASE_URL to be explicitly provided. They never use the
application .env URL or the default/public database.
"""

from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from traffic_api.models import Base


@contextmanager
def isolated_postgres_schema(*, before_cleanup=None):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise RuntimeError("Set TEST_DATABASE_URL explicitly to run PostgreSQL integration tests")
    schema = "test_traffic_" + uuid.uuid4().hex[:16]
    if not re.fullmatch(r"test_traffic_[a-f0-9]{16}", schema):
        raise RuntimeError("Unexpected test schema name")
    admin = create_engine(url, pool_pre_ping=True)
    engine = None
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(
            url,
            pool_pre_ping=True,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        Base.metadata.create_all(engine)
        yield schema, engine, sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    finally:
        try:
            if before_cleanup is not None and not before_cleanup():
                raise RuntimeError(f'Retained owned test schema {schema}; its writer is still active')
            if engine is not None:
                engine.dispose()
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            admin.dispose()
