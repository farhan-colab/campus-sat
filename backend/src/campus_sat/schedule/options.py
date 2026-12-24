"""Weight-profile options: one re-optimisation pass per named profile.

`generate_options` runs the Task 7 re-optimisation once per named weight profile
(PRD §9.5) over the *same* pinned inputs: the same Snapshot 2, the same approved
provisional as drift reference and the same enrolments, differing only by the
profile's weights. Each profile yields one `ScheduleOption`:

- a **feasible** profile materialises its schedule as an *unapproved* proposal
  (diffed against the approved provisional and pinned to Snapshot 2, so approval
  and export take the same path as any other change) and carries that schedule's
  `ImpactReport` - the kernel's metrics plus the diff against the provisional;
- an **infeasible** profile carries the kernel's `Diagnostic` and no proposal,
  and never blocks the comparison of the feasible profiles.

Every option of a comparison is also recorded (`ScheduleOptionRow`), because an
option is what the Registrar *approves*: `approve_option` names the option, pins
the impact report it was generated with on the schedule version approval creates,
and refuses an infeasible option that has no schedule to approve. The option's id
is deterministic, so re-running the same profile over the same schedule names the
same option.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, DateTime, String, Uuid
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import ConstraintConfig
from campus_sat.config.weight_profiles import (
    WeightProfile,
    allows_overload,
    current_weight_profiles,
    get_weight_profile,
    objective_weights,
)
from campus_sat.db.models import Base, utcnow
from campus_sat.export.service import create_proposal
from campus_sat.ib.adapter import IBAdapter
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.impact import ImpactReport, compute_impact
from campus_sat.schedule.reexport import (
    ReoptimisationInputs,
    build_reoptimisation_inputs,
    proposed_assignment,
)
from campus_sat.schedule.versions import ProposalStatus
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import Diagnostic, SolveInput

#: Namespace for the deterministic id of one option in a comparison.
_OPTION_NAMESPACE = uuid.UUID("7d3b1c1e-5a0c-4d2e-9a51-2b7c0f0d8e11")


class ScheduleOptionStatus(StrEnum):
    """`FEASIBLE` carries an unapproved proposal; `INFEASIBLE` only its diagnosis."""

    FEASIBLE = "FEASIBLE"
    INFEASIBLE = "INFEASIBLE"


class NoWeightProfilesSelected(ValueError):
    """An options comparison named no weight profile to compare."""


class OptionSolveInconclusive(RuntimeError):
    """A profile's solve neither produced a schedule nor diagnosed infeasibility."""


class ScheduleOption(BaseModel):
    """One weight profile's option: its schedule, its impact, or its diagnosis.

    `option_id` identifies the option (the same profile over the same proposal
    always gets the same id). `proposal_id` is the unapproved proposal a feasible
    option materialised; an infeasible option has none and carries the kernel's
    `diagnostic` instead. `status` is the `ScheduleOptionStatus` value: only a
    schedule the kernel returned or a diagnosis it proved yields an option.
    """

    model_config = ConfigDict(frozen=True)

    option_id: uuid.UUID
    profile_id: str
    proposal_id: uuid.UUID | None = None
    status: ScheduleOptionStatus
    impact: ImpactReport
    diagnostic: Diagnostic | None = None


# --- the option record the Registrar approves ------------------------------------


class OptionNotFound(LookupError):
    """No option with that id."""


class OptionNotApprovable(ValueError):
    """The option has no schedule the Registrar can approve."""


class ScheduleOptionRow(Base):
    """One weight-profile option, as the Registrar approves it.

    `impact_report` is the option's own immutable impact report, exactly as the
    solve produced it: approval pins it on the schedule version it creates, so
    the version carries the report the Registrar actually approved rather than
    one recomputed later. `proposal_id` is the unapproved proposal a feasible
    option materialised (an infeasible option has none). The approval columns are
    workflow state, like a proposal's: they record the Registrar's decision and
    the immutable version it produced.
    """

    __tablename__ = "schedule_options"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    profile_id: Mapped[str] = mapped_column(String(128), nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    impact_report: Mapped[dict] = mapped_column(JSON, nullable=False)
    diagnostic: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    schedule_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)


def get_option(session: Session, option_id: uuid.UUID) -> ScheduleOptionRow:
    option = session.get(ScheduleOptionRow, option_id)
    if option is None:
        raise OptionNotFound(str(option_id))
    return option


def record_option(
    session: Session, option: ScheduleOption, *, term_id: str, actor: Actor
) -> ScheduleOptionRow:
    """Store `option` so approval can name it.

    An option already recorded under the same id is left as it is: the id is
    deterministic, so this is the same profile over the same schedule (an
    infeasible profile gets the same id on every comparison of the term).
    """
    existing = session.get(ScheduleOptionRow, option.option_id)
    if existing is not None:
        return existing
    row = ScheduleOptionRow(
        id=option.option_id,
        term_id=term_id,
        profile_id=option.profile_id,
        proposal_id=option.proposal_id,
        status=option.status,
        impact_report=option.impact.model_dump(mode="json"),
        diagnostic=(
            option.diagnostic.model_dump(mode="json")
            if option.diagnostic is not None
            else None
        ),
        created_by=actor.actor_id,
        approved_by=None,
        approved_at=None,
        schedule_version_id=None,
    )
    session.add(row)
    session.flush()
    return row


def option_id_for(term_id: str, profile_id: str, proposal_id: uuid.UUID | None) -> uuid.UUID:
    """The deterministic id of one option (its profile over one term's schedule)."""
    seed = f"{term_id}|{profile_id}|{proposal_id if proposal_id is not None else 'infeasible'}"
    return uuid.uuid5(_OPTION_NAMESPACE, seed)


def generate_options(
    session: Session,
    ib: IBAdapter,
    term_id: str,
    profile_ids: Iterable[str],
    actor: Actor,
    *,
    allow_day_changes_for: Iterable[str] = (),
) -> dict[str, ScheduleOption]:
    """Compare `term_id` under each named weight profile; options keyed by profile id.

    Every profile solves the same pinned inputs (see
    `build_reoptimisation_inputs`): a term with no approved schedule or no
    projection raises there before any solve, and an unknown profile id raises
    `UnknownWeightProfile` before the term is even read. Naming no profile at all
    raises `NoWeightProfilesSelected`: an empty comparison is never reported as
    an empty result. Feasible profiles each create an unapproved proposal;
    infeasible ones are returned in place. Every option is recorded, so the one
    the Registrar approves can be named by id.
    """
    requested = list(dict.fromkeys(profile_ids))
    if not requested:
        raise NoWeightProfilesSelected(
            "an options comparison needs at least one weight profile id"
        )
    profiles_by_id = current_weight_profiles(session)
    profiles = [get_weight_profile(profile_id, profiles_by_id) for profile_id in requested]
    inputs = build_reoptimisation_inputs(
        session, ib, term_id, actor, allow_day_changes_for=allow_day_changes_for
    )
    options = {
        profile.id: generate_option(
            session, inputs, profile, actor, config=inputs.constraint_config
        )
        for profile in profiles
    }
    for option in options.values():
        record_option(session, option, term_id=inputs.term_id, actor=actor)
    _audit_comparison(session, actor, inputs, options)
    return options


def apply_profile(profile: WeightProfile, solve_input: SolveInput) -> SolveInput:
    """`solve_input` as one profile's pass solves it: its weights and its overload rule.

    This is the one place a weight profile is turned into a kernel input. The
    options comparison solves the result and the acceptance replay *measures*
    the same call, so the profile quality a replay reports can only ever
    describe the solve the chain actually ran: the profile's soft-objective
    weights replace the configured ones and `overload_allowed` sets whether a
    contact-hour overload is permitted; the configured on/off and hard/soft
    status still apply.
    """
    return solve_input.model_copy(
        update={
            "weights": objective_weights(profile),
            "allow_overload": allows_overload(profile),
        }
    )


def generate_option(
    session: Session,
    inputs: ReoptimisationInputs,
    profile: WeightProfile,
    actor: Actor,
    *,
    config: ConstraintConfig | None = None,
) -> ScheduleOption:
    """One profile's pass over `inputs`: its option, proposal and impact report.

    The profile's numbers replace the configured soft-objective weights for this
    one pass (`apply_profile`); the configured constraint on/off and hard/soft
    status still apply (`config` defaults to the inputs' pinned configuration).
    Only the kernel's two decided verdicts yield an option - a schedule
    (`FEASIBLE`) or a proved diagnosis (`INFEASIBLE`); anything else (a
    `CANCELLED` solve, or `FEASIBLE` with no schedule) raises
    `OptionSolveInconclusive` instead of being labelled infeasible with no
    diagnosis.
    """
    solve_input = apply_profile(profile, inputs.solve_input)
    if config is None:
        config = inputs.constraint_config
    output = solve(solve_input, config) if config is not None else solve(solve_input)
    if output.status == "FEASIBLE" and output.assignment is not None:
        proposed = proposed_assignment(
            inputs.term_id, inputs.snapshot.id, inputs.reference, output.assignment
        )
        unresolved = [exception for exception in output.exceptions if not exception.resolved]
        impact = compute_impact(
            reference=inputs.reference.placements,
            option=output.assignment,
            students=inputs.students,
            metrics=output.metrics,
            diagnostic=output.diagnostic,
            exceptions=output.exceptions,
            unmet_demand=inputs.unmet_demand,
            section_count=len(proposed.sections),
            rooms=solve_input.rooms,
            building_by_room=inputs.room_buildings,
            grid=solve_input.term,
            drift=output.metrics.drift,
        )
        proposal = create_proposal(
            session,
            inputs.base,
            proposed,
            impact,
            actor,
            status=(
                ProposalStatus.NEEDS_REGISTRAR_DECISION
                if unresolved
                else ProposalStatus.PROPOSED
            ),
        )
        return ScheduleOption(
            option_id=option_id_for(inputs.term_id, profile.id, proposal.id),
            profile_id=profile.id,
            proposal_id=proposal.id,
            status=ScheduleOptionStatus.FEASIBLE,
            impact=impact,
        )

    if output.status != "INFEASIBLE":
        # A cancelled solve (or a FEASIBLE solve with no schedule) is not a
        # diagnosis: labelling it INFEASIBLE would report an option the kernel
        # never proved infeasible, with no diagnostic to show for it.
        raise OptionSolveInconclusive(
            f"weight profile {profile.id!r} solved to {output.status!r}: only a FEASIBLE "
            "schedule or an INFEASIBLE diagnosis yields an option"
        )

    # No schedule for this profile: keep its diagnosis in place, create no proposal.
    impact = ImpactReport.from_solve(
        output.metrics,
        output.diagnostic,
        section_count=len(inputs.reference.sections),
        unresolved_exceptions=[
            exception for exception in output.exceptions if not exception.resolved
        ],
        unmet_demand=inputs.unmet_demand,
    )
    return ScheduleOption(
        option_id=option_id_for(inputs.term_id, profile.id, None),
        profile_id=profile.id,
        proposal_id=None,
        status=ScheduleOptionStatus.INFEASIBLE,
        impact=impact,
        diagnostic=output.diagnostic,
    )


def _audit_comparison(
    session: Session,
    actor: Actor,
    inputs: ReoptimisationInputs,
    options: dict[str, ScheduleOption],
) -> None:
    """Record the comparison run (like a re-optimisation run): who chose what."""
    append_audit(
        session,
        actor=actor,
        action="OPTIONS_GENERATED",
        entity="term",
        entity_id=inputs.term_id,
        before=None,
        after={
            "term_id": inputs.term_id,
            "snapshot_id": str(inputs.snapshot.id),
            "base_version_id": str(inputs.base.id) if inputs.base is not None else None,
            "allow_day_changes_for": list(inputs.solve_input.allow_day_changes_for),
            "constraint_config_version_id": (
                inputs.constraint_config.version_id
                if inputs.constraint_config is not None
                else None
            ),
            "drift_reference_unmeasured": dict(inputs.reference.unmeasured),
            "enrolments_unattributed": inputs.unattributed_enrolments,
            "options": {
                profile_id: {
                    "option_id": str(option.option_id),
                    "proposal_id": (
                        str(option.proposal_id) if option.proposal_id is not None else None
                    ),
                    "status": option.status,
                }
                for profile_id, option in options.items()
            },
        },
    )
    session.commit()
