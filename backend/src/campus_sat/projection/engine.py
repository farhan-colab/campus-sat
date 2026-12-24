"""Tiered per-course section projection: the engine, its versions and overrides.

A projection reads one frozen snapshot (never live IB) plus one published setup
version, and is stored as an immutable `ProjectionVersion` pinning both ids. It
is per course, not load-aware: a student may count as demand for several
courses in the same term.

Section math (PRD §7.3), per course:
    sections = min(ceil(tier_weighted_demand / section_capacity), instructor_capacity)
    unmet    = demand that `sections * section_capacity` seats cannot serve,
               allocated tier by tier, highest priority first.

The instructor cap is the `section_ceiling` constraint, and it is configuration:
the projection reads the published constraint definition. Hard (the default)
caps projected sections exactly as above; soft tolls every section above the
cap at the configured weight (sections then follow demand); disabled (or `off`)
does not apply the ceiling at all. `assumptions["section_ceiling"]` records,
per course, what the configured ceiling did.

Overrides never edit a version in place: each one appends a new
`ProjectionVersion` referencing the previous one, and is audited.

Every projected section is also recorded in the audit ledger under its own
canonical reference (`audit.history`): the projection is where a section's
history starts, and the sections an override adds or drops are what a reader of
that history needs to see.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from campus_sat.audit.history import record_section_event
from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import (
    DEFAULT_HARD_SOFT_WEIGHT,
    ConstraintConfig,
    default_constraints,
)
from campus_sat.db.models import ProjectionVersion, SetupVersion, Snapshot
from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    RequirementProgressDTO,
    SectionKey,
    StudentDTO,
)
from campus_sat.projection.tiers import (
    TIER_ORDER,
    Tier,
    demand_tier,
    evaluate_eligibility,
    skipped_gates,
)
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.versions import section_key
from campus_sat.timeutil import iso_utc

#: Seats per section used when the caller supplies no target for a course.
#: Phase 1 has no published section-capacity configuration yet (Task 10 adds
#: it), so this is the documented default the request can override per course.
DEFAULT_SECTION_CAPACITY = 30

#: How the configured `section_ceiling` constraint applies: enforced hard (the
#: default), a priced soft violation, or not applied at all.
CEILING_HARD = "hard"
CEILING_SOFT = "soft"
CEILING_OFF = "off"


def _section_ceiling_policy(
    config: ConstraintConfig | None,
) -> tuple[str, bool, str, float]:
    """The `(mode, enabled, kind, weight)` the `section_ceiling` constraint configures.

    No pinned configuration (or one that leaves the key out) reads the frozen
    default taxonomy's hard ceiling, so a projection with no published
    configuration behaves exactly as Phase 1 always did. A taxonomy that somehow
    carries no `section_ceiling` entry at all still reads the hard default ceiling
    rather than raising: the ceiling is never silently switched off.
    """
    definition = config.definition("section_ceiling") if config is not None else None
    if definition is None:
        definition = next(
            (entry for entry in default_constraints() if entry.key == "section_ceiling"),
            None,
        )
    if definition is None:  # pragma: no cover - the frozen taxonomy always carries the key
        return CEILING_HARD, True, "hard", DEFAULT_HARD_SOFT_WEIGHT
    if not definition.enabled:
        mode = CEILING_OFF
    elif definition.kind == "soft":
        mode = CEILING_SOFT
    else:
        mode = CEILING_HARD
    return mode, definition.enabled, definition.kind, float(definition.weight)


class ProjectionVersionNotFound(LookupError):
    pass


class ProjectionCourseNotFound(LookupError):
    pass


# --- the pure calculation ------------------------------------------------------


@dataclass(frozen=True)
class ProjectedCourse:
    """One course's projected sections, demand by tier, and what stays unmet."""

    course_id: str
    sections: int
    students_by_tier: dict[Tier, int]
    instructor_cap_applied: bool
    unmet_by_tier: dict[Tier, int]
    assumptions_id: str
    overridden: bool = False
    #: Gates the snapshot/setup gave nothing to evaluate: gate -> why.
    gates_skipped: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectionResult:
    """Every projected course of one term, plus the assumptions behind them."""

    courses: dict[str, ProjectedCourse]
    assumptions: dict = field(default_factory=dict)


def required_sections(demand: int, section_capacity: int) -> int:
    """Sections needed to seat `demand` at `section_capacity` seats each."""
    if demand <= 0:
        return 0
    if section_capacity < 1:
        raise ValueError(f"section_capacity must be at least 1, got {section_capacity}")
    return math.ceil(demand / section_capacity)


def tier_weighted_demand(students_by_tier: dict[Tier, int]) -> int:
    """Demand in student seats.

    Phase 1 has no historical take-rate data, so every tier counts at full
    weight for required courses (PRD §7.3 discounts electives only, and only
    with take-rate data).
    """
    return sum(students_by_tier.values())


def unmet_by_tier(students_by_tier: dict[Tier, int], seats: int) -> dict[Tier, int]:
    """Seats go to the highest-priority tier first; the rest is unmet."""
    unmet: dict[Tier, int] = {}
    remaining = max(seats, 0)
    for tier in TIER_ORDER:
        demand = students_by_tier.get(tier, 0)
        if not demand:
            continue
        served = min(demand, remaining)
        unmet[tier] = demand - served
        remaining -= served
    return unmet


def qualified_faculty_counts(setup: SetupVersion) -> dict[str, int]:
    """Sections a course can staff: how many faculty are qualified to teach it.

    One faculty member counts once per distinct qualified course, matching the
    solve input's faculty dedupe (`solver.job_runner._faculty`: a duplicate id
    uses the first setup entry). Duplicate setup entries or repeated courses
    must not inflate the ceiling above the instructors the solver can actually
    assign.

    The instructor cap is the configurable `section_ceiling` constraint (PRD
    §7.3): hard, never project a section no qualified instructor can take;
    soft, price the sections above the cap; disabled, do not cap at all. Phase
    1 bounds it by the qualified faculty count from the pinned setup master
    data; contact-hour weighing arrives with the configurable constraint set.
    """
    counts: dict[str, int] = defaultdict(int)
    seen: set[str] = set()
    for entry in setup.payload.get("faculty") or []:
        faculty_id = entry.get("id")
        if faculty_id in seen:
            continue
        seen.add(faculty_id)
        for course_id in dict.fromkeys(entry.get("courses") or []):
            counts[course_id] += 1
    return dict(counts)


def _snapshot_rows(snapshot: Snapshot, dataset: str) -> list[dict]:
    return list((snapshot.raw_payloads or {}).get(dataset) or [])


def _assumptions_id(course_id: str, snapshot_id: str, setup_version_id: str, entry: dict) -> str:
    """A stable id for one course's assumption set (the same inputs, same id)."""
    canonical = json.dumps(
        {
            "course_id": course_id,
            "snapshot_id": snapshot_id,
            "setup_version_id": setup_version_id,
            "assumptions": entry,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _capacity_assumption(
    course_id: str,
    requested: dict[str, int],
    derived: int,
    derived_source: str,
) -> tuple[dict, int]:
    """The capacity used and where it came from: the request wins, else derived."""
    if course_id in requested:
        value = int(requested[course_id])
        return {"value": value, "source": "request"}, value
    return {"value": derived, "source": derived_source}, derived


def project(
    snapshot: Snapshot,
    setup: SetupVersion,
    instructor_capacity: dict[str, int] | None = None,
    section_capacity: dict[str, int] | None = None,
    config: ConstraintConfig | None = None,
) -> ProjectionResult:
    """Project sections per course offered in `snapshot`, under `setup`'s rules.

    `instructor_capacity` and `section_capacity` are the Registrar's per-course
    assumptions; a course named in neither falls back to the qualified-faculty
    ceiling and `DEFAULT_SECTION_CAPACITY`. Every student each gate rejected is
    recorded in the assumptions payload, and every gate that could not be
    evaluated at all (absent course level/prerequisites, absent unit-cap band,
    absent study plan) is disclosed in `gates_skipped`, per course.

    `config` is the published constraint configuration the projection reads:
    the `section_ceiling` constraint's kind, enabled flag and weight govern the
    instructor-cap ceiling (`None` reads the frozen default taxonomy, whose hard
    ceiling is exactly the Phase 1 behaviour). The constraint carries no
    parameters the ceiling reads (they are recorded and validated, not consumed):
    what a ceiling does is `kind` and `enabled`, and what an excess costs is
    `weight`. A disabled ceiling applies no cap at all, and a per-request
    `instructor_capacity` assumption it therefore did not use is recorded as
    ignored (`assumptions["section_ceiling"][course_id]["ignored_assumption"]`),
    never dropped in silence.
    """
    instructor_capacity = dict(instructor_capacity or {})
    section_capacity = dict(section_capacity or {})
    ceiling_mode, ceiling_enabled, ceiling_kind, ceiling_weight = _section_ceiling_policy(
        config
    )

    students = [StudentDTO.model_validate(row) for row in _snapshot_rows(snapshot, "students")]
    offerings = [
        CourseOfferingDTO.model_validate(row)
        for row in _snapshot_rows(snapshot, "course_offerings")
    ]
    progress_by_student: dict[str, list[RequirementProgressDTO]] = defaultdict(list)
    for row in _snapshot_rows(snapshot, "requirement_progress"):
        progress = RequirementProgressDTO.model_validate(row)
        progress_by_student[progress.student_id].append(progress)
    qualified = qualified_faculty_counts(setup)

    snapshot_id = str(snapshot.id)
    setup_version_id = str(setup.id)
    courses: dict[str, ProjectedCourse] = {}
    eligibility: dict[str, dict] = {}
    instructor_assumptions: dict[str, dict] = {}
    section_assumptions: dict[str, dict] = {}
    ceiling_assumptions: dict[str, dict] = {}

    for course in offerings:
        students_by_tier: dict[Tier, int] = {}
        rejected: list[dict] = []
        skipped = skipped_gates(course, setup, students)
        for student in students:
            progress = progress_by_student.get(student.student_id, [])
            decision = evaluate_eligibility(student, course, progress, setup)
            if not decision.eligible:
                rejected.append(decision.to_assumption())
                continue
            tier = demand_tier(student, course, progress, setup)
            assert tier is not None, "an eligible student always has a demand tier"
            students_by_tier[tier] = students_by_tier.get(tier, 0) + 1

        instructor_assumption, instructor_cap = _capacity_assumption(
            course.course_id,
            instructor_capacity,
            qualified.get(course.course_id, 0),
            "qualified_faculty",
        )
        section_assumption, seats_per_section = _capacity_assumption(
            course.course_id, section_capacity, DEFAULT_SECTION_CAPACITY, "default"
        )
        demand = tier_weighted_demand(students_by_tier)
        needed = required_sections(demand, seats_per_section)
        excess = max(needed - instructor_cap, 0)
        if ceiling_mode == CEILING_HARD:
            # The configured ceiling is enforced: never project a section no
            # qualified instructor can take (PRD §7.3).
            sections = min(needed, instructor_cap)
            blocked = excess
            penalty = 0.0
        elif ceiling_mode == CEILING_SOFT:
            # Configured soft: the ceiling is a priced violation, so demand is
            # projected in full and every section above the cap is tolled.
            sections = needed
            blocked = 0
            penalty = ceiling_weight * excess
        else:
            # Disabled: no instructor-cap ceiling applies at all.
            sections = needed
            blocked = 0
            penalty = 0.0
        unmet = unmet_by_tier(students_by_tier, sections * seats_per_section)

        ceiling_entry = {
            "mode": ceiling_mode,
            "kind": ceiling_kind,
            "enabled": ceiling_enabled,
            "weight": ceiling_weight,
            "cap": instructor_cap,
            "cap_source": instructor_assumption["source"],
            # A disabled ceiling caps nothing, so an explicit per-request
            # instructor capacity is recorded as an ignored assumption.
            "ignored_assumption": (
                "instructor_capacity"
                if ceiling_mode == CEILING_OFF and course.course_id in instructor_capacity
                else None
            ),
            "sections_needed": needed,
            "sections_projected": sections,
            "excess_sections": excess,
            "blocked_sections": blocked,
            "penalty": penalty,
        }
        assumptions_entry = {
            "section_capacity": section_assumption,
            "instructor_capacity": instructor_assumption,
            "section_ceiling": ceiling_entry,
            "tier_weighted_demand": demand,
            "eligible": sum(students_by_tier.values()),
            "rejected": rejected,
            "gates_skipped": skipped,
        }
        assumptions_id = _assumptions_id(
            course.course_id, snapshot_id, setup_version_id, assumptions_entry
        )
        courses[course.course_id] = ProjectedCourse(
            course_id=course.course_id,
            sections=sections,
            students_by_tier=students_by_tier,
            instructor_cap_applied=sections < needed,
            unmet_by_tier=unmet,
            assumptions_id=assumptions_id,
            gates_skipped=skipped,
        )
        instructor_assumptions[course.course_id] = instructor_assumption
        section_assumptions[course.course_id] = section_assumption
        ceiling_assumptions[course.course_id] = ceiling_entry
        eligibility[course.course_id] = {
            "eligible": assumptions_entry["eligible"],
            "rejected": rejected,
            "gates_skipped": skipped,
        }

    return ProjectionResult(
        courses=courses,
        assumptions={
            "snapshot_id": snapshot_id,
            "setup_version_id": setup_version_id,
            "source_gaps": list(snapshot.source_gaps or []),
            "section_capacity_default": DEFAULT_SECTION_CAPACITY,
            "constraint_config_version_id": (
                config.version_id if config is not None else None
            ),
            "section_ceiling_constraint": {
                "key": "section_ceiling",
                "kind": ceiling_kind,
                "enabled": ceiling_enabled,
                "weight": ceiling_weight,
                "mode": ceiling_mode,
            },
            "section_ceiling": ceiling_assumptions,
            "instructor_capacity": instructor_assumptions,
            "section_capacity": section_assumptions,
            "eligibility": eligibility,
        },
    )


# --- views ---------------------------------------------------------------------


class ProjectionCourseView(BaseModel):
    course_id: str
    sections: int
    students_by_tier: dict[Tier, int]
    instructor_cap_applied: bool
    unmet_by_tier: dict[Tier, int]
    assumptions_id: str
    overridden: bool = False
    #: Gates that were never evaluated (absent snapshot/setup data), gate -> why.
    gates_skipped: dict[str, str] = Field(default_factory=dict)


class ProjectionVersionView(BaseModel):
    """One projection version, exactly as it was frozen."""

    projection_version_id: uuid.UUID
    term_id: str
    version: int
    snapshot_id: uuid.UUID
    setup_version_id: uuid.UUID
    previous_version_id: uuid.UUID | None
    created_at: str
    created_by: str
    override: dict | None
    courses: dict[str, ProjectionCourseView]
    assumptions: dict


class CreateProjectionResult(BaseModel):
    """The API answer to "project this term": the new version and its courses."""

    projection_version_id: uuid.UUID
    term_id: str
    version: int
    snapshot_id: uuid.UUID
    setup_version_id: uuid.UUID
    courses: list[ProjectionCourseView]
    assumptions: dict


class OverrideResult(BaseModel):
    projection_version_id_new: uuid.UUID


def _course_payload(course: ProjectedCourse) -> dict:
    return {
        "course_id": course.course_id,
        "sections": course.sections,
        "students_by_tier": {
            tier.value: course.students_by_tier[tier]
            for tier in TIER_ORDER
            if tier in course.students_by_tier
        },
        "instructor_cap_applied": course.instructor_cap_applied,
        "unmet_by_tier": {
            tier.value: course.unmet_by_tier[tier]
            for tier in TIER_ORDER
            if tier in course.unmet_by_tier
        },
        "assumptions_id": course.assumptions_id,
        "overridden": course.overridden,
        "gates_skipped": dict(course.gates_skipped),
    }


def _version_payload(result: ProjectionResult) -> dict:
    courses = {
        course_id: _course_payload(course) for course_id, course in result.courses.items()
    }
    return {"courses": courses, "assumptions": result.assumptions}


# --- persistence: versions and overrides ---------------------------------------


def projected_sections(term_id: str, course_id: str, sections: int) -> list[SectionKey]:
    """The `(Term, Course, Section)` keys a course's `sections` projected sections name.

    Phase 1 numbers a course's sections `001`, `002`, ... in order, which is the
    numbering the solve and the export write to PeopleSoft.
    """
    return [section_key(term_id, course_id, f"{index:03d}") for index in range(1, sections + 1)]


def get_projection_version(session: Session, projection_version_id: uuid.UUID) -> ProjectionVersion:
    version = session.get(ProjectionVersion, projection_version_id)
    if version is None:
        raise ProjectionVersionNotFound(str(projection_version_id))
    return version


def _next_version(session: Session, term_id: str) -> int:
    latest = session.scalar(
        select(func.max(ProjectionVersion.version)).where(ProjectionVersion.term_id == term_id)
    )
    return (latest or 0) + 1


def create_projection_version(
    session: Session,
    *,
    term_id: str,
    snapshot: Snapshot,
    setup: SetupVersion,
    result: ProjectionResult,
    actor: Actor,
) -> ProjectionVersion:
    """Freeze `result` as the term's next immutable projection version."""
    version = ProjectionVersion(
        id=uuid.uuid4(),
        term_id=term_id,
        version=_next_version(session, term_id),
        snapshot_id=snapshot.id,
        setup_version_id=setup.id,
        previous_version_id=None,
        payload=_version_payload(result),
        reason=None,
        created_by=actor.actor_id,
    )
    session.add(version)
    session.flush()
    _record_projected_sections(session, actor, version, result, snapshot, setup)

    append_audit(
        session,
        actor=actor,
        action="PROJECTION_CREATED",
        entity="projection",
        entity_id=str(version.id),
        before=None,
        after={
            "term_id": term_id,
            "snapshot_id": str(snapshot.id),
            "setup_version_id": str(setup.id),
            # The constraint configuration the projection read, alongside the
            # snapshot and setup it pinned: the ceiling's kind/enabled/weight.
            "constraint_config_version_id": (
                (result.assumptions or {}).get("constraint_config_version_id")
            ),
            "courses": {course_id: course.sections for course_id, course in result.courses.items()},
        },
    )
    session.commit()
    return version


def _record_projected_sections(
    session: Session,
    actor: Actor,
    version: ProjectionVersion,
    result: ProjectionResult,
    snapshot: Snapshot,
    setup: SetupVersion,
) -> None:
    """One ledger row per projected section: where that section's history starts.

    Written before the projection's own row, so the summary is the last word on
    the version and a section's chain reads PROJECTED first.
    """
    for course_id in sorted(result.courses):
        course = result.courses[course_id]
        for key in projected_sections(version.term_id, course_id, course.sections):
            record_section_event(
                session,
                actor=actor,
                action="PROJECTED",
                key=key,
                before=None,
                after={
                    "term_id": version.term_id,
                    "projection_version_id": str(version.id),
                    "version": version.version,
                    "course_id": key.course_id,
                    "section": key.section,
                    "sections": course.sections,
                    "students_by_tier": {
                        tier.value: course.students_by_tier[tier]
                        for tier in TIER_ORDER
                        if tier in course.students_by_tier
                    },
                    "snapshot_id": str(snapshot.id),
                    "setup_version_id": str(setup.id),
                },
            )


def _override_instructor_cap_applied(
    course_id: str, assumptions: dict, sections: int
) -> bool:
    """Whether the hard instructor cap shapes an overridden section count.

    `instructor_cap_applied` is `sections < needed` for a projection the cap
    held below demand; an override can also raise the count above the
    qualified-instructor ceiling, which is the cap being reached from above.
    Soft and off ceilings never cap, so their flag stays False.
    """
    ceiling = (assumptions.get("section_ceiling") or {}).get(course_id) or {}
    if ceiling.get("mode", CEILING_HARD) != CEILING_HARD:
        return False
    needed = int(ceiling.get("sections_needed") or 0)
    cap = ceiling.get("cap")
    if cap is None:
        cap = ((assumptions.get("instructor_capacity") or {}).get(course_id) or {}).get("value")
    return sections < needed or sections > int(cap or 0)


def override_projection(
    session: Session,
    projection_version_id: uuid.UUID,
    course_id: str,
    sections: int,
    reason: str,
    actor: Actor,
) -> ProjectionVersion:
    """Pin `sections` for one course, as a new version referencing the old one.

    The Registrar's reason is required and audited. Demand stays what the
    projection found; the unmet figures are re-derived from the pinned number of
    sections, so a new version never carries stale unmet numbers, and
    `instructor_cap_applied` is recomputed for the overridden count.
    """
    if sections < 0:
        raise ValueError(f"sections cannot be negative, got {sections}")
    source = get_projection_version(session, projection_version_id)
    payload = copy.deepcopy(source.payload)
    course = (payload.get("courses") or {}).get(course_id)
    if course is None:
        raise ProjectionCourseNotFound(
            f"course {course_id!r} is not in projection {projection_version_id}"
        )

    previous_sections = course["sections"]
    course["sections"] = sections
    course["overridden"] = True
    course["instructor_cap_applied"] = _override_instructor_cap_applied(
        course_id, payload.get("assumptions") or {}, sections
    )
    capacity = (
        ((payload.get("assumptions") or {}).get("section_capacity") or {}).get(course_id) or {}
    )
    seats_per_section = int(capacity.get("value") or DEFAULT_SECTION_CAPACITY)
    demand_by_tier = {Tier(tier): count for tier, count in course["students_by_tier"].items()}
    course["unmet_by_tier"] = {
        tier.value: count
        for tier, count in unmet_by_tier(demand_by_tier, sections * seats_per_section).items()
    }
    payload["override"] = {
        "course_id": course_id,
        "sections": sections,
        "previous_sections": previous_sections,
        "reason": reason,
    }

    version = ProjectionVersion(
        id=uuid.uuid4(),
        term_id=source.term_id,
        version=_next_version(session, source.term_id),
        snapshot_id=source.snapshot_id,
        setup_version_id=source.setup_version_id,
        previous_version_id=source.id,
        payload=payload,
        reason=reason,
        created_by=actor.actor_id,
    )
    session.add(version)
    session.flush()
    _record_overridden_sections(session, actor, version, course_id, previous_sections, sections)

    append_audit(
        session,
        actor=actor,
        action="PROJECTION_OVERRIDDEN",
        entity="projection",
        entity_id=str(source.id),
        before={"sections": previous_sections},
        after={
            "projection_version_id": str(version.id),
            "sections": sections,
            "reason": reason,
        },
    )
    session.commit()
    return version


def _record_overridden_sections(
    session: Session,
    actor: Actor,
    version: ProjectionVersion,
    course_id: str,
    previous_sections: int,
    sections: int,
) -> None:
    """One ledger row per section this override adds or drops for the course.

    A course's projected sections are a range (`001` .. count): an override that
    raises the count adds the sections above the old count, one that lowers it
    drops the sections above the new one. Written before the override's own row.
    """
    before = projected_sections(version.term_id, course_id, previous_sections)
    after = projected_sections(version.term_id, course_id, sections)
    changes = [(key, "added") for key in after if key not in before]
    changes += [(key, "removed") for key in before if key not in after]
    for key, change in changes:
        record_section_event(
            session,
            actor=actor,
            action="PROJECTION_OVERRIDDEN",
            key=key,
            before={"sections": previous_sections},
            after={
                "term_id": version.term_id,
                "projection_version_id": str(version.id),
                "version": version.version,
                "course_id": course_id,
                "section": key.section,
                "change": change,
                "sections": sections,
                "previous_sections": previous_sections,
                "reason": version.reason,
            },
        )


def to_version_view(version: ProjectionVersion) -> ProjectionVersionView:
    payload = version.payload or {}
    return ProjectionVersionView(
        projection_version_id=version.id,
        term_id=version.term_id,
        version=version.version,
        snapshot_id=version.snapshot_id,
        setup_version_id=version.setup_version_id,
        previous_version_id=version.previous_version_id,
        created_at=iso_utc(version.created_at),
        created_by=version.created_by,
        override=payload.get("override"),
        courses={
            course_id: ProjectionCourseView.model_validate(course)
            for course_id, course in (payload.get("courses") or {}).items()
        },
        assumptions=payload.get("assumptions") or {},
    )


def to_create_result(version: ProjectionVersion) -> CreateProjectionResult:
    payload = version.payload or {}
    return CreateProjectionResult(
        projection_version_id=version.id,
        term_id=version.term_id,
        version=version.version,
        snapshot_id=version.snapshot_id,
        setup_version_id=version.setup_version_id,
        courses=[
            ProjectionCourseView.model_validate(course)
            for course in (payload.get("courses") or {}).values()
        ],
        assumptions=payload.get("assumptions") or {},
    )
