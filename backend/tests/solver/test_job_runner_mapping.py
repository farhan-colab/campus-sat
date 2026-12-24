"""Solver harness: the pinned-input mapping `job_runner` gives the pure kernel.

The kernel itself is exercised in `test_kernel_properties.py`; these tests pin
the deterministic mapping from pinned snapshot/projection/setup rows to
`SolveInput` (faculty dedupe, contact-hour defaults, per-section seats) and the
worker's failure recording, without HTTP.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from campus_sat.projection.engine import qualified_faculty_counts
from campus_sat.setup.validation import FacultySetup
from campus_sat.solver.job_runner import (
    DEFAULT_ENROLLMENT,
    _finish_failed,
    build_solve_input,
    projected_section_capacity,
)


def _snapshot(faculty: list[dict] | None = None) -> SimpleNamespace:
    return SimpleNamespace(raw_payloads={"rooms": [], "faculty": faculty or []})


def _projection(courses: dict | None = None, capacity: dict | None = None) -> SimpleNamespace:
    assumptions = {"section_capacity": capacity or {}}
    return SimpleNamespace(payload={"courses": courses or {}, "assumptions": assumptions})


def test_projected_section_capacity_keeps_zero_and_defaults_only_when_missing():
    payload = {
        "assumptions": {
            "section_capacity": {
                "C1": {"value": 0},
                "C2": {"value": 45},
            }
        }
    }
    assert projected_section_capacity(payload, "C1") == 0
    assert projected_section_capacity(payload, "C2") == 45
    assert projected_section_capacity(payload, "C3") == DEFAULT_ENROLLMENT
    assert projected_section_capacity(None, "C1") == DEFAULT_ENROLLMENT


def test_faculty_setup_without_limit_is_no_limit_in_the_kernel_input():
    assert FacultySetup(id="F1", courses=["CS101"]).contact_hour_limit is None
    assert FacultySetup(id="F1", courses=["CS101"], contact_hour_limit=0).contact_hour_limit == 0

    setup = SimpleNamespace(payload={"faculty": [{"id": "F1", "courses": ["CS101"]}]})
    solve_input = build_solve_input(_snapshot(), _projection(), setup)
    assert [member.faculty_id for member in solve_input.faculty] == ["F1"]
    assert solve_input.faculty[0].contact_hour_limit is None

    zero = SimpleNamespace(
        payload={
            "faculty": [
                {"id": "F1", "courses": ["CS101"], "contact_hour_limit": 0}
            ]
        }
    )
    assert build_solve_input(_snapshot(), _projection(), zero).faculty[0].contact_hour_limit == 0


def test_faculty_dedupe_matches_the_projection_qualified_count():
    setup = SimpleNamespace(
        payload={
            "faculty": [
                {"id": "F1", "courses": ["CS101", "CS101"], "contact_hour_limit": 12},
                {"id": "F1", "courses": ["CS101"], "contact_hour_limit": 99},
                {"id": "F2", "courses": ["CS101"], "contact_hour_limit": 0},
            ]
        }
    )
    # A duplicate faculty entry must not inflate the projection's ceiling.
    assert qualified_faculty_counts(setup) == {"CS101": 2}

    roster = [
        {
            "faculty_id": "F1",
            "name": "dup",
            "qualified_courses": ["CS101"],
            "contact_hour_limit": 12,
        },
        {
            "faculty_id": "F3",
            "name": "roster",
            "qualified_courses": ["CS101"],
            "contact_hour_limit": 7,
        },
    ]
    solve_input = build_solve_input(_snapshot(roster), _projection(), setup)
    assert [member.faculty_id for member in solve_input.faculty] == ["F1", "F2", "F3"]
    f1 = next(member for member in solve_input.faculty if member.faculty_id == "F1")
    assert f1.contact_hour_limit == 12  # the first setup entry wins


def test_finish_failed_raises_when_the_claimed_row_has_disappeared():
    class MissingRowSession:
        def rollback(self) -> None:
            pass

        def get(self, model, key):
            return None

    job = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(RuntimeError, match="disappeared"):
        _finish_failed(MissingRowSession(), job, RuntimeError("boom"))
