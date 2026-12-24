"""Approval and export: proposals, the approval gate, and idempotent export.

`create_proposal` stores a versioned proposal `{base, proposed, diff, impact
report, requested by, status}`. `approve` is the only way a `ScheduleVersion`
comes into existence: it refuses a proposal without an impact report (or one
that is not `PROPOSED`) and records the approving Registrar.

`export_schedule` pushes an approved version to PeopleSoft through `IBAdapter`
and returns a persisted `ExportBatch` with one outcome per touched section:

1. **Approval gate.** A schedule version without a recorded approval is refused.
2. **Pre-export re-validation.** Every touched key — the version's sections plus
   the sections PeopleSoft holds for the term — is re-read. If any touched
   section differs from the pinned snapshot (a section an earlier batch of this
   version already applied is allowed to match that applied state instead), the
   batch aborts before writing anything and every touched section is recorded
   `DIVERGED_SKIPPED`.
3. **Idempotent writes.** Each section the version names is written once, keyed
   by `(Term, Course, Section)`. A section an earlier batch of this version
   applied and that still holds the applied values is `ALREADY_APPLIED` and is
   not written again; a failed write is `FAILED` with PeopleSoft's reason and is
   never retried inside the batch.
4. **Removals.** A section PeopleSoft holds but the version omits is never
   auto-deleted when it holds enrollments: it is `PENDING_REMOVAL`, left in
   place for the Registrar. A stale section with no enrollments is removed (when
   the adapter supports `SectionDeletion`) and recorded `APPLIED`. A stale
   section whose record could not be read is `FAILED`, never assumed
   enrollment-free.

Every batch and every transition is audited (`PROPOSAL_CREATED`,
`PROPOSAL_APPROVED`, `EXPORT_RUN`), and every section a batch applied carries its
own ledger row (`PROVISIONAL_EXPORTED` for the term's first approved schedule,
`FINAL_EXPORTED` once a version supersedes one, `SECTION_REMOVED` for a section
the version omits), so one section's whole life is reconstructible from the
ledger (`audit.history`).

`approve_option` is how a re-optimisation option becomes the term's final
schedule: the ordinary `approve` of the option's proposal, pinning the option's
own impact report on the version it creates. `rollback` restores a schedule an
approved version superseded - as a *new* proposal, so it takes the same approve
and export cycle rather than editing anything in place.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from functools import partial
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.history import SECTION_REMOVED_ACTION, record_section_event
from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import Snapshot, utcnow
from campus_sat.export.reconciliation import (
    ExportBatch,
    Outcome,
    parse_section_ref,
    section_ref,
    summarise_outcomes,
)
from campus_sat.ib.adapter import IBAdapter, SectionDeletion, SectionKeyReporting
from campus_sat.ib.contracts import (
    SectionKey,
    SectionRecordDTO,
    SectionWriteDTO,
    SectionWriteResultDTO,
)
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.impact import ImpactReport, compute_impact
from campus_sat.schedule.versions import (
    ExportStage,
    MissingImpactReport,
    ProposalNotApprovable,
    ProposalStatus,
    ScheduleAssignment,
    ScheduleProposal,
    ScheduleVersion,
    ScheduleVersionNotFound,
    diff_assignments,
    export_stage,
    get_proposal,
    get_schedule_version,
    next_schedule_version_number,
)
from campus_sat.snapshots.service import SnapshotPhase, get_snapshot, latest_snapshot_for_term

#: The IB result status that means the write (or removal) took effect.
IB_OK = "OK"

#: One item of an adapter batch call (a section to write, or a key to remove).
_Item = TypeVar("_Item")


class ExportRequiresApproval(ValueError):
    """The schedule version was not produced by approving a proposal."""


class ExportRequiresSnapshot(ValueError):
    """The schedule version has no usable pinned snapshot to re-validate against."""


# --- proposals and approval -----------------------------------------------------


def create_proposal(
    session: Session,
    base: ScheduleVersion | None,
    proposed: ScheduleAssignment,
    impact: ImpactReport | None,
    requested_by: Actor,
    *,
    status: ProposalStatus = ProposalStatus.PROPOSED,
) -> ScheduleProposal:
    """Store a proposed schedule change, diffed against `base` when there is one.

    `impact` is the proposal's impact report; a proposal stored without one is
    kept (so the gap is visible) but can never be approved. When the assignment
    pins no snapshot, the base version's pinned snapshot is inherited.

    `status` is `PROPOSED` (awaiting the Registrar's approval) unless the change
    carries unresolved exceptions: `NEEDS_REGISTRAR_DECISION` keeps such a
    proposal visible for a decision, and `approve` refuses it.
    """
    if base is not None and base.term_id != proposed.term_id:
        raise ValueError(
            f"base version {base.id} is for term {base.term_id!r}, "
            f"the proposal is for {proposed.term_id!r}"
        )
    snapshot_id = proposed.snapshot_id
    if snapshot_id is None and base is not None:
        snapshot_id = base.snapshot_id

    proposal = ScheduleProposal(
        id=uuid.uuid4(),
        term_id=proposed.term_id,
        status=status.value,
        base_version_id=base.id if base is not None else None,
        snapshot_id=snapshot_id,
        proposed=proposed.payload(),
        diff=diff_assignments(base.assignment if base is not None else None, proposed),
        impact_report=impact.model_dump(mode="json") if impact is not None else None,
        requested_by=requested_by.actor_id,
        approved_by=None,
        approved_at=None,
    )
    session.add(proposal)
    session.flush()

    append_audit(
        session,
        actor=requested_by,
        action="PROPOSAL_CREATED",
        entity="schedule_proposal",
        entity_id=str(proposal.id),
        before=None,
        after={
            "term_id": proposal.term_id,
            "status": proposal.status,
            "base_version_id": (
                str(proposal.base_version_id) if proposal.base_version_id is not None else None
            ),
            "snapshot_id": str(snapshot_id) if snapshot_id is not None else None,
            "sections": len(proposed.sections),
            "diff": proposal.diff,
            "has_impact_report": proposal.impact_report is not None,
        },
    )
    session.commit()
    return proposal


def approve(session: Session, proposal_id: uuid.UUID, actor: Actor) -> ScheduleVersion:
    """Approve a proposal: the Registrar's decision becomes an immutable version.

    Refuses (`ProposalNotApprovable`, or `MissingImpactReport` for the specific
    gap) a proposal that is not `PROPOSED`, was already approved, or carries no
    impact report.
    """
    proposal = get_proposal(session, proposal_id)
    if proposal.status == ProposalStatus.APPROVED.value:
        raise ProposalNotApprovable(f"proposal {proposal_id} is already approved")
    if proposal.status != ProposalStatus.PROPOSED.value:
        raise ProposalNotApprovable(
            f"proposal {proposal_id} is {proposal.status}: only a proposed change can be approved"
        )
    if not proposal.impact_report:
        raise MissingImpactReport(
            f"proposal {proposal_id} carries no impact report: approval requires one"
        )

    version = ScheduleVersion(
        id=uuid.uuid4(),
        term_id=proposal.term_id,
        version=next_schedule_version_number(session, proposal.term_id),
        proposal_id=proposal.id,
        base_version_id=proposal.base_version_id,
        snapshot_id=proposal.snapshot_id,
        payload=proposal.proposed,
        impact_report=proposal.impact_report,
        approved_by=actor.actor_id,
        approved_at=utcnow(),
    )
    session.add(version)

    before_status = proposal.status
    proposal.status = ProposalStatus.APPROVED.value
    proposal.approved_by = actor.actor_id
    proposal.approved_at = version.approved_at
    session.flush()

    append_audit(
        session,
        actor=actor,
        action="PROPOSAL_APPROVED",
        entity="schedule_proposal",
        entity_id=str(proposal.id),
        before={"status": before_status},
        after={
            "status": proposal.status,
            "approved_by": actor.actor_id,
            "term_id": version.term_id,
            "schedule_version_id": str(version.id),
            "version": version.version,
            "section_count": len(version.sections),
        },
    )
    session.commit()
    return version


# --- options: the final schedule the Registrar approves ----------------------------


def approve_option(session: Session, option_id: uuid.UUID, actor: Actor) -> ScheduleVersion:
    """Approve one weight-profile option: the Registrar's decision on its schedule.

    Approval is the ordinary `approve` of the option's unapproved proposal - the
    same gate, the same immutable version, the same export path - plus what the
    option adds: the version pins the option's *own* impact report (the report
    the Registrar chose it on), and the option record carries the decision. An
    infeasible option has no schedule to approve (`OptionNotApprovable`); an
    option already approved fails the proposal's own gate
    (`ProposalNotApprovable`).
    """
    # Imported here: `schedule.options` imports this module's `create_proposal`.
    from campus_sat.schedule.options import (
        OptionNotApprovable,
        ScheduleOptionStatus,
        get_option,
    )

    option = get_option(session, option_id)
    if option.status != ScheduleOptionStatus.FEASIBLE.value or option.proposal_id is None:
        raise OptionNotApprovable(
            f"option {option_id} is {option.status}: only a feasible option has a schedule "
            "the Registrar can approve"
        )
    before = {
        "status": option.status,
        "approved_by": option.approved_by,
        "schedule_version_id": option.schedule_version_id,
    }

    version = approve(session, option.proposal_id, actor)
    version.impact_report = option.impact_report
    option.approved_by = actor.actor_id
    option.approved_at = version.approved_at
    option.schedule_version_id = version.id
    append_audit(
        session,
        actor=actor,
        action="OPTION_APPROVED",
        entity="schedule_option",
        entity_id=str(option_id),
        before=before,
        after={
            "option_id": str(option_id),
            "term_id": option.term_id,
            "profile_id": option.profile_id,
            "proposal_id": str(option.proposal_id),
            "schedule_version_id": str(version.id),
            "version": version.version,
            "approved_by": actor.actor_id,
            "section_count": len(version.sections),
            "impact_report": _impact_summary(version.impact_report),
        },
    )
    session.commit()
    return version


# --- rollback: the predecessor's schedule, as a new proposal -----------------------


class RollbackRequiresApproval(ValueError):
    """The schedule version to roll back from was never approved."""


class RollbackHasNoPredecessor(ValueError):
    """The version is the term's first approved schedule: there is nothing to restore."""


class RollbackNotCurrent(ValueError):
    """The term's schedule has moved past this version."""


class RollbackBaseMissing(ValueError):
    """The version names a base version that no longer exists in the ledger."""


def rollback(session: Session, schedule_version_id: uuid.UUID, actor: Actor) -> ScheduleProposal:
    """Propose the schedule `schedule_version_id` superseded, as a new proposal.

    A rollback is never an edit: the new proposal's `proposed` is the predecessor
    version's assignment and its `base` is the version in force, so the Registrar
    approves it and export pushes it exactly as any other change - through the
    approval gate and the idempotent, re-validated export path.

    The proposal pins the freshest frozen picture of the term's PeopleSoft
    sections the ledger holds (the term's latest enrolment-phase snapshot, else
    the version's own), because pre-export re-validation compares PeopleSoft to
    the pinned snapshot: when the schedule in force was exported after that
    picture was taken, the Registrar refreshes it before the rollback exports.

    Raises `RollbackRequiresApproval`, `RollbackHasNoPredecessor`,
    `RollbackBaseMissing` or `RollbackNotCurrent` - and `ScheduleVersionNotFound`
    - before any proposal exists, and the pinned-input errors a term without a
    projection or snapshot raises (`ReoptimisationRequiresProjection`,
    `SnapshotNotFound`).
    """
    # Imported here: `schedule.reexport` imports this module's `create_proposal`.
    from campus_sat.schedule.reexport import latest_approved_version

    version = get_schedule_version(session, schedule_version_id)
    try:
        _require_approved(session, version)
    except ExportRequiresApproval as exc:
        raise RollbackRequiresApproval(str(exc)) from exc
    if version.base_version_id is None:
        raise RollbackHasNoPredecessor(
            f"schedule version {version.id} is the term's first approved schedule: "
            "there is no predecessor to roll back to"
        )
    predecessor = _predecessor(session, version.id, version.base_version_id)
    current = latest_approved_version(session, version.term_id)
    if current is None or current.id != version.id:
        in_force = f"version {current.version} is" if current is not None else "there is none"
        raise RollbackNotCurrent(
            f"schedule version {version.id} is no longer the term's schedule in force "
            f"({in_force}): rolling back from it would revert the change that superseded it"
        )

    snapshot_id = _rollback_snapshot_id(session, version)
    proposed = predecessor.assignment.model_copy(update={"snapshot_id": snapshot_id})
    proposal = create_proposal(
        session, version, proposed, _rollback_impact(session, version, predecessor), actor
    )

    append_audit(
        session,
        actor=actor,
        action="ROLLBACK_PROPOSED",
        entity="schedule_proposal",
        entity_id=str(proposal.id),
        before=None,
        after={
            "term_id": proposal.term_id,
            "proposal_id": str(proposal.id),
            "status": proposal.status,
            "rolled_back_from_version_id": str(version.id),
            "rolled_back_from_version": version.version,
            "restored_version_id": str(predecessor.id),
            "restored_version": predecessor.version,
            "snapshot_id": str(snapshot_id) if snapshot_id is not None else None,
            "section_count": len(proposed.sections),
            "diff": proposal.diff,
            "impact": _impact_summary(proposal.impact_report),
        },
    )
    session.commit()
    return proposal


def _predecessor(
    session: Session, version_id: uuid.UUID, base_version_id: uuid.UUID
) -> ScheduleVersion:
    """The approved schedule a version superseded, or `RollbackBaseMissing`.

    The base version is a stored reference, not the caller's path parameter: a
    base row that is gone is a conflict with what the ledger holds, never an
    "unknown schedule version" blamed on the request.
    """
    try:
        return get_schedule_version(session, base_version_id)
    except ScheduleVersionNotFound as exc:
        raise RollbackBaseMissing(
            f"schedule version {version_id} names base version {base_version_id}, "
            "which is not in the ledger: the schedule it superseded cannot be restored"
        ) from exc


def _rollback_snapshot_id(session: Session, version: ScheduleVersion) -> uuid.UUID | None:
    """The frozen picture of PeopleSoft a rollback is re-validated against.

    The term's latest enrolment-phase snapshot when it has one - the picture of
    PeopleSoft every post-Add/Drop decision reads - else the version's own.
    """
    latest = latest_snapshot_for_term(session, version.term_id, phase=SnapshotPhase.ENROLLMENT)
    return latest.id if latest is not None else version.snapshot_id


def _rollback_impact(
    session: Session, version: ScheduleVersion, predecessor: ScheduleVersion
) -> ImpactReport:
    """What restoring `predecessor`'s placements costs against the schedule in force.

    The diffed half of an impact report: the students, rooms and grid the pinned
    inputs hold, the version in force as the reference and the restored placement
    as the option. No solve runs, so the kernel's metrics stay at zero - a
    rollback restores a placement a solve already produced.
    """
    # Imported here: `schedule.reexport` imports this module's `create_proposal`.
    from campus_sat.schedule.reexport import build_local_inputs, reference_schedule

    inputs = build_local_inputs(session, version.term_id, version.sections)
    return compute_impact(
        reference=reference_schedule(version.sections).placements,
        option=reference_schedule(predecessor.sections).placements,
        students=inputs.students,
        unmet_demand=inputs.unmet_demand,
        section_count=len(predecessor.sections),
        rooms=inputs.solve_input.rooms,
        building_by_room=inputs.room_buildings,
        grid=inputs.solve_input.term,
    )


def _impact_summary(report: dict | None) -> dict:
    """An impact report's headline figures, for a ledger row."""
    report = report or {}
    return {
        "section_count": report.get("section_count"),
        "hard_violations": report.get("hard_violations"),
        "soft_penalty": report.get("soft_penalty"),
        "clashes_created": report.get("clashes_created"),
        "clashes_resolved": report.get("clashes_resolved"),
        "students_affected": report.get("students_affected"),
    }


# --- export ---------------------------------------------------------------------


def export_schedule(
    session: Session,
    ib: IBAdapter,
    schedule_version_id: uuid.UUID,
    actor: Actor,
) -> ExportBatch:
    """Export one approved schedule version to PeopleSoft; return the batch.

    Raises `ScheduleVersionNotFound`, `ExportRequiresApproval` or
    `ExportRequiresSnapshot` (or `SnapshotNotFound` when the pinned snapshot row
    is gone) before touching PeopleSoft at all. A PeopleSoft read that raises
    during pre-export re-validation never escapes as a 500: it is recorded as a
    batch whose every touched section is `FAILED` with the read's error.
    """
    version = get_schedule_version(session, schedule_version_id)
    _require_approved(session, version)
    snapshot = _pinned_snapshot(session, version)

    term_id = version.term_id
    desired = version.sections
    expected = _expected_sections(snapshot, term_id)
    applied_before = _applied_keys(session, version.id)

    try:
        touched = _ordered_keys(set(desired) | set(_people_soft_keys(ib, term_id, expected)))
        current = ib.read_sections(term_id, touched)
    except Exception as exc:  # a broken PeopleSoft read is a recorded batch failure
        return _record_read_failure(session, version, actor, desired, expected, exc)
    stale = [key for key in touched if key not in desired]

    divergence = _divergence(touched, desired, expected, current, applied_before)
    if divergence:
        outcomes = {key: Outcome.DIVERGED_SKIPPED for key in touched}
        reasons = {
            key: divergence.get(
                key, "aborted before any write: another touched section diverged"
            )
            for key in touched
        }
        return _record_batch(
            session, version=version, actor=actor, outcomes=outcomes, reasons=reasons, aborted=True
        )

    outcomes: dict[SectionKey, Outcome] = {}
    reasons: dict[SectionKey, str] = {}

    for key in touched:
        if key in desired and key in applied_before:
            outcomes[key] = Outcome.ALREADY_APPLIED

    to_write = [
        desired[key] for key in touched if key in desired and key not in applied_before
    ]
    if to_write:
        for write, result in _adapter_results(
            partial(ib.write_sections, term_id), to_write, lambda write: write.key
        ):
            if result.status == IB_OK:
                outcomes[write.key] = Outcome.APPLIED
            else:
                outcomes[write.key] = Outcome.FAILED
                reasons[write.key] = result.message or (
                    f"PeopleSoft write failed with status {result.status!r}"
                )

    to_delete: list[SectionKey] = []
    for key in stale:
        record = current.get(key)
        if record is None:
            if key in applied_before:
                outcomes[key] = Outcome.ALREADY_APPLIED
                reasons[key] = "already removed by an earlier batch of this version"
            else:
                # Never assume an unread section is enrollment-free: deleting it
                # is irreversible, so it is reported for the Registrar instead.
                outcomes[key] = Outcome.FAILED
                reasons[key] = (
                    "record not read: cannot confirm the section holds no enrollments"
                )
            continue
        if record.enrolled > 0:
            outcomes[key] = Outcome.PENDING_REMOVAL
            reasons[key] = (
                f"section holds {record.enrolled} enrollments: "
                "removal needs a Registrar decision"
            )
        else:
            to_delete.append(key)
    if to_delete:
        if isinstance(ib, SectionDeletion):
            for key, result in _adapter_results(
                partial(ib.delete_sections, term_id), to_delete, _same_key
            ):
                if result.status == IB_OK:
                    outcomes[key] = Outcome.APPLIED
                    reasons[key] = "removed: absent from this version, holds no enrollments"
                else:
                    outcomes[key] = Outcome.FAILED
                    reasons[key] = result.message or (
                        f"PeopleSoft removal failed with status {result.status!r}"
                    )
        else:
            for key in to_delete:
                outcomes[key] = Outcome.FAILED
                reasons[key] = (
                    "not removed: the adapter cannot delete sections (no SectionDeletion)"
                )

    return _record_batch(
        session, version=version, actor=actor, outcomes=outcomes, reasons=reasons, aborted=False
    )


# --- export internals -------------------------------------------------------------


def _require_approved(session: Session, version: ScheduleVersion) -> None:
    """Refuse a version without a recorded Registrar approval of its proposal."""
    if version.proposal_id is None or version.approved_by is None:
        raise ExportRequiresApproval(
            f"schedule version {version.id} was not produced by approving a proposal"
        )
    proposal = session.get(ScheduleProposal, version.proposal_id)
    if proposal is None or proposal.status != ProposalStatus.APPROVED.value:
        raise ExportRequiresApproval(
            f"schedule version {version.id} carries no approved proposal record"
        )


def _pinned_snapshot(session: Session, version: ScheduleVersion) -> Snapshot:
    if version.snapshot_id is None:
        raise ExportRequiresSnapshot(
            f"schedule version {version.id} pins no snapshot: PeopleSoft cannot be re-validated"
        )
    snapshot = get_snapshot(session, version.snapshot_id)
    if snapshot.term_id != version.term_id:
        raise ExportRequiresSnapshot(
            f"schedule version {version.id} is for {version.term_id!r} but its pinned snapshot "
            f"{snapshot.id} is for {snapshot.term_id!r}"
        )
    return snapshot


def _expected_sections(
    snapshot: Snapshot, term_id: str
) -> dict[SectionKey, SectionRecordDTO]:
    """The pinned snapshot's expected PeopleSoft record for every section of `term_id`."""
    records: dict[SectionKey, SectionRecordDTO] = {}
    for row in (snapshot.raw_payloads or {}).get("sections") or []:
        if row.get("term_id") != term_id:
            continue
        key = SectionKey(
            term_id=term_id, course_id=row["course_id"], section=row["section"]
        )
        records[key] = SectionRecordDTO(
            key=key,
            capacity=int(row.get("capacity") or 0),
            faculty_id=row.get("faculty_id"),
            room_id=row.get("room_id"),
            meeting_times=list(row.get("meeting_times") or []),
            enrolled=int(row.get("enrolled") or 0),
        )
    return records


def _people_soft_keys(
    ib: IBAdapter, term_id: str, expected: dict[SectionKey, SectionRecordDTO]
) -> list[SectionKey]:
    """The keys PeopleSoft holds for the term now.

    An adapter that can list sections is asked directly (so a section created
    outside campus-sat is seen and re-validated); otherwise the pinned snapshot's
    sections stand in for what PeopleSoft holds.
    """
    if isinstance(ib, SectionKeyReporting):
        return list(ib.section_keys(term_id))
    return list(expected)


def _ordered_keys(keys: set[SectionKey]) -> list[SectionKey]:
    return sorted(keys, key=lambda key: (key.term_id, key.course_id, key.section))


def _state(record: SectionRecordDTO | None) -> tuple | None:
    """The schedule-relevant state of a PeopleSoft section record.

    Everything an export writes and nothing else: `enrolled` is not part of the
    schedule state. Enrollment is not something the schedule asserts, and a
    stale section that holds enrollments is handled by the `PENDING_REMOVAL`
    rule, never by divergence.
    """
    if record is None:
        return None
    return (record.capacity, record.faculty_id, record.room_id, tuple(record.meeting_times))


def _write_state(write: SectionWriteDTO) -> tuple:
    return (write.capacity, write.faculty_id, write.room_id, tuple(write.meeting_times))


def _unchanged(
    current: SectionRecordDTO | None, expected: SectionRecordDTO | None
) -> bool:
    return _state(current) == _state(expected)


def _matches_write(record: SectionRecordDTO | None, write: SectionWriteDTO) -> bool:
    return record is not None and _state(record) == _write_state(write)


def _applied_keys(session: Session, schedule_version_id: uuid.UUID) -> set[SectionKey]:
    """Sections an earlier batch of this schedule version already applied.

    Both writes and removals count: a stale section an earlier batch removed must
    not be re-validated as if the snapshot still expected it to be there.
    """
    batches = session.scalars(
        select(ExportBatch).where(ExportBatch.schedule_version_id == schedule_version_id)
    )
    applied: set[SectionKey] = set()
    for batch in batches:
        for ref, outcome in (batch.outcomes or {}).items():
            if outcome == Outcome.APPLIED.value:
                applied.add(parse_section_ref(ref))
    return applied


def _divergence(
    touched: list[SectionKey],
    desired: dict[SectionKey, SectionWriteDTO],
    expected: dict[SectionKey, SectionRecordDTO],
    current: dict[SectionKey, SectionRecordDTO],
    applied_before: set[SectionKey],
) -> dict[SectionKey, str]:
    """Every touched section that no longer matches what export expects to find.

    A section this version already applied is expected to hold the applied
    values; every other touched section is expected to still match the pinned
    snapshot (or still be absent, as the snapshot says). A stale section this
    version already removed is expected to be absent: its own removal is what
    is being observed, not divergence.
    """
    divergent: dict[SectionKey, str] = {}
    for key in touched:
        record = current.get(key)
        if key in desired:
            if key in applied_before:
                if not _matches_write(record, desired[key]):
                    divergent[key] = (
                        "PeopleSoft changed after this version applied the section"
                    )
            elif not _unchanged(record, expected.get(key)):
                divergent[key] = "PeopleSoft differs from the pinned snapshot"
        elif key in applied_before and record is None:
            continue
        elif not _unchanged(record, expected.get(key)):
            divergent[key] = (
                "PeopleSoft section absent from this schedule differs from the pinned snapshot"
            )
    return divergent


def _same_key(key: SectionKey) -> SectionKey:
    return key


def _adapter_results(
    call: Callable[[list[_Item]], list[SectionWriteResultDTO]],
    items: list[_Item],
    key_of: Callable[[_Item], SectionKey],
) -> list[tuple[_Item, SectionWriteResultDTO]]:
    """Normalise one adapter batch call into one result per item.

    An adapter exception fails every item in the batch with the error message;
    an item the adapter returned no result for fails with "PeopleSoft returned
    no result". A broken call is reported per section, never lost.
    """
    try:
        results = call(items)
    except Exception as exc:  # a broken call is reported per section, never lost
        message = f"{type(exc).__name__}: {exc}"
        results = [
            SectionWriteResultDTO(key=key_of(item), status="ERROR", message=message)
            for item in items
        ]
    by_key = {result.key: result for result in results}
    return [
        (
            item,
            by_key.get(key_of(item))
            or SectionWriteResultDTO(
                key=key_of(item), status="ERROR", message="PeopleSoft returned no result"
            ),
        )
        for item in items
    ]


def _record_read_failure(
    session: Session,
    version: ScheduleVersion,
    actor: Actor,
    desired: dict[SectionKey, SectionWriteDTO],
    expected: dict[SectionKey, SectionRecordDTO],
    exc: Exception,
) -> ExportBatch:
    """Record a pre-export read that raised, as a failed batch the Registrar can read.

    A `section_keys`/`read_sections` call that raises is a failed re-validation,
    not an unhandled 500: nothing was written, every touched section is `FAILED`
    with the read's error, and the batch's `EXPORT_RUN` audit row carries the
    same reason, so the abort is reconstructible from the ledger.
    """
    reason = f"PeopleSoft read failed: {type(exc).__name__}: {exc}"
    keys = _ordered_keys(set(desired) | set(expected))
    return _record_batch(
        session,
        version=version,
        actor=actor,
        outcomes={key: Outcome.FAILED for key in keys},
        reasons={key: reason for key in keys},
        aborted=False,
        failure_reason=reason,
    )


def _record_batch(
    session: Session,
    *,
    version: ScheduleVersion,
    actor: Actor,
    outcomes: dict[SectionKey, Outcome],
    reasons: dict[SectionKey, str],
    aborted: bool,
    failure_reason: str | None = None,
) -> ExportBatch:
    """Persist one export batch, its section rows and its `EXPORT_RUN` audit entry."""
    batch = ExportBatch(
        id=uuid.uuid4(),
        schedule_version_id=version.id,
        term_id=version.term_id,
        approver=version.approved_by or "",
        run_by=actor.actor_id,
        aborted_divergence=aborted,
        outcomes={
            section_ref(key): outcome.value for key, outcome in outcomes.items()
        },
        reasons={section_ref(key): reason for key, reason in reasons.items()},
    )
    session.add(batch)
    session.flush()
    _record_section_exports(session, version=version, batch=batch, actor=actor, outcomes=outcomes)

    append_audit(
        session,
        actor=actor,
        action="EXPORT_RUN",
        entity="export_batch",
        entity_id=str(batch.id),
        before=None,
        after={
            "export_batch_id": str(batch.id),
            "schedule_version_id": str(version.id),
            "term_id": version.term_id,
            "snapshot_id": (
                str(version.snapshot_id) if version.snapshot_id is not None else None
            ),
            "approver": version.approved_by,
            "run_by": actor.actor_id,
            "aborted_for_divergence": aborted,
            "failure_reason": failure_reason,
            "summary": summarise_outcomes(batch.outcomes),
            "outcomes": dict(batch.outcomes),
        },
    )
    session.commit()
    return batch


def _record_section_exports(
    session: Session,
    *,
    version: ScheduleVersion,
    batch: ExportBatch,
    actor: Actor,
    outcomes: dict[SectionKey, Outcome],
) -> None:
    """One ledger row per section this batch applied, so each has a history chain.

    Only a section the batch `APPLIED` (or found `ALREADY_APPLIED`) reached
    PeopleSoft, so only those get a row of their own: a failed or diverged
    section is in the batch's `EXPORT_RUN` row and never claims to have been
    exported. The action names the stage: the term's first approved schedule
    exports `PROVISIONAL_EXPORTED`, one that supersedes it `FINAL_EXPORTED`; a
    section the version omits is `SECTION_REMOVED`, not exported.
    """
    stage: ExportStage = export_stage(version)
    desired = version.sections
    for key in _ordered_keys(set(outcomes)):
        outcome = outcomes[key]
        if outcome not in (Outcome.APPLIED, Outcome.ALREADY_APPLIED):
            continue
        write = desired.get(key)
        record_section_event(
            session,
            actor=actor,
            action=(
                f"{stage.value}_EXPORTED" if write is not None else SECTION_REMOVED_ACTION
            ),
            key=key,
            before=None,
            after={
                "term_id": version.term_id,
                "stage": stage.value,
                "schedule_version_id": str(version.id),
                "version": version.version,
                "export_batch_id": str(batch.id),
                "outcome": outcome.value,
                "snapshot_id": (
                    str(version.snapshot_id) if version.snapshot_id is not None else None
                ),
                "capacity": write.capacity if write is not None else None,
                "faculty_id": write.faculty_id if write is not None else None,
                "room_id": write.room_id if write is not None else None,
                "meeting_times": list(write.meeting_times) if write is not None else [],
            },
        )
