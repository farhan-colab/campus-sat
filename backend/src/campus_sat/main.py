"""FastAPI application factory.

`create_app` is the injected-args factory tests use; `build_dev_app` wires the
runnable configuration from the environment (see `campus_sat.dev`).

Run the dev server with `python -m campus_sat` (or `campus-sat-dev`), which
serves `build_dev_app()` on http://127.0.0.1:8000 for the frontend dev proxy.
"""

from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy.orm import sessionmaker

from campus_sat.api.approvals import router as approvals_router
from campus_sat.api.audit import router as audit_router
from campus_sat.api.config import router as config_router
from campus_sat.api.exports import router as exports_router
from campus_sat.api.options import router as options_router
from campus_sat.api.projection import router as projection_router
from campus_sat.api.reoptimisation import router as reoptimisation_router
from campus_sat.api.replay import router as replay_router
from campus_sat.api.setup import router as setup_router
from campus_sat.api.snapshots import router as snapshots_router
from campus_sat.api.solve_jobs import router as solve_jobs_router
from campus_sat.db.models import Base
from campus_sat.db.session import build_engine, build_session_factory, database_url
from campus_sat.dev import make_dev_actors, make_dev_fixture
from campus_sat.export import reconciliation as export_reconciliation  # noqa: F401
from campus_sat.ib.adapter import IBAdapter
from campus_sat.ib.fake_ib import FakeIB
from campus_sat.rbac.capabilities import ActorDirectory
from campus_sat.replay import pipeline as replay_pipeline  # noqa: F401  (registers replay_runs)
from campus_sat.schedule import exception_editor as schedule_exception_editor  # noqa: F401
from campus_sat.schedule import options as schedule_options  # noqa: F401
from campus_sat.schedule import versions as schedule_versions  # noqa: F401
from campus_sat.solver import job_models  # noqa: F401  (registers solve_jobs with Base)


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
    app.include_router(config_router)
    app.include_router(setup_router)
    app.include_router(projection_router)
    app.include_router(solve_jobs_router)
    app.include_router(approvals_router)
    app.include_router(exports_router)
    app.include_router(reoptimisation_router)
    app.include_router(options_router)
    app.include_router(replay_router)
    app.include_router(audit_router)
    return app


def build_dev_app() -> FastAPI:
    """The runnable app: dev fixture IB + Registrar actor + configured database."""
    return create_app(
        ib=FakeIB(make_dev_fixture()),
        actors=make_dev_actors(),
    )
