"""Database engine and session wiring.

Tests override `DATABASE_URL` (SQLite in memory); dev/prod use PostgreSQL.
"""

from __future__ import annotations

import os

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

DEFAULT_DATABASE_URL = "postgresql+psycopg://campus_sat:campus_sat@localhost:5432/campus_sat"


def database_url() -> str:
    """The configured database URL (env override wins)."""
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


def build_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        # In-memory SQLite needs a shared connection across sessions.
        kwargs = {"connect_args": {"check_same_thread": False}}
        if ":memory:" in url or url in {"sqlite://", "sqlite+pysqlite://"}:
            kwargs["poolclass"] = StaticPool
        return create_engine(url, **kwargs)
    return create_engine(url, pool_pre_ping=True)


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)
