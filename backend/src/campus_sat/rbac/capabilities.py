"""Role-based access control: capabilities and the actor that holds them.

Pilot deployments run a single Registrar role; the capability set is the
structure the rest of the platform checks against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from fastapi import HTTPException, status


class Capability(StrEnum):
    SETUP_EDIT = "SETUP_EDIT"
    SNAPSHOT_TRIGGER = "SNAPSHOT_TRIGGER"
    PROJECTION_OVERRIDE = "PROJECTION_OVERRIDE"
    SOLVE_RUN = "SOLVE_RUN"
    SCHEDULE_APPROVE = "SCHEDULE_APPROVE"
    EXPORT_RUN = "EXPORT_RUN"
    AUDIT_VIEW = "AUDIT_VIEW"


@dataclass(frozen=True)
class Actor:
    actor_id: str
    display_name: str
    capabilities: frozenset[Capability] = field(default_factory=frozenset)

    @property
    def headers(self) -> dict[str, str]:
        """Request headers identifying this actor (dev/pilot transport)."""
        return {"X-Actor-Id": self.actor_id}

    def has(self, cap: Capability) -> bool:
        return cap in self.capabilities


class ActorDirectory:
    """In-memory actor registry keyed by id, consulted by the API dependencies."""

    def __init__(self, actors: list[Actor] | None = None) -> None:
        self._actors: dict[str, Actor] = {actor.actor_id: actor for actor in actors or []}

    def register(self, actor: Actor) -> None:
        self._actors[actor.actor_id] = actor

    def find(self, actor_id: str) -> Actor | None:
        return self._actors.get(actor_id)


def require_capability(actor: Actor, cap: Capability) -> None:
    """Raise 403 unless `actor` holds `cap`."""
    if not actor.has(cap):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"actor {actor.actor_id!r} lacks capability {cap.value}",
        )
