"""Shared fixtures for the workflow seam (FastAPI TestClient + FakeIB)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from campus_sat.db.models import AuditEntry, Base
from campus_sat.ib.fake_ib import FakeIB
from campus_sat.main import create_app
from campus_sat.rbac.capabilities import Actor, ActorDirectory, Capability
from tests.fixtures.term_fixture import make_term_fixture


@pytest.fixture()
def term_fixture():
    return make_term_fixture()


@pytest.fixture()
def session_factory() -> Iterator[sessionmaker]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture()
def registrar() -> Actor:
    return Actor(
        actor_id="registrar",
        display_name="Registrar",
        capabilities=frozenset(Capability),
    )


@pytest.fixture()
def non_registrar() -> Actor:
    return Actor(
        actor_id="viewer",
        display_name="Viewer",
        capabilities=frozenset({Capability.AUDIT_VIEW}),
    )


@pytest.fixture(autouse=True)
def actors(registrar, non_registrar) -> ActorDirectory:
    return ActorDirectory([registrar, non_registrar])


@pytest.fixture()
def fake_ib(term_fixture) -> FakeIB:
    return FakeIB(term_fixture)


@pytest.fixture()
def client(session_factory, fake_ib, actors) -> TestClient:
    app = create_app(
        ib=fake_ib,
        session_factory=session_factory,
        actors=actors,
    )
    return TestClient(app)


class AuditRows:
    """Read-only window onto the audit ledger for assertions."""

    def __init__(self, session_factory: sessionmaker) -> None:
        self._session_factory = session_factory

    def all(self) -> list[AuditEntry]:
        with self._session_factory() as session:
            return list(session.scalars(select(AuditEntry).order_by(AuditEntry.id)))

    def last(self, action: str) -> AuditEntry:
        matches = [row for row in self.all() if row.action == action]
        assert matches, f"no audit row with action {action!r}"
        return matches[-1]


@pytest.fixture()
def audit_rows(session_factory) -> AuditRows:
    return AuditRows(session_factory)
