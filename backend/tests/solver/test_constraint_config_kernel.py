"""Seam 2: the pure kernel reads the institute's constraint configuration.

`solve(inp, config)` scores and enforces exactly what `ConstraintConfig` says:
no constraint weight or hard/soft status is hardcoded. An input solved with no
config still uses the frozen default taxonomy, so it solves exactly as before.
"""

from __future__ import annotations

from campus_sat.config.constraint_config import ConstraintConfig, default_constraints
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import (
    DriftKind,
    Faculty,
    Placement,
    Room,
    SectionRequirement,
    SolveInput,
    StudentEnrollment,
    TermGrid,
    Unavailability,
)


def default_config() -> ConstraintConfig:
    return ConstraintConfig(version_id=None, constraints=default_constraints())


def config_with(**overrides) -> ConstraintConfig:
    """The default taxonomy with `key -> {field: value}` overrides applied."""
    definitions = []
    for definition in default_constraints():
        changes = overrides.get(definition.key)
        definitions.append(
            definition.model_copy(update=changes) if changes else definition
        )
    return ConstraintConfig(version_id=None, constraints=definitions)


def preference_instance() -> SolveInput:
    """F1 prefers MON, is unavailable on MON, and is the only qualified faculty."""
    return SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=[(480, 600)]),
        sections=[SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                preferred_days=["MON"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=600)],
            )
        ],
        enrolled_students=[StudentEnrollment(student_id="S77", section_ids=["S1"])],
    )


def test_default_config_solves_exactly_like_no_config():
    instance = preference_instance()
    plain = solve(instance)
    configured = solve(instance, default_config())

    assert configured.status == plain.status == "FEASIBLE"
    assert configured.metrics.soft_penalty == plain.metrics.soft_penalty == 1.0
    assert configured.assignment == plain.assignment


def test_disabling_a_soft_constraint_drops_its_penalty():
    out = solve(
        preference_instance(),
        config_with(faculty_time_preference={"enabled": False}),
    )
    assert out.status == "FEASIBLE"
    assert out.metrics.soft_penalty == 0.0
    assert out.metrics.preference_violations == 1  # still reported, just not priced


def test_flipping_room_capacity_soft_penalises_instead_of_infeasible():
    instance = SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(
                section_id="S1", course_id="C1", session_minutes=60, expected_enrollment=40
            )
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[Faculty(faculty_id="F1", qualified_courses=["C1"])],
    )
    assert solve(instance).status == "INFEASIBLE"

    out = solve(instance, config_with(room_capacity={"kind": "soft", "weight": 25.0}))
    assert out.status == "FEASIBLE"
    assert out.metrics.hard_violations == 0
    assert out.metrics.soft_penalty == 25.0


def drift_instance() -> SolveInput:
    """The reference starts at 08:00; a 09:00 start is 60 minutes away."""
    return SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600), (540, 660)]),
        sections=[SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=540)],
            )
        ],
        drift_reference={
            "S1": Placement(
                room_id="R1", faculty_id="F1", days=["MON"], start_min=480, end_min=540
            )
        },
        enrolled_students=[StudentEnrollment(student_id="S77", section_ids=["S1"])],
    )


def _drift_parameters(**overrides) -> dict:
    drift = next(d for d in default_constraints() if d.key == "drift")
    return {**drift.parameters, **overrides}


def test_drift_window_parameter_is_read_from_the_config():
    instance = drift_instance()

    # Default config window 60: 09:00 is inside the window, a priced TIME_SHIFT.
    out = solve(instance, default_config())
    assert out.status == "FEASIBLE"
    assert out.assignment["S1"].start_min == 540
    assert out.metrics.drift.sections_moved == {"S1": DriftKind.TIME_SHIFT}

    # A zero window from the config admits no other start: no schedule.
    closed = solve(
        instance,
        config_with(drift={"parameters": _drift_parameters(same_day_window_minutes=0)}),
    )
    assert closed.status == "INFEASIBLE"


def test_a_config_window_takes_precedence_over_the_input_default():
    instance = drift_instance().model_copy(update={"drift_window_minutes": 0})
    # Without a config, the input's own window (0) keeps the start fixed.
    assert solve(instance).status == "INFEASIBLE"
    # With a config, the institute's window parameter (60) is the one read.
    assert solve(instance, default_config()).status == "FEASIBLE"


def test_contact_hour_limit_flipped_hard_forbids_overload():
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="S2", course_id="C1", session_minutes=60),
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[Faculty(faculty_id="F1", qualified_courses=["C1"], contact_hour_limit=1)],
    )
    soft = solve(instance, default_config())
    assert soft.status == "FEASIBLE"
    assert [overload.faculty_id for overload in soft.metrics.overloads] == ["F1"]

    hard = solve(instance, config_with(contact_hour_limit={"kind": "hard"}))
    assert hard.status == "INFEASIBLE"
    assert hard.diagnostic.conflicting_constraints == ["contact_hours"]
