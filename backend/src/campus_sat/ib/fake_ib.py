"""In-memory IB adapter backed by a `TermFixture`.

This is the default adapter: no live PeopleSoft sandbox exists during
development, so every workflow runs against fixture data.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    EnrollmentDTO,
    FacultyDTO,
    ProgramDTO,
    RequirementProgressDTO,
    RoomDTO,
    SectionKey,
    SectionRecordDTO,
    SectionWriteDTO,
    SectionWriteResultDTO,
    StudentDTO,
    TermDTO,
)

#: Datasets PeopleSoft's IB does not currently expose. A fixture term is
#: app-maintained for a dataset when it carries no rows for it, and those
#: datasets are reported as source gaps on every snapshot.
SOURCE_GAP_DATASETS: tuple[str, ...] = (
    "faculty_preferences",
    "study_plans",
    "cgpa_unit_caps",
)


@dataclass
class TermFixture:
    """Seed data for one term, mirroring what IB would return."""

    term_id: str
    term_name: str = "Fixture Term"
    starts_on: str | None = None
    ends_on: str | None = None
    students: list[StudentDTO] = field(default_factory=list)
    programs: list[ProgramDTO] = field(default_factory=list)
    course_offerings: list[CourseOfferingDTO] = field(default_factory=list)
    rooms: list[RoomDTO] = field(default_factory=list)
    enrollments: list[EnrollmentDTO] = field(default_factory=list)
    faculty: list[FacultyDTO] = field(default_factory=list)
    requirement_progress: list[RequirementProgressDTO] = field(default_factory=list)
    sections: dict[SectionKey, SectionRecordDTO] = field(default_factory=dict)
    #: Datasets this fixture marks as "app-maintained" (not available from IB).
    app_maintained: tuple[str, ...] = SOURCE_GAP_DATASETS

    def source_gaps(self) -> list[str]:
        """App-maintained datasets, in declaration order (stable in the snapshot)."""
        return list(self.app_maintained)


class FakeIB:
    """`IBAdapter` over an in-memory `TermFixture`.

    Test-injection hooks (tests only; no institute logic lives here):

    - `fail_keys`: `write_sections` returns a failed result for those keys and
      leaves the fixture untouched;
    - `diverge_keys`: `read_sections` returns a record that differs from what
      the fixture holds (so pre-export re-validation sees a divergence);
    - `sections_with_enrollments`: `read_sections` reports these sections as
      holding enrollments even when the fixture says 0;
    - `writes`: every `SectionWriteDTO` written through this adapter, in call
      order (failed attempts included);
    - `write_count_for(version)`: how many recorded writes targeted a schedule
      version's sections (a schedule version exposes `.sections` as a mapping
      keyed by `SectionKey`).
    """

    def __init__(self, seed: TermFixture) -> None:
        self.seed = seed
        self.fail_keys: set[SectionKey] = set()
        self.diverge_keys: set[SectionKey] = set()
        self.sections_with_enrollments: set[SectionKey] = set()
        self.writes: list[SectionWriteDTO] = []

    def _check_term(self, term_id: str) -> None:
        if term_id != self.seed.term_id:
            raise KeyError(f"unknown term {term_id!r}")

    def fetch_term(self, term_id: str) -> TermDTO:
        self._check_term(term_id)
        return TermDTO(
            term_id=self.seed.term_id,
            name=self.seed.term_name,
            starts_on=self.seed.starts_on,
            ends_on=self.seed.ends_on,
        )

    def fetch_students(self, term_id: str) -> list[StudentDTO]:
        self._check_term(term_id)
        return list(self.seed.students)

    def fetch_programs(self, term_id: str) -> list[ProgramDTO]:
        self._check_term(term_id)
        return list(self.seed.programs)

    def fetch_course_offerings(self, term_id: str) -> list[CourseOfferingDTO]:
        self._check_term(term_id)
        return list(self.seed.course_offerings)

    def fetch_rooms(self, term_id: str) -> list[RoomDTO]:
        self._check_term(term_id)
        return list(self.seed.rooms)

    def fetch_enrollments(self, term_id: str) -> list[EnrollmentDTO]:
        self._check_term(term_id)
        return list(self.seed.enrollments)

    def fetch_faculty(self, term_id: str) -> list[FacultyDTO]:
        self._check_term(term_id)
        return list(self.seed.faculty)

    def fetch_requirement_progress(self, term_id: str) -> list[RequirementProgressDTO]:
        self._check_term(term_id)
        return list(self.seed.requirement_progress)

    def source_gaps(self, term_id: str) -> list[str]:
        self._check_term(term_id)
        return self.seed.source_gaps()

    def section_keys(self, term_id: str) -> list[SectionKey]:
        self._check_term(term_id)
        return [key for key in self.seed.sections if key.term_id == term_id]

    def read_sections(
        self, term_id: str, keys: list[SectionKey]
    ) -> dict[SectionKey, SectionRecordDTO]:
        """The fixture's record for each key, as a copy: callers cannot mutate the seed.

        Every record handed back is a deep copy of what the fixture holds, so a
        caller that edits a record (its `meeting_times` list included) changes
        only its own read, never the PeopleSoft the fixture stands for.
        """
        self._check_term(term_id)
        records: dict[SectionKey, SectionRecordDTO] = {}
        for key in keys:
            record = self.seed.sections.get(key)
            if record is None:
                continue
            record = record.model_copy(deep=True)
            if key in self.diverge_keys:
                # Differs from the fixture (the snapshot expectation) in a field
                # the schedule writes, so re-validation sees the divergence.
                record = record.model_copy(
                    update={
                        "capacity": record.capacity + 1000,
                        "meeting_times": ["DIVERGED"],
                    }
                )
            if key in self.sections_with_enrollments:
                record = record.model_copy(update={"enrolled": max(record.enrolled, 1)})
            records[key] = record
        return records

    def write_sections(
        self, term_id: str, writes: list[SectionWriteDTO]
    ) -> list[SectionWriteResultDTO]:
        self._check_term(term_id)
        results: list[SectionWriteResultDTO] = []
        for write in writes:
            self.writes.append(write)
            if write.key in self.fail_keys:
                results.append(
                    SectionWriteResultDTO(
                        key=write.key, status="ERROR", message="injected write failure"
                    )
                )
                continue
            existing = self.seed.sections.get(write.key)
            self.seed.sections[write.key] = SectionRecordDTO(
                key=write.key,
                capacity=write.capacity,
                faculty_id=write.faculty_id,
                room_id=write.room_id,
                meeting_times=list(write.meeting_times),
                enrolled=existing.enrolled if existing else 0,
            )
            results.append(SectionWriteResultDTO(key=write.key, status="OK"))
        return results

    def delete_sections(
        self, term_id: str, keys: list[SectionKey]
    ) -> list[SectionWriteResultDTO]:
        """Remove sections from the fixture; an enrollment-bearing section stays."""
        self._check_term(term_id)
        results: list[SectionWriteResultDTO] = []
        for key in keys:
            record = self.seed.sections.get(key)
            if record is not None and (
                record.enrolled > 0 or key in self.sections_with_enrollments
            ):
                results.append(
                    SectionWriteResultDTO(
                        key=key, status="ERROR", message="section holds enrollments"
                    )
                )
                continue
            self.seed.sections.pop(key, None)
            results.append(SectionWriteResultDTO(key=key, status="OK"))
        return results

    def write_count_for(self, schedule_version) -> int:
        """How many recorded writes targeted a schedule version's sections."""
        keys = set(schedule_version.sections)
        return sum(1 for write in self.writes if write.key in keys)
