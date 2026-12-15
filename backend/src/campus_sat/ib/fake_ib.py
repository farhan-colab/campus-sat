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
    """`IBAdapter` over an in-memory `TermFixture`."""

    def __init__(self, seed: TermFixture) -> None:
        self.seed = seed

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
        self._check_term(term_id)
        return {key: self.seed.sections[key] for key in keys if key in self.seed.sections}

    def write_sections(
        self, term_id: str, writes: list[SectionWriteDTO]
    ) -> list[SectionWriteResultDTO]:
        self._check_term(term_id)
        results: list[SectionWriteResultDTO] = []
        for write in writes:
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
