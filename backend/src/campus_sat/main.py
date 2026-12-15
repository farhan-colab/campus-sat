"""FastAPI application factory."""

from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy.orm import sessionmaker

from campus_sat.api.snapshots import router as snapshots_router
from campus_sat.db.models import Base
from campus_sat.db.session import build_engine, build_session_factory, database_url
from campus_sat.ib.adapter import IBAdapter
from campus_sat.rbac.capabilities import ActorDirectory


def create_app(
    *,
    ib: IBAdapter,
    session_factory: sessionmaker | None = None,
    actors: ActorDirectory | None = None,
) -> FastAPI:
    """Build the app. Tests inject `FakeIB` and an in-memory session factory."""
    if session_factory is None:
        engine = build_engine(database_url())
        Base.metadata.create_all(engine)
        session_factory = build_session_factory(engine)

    app = FastAPI(title="campus-sat", version="0.1.0")
    app.state.ib = ib
    app.state.session_factory = session_factory
    app.state.actors = actors if actors is not None else ActorDirectory()

    app.include_router(snapshots_router)
    return app
