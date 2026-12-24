"""Synthetic completed term dataset for the acceptance replay pipeline (Task 11).

**FIXTURE-ONLY.** This is synthetic test data (see `FIXTURE_ONLY.md`): it can
never produce an acceptance go/no-go. The dataset marks itself
`"data_source": "fixture"`, so the replay reports `signoff_ready: false` for it
and leaves `registrar_effort` blocked until a real manual baseline is supplied.

The dataset is a completed term (`T1`) carrying every IB dataset a replay reads
(students, programs, course offerings, rooms, faculty, the term's completed
enrollments and the sections PeopleSoft holds), the setup master data the
projection reads and the Registrar's replay inputs (section capacity
assumptions, the weight profiles to compare, any manual edits). The replay
pipeline loads the term rows through its IB port (a fixture-backed adapter) and
runs the whole Phase 1 chain on them.

`dataset.json` is the checked-in payload the smoke check uploads; the
`test_the_checked_in_fixture_dataset_is_the_builder_output` test in
`tests/workflow/test_replay_pipeline.py` pins it to `dataset_payload()`.
"""

from __future__ import annotations

import json
from pathlib import Path

from campus_sat.ib.contracts import EnrollmentDTO
from campus_sat.ib.fake_ib import TermFixture
from tests.fixtures.options_fixture import make_options_term, setup_payload

#: The term the fixture dataset describes.
TERM_ID = "T1"

#: The checked-in dataset JSON the smoke check uploads to `POST /api/replay`.
DATASET_PATH = Path(__file__).with_name("dataset.json")

#: The completed term's enrollments (Add/Drop closed): every student sits in
#: one section, so no student clash constrains the re-optimisation.
ENROLLMENTS = (
    EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
    EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="001"),
    EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
    EnrollmentDTO(student_id="S-04", course_id="CHEM-101", section="002"),
    EnrollmentDTO(student_id="S-05", course_id="MATH-101", section="001"),
    EnrollmentDTO(student_id="S-06", course_id="MATH-101", section="001"),
    EnrollmentDTO(student_id="S-07", course_id="MATH-101", section="002"),
    EnrollmentDTO(student_id="S-08", course_id="MATH-101", section="002"),
)

#: Seats per projected section: 12 students / 6 seats = two sections per course.
SECTION_CAPACITY = {"CHEM-101": 6, "MATH-101": 6}

#: The weight profiles the replay compares.
PROFILE_IDS = ("least-disruption", "faculty-friendly")


def make_replay_term() -> TermFixture:
    """The completed term the fixture dataset carries (synthetic, fixture-only)."""
    fixture = make_options_term()
    fixture.term_name = "Replay Fixture Term"
    fixture.enrollments = list(ENROLLMENTS)
    return fixture


def term_payload(fixture: TermFixture) -> dict:
    """A `TermFixture` as the JSON term rows the replay dataset carries."""
    return {
        "term_id": fixture.term_id,
        "term_name": fixture.term_name,
        "starts_on": fixture.starts_on,
        "ends_on": fixture.ends_on,
        "students": [row.model_dump(mode="json") for row in fixture.students],
        "programs": [row.model_dump(mode="json") for row in fixture.programs],
        "course_offerings": [row.model_dump(mode="json") for row in fixture.course_offerings],
        "rooms": [row.model_dump(mode="json") for row in fixture.rooms],
        "enrollments": [row.model_dump(mode="json") for row in fixture.enrollments],
        "faculty": [row.model_dump(mode="json") for row in fixture.faculty],
        "requirement_progress": [
            row.model_dump(mode="json") for row in fixture.requirement_progress
        ],
        "sections": [
            record.model_dump(mode="json") for record in fixture.sections.values()
        ],
    }


def dataset_payload(
    *,
    manual_edits: list[dict] | tuple = (),
    data_source: str = "fixture",
    contact_hour_limit: int | None = None,
    faculty_ids: tuple[str, ...] | None = None,
    term_name: str | None = None,
    provenance: dict | None = None,
) -> dict:
    """The replay dataset payload the API takes (`POST /api/replay`'s `dataset`).

    The keyword-only variations build the datasets the acceptance tests need on
    top of the same synthetic completed term: `contact_hour_limit` rewrites the
    setup's contact-hour limits (a tight limit makes a solve overload),
    `faculty_ids` keeps only those faculty in the setup and the term rows (the
    projection caps a course's sections at its qualified faculty count),
    `term_name` relabels the term's own rows (a dataset that is no longer the
    synthetic fixture's content) and `provenance` stamps a dataset attestation.
    The default payload is the checked-in `dataset.json`, unchanged.
    """
    term = term_payload(make_replay_term())
    setup = setup_payload()
    if term_name is not None:
        term["term_name"] = term_name
    if contact_hour_limit is not None:
        for entry in setup["faculty"]:
            entry["contact_hour_limit"] = contact_hour_limit
    if faculty_ids is not None:
        keep = set(faculty_ids)
        setup["faculty"] = [entry for entry in setup["faculty"] if entry["id"] in keep]
        term["faculty"] = [row for row in term["faculty"] if row["faculty_id"] in keep]
    payload = {
        "term_id": TERM_ID,
        "data_source": data_source,
        "label": "synthetic fixture-only completed term: never acceptance data",
        "setup": setup,
        "section_capacity": dict(SECTION_CAPACITY),
        "instructor_capacity": {},
        "profile_ids": list(PROFILE_IDS),
        "manual_edits": [dict(edit) for edit in manual_edits],
        "term": term,
    }
    if provenance is not None:
        payload["provenance"] = dict(provenance)
    return payload


def dataset_bytes(**kwargs) -> bytes:
    """The dataset payload as the JSON file the multipart upload carries."""
    return json.dumps(dataset_payload(**kwargs), sort_keys=True, indent=2).encode("utf-8")


def dataset_files(**kwargs) -> dict:
    """The multipart form one replay upload sends: the dataset JSON file."""
    return {"dataset": ("dataset.json", dataset_bytes(**kwargs), "application/json")}


def baseline_bytes(registrar_minutes: float = 480.0, note: str | None = None) -> bytes:
    """A manual baseline: how long the Registrar took building the term by hand."""
    payload: dict = {"registrar_minutes": registrar_minutes}
    if note:
        payload["note"] = note
    return json.dumps(payload, sort_keys=True).encode("utf-8")


def baseline_files(registrar_minutes: float = 480.0, **dataset_kwargs) -> dict:
    """A replay upload with a manual baseline alongside the dataset."""
    return {
        **dataset_files(**dataset_kwargs),
        "baseline": ("baseline.json", baseline_bytes(registrar_minutes), "application/json"),
    }


class ReplayFixture:
    """The fixture dataset as tests and the smoke check upload it.

    `files` is the multipart form for `POST /api/replay`; `files_with_manual_edit`
    and `files_with_baseline` add a Registrar hand edit or a manual baseline.
    """

    term_id = TERM_ID
    dataset_path = DATASET_PATH

    @property
    def files(self) -> dict:
        return dataset_files()

    def files_with_manual_edit(self, edit: dict) -> dict:
        return dataset_files(manual_edits=[edit])

    def files_with_baseline(self, registrar_minutes: float = 480.0, **kwargs) -> dict:
        return baseline_files(registrar_minutes, **kwargs)

    def files_for(
        self,
        *,
        data_source: str = "fixture",
        registrar_minutes: float | None = None,
        manual_edits: list[dict] | tuple = (),
        contact_hour_limit: int | None = None,
        faculty_ids: tuple[str, ...] | None = None,
        term_name: str | None = None,
        provenance: dict | None = None,
    ) -> dict:
        dataset_kwargs = {
            "data_source": data_source,
            "manual_edits": list(manual_edits),
            "contact_hour_limit": contact_hour_limit,
            "faculty_ids": faculty_ids,
            "term_name": term_name,
            "provenance": provenance,
        }
        if registrar_minutes is None:
            return dataset_files(**dataset_kwargs)
        return baseline_files(registrar_minutes, **dataset_kwargs)
