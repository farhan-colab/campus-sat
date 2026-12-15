"""API dependencies: per-request session, IB adapter and actor."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from campus_sat.ib.adapter import IBAdapter
from campus_sat.rbac.capabilities import Actor, ActorDirectory


def get_session(request: Request) -> Iterator[Session]:
    factory = request.app.state.session_factory
    with factory() as session:
        yield session


def get_ib(request: Request) -> IBAdapter:
    return request.app.state.ib


def get_actor(
    request: Request,
    x_actor_id: Annotated[str | None, Header(alias="X-Actor-Id")] = None,
) -> Actor:
    directory: ActorDirectory = request.app.state.actors
    actor = directory.find(x_actor_id) if x_actor_id else None
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="unknown or missing actor",
        )
    return actor


SessionDep = Annotated[Session, Depends(get_session)]
IBDep = Annotated[IBAdapter, Depends(get_ib)]
ActorDep = Annotated[Actor, Depends(get_actor)]
