"""Eligibility gates and demand tiers for per-course section projection.

Pure rules over one `(student, course)` pair: nothing here reads the database or
live IB. Everything institute-specific (study plans, CGPA-governed term unit
caps) comes from the published `SetupVersion` the projection pins; everything
student- or course-specific comes from the snapshot's DTOs.

Spec references: PRD §7.1 (eligibility gates, in order) and §7.2 (demand tiers).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from campus_sat.db.models import SetupVersion
from campus_sat.ib.contracts import CourseOfferingDTO, RequirementProgressDTO, StudentDTO

#: Requirement progress statuses (R4), normalised to snake_case. Any other
#: value on a progress row (for example a requirement type such as `core`)
#: means the requirement is still outstanding.
COMPLETED = "completed"
FAILED = "failed"
IN_PROGRESS = "in_progress"


class Tier(StrEnum):
    """Demand tiers, declared highest priority first (PRD §7.2).

    `TIER_ORDER` is the order seats are allocated in; `priority` is a plain
    number (higher wins) for anything that needs to sort tiers numerically.
    """

    FAILED_REPEAT = "FAILED_REPEAT"
    GRADUATING_BLOCKED = "GRADUATING_BLOCKED"
    ON_PLAN = "ON_PLAN"
    CATCH_UP = "CATCH_UP"

    @property
    def priority(self) -> int:
        return len(TIER_ORDER) - TIER_ORDER.index(self)


#: Tiers from highest to lowest priority: FAILED_REPEAT > GRADUATING_BLOCKED
#: > ON_PLAN > CATCH_UP.
TIER_ORDER: tuple[Tier, ...] = (
    Tier.FAILED_REPEAT,
    Tier.GRADUATING_BLOCKED,
    Tier.ON_PLAN,
    Tier.CATCH_UP,
)


class EligibilityGate(StrEnum):
    """The PRD §7.1 gate that rejected a student.

    §7.1.5 ("the course is offered for term T") holds by construction: the
    engine only ever projects the snapshot's course offerings, so it has no
    gate of its own here.
    """

    REQUIREMENT = "REQUIREMENT"
    PREREQUISITE = "PREREQUISITE"
    LEVEL = "LEVEL"
    UNIT_CAP = "UNIT_CAP"


#: Which §7.1 step each gate is, for the recorded assumptions.
SPEC_STEP: dict[EligibilityGate, int] = {
    EligibilityGate.REQUIREMENT: 1,
    EligibilityGate.PREREQUISITE: 2,
    EligibilityGate.LEVEL: 3,
    EligibilityGate.UNIT_CAP: 4,
}

#: A student's requirement progress rows: one row, all of that student's rows,
#: or none. Prerequisite checks need every row, not just the course's own.
ProgressInput = RequirementProgressDTO | Sequence[RequirementProgressDTO] | None


@dataclass(frozen=True)
class EligibilityDecision:
    """Whether a student counts as demand for a course, and why not if not."""

    student_id: str
    course_id: str
    gate: EligibilityGate | None
    reason: str | None

    @property
    def eligible(self) -> bool:
        return self.gate is None

    def to_assumption(self) -> dict:
        """The rejected-student record the projection's assumptions carry."""
        assert self.gate is not None
        return {
            "student_id": self.student_id,
            "gate": self.gate.value,
            "spec_step": SPEC_STEP[self.gate],
            "reason": self.reason,
        }


def _rows(progress: ProgressInput) -> tuple[RequirementProgressDTO, ...]:
    if progress is None:
        return ()
    if isinstance(progress, RequirementProgressDTO):
        return (progress,)
    return tuple(progress)


def _status(requirement: str) -> str:
    return requirement.strip().lower().replace("-", "_").replace(" ", "_")


def _student_rows(
    progress: ProgressInput, student: StudentDTO
) -> tuple[RequirementProgressDTO, ...]:
    """The progress rows that belong to this student's own program."""
    return tuple(
        row
        for row in _rows(progress)
        if row.student_id == student.student_id and row.program_id == student.program_id
    )


def _statuses(rows: Sequence[RequirementProgressDTO], course_id: str) -> set[str]:
    return {_status(row.requirement) for row in rows if row.course_id == course_id}


def study_plan(setup: SetupVersion, program_id: str) -> dict[int, tuple[str, ...]]:
    """The program's level -> courses map, from the pinned setup master data."""
    plan = (setup.payload.get("study_plans") or {}).get(program_id) or {}
    return {
        int(level): tuple(courses)
        for level, courses in sorted(plan.items(), key=lambda item: int(item[0]))
    }


def unit_cap(setup: SetupVersion, cgpa: float) -> int | None:
    """The student's term unit cap: the highest CGPA band they reach, if any.

    Bands are `{min_cgpa, max_units}` master data on the setup version; a
    student with no matching band has no configured cap and is not capped.
    """
    bands = [
        band for band in setup.payload.get("unit_caps") or [] if float(band["min_cgpa"]) <= cgpa
    ]
    if not bands:
        return None
    return int(max(bands, key=lambda band: float(band["min_cgpa"]))["max_units"])


def _is_requirement(
    course_id: str,
    student: StudentDTO,
    rows: Sequence[RequirementProgressDTO],
    setup: SetupVersion,
) -> bool:
    """Is `course_id` an outstanding program requirement for this student?"""
    if FAILED in _statuses(rows, course_id):
        return True  # a failed course is still owed
    if any(row.course_id == course_id for row in rows):
        return True  # progress was recorded against it: it is one of their requirements
    plan = study_plan(setup, student.program_id)
    return any(course_id in courses for courses in plan.values())


def _rejected(
    student: StudentDTO, course: CourseOfferingDTO, gate: EligibilityGate, reason: str
) -> EligibilityDecision:
    return EligibilityDecision(
        student_id=student.student_id, course_id=course.course_id, gate=gate, reason=reason
    )


def evaluate_eligibility(
    student: StudentDTO,
    course: CourseOfferingDTO,
    progress: ProgressInput,
    setup: SetupVersion,
) -> EligibilityDecision:
    """The PRD §7.1 gates, in order; the first the student fails is recorded.

    The unit cap is checked per course (the course's units must fit the
    student's cap) and never bounds total load across courses: projection is
    per-course, not load-aware.
    """
    rows = _student_rows(progress, student)
    statuses = _statuses(rows, course.course_id)

    # §7.1.1 the course is an unmet program/study requirement
    if COMPLETED in statuses:
        return _rejected(
            student,
            course,
            EligibilityGate.REQUIREMENT,
            f"{course.course_id} is already completed by {student.student_id}",
        )
    if not _is_requirement(course.course_id, student, rows, setup):
        return _rejected(
            student,
            course,
            EligibilityGate.REQUIREMENT,
            f"{course.course_id} is not a requirement of program {student.program_id!r}",
        )
    if IN_PROGRESS in statuses:
        return _rejected(
            student,
            course,
            EligibilityGate.REQUIREMENT,
            f"{course.course_id} is already in progress for {student.student_id}",
        )

    # §7.1.2 prerequisites satisfied
    missing = [
        prerequisite
        for prerequisite in course.prerequisites
        if COMPLETED not in _statuses(rows, prerequisite)
    ]
    if missing:
        return _rejected(
            student,
            course,
            EligibilityGate.PREREQUISITE,
            f"{course.course_id} needs prerequisite(s) {', '.join(missing)} "
            f"that {student.student_id} has not completed",
        )

    # §7.1.3 the student's academic level allows the course
    if course.level is not None and course.level > student.level * 100:
        return _rejected(
            student,
            course,
            EligibilityGate.LEVEL,
            f"{course.course_id} is {course.level}-level and {student.student_id} is at level "
            f"{student.level}",
        )

    # §7.1.4 the course fits the student's CGPA-governed term unit cap
    cap = unit_cap(setup, student.cgpa)
    if cap is not None and course.units > cap:
        return _rejected(
            student,
            course,
            EligibilityGate.UNIT_CAP,
            f"{course.course_id} is {course.units} units and the term unit cap for a CGPA of "
            f"{student.cgpa} is {cap} units",
        )

    return EligibilityDecision(
        student_id=student.student_id, course_id=course.course_id, gate=None, reason=None
    )


def is_eligible(
    student: StudentDTO,
    course: CourseOfferingDTO,
    progress: ProgressInput,
    setup: SetupVersion,
) -> bool:
    """Whether the student passes every PRD §7.1 eligibility gate."""
    return evaluate_eligibility(student, course, progress, setup).eligible


def skipped_gates(
    course: CourseOfferingDTO,
    setup: SetupVersion,
    students: Sequence[StudentDTO] = (),
) -> dict[str, str]:
    """Gates the snapshot/setup leaves nothing to evaluate, gate -> why.

    A gate that cannot run never rejects anyone, so without this disclosure a
    projection can overstate demand while looking fully audited. Keys are
    `EligibilityGate` values:

    - `REQUIREMENT`: the setup version has no study plan, or one of the
      students' programmes has no study plan, so the requirement gate's plan
      input is missing (progress rows alone may reject every student).
    - `PREREQUISITE`: the snapshot row carries no prerequisites (`[]` cannot be
      told apart from "IB did not publish them", so it is always disclosed).
    - `LEVEL`: the snapshot row carries no course level, so no student can be
      level-gated.
    - `UNIT_CAP`: the setup version has no CGPA unit-cap band, or one of the
      students' CGPAs is covered by none.
    """
    skipped: dict[str, str] = {}
    plans = setup.payload.get("study_plans") or {}
    if not plans:
        skipped[EligibilityGate.REQUIREMENT.value] = "setup has no study plan configured"
    elif any(not study_plan(setup, student.program_id) for student in students):
        skipped[EligibilityGate.REQUIREMENT.value] = (
            "no study plan configured for every student's programme"
        )
    if not course.prerequisites:
        skipped[EligibilityGate.PREREQUISITE.value] = "snapshot has no prerequisites"
    if course.level is None:
        skipped[EligibilityGate.LEVEL.value] = "snapshot has no course level"
    if not (setup.payload.get("unit_caps") or []):
        skipped[EligibilityGate.UNIT_CAP.value] = "setup has no CGPA unit-cap band configured"
    elif any(unit_cap(setup, student.cgpa) is None for student in students):
        skipped[EligibilityGate.UNIT_CAP.value] = (
            "no CGPA unit-cap band configured for every student's CGPA"
        )
    return skipped


def demand_tier(
    student: StudentDTO,
    course: CourseOfferingDTO,
    progress: ProgressInput,
    setup: SetupVersion,
) -> Tier | None:
    """The priority tier the student's demand counts in (PRD §7.2), None if ineligible."""
    decision = evaluate_eligibility(student, course, progress, setup)
    if not decision.eligible:
        return None

    rows = _student_rows(progress, student)
    if FAILED in _statuses(rows, course.course_id):
        return Tier.FAILED_REPEAT

    plan = study_plan(setup, student.program_id)
    if plan:
        final_level = max(plan)
        if student.level >= final_level:
            # The student's final level: this requirement blocks graduation.
            return Tier.GRADUATING_BLOCKED
    if course.course_id in plan.get(student.level, ()):
        return Tier.ON_PLAN
    return Tier.CATCH_UP
