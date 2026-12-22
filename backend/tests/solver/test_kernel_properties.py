"""Seam 2: the solver kernel, exercised only through `solve(SolveInput)`.

No database, no HTTP, no PeopleSoft: the kernel is pure CP-SAT, so the
properties below must hold for every instance Hypothesis produces. Instances
stay tiny (2-4 sections, 2-3 rooms, 2-3 faculty, a handful of day slots) so a
bounded number of examples keeps the suite fast.
"""

from __future__ import annotations

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

import campus_sat.solver.kernel as kernel
from campus_sat.solver.kernel import (
    COMPONENT_LINK,
    CONTACT_HOURS,
    FACULTY_NO_OVERLAP,
    FACULTY_QUALIFICATION,
    ROOM_NO_OVERLAP,
    solve,
)
from campus_sat.solver.models import (
    ComponentLink,
    Faculty,
    Overload,
    OverrideEnrollment,
    Room,
    SectionRequirement,
    SolveInput,
    StudentEnrollment,
    TermGrid,
    Unavailability,
)

DAYS = ["MON", "TUE", "WED", "THU", "FRI"]
SLOTS = [(480, 600), (600, 720)]
ROOM_TYPES = ["LECTURE", "LAB"]

#: Bounded so the property suite stays fast (each example may solve several
#: CP-SAT models: the solve itself plus the infeasibility diagnostic pass).
PROPERTY_SETTINGS = settings(max_examples=20, deadline=None)


# --- harness helpers ----------------------------------------------------------


def small_instance() -> SolveInput:
    """A feasible two-section term the measurement test proves optimal."""
    return SolveInput(
        term=TermGrid(
            days=["MON", "WED", "FRI"],
            slots_per_day_minutes=[(480, 600), (600, 720)],
            holidays=[],
        ),
        sections=[
            SectionRequirement(
                section_id="S1",
                course_id="C1",
                meetings_per_week=2,
                session_minutes=60,
                expected_enrollment=20,
                required_room_type="LECTURE",
            ),
            SectionRequirement(
                section_id="S2",
                course_id="C2",
                meetings_per_week=1,
                session_minutes=60,
                expected_enrollment=10,
                required_room_type="LAB",
            ),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=20, room_type="LAB"),
        ],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"], contact_hour_limit=6),
            Faculty(faculty_id="F2", qualified_courses=["C2"], contact_hour_limit=6),
        ],
    )


def impossible_instance() -> SolveInput:
    """Two courses, one room, a single day slot: both are forced to overlap."""
    return SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600)], holidays=[]),
        sections=[
            SectionRequirement(
                section_id="S1",
                course_id="C1",
                meetings_per_week=1,
                session_minutes=60,
                expected_enrollment=20,
                required_room_type="LECTURE",
            ),
            SectionRequirement(
                section_id="S2",
                course_id="C2",
                meetings_per_week=1,
                session_minutes=60,
                expected_enrollment=20,
                required_room_type="LECTURE",
            ),
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"], contact_hour_limit=10),
            Faculty(faculty_id="F2", qualified_courses=["C2"], contact_hour_limit=10),
        ],
    )


def two_section_term(*, faculty: list[Faculty]) -> SolveInput:
    """One room, one daily slot, two one-hour sections and the given faculty."""
    return SolveInput(
        term=TermGrid(days=["TUE", "THU"], slots_per_day_minutes=[(480, 600)], holidays=[]),
        sections=[
            SectionRequirement(
                section_id="S1", course_id="C1", session_minutes=60, expected_enrollment=20
            ),
            SectionRequirement(
                section_id="S2", course_id="C2", session_minutes=60, expected_enrollment=20
            ),
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=faculty,
    )


# --- Hypothesis strategy ------------------------------------------------------


@st.composite
def _unavailability(draw, days: list[str], slots: list[tuple[int, int]]) -> Unavailability:
    slot = draw(st.sampled_from(slots))
    return Unavailability(
        day=draw(st.sampled_from(days)), start_min=slot[0], end_min=slot[1]
    )


@st.composite
def random_instance(draw) -> SolveInput:
    """A small, arbitrarily conflict-prone term.

    Rooms and faculty are drawn freely, so instances range from comfortably
    feasible to hard-infeasible: every property test must handle both.
    """
    days = draw(st.lists(st.sampled_from(DAYS), min_size=2, max_size=4, unique=True))
    days = [day for day in DAYS if day in days]
    slots = draw(st.lists(st.sampled_from(SLOTS), min_size=1, max_size=2, unique=True))
    slots = [slot for slot in SLOTS if slot in slots]
    holidays: list[str] = []
    if len(days) >= 3 and draw(st.booleans()):
        holidays = draw(st.lists(st.sampled_from(days), min_size=1, max_size=1, unique=True))

    course_ids = ["C1", "C2"]
    sections = [
        SectionRequirement(
            section_id=f"S{index}",
            course_id=draw(st.sampled_from(course_ids)),
            meetings_per_week=draw(st.integers(1, 2)),
            session_minutes=draw(st.sampled_from([60, 90, 120])),
            expected_enrollment=draw(st.sampled_from([10, 20, 30, 40])),
            required_room_type=draw(st.sampled_from([None, "LECTURE", "LAB"])),
        )
        for index in range(draw(st.integers(2, 4)))
    ]

    rooms = [
        Room(
            room_id=f"R{index}",
            capacity=draw(st.sampled_from([20, 30, 50])),
            room_type=draw(st.sampled_from(ROOM_TYPES)),
        )
        for index in range(draw(st.integers(2, 3)))
    ]

    used_courses = sorted({section.course_id for section in sections})
    qualified: list[list[str]] = [
        draw(
            st.lists(
                st.sampled_from(used_courses),
                min_size=1,
                max_size=len(used_courses),
                unique=True,
            )
        )
        for _ in range(draw(st.integers(2, 3)))
    ]
    # Cover every course at least once so qualification gaps stay occasional.
    for course_id in used_courses:
        if all(course_id not in courses for courses in qualified):
            qualified[draw(st.integers(0, len(qualified) - 1))].append(course_id)

    faculty = [
        Faculty(
            faculty_id=f"F{index}",
            qualified_courses=sorted(set(courses)),
            contact_hour_limit=draw(st.sampled_from([None, 1, 2, 3, 4])),
            unavailable=draw(st.lists(_unavailability(days, slots), max_size=1)),
            preferred_days=(
                draw(st.lists(st.sampled_from(days), max_size=len(days), unique=True))
                if draw(st.booleans())
                else []
            ),
        )
        for index, courses in enumerate(qualified)
    ]

    overrides: list[OverrideEnrollment] = []
    if draw(st.booleans()):
        for section in draw(
            st.lists(
                st.sampled_from(sections),
                max_size=2,
                unique_by=lambda section: section.section_id,
            )
        ):
            # Overrides only raise enrollment: `room(id).allows(...)` then
            # stays a safe over-approximation of what the kernel enforces.
            overrides.append(
                OverrideEnrollment(
                    section_id=section.section_id,
                    enrolled=section.expected_enrollment + draw(st.integers(0, 20)),
                )
            )

    links: list[ComponentLink] = []
    if len(sections) >= 2 and draw(st.booleans()):
        links.append(ComponentLink(section_ids=[sections[0].section_id, sections[1].section_id]))

    # Enrolments (with Registrar-override flags) so the properties cover the
    # enrolled-student no-clash rule and the override decision variables too.
    enrolled_students: list[StudentEnrollment] = []
    if len(sections) >= 2 and draw(st.booleans()):
        for index in range(draw(st.integers(1, 2))):
            held = draw(
                st.lists(
                    st.sampled_from(sections),
                    min_size=1,
                    max_size=min(len(sections), 3),
                    unique_by=lambda section: section.section_id,
                )
            )
            held_ids = [section.section_id for section in held]
            enrolled_students.append(
                StudentEnrollment(
                    student_id=f"ST{index}",
                    section_ids=held_ids,
                    override_sections=held_ids if draw(st.booleans()) else [],
                )
            )

    return SolveInput(
        term=TermGrid(days=days, slots_per_day_minutes=slots, holidays=holidays),
        sections=sections,
        rooms=rooms,
        faculty=faculty,
        links=links,
        overrides=overrides,
        enrolled_students=enrolled_students,
    )


# --- properties from the brief -------------------------------------------------


@given(random_instance())
@PROPERTY_SETTINGS
def test_emitted_schedule_never_violates_hard_constraints(instance):
    out = solve(instance)
    if out.status == "FEASIBLE":
        assert out.metrics.hard_violations == 0
        for section, place in out.assignment.items():
            assert instance.room(place.room_id).allows(section)
            assert place.faculty_id in instance.qualified_for(section)


@given(random_instance())
@PROPERTY_SETTINGS
def test_overloads_only_when_infeasible_without_them(instance):
    out = solve(instance)
    if out.metrics.overloads:
        relaxed = solve(instance.with_contact_limits_disabled())
        assert relaxed.status == "INFEASIBLE"  # no feasible alternative existed
        assert all(o.excess_hours > 0 for o in out.metrics.overloads)


def test_infeasible_instance_yields_diagnostic_not_schedule():
    out = solve(impossible_instance())  # two courses, one room, forced overlapping patterns
    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert out.diagnostic.affected_courses
    assert out.diagnostic.conflicting_constraints


def test_measurement_run_records_time_to_optimal():
    out = solve(small_instance(), measurement=True)
    assert out.metrics.runtime_seconds > 0
    assert out.metrics.proven_optimal is True


def test_failed_self_verification_raises_instead_of_reporting_infeasible(monkeypatch):
    """A hard-constraint bug in the kernel is loud, never a fabricated INFEASIBLE."""
    monkeypatch.setattr(kernel, "_verify", lambda inp, assignment: 1)

    with pytest.raises(RuntimeError, match="kernel emitted a schedule with 1 hard violations"):
        kernel.solve(small_instance())


# --- hard-constraint behaviour --------------------------------------------------


def test_feasible_schedule_places_every_section_inside_the_term_grid():
    instance = small_instance()
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.diagnostic is None
    assert out.metrics.hard_violations == 0
    assert out.metrics.overloads == []
    assert out.metrics.drift is None
    assert out.metrics.unmet == []
    assert set(out.assignment) == {"S1", "S2"}

    s1 = out.assignment["S1"]
    assert len(s1.days) == 2 and len(set(s1.days)) == 2
    assert set(s1.days) <= set(instance.term.days)
    assert any(
        s1.start_min == start and s1.end_min <= end
        for start, end in instance.term.slots_per_day_minutes
    )
    assert s1.end_min - s1.start_min == 60  # the session length, not the whole slot
    assert instance.room(s1.room_id).allows("S1")
    assert s1.faculty_id in instance.qualified_for("S1")


def test_holiday_day_and_unavailable_window_are_avoided():
    instance = SolveInput(
        term=TermGrid(
            days=["MON", "TUE", "WED"],
            slots_per_day_minutes=[(480, 600), (600, 720)],
            holidays=["MON"],
        ),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="TUE", start_min=480, end_min=720)],
            )
        ],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    place = out.assignment["S1"]
    assert place.days == ["WED"]  # neither the holiday MON nor the blocked TUE
    assert place.faculty_id == "F1"


def test_linked_components_share_the_same_slot_pattern():
    instance = SolveInput(
        term=TermGrid(
            days=["MON", "WED"], slots_per_day_minutes=[(480, 600), (600, 720)]
        ),
        sections=[
            SectionRequirement(section_id="LEC", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="LAB", course_id="C1", session_minutes=60),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=30, room_type="LAB"),
        ],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"]),
            Faculty(faculty_id="F2", qualified_courses=["C1"]),
        ],
        links=[ComponentLink(section_ids=["LEC", "LAB"])],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    lecture, lab = out.assignment["LEC"], out.assignment["LAB"]
    assert (lecture.days, lecture.start_min, lecture.end_min) == (
        lab.days,
        lab.start_min,
        lab.end_min,
    )
    assert lecture.room_id != lab.room_id  # one room cannot host both at once


def test_linked_lecture_and_lab_with_different_durations_share_a_slot():
    """A 2x90 min lecture and a 1x180 min lab share a cohort slot, not a profile."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "WED"], slots_per_day_minutes=[(480, 720)]),
        sections=[
            SectionRequirement(
                section_id="LEC", course_id="C1", meetings_per_week=2, session_minutes=90
            ),
            SectionRequirement(
                section_id="LAB", course_id="C1", meetings_per_week=1, session_minutes=180
            ),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=30, room_type="LAB"),
        ],
        faculty=[
            Faculty(faculty_id="F1", qualified_courses=["C1"]),
            Faculty(faculty_id="F2", qualified_courses=["C1"]),
        ],
        links=[ComponentLink(section_ids=["LEC", "LAB"])],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    lecture, lab = out.assignment["LEC"], out.assignment["LAB"]
    assert lecture.start_min == lab.start_min  # the shared cohort slot
    assert set(lecture.days) & set(lab.days)  # ...on a common day
    assert lecture.end_min - lecture.start_min == 90  # each keeps its own length
    assert lab.end_min - lab.start_min == 180


def test_link_with_no_common_slot_is_diagnosed_as_component_link():
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="S2", course_id="C2", session_minutes=60),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=30, room_type="LECTURE"),
        ],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                unavailable=[Unavailability(day="TUE", start_min=0, end_min=1440)],
            ),
            Faculty(
                faculty_id="F2",
                qualified_courses=["C2"],
                unavailable=[Unavailability(day="MON", start_min=0, end_min=1440)],
            ),
        ],
        links=[ComponentLink(section_ids=["S1", "S2"])],
    )
    out = solve(instance)

    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert out.diagnostic.conflicting_constraints == [COMPONENT_LINK]
    assert set(out.diagnostic.affected_courses) == {"C1", "C2"}


def test_enrollment_override_keeps_a_room_that_got_too_small_out():
    instance = small_instance()
    assert instance.room("R2").allows("S2")

    overridden = instance.model_copy(
        update={"overrides": [OverrideEnrollment(section_id="S2", enrolled=50)]}
    )
    assert not overridden.room("R2").allows("S2")

    out = solve(overridden)
    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert ROOM_NO_OVERLAP not in out.diagnostic.conflicting_constraints
    assert "room_capacity" in out.diagnostic.conflicting_constraints
    assert "C2" in out.diagnostic.affected_courses


# --- contact hours: high-penalty soft constraint --------------------------------


def test_overload_is_flagged_only_when_no_zero_overload_schedule_exists():
    one_faculty = [
        Faculty(faculty_id="F1", qualified_courses=["C1", "C2"], contact_hour_limit=1)
    ]
    out = solve(two_section_term(faculty=one_faculty))

    assert out.status == "FEASIBLE"
    assert out.metrics.overloads == [Overload(faculty_id="F1", excess_hours=1.0)]
    assert all(o.excess_hours > 0 for o in out.metrics.overloads)
    # With the overload allowance disabled the same instance has no schedule...
    disabled = solve(two_section_term(faculty=one_faculty).with_contact_limits_disabled())
    assert disabled.status == "INFEASIBLE"
    # ...and the diagnostic names the contact-hour limit as the conflict.
    assert disabled.diagnostic.conflicting_constraints == [CONTACT_HOURS]


def test_spare_qualified_faculty_means_zero_overload():
    two_faculty = [
        Faculty(faculty_id="F1", qualified_courses=["C1", "C2"], contact_hour_limit=1),
        Faculty(faculty_id="F2", qualified_courses=["C1", "C2"], contact_hour_limit=1),
    ]
    out = solve(two_section_term(faculty=two_faculty))

    assert out.status == "FEASIBLE"
    assert out.metrics.overloads == []
    assert out.metrics.soft_penalty == 0.0
    assert solve(two_section_term(faculty=two_faculty).with_contact_limits_disabled()).status == (
        "FEASIBLE"
    )


# --- infeasibility diagnostics ---------------------------------------------------


def test_room_conflict_is_diagnosed_as_room_overlap():
    out = solve(impossible_instance())

    assert out.status == "INFEASIBLE"
    assert out.metrics.proven_optimal is None
    assert out.metrics.overloads == []
    assert out.diagnostic.conflicting_constraints == [ROOM_NO_OVERLAP]
    assert out.diagnostic.affected_courses == ["C1", "C2"]
    assert out.diagnostic.minimum_relaxations


def test_unqualified_section_is_diagnosed_as_faculty_qualification():
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="S2", course_id="C2", session_minutes=60),
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[Faculty(faculty_id="F1", qualified_courses=["C1"])],
    )
    out = solve(instance)

    assert out.status == "INFEASIBLE"
    assert out.diagnostic.conflicting_constraints == [FACULTY_QUALIFICATION]
    assert out.diagnostic.affected_courses == ["C2"]


def test_faculty_overlap_conflict_is_diagnosed():
    instance = SolveInput(
        term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60),
            SectionRequirement(section_id="S2", course_id="C2", session_minutes=60),
        ],
        rooms=[
            Room(room_id="R1", capacity=30, room_type="LECTURE"),
            Room(room_id="R2", capacity=30, room_type="LECTURE"),
        ],
        faculty=[Faculty(faculty_id="F1", qualified_courses=["C1", "C2"])],
    )
    out = solve(instance)

    assert out.status == "INFEASIBLE"
    assert FACULTY_NO_OVERLAP in out.diagnostic.conflicting_constraints
    assert set(out.diagnostic.affected_courses) == {"C1", "C2"}


# --- faculty preferences: the itemised soft component -----------------------------


def test_a_meeting_on_a_non_preferred_day_is_itemised_on_the_metrics():
    """F1 prefers MON; MON is blocked, so the only placement is on TUE."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(section_id="S1", course_id="C1", session_minutes=60)
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                preferred_days=["MON"],
                unavailable=[Unavailability(day="MON", start_min=480, end_min=600)],
            )
        ],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.assignment["S1"].days == ["TUE"]
    assert out.metrics.preference_violations == 1
    # The preference component is priced at the weight the kernel already uses.
    assert out.metrics.soft_penalty == kernel.PREFERENCE_WEIGHT

    # The preferred day available: nothing is violated, nothing is priced.
    open_day = instance.model_copy(
        update={"faculty": [instance.faculty[0].model_copy(update={"unavailable": []})]}
    )
    kept = solve(open_day)
    assert kept.assignment["S1"].days == ["MON"]
    assert kept.metrics.preference_violations == 0
    assert kept.metrics.soft_penalty == 0.0

    # A faculty member who states no preference has no preference to violate.
    silent = instance.model_copy(
        update={"faculty": [instance.faculty[0].model_copy(update={"preferred_days": []})]}
    )
    assert solve(silent).metrics.preference_violations == 0


def test_every_non_preferred_meeting_counts_not_every_section():
    """Two meetings of one section off its preferred day are two violations."""
    instance = SolveInput(
        term=TermGrid(days=["MON", "TUE", "WED"], slots_per_day_minutes=[(480, 600)]),
        sections=[
            SectionRequirement(
                section_id="S1", course_id="C1", meetings_per_week=2, session_minutes=60
            )
        ],
        rooms=[Room(room_id="R1", capacity=30, room_type="LECTURE")],
        faculty=[
            Faculty(
                faculty_id="F1",
                qualified_courses=["C1"],
                preferred_days=["MON"],
                unavailable=[Unavailability(day="MON", start_min=0, end_min=1440)],
            )
        ],
    )
    out = solve(instance)

    assert out.status == "FEASIBLE"
    assert out.assignment["S1"].days == ["TUE", "WED"]  # MON is blocked outright
    assert out.metrics.preference_violations == 2  # both meetings are off the preference
    # Priced as the kernel always priced it: two preference meetings plus the
    # spread term for the consecutive TUE/WED pair.
    assert out.metrics.soft_penalty == (
        2 * kernel.PREFERENCE_WEIGHT + kernel.SPREAD_WEIGHT
    )
