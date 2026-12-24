"""One-time setup master data: the draft shape and its validation rules.

`validate_setup` is the single rule set every setup write goes through: the
draft PUT, the publish gate and each CSV import row all call it. Rules that
need PeopleSoft master data (rooms, programs, courses) only run when a
snapshot is supplied; the self-contained rules (capacity, faculty
qualifications, chemistry-lab exclusivity) always run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

#: Case-insensitive marker naming a chemistry room/course type.
_CHEMISTRY = "chem"


class _DraftModel(BaseModel):
    """Draft shapes reject unknown fields: a typo is an error, never silently dropped."""

    model_config = ConfigDict(extra="forbid")


class SnapshotLike(Protocol):
    """What validation needs from a snapshot: its raw IB payloads."""

    raw_payloads: dict


class ValidationError(_DraftModel):
    """One reason a setup draft cannot be saved, tied to the offending field."""

    path: str
    reason: str


class AvailabilityBlock(_DraftModel):
    """A window a faculty member cannot teach in (a blackout on one day)."""

    day: str
    start_min: int = Field(ge=0, le=1440)
    end_min: int = Field(ge=0, le=1440)


class FacultySetup(_DraftModel):
    id: str
    courses: list[str] = Field(default_factory=list)
    #: Weekly contact-hour ceiling. None = no limit (matching the kernel's
    #: `Faculty.contact_hour_limit`); an explicit 0 still means zero hours.
    contact_hour_limit: int | None = None
    #: Days the faculty member prefers to teach on (empty = no preference).
    preferred_days: list[str] = Field(default_factory=list)
    #: Declared blackouts: the solver never schedules the member inside them.
    unavailable: list[AvailabilityBlock] = Field(default_factory=list)


class UnitCapBand(_DraftModel):
    """A CGPA band and the term unit cap it allows (PRD §6.2).

    The cap is institute configuration: it is never hardcoded in projection.
    """

    min_cgpa: float
    max_units: int


class Partitions(_DraftModel):
    """Registrar-curated eligibility mappings layered over IB rooms/buildings."""

    building_campuses: dict[str, set[str]] = Field(default_factory=dict)
    building_programs: dict[str, set[str]] = Field(default_factory=dict)
    room_course_types: dict[str, set[str]] = Field(default_factory=dict)


class SetupDraft(_DraftModel):
    """The setup master data being edited, before it is published."""

    partitions: Partitions = Field(default_factory=Partitions)
    study_plans: dict[str, dict[int, list[str]]] = Field(default_factory=dict)
    faculty: list[FacultySetup] = Field(default_factory=list)
    unit_caps: list[UnitCapBand] = Field(default_factory=list)

    def to_payload(self) -> dict:
        """A JSON-ready copy: sets become sorted lists, keys are stable."""
        return {
            "partitions": {
                "building_campuses": {
                    key: sorted(values)
                    for key, values in sorted(self.partitions.building_campuses.items())
                },
                "building_programs": {
                    key: sorted(values)
                    for key, values in sorted(self.partitions.building_programs.items())
                },
                "room_course_types": {
                    key: sorted(values)
                    for key, values in sorted(self.partitions.room_course_types.items())
                },
            },
            "study_plans": {
                program_id: {
                    str(level): list(courses)
                    for level, courses in sorted(levels.items())
                }
                for program_id, levels in sorted(self.study_plans.items())
            },
            "faculty": [
                {
                    "id": faculty.id,
                    "courses": list(faculty.courses),
                    "contact_hour_limit": faculty.contact_hour_limit,
                    # Absent when empty, so a draft without preferences or
                    # blackouts keeps the compact shape it always had.
                    **(
                        {"preferred_days": list(faculty.preferred_days)}
                        if faculty.preferred_days
                        else {}
                    ),
                    **(
                        {"unavailable": [block.model_dump() for block in faculty.unavailable]}
                        if faculty.unavailable
                        else {}
                    ),
                }
                for faculty in self.faculty
            ],
            "unit_caps": [
                {"min_cgpa": band.min_cgpa, "max_units": band.max_units}
                for band in sorted(self.unit_caps, key=lambda band: band.min_cgpa)
            ],
        }

    @classmethod
    def from_payload(cls, payload: dict) -> SetupDraft:
        return cls.model_validate(payload or {})


@dataclass(frozen=True)
class MasterData:
    """The PeopleSoft reference data a setup draft is checked against.

    `known` is False when there is no snapshot yet: membership checks are then
    skipped rather than failing every id.
    """

    known: bool = False
    rooms: dict[str, str] = field(default_factory=dict)  # room_id -> room_type
    buildings: set[str] = field(default_factory=set)
    programs: dict[str, int] = field(default_factory=dict)  # program_id -> level count
    courses: set[str] = field(default_factory=set)
    faculty: set[str] = field(default_factory=set)

    @classmethod
    def from_snapshot(cls, snapshot: SnapshotLike | None) -> MasterData:
        if snapshot is None:
            return cls()
        payloads = snapshot.raw_payloads or {}

        def rows(dataset: str) -> list[dict]:
            return list(payloads.get(dataset) or [])

        return cls(
            known=True,
            rooms={row["room_id"]: row.get("room_type", "") for row in rows("rooms")},
            buildings={row["building"] for row in rows("rooms") if row.get("building")},
            programs={
                row["program_id"]: int(row.get("level_count", 0)) for row in rows("programs")
            },
            courses={row["course_id"] for row in rows("course_offerings")},
            faculty={row["faculty_id"] for row in rows("faculty")},
        )


def _is_chemistry_lab(room_id: str, room_type: str | None) -> bool:
    """A chemistry lab is recognised by its id or its IB room type."""
    return _CHEMISTRY in room_id.lower() or _CHEMISTRY in (room_type or "").lower()


def _is_chemistry_course_type(course_type: str) -> bool:
    """Course types are department codes (`CS`) or course ids (`CHEM101`)."""
    return _CHEMISTRY in course_type.strip().lower()


def _validate_partitions(partitions: Partitions, master: MasterData) -> list[ValidationError]:
    errors: list[ValidationError] = []

    for field_name in ("building_campuses", "building_programs"):
        for building in sorted(getattr(partitions, field_name)):
            if master.known and building not in master.buildings:
                errors.append(
                    ValidationError(
                        path=f"partitions.{field_name}.{building}",
                        reason=f"unknown building {building!r}: no such building in the snapshot",
                    )
                )

    # `building_campuses` values are not checked: the snapshot holds no campus
    # dataset, so a campus id has nothing to be validated against (yet).
    for building, program_ids in sorted(partitions.building_programs.items()):
        for program_id in sorted(program_ids):
            if master.known and program_id not in master.programs:
                errors.append(
                    ValidationError(
                        path=f"partitions.building_programs.{building}",
                        reason=f"unknown program {program_id!r}: no such program in the snapshot",
                    )
                )

    for room_id, course_types in sorted(partitions.room_course_types.items()):
        path = f"partitions.room_course_types.{room_id}"
        if not room_id.strip():
            errors.append(ValidationError(path=path, reason="room is required"))
            continue
        if not course_types:
            errors.append(
                ValidationError(path=path, reason=f"room {room_id!r} has no allowed course type")
            )
        if master.known and room_id not in master.rooms:
            errors.append(
                ValidationError(
                    path=path,
                    reason=f"unknown room {room_id!r}: no such room in the snapshot",
                )
            )
        if _is_chemistry_lab(room_id, master.rooms.get(room_id)):
            allowed = sorted(t for t in course_types if _is_chemistry_course_type(t))
            if len(allowed) != len(course_types):
                errors.append(
                    ValidationError(
                        path=path,
                        reason=(
                            f"room {room_id!r} is a chemistry lab and may only host "
                            f"chemistry courses; got {sorted(course_types)}"
                        ),
                    )
                )
    return errors


def _validate_study_plans(
    study_plans: dict[str, dict[int, list[str]]], master: MasterData
) -> list[ValidationError]:
    errors: list[ValidationError] = []

    for program_id, levels in sorted(study_plans.items()):
        path = f"study_plans.{program_id}"
        if master.known and program_id not in master.programs:
            errors.append(
                ValidationError(
                    path=path, reason=f"unknown program {program_id!r}: not in the snapshot"
                )
            )
        if master.known:
            level_count = master.programs.get(program_id, 0)
            for level in range(1, level_count + 1):
                if level not in levels:
                    errors.append(
                        ValidationError(
                            path=path,
                            reason=(
                                f"study plan for program {program_id!r} is missing level {level}"
                            ),
                        )
                    )
        for level, courses in sorted(levels.items()):
            if level < 1:
                errors.append(
                    ValidationError(
                        path=f"{path}.{level}",
                        reason=f"level {level} of program {program_id!r} is invalid: levels start at 1",
                    )
                )
            if master.known and program_id in master.programs:
                level_count = master.programs[program_id]
                if level > level_count:
                    errors.append(
                        ValidationError(
                            path=f"{path}.{level}",
                            reason=(
                                f"level {level} of program {program_id!r} is above the "
                                f"programme's {level_count} level(s)"
                            ),
                        )
                    )
            if not courses:
                errors.append(
                    ValidationError(
                        path=f"{path}.{level}",
                        reason=f"level {level} of program {program_id!r} has no course",
                    )
                )
            for course_id in courses:
                if master.known and course_id not in master.courses:
                    errors.append(
                        ValidationError(
                            path=f"{path}.{level}",
                            reason=(
                                f"unknown course {course_id!r} in study plan for "
                                f"{program_id!r} level {level}"
                            ),
                        )
                    )
    return errors


def _validate_faculty(faculty: list[FacultySetup], master: MasterData) -> list[ValidationError]:
    errors: list[ValidationError] = []

    for entry in faculty:
        path = f"faculty.{entry.id}"
        if not entry.id.strip():
            errors.append(ValidationError(path=path, reason="faculty id is required"))
        elif master.known and entry.id not in master.faculty:
            errors.append(
                ValidationError(
                    path=path,
                    reason=f"faculty {entry.id!r} is not in the snapshot roster",
                )
            )
        if entry.contact_hour_limit is not None and entry.contact_hour_limit < 0:
            errors.append(
                ValidationError(
                    path=path,
                    reason=(
                        f"faculty {entry.id!r} contact_hour_limit {entry.contact_hour_limit} "
                        f"is invalid: capacity cannot be negative"
                    ),
                )
            )
        if not entry.courses:
            errors.append(
                ValidationError(
                    path=path,
                    reason=(
                        f"faculty {entry.id!r} has no course qualifications: "
                        f"at least one course is required"
                    ),
                )
            )
        for course_id in entry.courses:
            if master.known and course_id not in master.courses:
                errors.append(
                    ValidationError(
                        path=path,
                        reason=f"faculty {entry.id!r} is qualified for unknown course {course_id!r}",
                    )
                )
        for day in entry.preferred_days:
            if not day.strip():
                errors.append(
                    ValidationError(
                        path=f"{path}.preferred_days",
                        reason=f"faculty {entry.id!r} has a blank preferred teaching day",
                    )
                )
        if len(set(entry.preferred_days)) != len(entry.preferred_days):
            errors.append(
                ValidationError(
                    path=f"{path}.preferred_days",
                    reason=f"faculty {entry.id!r} lists a preferred teaching day twice",
                )
            )
        for block in entry.unavailable:
            if not block.day.strip():
                errors.append(
                    ValidationError(
                        path=f"{path}.unavailable",
                        reason=f"faculty {entry.id!r} has an availability block with no day",
                    )
                )
            if block.end_min <= block.start_min:
                errors.append(
                    ValidationError(
                        path=f"{path}.unavailable",
                        reason=(
                            f"faculty {entry.id!r} has an availability block on {block.day!r} "
                            f"whose end {block.end_min} is not after its start {block.start_min}"
                        ),
                    )
                )
    return errors


def _validate_unit_caps(unit_caps: list[UnitCapBand]) -> list[ValidationError]:
    """CGPA bands must be unambiguous, finite, start at 0.0 and allow a real load."""
    errors: list[ValidationError] = []
    seen: set[float] = set()
    finite: list[UnitCapBand] = []
    for band in unit_caps:
        if not isfinite(band.min_cgpa):
            errors.append(
                ValidationError(
                    path=f"unit_caps.{band.min_cgpa}",
                    reason=(
                        f"CGPA band min_cgpa {band.min_cgpa!r} is invalid: "
                        f"a band boundary must be a finite number"
                    ),
                )
            )
            continue
        finite.append(band)
    if finite:
        lowest = min(band.min_cgpa for band in finite)
        if lowest > 0:
            errors.append(
                ValidationError(
                    path="unit_caps",
                    reason=(
                        f"CGPA bands need a bottom band starting at 0.0; "
                        f"the lowest min_cgpa is {lowest}"
                    ),
                )
            )
    for band in sorted(finite, key=lambda band: band.min_cgpa):
        path = f"unit_caps.{band.min_cgpa}"
        if band.min_cgpa < 0:
            errors.append(
                ValidationError(
                    path=path,
                    reason=f"CGPA band {band.min_cgpa} is invalid: CGPA cannot be negative",
                )
            )
        if band.max_units < 1:
            errors.append(
                ValidationError(
                    path=path,
                    reason=(
                        f"CGPA band {band.min_cgpa} has max_units {band.max_units}: "
                        f"a term unit cap must allow at least one unit"
                    ),
                )
            )
        if band.min_cgpa in seen:
            errors.append(
                ValidationError(path=path, reason=f"CGPA band {band.min_cgpa} is defined twice")
            )
        seen.add(band.min_cgpa)
    return errors


def validate_setup(draft: SetupDraft, snapshot: SnapshotLike | None = None) -> list[ValidationError]:
    """Every reason `draft` cannot be saved. Empty means valid."""
    master = MasterData.from_snapshot(snapshot)
    return [
        *_validate_partitions(draft.partitions, master),
        *_validate_study_plans(draft.study_plans, master),
        *_validate_faculty(draft.faculty, master),
        *_validate_unit_caps(draft.unit_caps),
    ]
