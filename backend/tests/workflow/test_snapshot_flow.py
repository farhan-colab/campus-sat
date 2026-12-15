"""Seam 1: the term workflow API, exercised through FastAPI + FakeIB."""

from __future__ import annotations

from tests.fixtures.term_fixture import make_student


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


def test_snapshot_is_immutable(client, registrar, term_fixture):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    term_fixture.students.append(make_student())
    again = client.get(f"/api/snapshots/{sid}", headers=registrar.headers).json()
    assert again["contents"]["students"] == len(term_fixture.students) - 1


def test_snapshot_requires_capability(client, non_registrar):
    assert client.post("/api/terms/T1/snapshots", headers=non_registrar.headers).status_code == 403


def test_snapshot_list_route_returns_created_snapshots(client, registrar, term_fixture):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    listed = client.get("/api/snapshots", headers=registrar.headers)
    assert listed.status_code == 200
    assert [row["snapshot_id"] for row in listed.json()] == [sid]


def test_unknown_snapshot_or_term_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/snapshots/{missing}", headers=registrar.headers).status_code == 404
    assert client.post("/api/terms/NOPE/snapshots", headers=registrar.headers).status_code == 404


def test_missing_actor_header_is_401(client):
    assert client.post("/api/terms/T1/snapshots").status_code == 401


def test_snapshot_pull_is_audited(client, registrar, term_fixture, audit_rows):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    assert audit_rows.last("SNAPSHOT_CREATED").entity_id == sid
