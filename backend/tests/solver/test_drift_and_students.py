"""Seam 2: enrolled-student clashes, Registrar-override exceptions and drift.

Pure kernel tests: `SolveInput` in, `SolveOutput` out. No database, no HTTP.
The properties the re-optimisation workflow relies on are:

- two sections one student holds never clash at overlapping times;
- a pair holding a Registrar-override section is a *decision variable*: the
  kernel resolves it or reports it unresolved, and never makes the term
  infeasible or accepts the clash as free;
- a section keeps its reference teaching days (a day change needs the
  Registrar's explicit exception), moves its start at most the drift window,
  and may change room and faculty freely - so a room change is not drift;
- drift is reported per moved section with the students it touches, and priced
  per moved section x students.
"""

from __future__ import annotations

import campus_sat.solver.kernel as kernel
from campus_sat.schedule.impact import compute_impact
from campus_sat.solver.kernel import DRIFT_RULES, STUDENT_NO_CLASH, solve
from campus_sat.solver.models import (
    DriftKind,
    DriftSummary,
    Faculty,
    OverrideException,
    Placement,
    Room,
    SectionRequirement,
    SolveInput,
    StudentEnrollment,
    TermGrid,
    Unavailability,
    drift_kind,
)

#: One teaching slot per day, so a section's only freedom is its day.
ONE_SLOT = [(480, 600)]
SESSION = (480, 540)


def placement(
    *,
    room_id: str = "R1",
    faculty_id: str = "F1",
    days: list[str] | None = None,
    start_min: int = SESSION[0],
    end_min: int = SESSION[1],
) -> Placement:
    """A reference placement on one day (the schedule the kernel replaces)."""
    return Placement(
        room_id=room_id,
        faculty_id=faculty_id,
        days=days or ["MON"],
        start_min=start_min,
        end_min=end_min,
    )


def two_sections(*, override_sections: list[str] | None = None) -> SolveInput:
    """Two sections in two rooms with two faculty, one student in both.

    Nothing but the student stands in the way of a clash-free schedule: the
    instance is feasible exactly when the student's clash may be resolved.
    """
    return SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=ONE_SLOT),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="S2", course_id="C2", session_minutes=60),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=30, room_type="LECTURE"),
        ],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"]),
            Faculty(faculty_id="F2", qualified_courses=["C2"]),
        ],
        enrolled_students=[
            StudentEnrollment(
                student_id="S77",
                section_ids=["S1", "S2"],
                override_sections=list(override_sections or []),
            )
        ],
    )


# --- enrolled-student no-clash -------------------------------------------------


def test_a_students_two_sections_may_not_clash():
    """One slot, one student in both sections: no clash-free schedule exists."""
    out = solve(two_sections())

    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert out.diagnostic.conflicting_constraints == [STUDENT_NO_CLASH]
    assert set(out.diagnostic.affected_courses) == {"C1", "C2"}


def test_two_sections_a_student_holds_are_placed_apart():
    """With a second day to use, the student's pair is separated, not accepted."""
    instance = two_sections().model_copy(
        update={
            "term": TermGrid(days=["MON", "TUE"], slots_per_day_minutes=ONE_SLOT),
        }
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.metrics.hard_violations == 0
    first, second = out.assignment["S1"], out.assignment["S2"]
    assert set(first.days) != set(second.days) or first.start_min != second.start_min
    assert out.exceptions == []  # no Registrar override, so no exception to report


# --- Registrar-override exceptions ------------------------------------------------


def test_a_registrar_override_pair_is_a_decision_variable_not_infeasible():
    """Flagged as an override, the same clash is reported instead of unsolvable."""
    out = solve(two_sections(override_sections=["S2"]))

    assert out.status == "FEASIBLE"
    assert out.metrics.hard_violations == 0
    assert out.exceptions == [
        OverrideException(student_id="S77", sections=["S1", "S2"], resolved=False)
    ]
    # Both sections still meet in the only slot there is: the clash is reported...
    assert out.assignment["S1"].start_min == out.assignment["S2"].start_min
    # ...and priced, never free.
    assert out.metrics.soft_penalty >= kernel.OVERRIDE_CLASH_PENALTY


def test_an_override_pair_is_resolved_when_rooms_are_the_only_obstacle():
    """Reseating a section resolves the pair with zero time drift.

    S1's reference room seats fewer students than the section now holds, so the
    solver moves it to a room that fits at the same day and start time: rooms
    changed, nothing moved in time, and the student's pair is clash-free.
    """
    instance = SolveInput(
        term=TermGrid(days=["MON", "WED"], slots_per_day_minutes=ONE_SLOT),
        sections=[
            SectionRequirement(
                section_id="S1", course_id="C1", session_minutes=60, expected_enrollment=20
            ),
            SectionRequirement(
                section_id="S2", course_id="C2", session_minutes=60, expected_enrollment=20
            ),
        ],
        rooms=[
            Room(room_id="R1", capacity=40, room_type="LECTURE"),
            Room(room_id="R2", capacity=40, room_type="LECTURE"),
            Room(room_id="R_TINY", capacity=5, room_type="LECTURE"),
        ],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"]),
            Faculty(faculty_id="F2", qualified_courses=["C2"]),
        ],
        drift_reference={
            "S1": placement(room_id="R_TINY", faculty_id="F1", days=["MON"]),
            "S2": placement(room_id="R1", faculty_id="F2", days=["WED"]),
        },
        enrolled_students=[
            StudentEnrollment(
                student_id="S77", section_ids=["S1", "S2"], override_sections=["S2"]
            )
        ],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    reseated, kept = out.assignment["S1"], out.assignment["S2"]
    assert reseated.room_id != "R_TINY"  # the room changed...
    assert (reseated.days, reseated.start_min) == (["MON"], SESSION[0])  # ...nothing else
    assert (kept.days, kept.start_min) == (["WED"], SESSION[0])
    assert out.metrics.drift == DriftSummary(sections_moved={}, students_affected=0)
    assert out.exceptions == [
        OverrideException(student_id="S77", sections=["S1", "S2"], resolved=True)
    ]


def test_no_schedule_means_no_override_pair_is_called_resolved():
    """An unsolvable term reports its override pairs unresolved, not resolved."""
    instance = two_sections(override_sections=["S2"]).model_copy(update={"rooms": []})
    out = solve(instance)

    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert out.exceptions == [
        OverrideException(student_id="S77", sections=["S1", "S2"], resolved=False)
    ]


# --- drift rules ------------------------------------------------------------------


def test_a_day_change_is_forbidden_unless_the_registrar_lists_the_section():
    """S1's reference day is MON and its faculty member is away that day."""
    base = {
        "term": TermGrid(days=["MON", "TUE"], slots_per_day_minutes=ONE_SLOT),
        "sections": [
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        "rooms": [Room(room_id="R1", capacity=30, room_type="LECTURE")],
        "faculty": [
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=600)],
            )
        ],
        "drift_reference": {"S1": placement()},
    }

    blocked = solve(SolveInput(**base))
    assert blocked.status == "INFEASIBLE"  # no exception, so MON is the only day
    assert blocked.diagnostic.conflicting_constraints

    allowed = solve(SolveInput(**base, allow_day_changes_for=["S1"]))
    assert allowed.status == "FEASIBLE"
    assert allowed.assignment["S1"].days == ["TUE"]
    assert allowed.metrics.drift.sections_moved == {"S1": DriftKind.DAY_CHANGE}


def test_a_reference_day_the_grid_no_longer_allows_is_diagnosed_as_drift_rules():
    """The reference teaches on a day the term grid now keeps as a holiday."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=ONE_SLOT, holidays=["MON"]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[Faculty(faculty_id="F1", qualified_courses=["C1"])],
        drift_reference={"S1": placement()},
    )
    out = solve(instance)

    assert out.status == "INFEASIBLE"
    assert out.diagnostic.conflicting_constraints == [DRIFT_RULES]


def test_a_start_time_may_move_inside_the_same_day_within_the_window():
    """Two starts 60 minutes apart: a 60-minute window admits the second."""
    instance = SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600), (540, 660)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=540)],
            )
        ],
        drift_reference={"S1": placement()},
        enrolled_students=[StudentEnrollment(student_id="S77", section_ids=["S1"])],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.assignment["S1"].start_min == 540  # the nearest start inside the window
    assert out.metrics.drift == DriftSummary(
        sections_moved={"S1": DriftKind.TIME_SHIFT}, students_affected=1
    )

    # A zero window leaves the reference start as the only legal one: no schedule.
    closed = solve(instance.model_copy(update={"drift_window_minutes": 0}))
    assert closed.status == "INFEASIBLE"


def test_drift_is_priced_per_moved_section_and_counted_per_student():
    """The Registrar's day-change exception lets S1 move, and the move is priced."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=ONE_SLOT),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=600)],
            )
        ],
        drift_reference={"S1": placement()},
        enrolled_students=[
            StudentEnrollment(student_id="S77", section_ids=["S1"]),
            StudentEnrollment(student_id="S-01", section_ids=["S1"]),
        ],
        allow_day_changes_for=["S1"],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.assignment["S1"].days == ["TUE"]
    assert out.metrics.drift == DriftSummary(
        sections_moved={"S1": DriftKind.DAY_CHANGE}, students_affected=2
    )
    assert out.metrics.soft_penalty == kernel.DAY_CHANGE_WEIGHT_PER_STUDENT * 2


def test_the_drift_penalty_keeps_a_section_on_its_reference_day():
    """With both days legal, the reference day is the one the kernel keeps."""

    def instance(reference_day: str | None) -> SolveInput:
        return SolveInput(
            term=TermGrid(days=["MON", "WED"], slots_per_day_minutes=ONE_SLOT),
            sections=[
                SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
            ],
            rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
            faculty=[Faculty(faculty_id="F1", qualified_courses=["C1"])],
            drift_reference=(
                None if reference_day is None else {"S1": placement(days=[reference_day])}
            ),
            enrolled_students=[StudentEnrollment(student_id="S77", section_ids=["S1"])],
        )

    for day in ("MON", "WED"):
        out = solve(instance(day))
        assert out.status == "FEASIBLE"
        assert out.assignment["S1"].days == [day]
        assert out.metrics.drift == DriftSummary(sections_moved={}, students_affected=0)
        assert out.metrics.soft_penalty == 0.0  # keeping the reference costs nothing

    # No reference schedule means no drift to report at all.
    assert solve(instance(None)).metrics.drift is None


# --- one drift rule, shared by the kernel and the impact report --------------------


def test_the_drift_predicate_beside_drift_kind_is_the_one_rule():
    """`drift_kind` is the single predicate both the kernel and reports use."""
    reference = placement(start_min=480, end_min=540)

    assert drift_kind(reference, reference) is None  # nothing changed
    assert drift_kind(reference, reference.model_copy(update={"room_id": "R9"})) is None
    assert drift_kind(reference, reference.model_copy(update={"faculty_id": "F9"})) is None
    assert (
        drift_kind(reference, reference.model_copy(update={"start_min": 540, "end_min": 600}))
        is DriftKind.TIME_SHIFT
    )
    assert (
        drift_kind(reference, reference.model_copy(update={"days": ["TUE"]}))
        is DriftKind.DAY_CHANGE
    )


def test_the_impact_report_diffs_drift_with_the_kernels_own_rule():
    """The report's diff and `metrics.drift` are the same rule, so they cannot diverge."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=ONE_SLOT),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=600)],
            )
        ],
        drift_reference={"S1": placement()},
        enrolled_students=[
            StudentEnrollment(student_id="S77", section_ids=["S1"]),
            StudentEnrollment(student_id="S-01", section_ids=["S1"]),
        ],
        allow_day_changes_for=["S1"],
    )
    out = solve(instance)
    assert out.status == "FEASIBLE"
    assert out.metrics.drift == DriftSummary(
        sections_moved={"S1": DriftKind.DAY_CHANGE}, students_affected=2
    )

    report = compute_impact(
        reference=instance.drift_reference,
        option=out.assignment,
        students=instance.enrolled_students,
        metrics=out.metrics,
    )
    assert report.drift == out.metrics.drift
