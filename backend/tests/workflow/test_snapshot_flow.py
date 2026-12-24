"""Seam 1: the term workflow API, exercised through FastAPI + FakeIB."""

from __future__ import annotations

import uuid
from collections import defaultdict

from fastapi.testclient import TestClient
from sqlalchemy import select

from campus_sat.db.models import SnapshotRow
from campus_sat.ib.contracts import SectionKey, SectionRecordDTO
from campus_sat.ib.fake_ib import FakeIB
from campus_sat.main import create_app
from tests.fixtures.term_fixture import make_student

#: Every dataset the snapshot must persist normalised rows for.
DATASETS = {
    "term",
    "students",
    "programs",
    "course_offerings",
    "rooms",
    "enrollments",
    "faculty",
    "requirement_progress",
    "sections",
}


def create_snapshot_via_api(client, registrar, term_id: str) -> str:
    resp = client.post(f"/api/terms/{term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["snapshot_id"]


def test_registrar_can_create_and_read_snapshot(client, registrar, term_fixture):
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201
    body = resp.json()
    assert body["term_id"] == term_fixture.term_id
    assert body["contents"]["students"] == len(term_fixture.students)
    assert body["source_gaps"] == ["faculty_preferences", "study_plans", "cgpa_unit_caps"]

    read = client.get(f"/api/snapshots/{body['snapshot_id']}", headers=registrar.headers)
    assert read.status_code == 200
    assert read.json() == body


def test_snapshot_persists_normalised_rows_for_every_dataset(
    client, registrar, term_fixture, session_factory
):
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()

    # The brief's count accessor keeps working at the top level of `contents`...
    assert body["contents"]["students"] == len(term_fixture.students)
    assert body["contents"]["programs"] == len(term_fixture.programs)
    # ...and the normalised rows are exposed alongside it.
    rows = body["contents"]["rows"]
    assert set(rows) == DATASETS
    assert [row["student_id"] for row in rows["students"]] == [
        student.student_id for student in term_fixture.students
    ]
    assert rows["term"][0]["term_id"] == term_fixture.term_id
    assert [offering["course_id"] for offering in rows["course_offerings"]] == ["CS101", "PHY101"]
    assert [section["section"] for section in rows["sections"]] == ["001"]
    assert rows["sections"][0]["course_id"] == "CS101"
    assert rows["sections"][0]["capacity"] == 60
    assert rows["sections"][0]["meeting_times"] == ["MWF 09:00-09:50"]

    # The rows are also persisted relationally, keyed to the snapshot id.
    with session_factory() as session:
        stored = session.scalars(
            select(SnapshotRow)
            .where(SnapshotRow.snapshot_id == uuid.UUID(body["snapshot_id"]))
            .order_by(SnapshotRow.dataset, SnapshotRow.ordinal)
        ).all()
    by_dataset: dict[str, list[SnapshotRow]] = defaultdict(list)
    for row in stored:
        by_dataset[row.dataset].append(row)
    assert set(by_dataset) == DATASETS
    assert [
        row.payload["student_id"] for row in sorted(by_dataset["students"], key=lambda r: r.ordinal)
    ] == [student.student_id for student in term_fixture.students]
    assert [row.ordinal for row in by_dataset["students"]] == [0, 1]


class RecordingFakeIB(FakeIB):
    """FakeIB that records the section keys read during ingestion."""

    def __init__(self, seed) -> None:
        super().__init__(seed)
        self.section_reads: list[list[SectionKey]] = []

    def read_sections(self, term_id, keys):
        self.section_reads.append(list(keys))
        return super().read_sections(term_id, keys)


def test_snapshot_reads_the_terms_sections_from_ib(
    session_factory, term_fixture, actors, registrar
):
    ib = RecordingFakeIB(term_fixture)
    client = TestClient(
        create_app(ib=ib, session_factory=session_factory, actors=actors)
    )
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text

    expected_keys = [key for key in term_fixture.sections if key.term_id == term_fixture.term_id]
    assert ib.section_reads == [expected_keys]
    assert [row["section"] for row in resp.json()["contents"]["rows"]["sections"]] == ["001"]

    # Reading the snapshot back never re-consults IB.
    client.get(f"/api/snapshots/{resp.json()['snapshot_id']}", headers=registrar.headers)
    assert len(ib.section_reads) == 1


def test_snapshot_is_immutable(client, registrar, term_fixture):
    original_student_ids = [student.student_id for student in term_fixture.students]
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)

    # Mutate the live IB fixture in place: a new student, and the CS101 section's
    # payload value changed. The frozen snapshot must keep the payload it stored.
    term_fixture.students.append(make_student())
    cs101 = SectionKey(term_id=term_fixture.term_id, course_id="CS101", section="001")
    term_fixture.sections[cs101] = SectionRecordDTO(
        key=cs101, capacity=999, meeting_times=["CHANGED"]
    )
    term_fixture.sections[
        SectionKey(term_id=term_fixture.term_id, course_id="PHY101", section="001")
    ] = SectionRecordDTO(
        key=SectionKey(term_id=term_fixture.term_id, course_id="PHY101", section="001"),
        capacity=40,
    )
    again = client.get(f"/api/snapshots/{sid}", headers=registrar.headers).json()
    assert again["contents"]["students"] == len(term_fixture.students) - 1
    student_rows = again["contents"]["rows"]["students"]
    assert len(student_rows) == len(original_student_ids)
    assert [row["student_id"] for row in student_rows] == original_student_ids
    assert all(row["student_id"] != term_fixture.students[-1].student_id for row in student_rows)
    assert len(again["contents"]["rows"]["sections"]) == 1
    stored_section = again["contents"]["rows"]["sections"][0]
    assert stored_section["capacity"] == 60
    assert stored_section["meeting_times"] == ["MWF 09:00-09:50"]


def test_snapshot_requires_capability(client, non_registrar):
    assert client.post("/api/terms/T1/snapshots", headers=non_registrar.headers).status_code == 403


def test_snapshot_list_route_returns_created_snapshots(client, registrar, term_fixture):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    listed = client.get("/api/snapshots", headers=registrar.headers)
    assert listed.status_code == 200
    assert [row["snapshot_id"] for row in listed.json()] == [sid]
    assert listed.json()[0]["contents"]["students"] == len(term_fixture.students)


def test_unknown_snapshot_or_term_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/snapshots/{missing}", headers=registrar.headers).status_code == 404
    assert client.post("/api/terms/NOPE/snapshots", headers=registrar.headers).status_code == 404


def test_missing_actor_header_is_401(client):
    assert client.post("/api/terms/T1/snapshots").status_code == 401


def test_snapshot_pull_is_audited(client, registrar, term_fixture, audit_rows):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    assert audit_rows.last("SNAPSHOT_CREATED").entity_id == sid


def test_raw_payloads_are_exposed_for_audit(client, registrar, term_fixture, non_registrar):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    raw = client.get(f"/api/snapshots/{sid}/raw", headers=registrar.headers)
    assert raw.status_code == 200
    body = raw.json()
    assert body["term"]["term_id"] == term_fixture.term_id
    assert [row["student_id"] for row in body["students"]] == [
        student.student_id for student in term_fixture.students
    ]
    # Raw payloads are audit data: AUDIT_VIEW is required.
    assert client.get(f"/api/snapshots/{sid}/raw").status_code == 401
    viewer = client.get(f"/api/snapshots/{sid}/raw", headers=non_registrar.headers)
    assert viewer.status_code == 200


def test_dev_app_serves_registrar_snapshot(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    from campus_sat.dev import DEV_TERM_ID
    from campus_sat.main import build_dev_app

    with TestClient(build_dev_app()) as client:
        created = client.post(
            f"/api/terms/{DEV_TERM_ID}/snapshots", headers={"X-Actor-Id": "registrar"}
        )
        assert created.status_code == 201, created.text
        snapshot_id = created.json()["snapshot_id"]

        read = client.get(f"/api/snapshots/{snapshot_id}", headers={"X-Actor-Id": "registrar"})
        assert read.status_code == 200
        assert read.json() == created.json()

        listed = client.get("/api/snapshots", headers={"X-Actor-Id": "registrar"})
        assert [row["snapshot_id"] for row in listed.json()] == [snapshot_id]


def test_dev_app_rejects_unknown_actor(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    from campus_sat.main import build_dev_app

    with TestClient(build_dev_app()) as client:
        assert client.get("/api/snapshots", headers={"X-Actor-Id": "nobody"}).status_code == 401


def test_dev_entrypoint_is_runnable():
    from campus_sat import __main__ as entrypoint

    assert callable(entrypoint.main)


def test_dev_actors_hold_every_capability():
    from campus_sat.dev import make_dev_actors
    from campus_sat.rbac.capabilities import Capability

    registrar = make_dev_actors().find("registrar")
    assert registrar is not None
    assert registrar.capabilities == frozenset(Capability)
