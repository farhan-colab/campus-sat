"""Per-institute constraint configuration: frozen taxonomy, draft, versions, kernel read.

Every solver constraint is configuration (PRD §8, P3): `{key, statement,
hard|soft, weight, enabled, parameters, effective_from}`. Nothing in the kernel
hardcodes whether a constraint is hard, soft, on, off or what a violation costs.

- `default_constraints()` is the **frozen taxonomy**: the constraint keys the
  institute configures. Keys never change; an edit changes a constraint's
  `kind`, `weight`, `enabled`, `parameters` or `effective_from`.
- The **draft** (`ConstraintConfigDraftRow`, a singleton) is what the Registrar
  edits; every save is validated (`validate_constraints`) and audited.
- **Publishing** freezes the draft into a new immutable
  `ConstraintConfigVersionRow`, effective-dated (the date from which every
  constraint in the version is in force) and audited `CONSTRAINT_CONFIG_PUBLISHED`.
- A solve job pins the published version id it reads (`constraint_config_version_id`);
  `ConstraintConfig` is what the kernel consumes via `solve(inp, config)`.

Taxonomy (PRD §8.1 hard / §8.2 soft):

======================= ====== ==================================================
key                     kind   what it is
======================= ====== ==================================================
room_capacity           hard   seat capacity: a room seats the section's enrollment
room_eligibility        hard   the room is eligible for the section: the room type
                               it requires, and one section at a time (a room is
                               never double-booked)
faculty_qualification   hard   the instructor is qualified for the course
faculty_no_double_booking hard a faculty member teaches one section at a time
faculty_unavailability  hard   declared blackouts are respected
student_no_clash        hard   a student's enrolled sections never overlap
lecture_lab_linkage     hard   linked components share one cohort slot
term_dates              hard   teaching days, daily time grid, holidays
section_ceiling         hard   projected section ceiling (§7.3, enforced by projection)
faculty_time_preference soft   preferred teaching days (penalty per meeting off them)
time_spread             soft   avoiding consecutive teaching days
room_utilisation_affinity soft room utilisation / home-building affinity
drift                   soft   provisional -> final movement penalty, drift window
contact_hour_limit      soft   instructor contact-hour limit (high-penalty overload)
======================= ====== ==================================================

Two taxonomy entries are declared configuration but carry no Phase 1 kernel
term: `section_ceiling` is enforced when projecting sections (PRD §7.3) and the
projection reads its kind, enabled flag and weight (`projection.engine.project`),
and `room_utilisation_affinity` is off by default because the Phase 1
`SolveInput` carries no building/hours data to price it. Both are recorded,
versioned and audited exactly like the rest so a later kernel can consume them.

A hard constraint flipped to `soft` becomes a penalty at its `weight` (per
violation); a soft constraint disabled stops contributing to the objective; a
hard constraint disabled is no longer enforced. A weight profile's numbers
replace the configured soft-objective weights for one comparison run, but the
configured on/off and hard/soft status always apply.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Date, DateTime, String, Uuid, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import Base, utcnow
from campus_sat.rbac.capabilities import Actor
from campus_sat.timeutil import iso_utc

#: The draft is a singleton row: this is its primary key.
DRAFT_ID = 1

#: The Phase 1 default weekly grid the `term_dates` constraint carries.
DEFAULT_TEACHING_DAYS: tuple[str, ...] = ("MON", "TUE", "WED", "THU", "FRI")
DEFAULT_SLOTS_PER_DAY_MINUTES: tuple[tuple[int, int], ...] = (
    (480, 600),
    (600, 720),
    (720, 840),
    (840, 960),
)

#: A day is 24 hours of minutes; times are minutes after midnight.
DAY_MINUTES = 24 * 60


# --- the data model ----------------------------------------------------------------


class ConstraintDef(BaseModel):
    """One configured constraint: what it says and how the solver treats it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    statement: str
    kind: Literal["hard", "soft"]
    weight: float
    enabled: bool = True
    parameters: dict[str, Any] = Field(default_factory=dict)
    effective_from: date


class ConstraintConfig(BaseModel):
    """The constraint set one solve reads.

    `version_id` is the published version it came from (`None` = the default
    taxonomy, e.g. a pure kernel call or a solve job that pinned no config).
    """

    model_config = ConfigDict(frozen=True)

    version_id: str | None = None
    constraints: list[ConstraintDef]

    def definition(self, key: str) -> ConstraintDef | None:
        for definition in self.constraints:
            if definition.key == key:
                return definition
        return None

    def by_key(self) -> dict[str, ConstraintDef]:
        return {definition.key: definition for definition in self.constraints}


class ValidationIssue(BaseModel):
    """One reason a constraint configuration cannot be saved, tied to its field."""

    model_config = ConfigDict(frozen=True)

    path: str
    reason: str


class ConstraintConfigRejected(ValueError):
    """The configuration failed validation; `errors` says why."""

    def __init__(self, errors: list[ValidationIssue]) -> None:
        self.errors = errors
        super().__init__("; ".join(error.reason for error in errors))


#: The hard constraints of the frozen taxonomy (PRD §8.1).
HARD_CONSTRAINTS: tuple[str, ...] = (
    "room_capacity",
    "room_eligibility",
    "faculty_qualification",
    "faculty_no_double_booking",
    "faculty_unavailability",
    "student_no_clash",
    "lecture_lab_linkage",
    "term_dates",
    "section_ceiling",
)
#: The soft constraints of the frozen taxonomy (PRD §8.2).
SOFT_CONSTRAINTS: tuple[str, ...] = (
    "faculty_time_preference",
    "time_spread",
    "room_utilisation_affinity",
    "drift",
    "contact_hour_limit",
)
#: Every key the frozen taxonomy exposes, in canonical order.
TAXONOMY_KEYS: tuple[str, ...] = HARD_CONSTRAINTS + SOFT_CONSTRAINTS

#: The weight a hard constraint's violation is penalised at when it is run soft
#: (a sensible default a Registrar can edit).
DEFAULT_HARD_SOFT_WEIGHT = 100.0
#: Default per-student drift weights and the same-day start-time window (PRD §4).
DEFAULT_DRIFT_WINDOW_MINUTES = 60
DEFAULT_TIME_SHIFT_WEIGHT_PER_STUDENT = 10
DEFAULT_DAY_CHANGE_WEIGHT_PER_STUDENT = 50
#: Default reported penalty per overloaded contact hour (PRD §8.4).
DEFAULT_OVERLOAD_PENALTY_PER_HOUR = 1000.0


def default_constraints() -> list[ConstraintDef]:
    """The frozen Phase 1 taxonomy with its Phase 1 default configuration.

    These are the values a solve with no pinned configuration uses, and the
    starting point of the Registrar's draft. They reproduce the kernel's Phase 1
    defaults exactly, so nothing changes until the institute configures it.
    """
    today = date.today()
    return [
        ConstraintDef(
            key="room_capacity",
            statement=(
                "A room must seat the section's enrollment: no section is placed in "
                "a room smaller than the seats it needs."
            ),
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="room_eligibility",
            statement=(
                "A room must be eligible for the section it hosts: the room type the "
                "section requires, and one section at a time (a room is never "
                "double-booked)."
            ),
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="faculty_qualification",
            statement="A section is taught by a faculty member qualified for its course.",
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="faculty_no_double_booking",
            statement="A faculty member teaches at most one section at a time.",
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="faculty_unavailability",
            statement="A faculty member is never scheduled inside a declared unavailability block.",
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="student_no_clash",
            statement=(
                "A student's enrolled sections never meet at overlapping times; a "
                "Registrar-override pair is reported instead of silently accepted."
            ),
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="lecture_lab_linkage",
            statement="Linked components (a lecture and its lab) share one cohort slot.",
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="term_dates",
            statement=(
                "Sections meet on the term's teaching days (holidays are not teaching "
                "days) inside its daily teaching slots."
            ),
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={
                "days": list(DEFAULT_TEACHING_DAYS),
                "slots_per_day_minutes": [list(slot) for slot in DEFAULT_SLOTS_PER_DAY_MINUTES],
                "holidays": [],
            },
            effective_from=today,
        ),
        ConstraintDef(
            key="section_ceiling",
            statement=(
                "A course's section count respects the projected section ceiling "
                "(PRD §7.3, including the qualified-instructor cap); enforced when the "
                "projection is computed, and the projection reads this constraint's "
                "kind (hard caps / soft prices the excess), enabled flag and weight."
            ),
            kind="hard",
            weight=DEFAULT_HARD_SOFT_WEIGHT,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="faculty_time_preference",
            statement=(
                "Faculty preferred teaching days are respected where possible: a "
                "meeting on a non-preferred day is penalised at the weight."
            ),
            kind="soft",
            weight=1.0,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="time_spread",
            statement=(
                "A section's teaching days are spread out: each pair of consecutive "
                "teaching days is penalised at the weight."
            ),
            kind="soft",
            weight=1.0,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="room_utilisation_affinity",
            statement=(
                "Room utilisation is balanced across buildings and campuses "
                "(home-building affinity, minimising travel between consecutive "
                "classes). Declared in the frozen taxonomy; the Phase 1 kernel has no "
                "building/hours data to price it and it is off."
            ),
            kind="soft",
            weight=1.0,
            enabled=False,
            parameters={},
            effective_from=today,
        ),
        ConstraintDef(
            key="drift",
            statement=(
                "After enrollment a section keeps its teaching days, and a start time "
                "moves at most the same-day window inside its day; day and time moves "
                "are penalised per enrolled student at the weights. Run it hard to "
                "enforce both rules (the same window still applies) instead of "
                "pricing the moves."
            ),
            kind="soft",
            weight=1.0,
            enabled=True,
            parameters={
                "same_day_window_minutes": DEFAULT_DRIFT_WINDOW_MINUTES,
                "time_shift_per_student": DEFAULT_TIME_SHIFT_WEIGHT_PER_STUDENT,
                "day_change_per_student": DEFAULT_DAY_CHANGE_WEIGHT_PER_STUDENT,
            },
            effective_from=today,
        ),
        ConstraintDef(
            key="contact_hour_limit",
            statement=(
                "Instructor contact-hour limits are respected: an excess hour is "
                "penalised at the weight (high by default) and flagged; set kind hard "
                "to forbid overloads outright."
            ),
            kind="soft",
            weight=DEFAULT_OVERLOAD_PENALTY_PER_HOUR,
            enabled=True,
            parameters={},
            effective_from=today,
        ),
    ]


# --- validation ----------------------------------------------------------------------

_NON_NEGATIVE_INT = "non_negative_int"
_DAYS = "days"
_SLOTS = "slots"

#: The parameters each constraint may carry, and each one's shape.
PARAMETER_RULES: dict[str, dict[str, str]] = {
    "drift": {
        "same_day_window_minutes": _NON_NEGATIVE_INT,
        "time_shift_per_student": _NON_NEGATIVE_INT,
        "day_change_per_student": _NON_NEGATIVE_INT,
    },
    "term_dates": {
        "days": _DAYS,
        "slots_per_day_minutes": _SLOTS,
        "holidays": _DAYS,
    },
}


def _whole_non_negative(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return value >= 0 and int(value) == value


def _validate_parameters(key: str, parameters: Mapping[str, Any]) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    rules = PARAMETER_RULES.get(key, {})
    for name, value in parameters.items():
        path = f"params.{key}.{name}"
        rule = rules.get(name)
        if rule is None:
            issues.append(
                ValidationIssue(
                    path=path,
                    reason=f"unknown parameter {name!r} for constraint {key!r}",
                )
            )
            continue
        if rule == _NON_NEGATIVE_INT:
            if not _whole_non_negative(value):
                issues.append(
                    ValidationIssue(
                        path=path,
                        reason=(
                            f"{key}.{name} must be a whole number >= 0, got {value!r}"
                        ),
                    )
                )
        elif rule == _DAYS:
            if not isinstance(value, list) or any(
                not isinstance(day, str) or not day.strip() for day in value
            ):
                issues.append(
                    ValidationIssue(
                        path=path,
                        reason=f"{key}.{name} must be a list of non-blank day labels",
                    )
                )
            elif name == "days" and not value:
                issues.append(
                    ValidationIssue(
                        path=path, reason=f"{key}.days must name at least one teaching day"
                    )
                )
        elif rule == _SLOTS:
            if not isinstance(value, list) or not value:
                issues.append(
                    ValidationIssue(
                        path=path,
                        reason=f"{key}.{name} must be a non-empty list of [start, end] slots",
                    )
                )
            else:
                for index, slot in enumerate(value):
                    if (
                        not isinstance(slot, (list, tuple))
                        or len(slot) != 2
                        or any(isinstance(part, bool) or not isinstance(part, int) for part in slot)
                        or not (0 <= slot[0] < slot[1] <= DAY_MINUTES)
                    ):
                        issues.append(
                            ValidationIssue(
                                path=f"{path}.{index}",
                                reason=(
                                    f"{key}.{name} slot {slot!r} must be [start, end] "
                                    f"minutes with 0 <= start < end <= {DAY_MINUTES}"
                                ),
                            )
                        )
    return issues


def validate_constraints(defs: Sequence[ConstraintDef]) -> list[ValidationIssue]:
    """Every reason `defs` is not a valid configuration. Empty means valid.

    The taxonomy is frozen: every taxonomy key must appear exactly once and no
    other key may, so a configuration can never drop or invent a constraint.
    """
    issues: list[ValidationIssue] = []
    seen: set[str] = set()
    for definition in defs:
        path = f"constraints.{definition.key}"
        if definition.key in seen:
            issues.append(ValidationIssue(path=path, reason=f"constraint {definition.key!r} is defined twice"))
            continue
        seen.add(definition.key)
        if definition.key not in TAXONOMY_KEYS:
            issues.append(
                ValidationIssue(
                    path=path,
                    reason=(
                        f"unknown constraint {definition.key!r}: the frozen taxonomy has "
                        f"{list(TAXONOMY_KEYS)}"
                    ),
                )
            )
            continue
        if not definition.statement.strip():
            issues.append(ValidationIssue(path=path, reason=f"constraint {definition.key!r} has no statement"))
        if definition.weight < 0:
            issues.append(
                ValidationIssue(
                    path=f"{path}.weight",
                    reason=(
                        f"constraint {definition.key!r} weight {definition.weight} must not "
                        "be negative"
                    ),
                )
            )
        elif not _whole_non_negative(definition.weight):
            issues.append(
                ValidationIssue(
                    path=f"{path}.weight",
                    reason=(
                        f"constraint {definition.key!r} weight {definition.weight} must be a "
                        "whole number (the solver objective is integer)"
                    ),
                )
            )
        issues.extend(_validate_parameters(definition.key, definition.parameters))
    for key in TAXONOMY_KEYS:
        if key not in seen:
            issues.append(
                ValidationIssue(
                    path=f"constraints.{key}",
                    reason=f"missing constraint {key!r}: every taxonomy constraint is configured",
                )
            )
    return issues


# --- persistence: the draft and immutable versions ------------------------------------


class ConstraintConfigDraftRow(Base):
    """The single constraint configuration draft being edited (id 1).

    Each save replaces its payload and appends an audit entry; publishing copies
    it into an immutable `ConstraintConfigVersionRow`.
    """

    __tablename__ = "constraint_config_drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    constraints: Mapped[list] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)


class ConstraintConfigVersionRow(Base):
    """A published configuration version: immutable once written, only inserted.

    `effective_from` is the date from which the whole version is in force (the
    latest effective date among the constraints it configures); each constraint
    also carries its own `effective_from`. A version whose effective date is in
    the future is recorded and listed in the history, and does not become the
    current configuration (the one a solve pins) until that date arrives.
    """

    __tablename__ = "constraint_config_versions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(unique=True, nullable=False, index=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    constraints: Mapped[list] = mapped_column(JSON, nullable=False)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    published_by: Mapped[str] = mapped_column(String(128), nullable=False)


class ConstraintConfigNotFound(LookupError):
    """No published constraint configuration version has that id."""


def _dump(defs: Sequence[ConstraintDef]) -> list[dict]:
    return [definition.model_dump(mode="json") for definition in defs]


def _load(rows: Sequence[dict]) -> list[ConstraintDef]:
    return [ConstraintDef.model_validate(row) for row in rows]


def constraint_audit_map(defs: Sequence[ConstraintDef]) -> dict[str, Any]:
    """The flat constraint map the audit ledger records in `after["constraints"]`.

    Every constraint appears under its own key (its whole configuration), and
    every parameter also appears under its dotted `key.parameter` path with its
    value, so an audit diff can name a single setting directly (for example
    `drift.same_day_window_minutes`).
    """
    audit: dict[str, Any] = {}
    for definition in defs:
        audit[definition.key] = {
            "statement": definition.statement,
            "kind": definition.kind,
            "weight": definition.weight,
            "enabled": definition.enabled,
            "parameters": dict(definition.parameters),
            "effective_from": definition.effective_from.isoformat(),
        }
        for name, value in definition.parameters.items():
            audit[f"{definition.key}.{name}"] = value
    return audit


def current_constraint_config_version(session: Session) -> ConstraintConfigVersionRow | None:
    """The latest published configuration version in force today, or None.

    A version is in force from its `effective_from` date: a future-dated version
    is published, recorded and visible in the version history, but it does not
    become the configuration a solve pins until its effective date arrives.
    Among the versions in force, the highest version number wins.
    """
    return session.scalar(
        select(ConstraintConfigVersionRow)
        .where(ConstraintConfigVersionRow.effective_from <= date.today())
        .order_by(ConstraintConfigVersionRow.version.desc())
        .limit(1)
    )


def latest_published_constraint_config_version(
    session: Session,
) -> ConstraintConfigVersionRow | None:
    """The highest published version number, whether or not it is in force yet.

    Version numbers record publication order, so the next version is numbered
    after the highest one ever published: a future-dated version keeps its
    number and is never reissued.
    """
    return session.scalar(
        select(ConstraintConfigVersionRow)
        .order_by(ConstraintConfigVersionRow.version.desc())
        .limit(1)
    )


def constraint_config_version_row(
    session: Session, version_id: str | uuid.UUID
) -> ConstraintConfigVersionRow | None:
    """One published version row by its id, or None when there is none."""
    try:
        parsed = uuid.UUID(str(version_id))
    except ValueError:
        return None
    return session.get(ConstraintConfigVersionRow, parsed)


def current_constraint_config_version_id(session: Session) -> str | None:
    """The id a solve pins to read the current published configuration (None: defaults)."""
    row = current_constraint_config_version(session)
    return str(row.id) if row is not None else None


def current_constraint_config(session: Session) -> ConstraintConfig | None:
    """The current published configuration, or None when none was ever published."""
    row = current_constraint_config_version(session)
    if row is None:
        return None
    return ConstraintConfig(version_id=str(row.id), constraints=_load(row.constraints))


def get_constraint_config(session: Session, version_id: str) -> ConstraintConfig:
    """One published configuration by its version id; `ConstraintConfigNotFound` otherwise."""
    try:
        parsed = uuid.UUID(str(version_id))
    except ValueError as exc:
        raise ConstraintConfigNotFound(f"no constraint config version {version_id!r}") from exc
    row = session.get(ConstraintConfigVersionRow, parsed)
    if row is None:
        raise ConstraintConfigNotFound(f"no constraint config version {version_id!r}")
    return ConstraintConfig(version_id=str(row.id), constraints=_load(row.constraints))


def constraint_config_draft(session: Session) -> list[ConstraintDef]:
    """The draft being edited: stored, else the current published, else the defaults."""
    row = session.get(ConstraintConfigDraftRow, DRAFT_ID)
    if row is not None:
        return _load(row.constraints)
    current = current_constraint_config_version(session)
    if current is not None:
        return _load(current.constraints)
    return default_constraints()


def save_constraint_config_draft(
    session: Session, defs: Sequence[ConstraintDef], actor: Actor
) -> list[ConstraintDef]:
    """Validate and store the draft; nothing is stored when invalid."""
    issues = validate_constraints(defs)
    if issues:
        raise ConstraintConfigRejected(issues)

    stored = list(defs)
    before = constraint_audit_map(constraint_config_draft(session))
    after = constraint_audit_map(stored)
    row = session.get(ConstraintConfigDraftRow, DRAFT_ID)
    if row is None:
        row = ConstraintConfigDraftRow(
            id=DRAFT_ID, constraints=_dump(stored), updated_by=actor.actor_id
        )
        session.add(row)
    else:
        row.constraints = _dump(stored)
        row.updated_by = actor.actor_id
        row.updated_at = utcnow()

    append_audit(
        session,
        actor=actor,
        action="CONSTRAINT_CONFIG_DRAFT_UPDATED",
        entity="constraint_config_draft",
        entity_id=str(DRAFT_ID),
        before={"constraints": before},
        after={"constraints": after},
    )
    session.commit()
    return stored


def publish_constraint_config(
    session: Session, defs: Sequence[ConstraintDef], actor: Actor
) -> ConstraintConfig:
    """Freeze `defs` into a new immutable, effective-dated version and audit it.

    The version is effective from the latest `effective_from` among the
    constraints it configures (the date every constraint is in force), and the
    audit row (`CONSTRAINT_CONFIG_PUBLISHED`) records the constraint map.
    Raises `ConstraintConfigRejected` when `defs` is not a valid configuration.
    """
    stored = list(defs)
    issues = validate_constraints(stored)
    if issues:
        raise ConstraintConfigRejected(issues)

    latest = latest_published_constraint_config_version(session)
    version = ConstraintConfigVersionRow(
        id=uuid.uuid4(),
        version=(latest.version + 1) if latest else 1,
        effective_from=max(definition.effective_from for definition in stored),
        constraints=_dump(stored),
        published_by=actor.actor_id,
    )
    session.add(version)
    session.flush()

    append_audit(
        session,
        actor=actor,
        action="CONSTRAINT_CONFIG_PUBLISHED",
        entity="constraint_config_version",
        entity_id=str(version.id),
        before=None,
        after={
            "version_id": str(version.id),
            "version": version.version,
            "effective_from": version.effective_from.isoformat(),
            "constraints": constraint_audit_map(stored),
        },
    )
    session.commit()
    return ConstraintConfig(version_id=str(version.id), constraints=stored)


# --- read helpers for the kernel's input mapping -------------------------------------


def term_grid_parameters(
    config: ConstraintConfig | None,
) -> tuple[list[str], list[tuple[int, int]], list[str]]:
    """The `(days, slots, holidays)` grid the `term_dates` constraint configures.

    `None` (no configuration pinned) yields the Phase 1 default grid; a
    constraint with a parameter missing falls back to its default too.
    """
    days: list[str] = list(DEFAULT_TEACHING_DAYS)
    slots: list[tuple[int, int]] = list(DEFAULT_SLOTS_PER_DAY_MINUTES)
    holidays: list[str] = []
    if config is None:
        return days, slots, holidays
    definition = config.definition("term_dates")
    if definition is None:
        return days, slots, holidays
    parameters = definition.parameters or {}
    if "days" in parameters:
        days = [str(day) for day in parameters["days"]] or days
    if "slots_per_day_minutes" in parameters:
        slots = [(int(start), int(end)) for start, end in parameters["slots_per_day_minutes"]] or slots
    if "holidays" in parameters:
        holidays = [str(day) for day in parameters["holidays"]]
    return days, slots, holidays


def replace_parameter(
    config: ConstraintConfig, key: str, name: str, value: Any
) -> ConstraintConfig:
    """A copy of `config` with one parameter replaced (used to pin a local re-solve)."""
    definitions: list[ConstraintDef] = []
    for definition in config.constraints:
        if definition.key == key:
            definitions.append(
                definition.model_copy(
                    update={"parameters": {**definition.parameters, name: value}}
                )
            )
        else:
            definitions.append(definition)
    return config.model_copy(update={"constraints": definitions})


# --- views --------------------------------------------------------------------------


class ConstraintConfigVersionView(BaseModel):
    """One published configuration version, exactly as it was frozen."""

    version_id: uuid.UUID
    version: int
    effective_from: date
    published_at: str
    published_by: str
    constraints: list[ConstraintDef]


class ConstraintConfigView(BaseModel):
    """The configuration screen: the draft being edited, the current version, history.

    `current` is the version in force today (its `effective_from` has arrived);
    `versions` is every published version, newest first, future-dated included.
    """

    constraints: list[ConstraintDef]
    current: ConstraintConfigVersionView | None = None
    versions: list[ConstraintConfigVersionView] = Field(default_factory=list)


def to_version_view(row: ConstraintConfigVersionRow) -> ConstraintConfigVersionView:
    return ConstraintConfigVersionView(
        version_id=row.id,
        version=row.version,
        effective_from=row.effective_from,
        published_at=iso_utc(row.published_at),
        published_by=row.published_by,
        constraints=_load(row.constraints),
    )


def constraint_config_view(session: Session) -> ConstraintConfigView:
    current = current_constraint_config_version(session)
    versions = list(
        session.scalars(
            select(ConstraintConfigVersionRow).order_by(ConstraintConfigVersionRow.version.desc())
        )
    )
    return ConstraintConfigView(
        constraints=constraint_config_draft(session),
        current=to_version_view(current) if current is not None else None,
        versions=[to_version_view(row) for row in versions],
    )
