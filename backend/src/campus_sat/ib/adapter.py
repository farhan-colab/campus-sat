"""The `IBAdapter` port: everything the platform needs from PeopleSoft."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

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


@runtime_checkable
class IBAdapter(Protocol):
    """Integration Broker boundary. Implementations: `FakeIB`, `PeopleSoftIB`."""

    def fetch_term(self, term_id: str) -> TermDTO: ...

    def fetch_students(self, term_id: str) -> list[StudentDTO]: ...

    def fetch_programs(self, term_id: str) -> list[ProgramDTO]: ...

    def fetch_course_offerings(self, term_id: str) -> list[CourseOfferingDTO]: ...

    def fetch_rooms(self, term_id: str) -> list[RoomDTO]: ...

    def fetch_enrollments(self, term_id: str) -> list[EnrollmentDTO]: ...

    def fetch_faculty(self, term_id: str) -> list[FacultyDTO]: ...

    def fetch_requirement_progress(self, term_id: str) -> list[RequirementProgressDTO]: ...

    def read_sections(
        self, term_id: str, keys: list[SectionKey]
    ) -> dict[SectionKey, SectionRecordDTO]: ...

    def write_sections(
        self, term_id: str, writes: list[SectionWriteDTO]
    ) -> list[SectionWriteResultDTO]: ...


@runtime_checkable
class SourceGapReporting(Protocol):
    """Optional adapter capability: names the datasets IB cannot supply.

    Adapters that know their gaps implement this; snapshot ingestion records
    the reported names as `source_gaps`.
    """

    def source_gaps(self, term_id: str) -> list[str]: ...


@runtime_checkable
class SectionKeyReporting(Protocol):
    """Optional adapter capability: lists the term's existing section keys.

    `read_sections` needs keys, and the core port has no listing call, so an
    adapter that can enumerate sections implements this; snapshot ingestion
    then reads each key's section record into the snapshot.
    """

    def section_keys(self, term_id: str) -> list[SectionKey]: ...


@runtime_checkable
class SectionDeletion(Protocol):
    """Optional adapter capability: removes section records PeopleSoft holds.

    The core port only upserts (`write_sections`). An adapter that can remove a
    provisional section implements this so export can delete a stale section
    that holds no enrollments; a section holding enrollments is never removed
    by export (it is recorded as pending removal for the Registrar).
    """

    def delete_sections(
        self, term_id: str, keys: list[SectionKey]
    ) -> list[SectionWriteResultDTO]: ...
