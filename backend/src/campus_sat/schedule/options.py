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
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.config.weight_profiles import (
    WeightProfile,
    allows_overload,
    get_weight_profile,
    objective_weights,
)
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
from campus_sat.solver.models import Diagnostic

#: Namespace for the deterministic id of one option in a comparison.
_OPTION_NAMESPACE = uuid.UUID("7d3b1c1e-5a0c-4d2e-9a51-2b7c0f0d8e11")


class ScheduleOption(BaseModel):
    """One weight profile's option: its schedule, its impact, or its diagnosis.

    `option_id` identifies the option (the same profile over the same proposal
    always gets the same id). `proposal_id` is the unapproved proposal a feasible
    option materialised; an infeasible option has none and carries the kernel's
    `diagnostic` instead.
    """

    model_config = ConfigDict(frozen=True)

    option_id: uuid.UUID
    profile_id: str
    proposal_id: uuid.UUID | None = None
    status: Literal["FEASIBLE", "INFEASIBLE"]
    impact: ImpactReport
    diagnostic: Diagnostic | None = None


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
    `UnknownWeightProfile` before the term is even read. Feasible profiles each
    create an unapproved proposal; infeasible ones are returned in place.
    """
    profiles = [get_weight_profile(profile_id) for profile_id in dict.fromkeys(profile_ids)]
    inputs = build_reoptimisation_inputs(
        session, ib, term_id, actor, allow_day_changes_for=allow_day_changes_for
    )
    options = {
        profile.id: generate_option(session, inputs, profile, actor) for profile in profiles
    }
    _audit_comparison(session, actor, inputs, options)
    return options


def generate_option(
    session: Session,
    inputs: ReoptimisationInputs,
    profile: WeightProfile,
    actor: Actor,
) -> ScheduleOption:
    """One profile's pass over `inputs`: its option, proposal and impact report."""
    solve_input = inputs.solve_input.model_copy(
        update={
            "weights": objective_weights(profile),
            "allow_overload": allows_overload(profile),
        }
    )
    output = solve(solve_input)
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
            status="FEASIBLE",
            impact=impact,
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
        status="INFEASIBLE",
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
