"""Seam 1: one-time setup master data, exercised through FastAPI + FakeIB.

The setup draft is validated against the latest snapshot (when one exists),
published as an immutable version and edited through the same validator as
the CSV import.
"""

from __future__ import annotations

import pytest

from campus_sat.ib.contracts import CourseOfferingDTO, RoomDTO


def put_draft(client, registrar, body):
    return client.put("/api/setup/draft", json=body, headers=registrar.headers)


def publish(client, registrar, setup) -> str:
    stored = put_draft(client, registrar, setup)
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/setup/publish", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["setup_version_id"]


def get_version(client, registrar, version_id) -> dict:
    resp = client.get(f"/api/setup/versions/{version_id}", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def reasons_of(resp) -> str:
    assert resp.status_code == 422, resp.text
    return " ".join(error["reason"] for error in resp.json()["errors"])


@pytest.fixture()
def tmp_csv():
    """Build the multipart payload for an import from CSV text."""

    def make(body: str) -> dict:
        return {"csv": ("setup.csv", body.encode("utf-8"), "text/csv")}

    return make


@pytest.fixture()
def valid_setup() -> dict:
    """A setup draft that is valid against the term fixture's master data."""
    return {
        "partitions": {
            "building_campuses": {"B01": ["C01"]},
            "building_programs": {"B01": ["P1", "P2"]},
            "room_course_types": {"B01-R1": ["CS", "PHY"], "B01-LAB1": ["PHY"]},
        },
        "study_plans": {
            "P1": {"1": ["CS101"], "2": ["CS101"], "3": ["CS101"], "4": ["CS101"]},
            "P2": {"1": ["PHY101"], "2": ["PHY101"], "3": ["PHY101"], "4": ["PHY101"]},
        },
        "faculty": [
            {"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12},
            {"id": "F2", "courses": ["PHY101"], "contact_hour_limit": 10},
        ],
    }


@pytest.fixture()
def snapshot(client, registrar, term_fixture) -> dict:
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- validation before saving -------------------------------------------------


def test_invalid_setup_is_rejected_before_saving(client, registrar):
    bad = {
        "partitions": {"room_course_types": {"CHEM-LAB-1": ["CS"]}},  # chemistry lab for CS
        "faculty": [{"id": "F1", "courses": [], "contact_hour_limit": 12}],
    }
    resp = put_draft(client, registrar, bad)
    reasons = reasons_of(resp)
    assert "chemistry" in reasons and "no course" in reasons

    # Nothing was stored: the draft still has no room partitions and no faculty.
    draft = client.get("/api/setup/draft", headers=registrar.headers).json()
    assert draft["partitions"]["room_course_types"] == {}
    assert draft["faculty"] == []


def test_faculty_contact_hour_limit_cannot_be_negative(client, registrar):
    resp = put_draft(
        client,
        registrar,
        {"faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": -1}]},
    )
    assert "capacity" in reasons_of(resp)


def test_study_plan_must_cover_every_level(client, registrar, snapshot):
    resp = put_draft(client, registrar, {"study_plans": {"P1": {"1": ["CS101"]}}})
    reasons = reasons_of(resp)
    assert "level" in reasons and "2" in reasons


def test_chemistry_lab_may_only_host_chemistry_courses(client, registrar, term_fixture):
    term_fixture.rooms.append(
        RoomDTO(room_id="CHEM-LAB-1", building="B02", capacity=20, room_type="CHEM_LAB")
    )
    term_fixture.course_offerings.append(
        CourseOfferingDTO(course_id="CHEM101", title="Intro to Chemistry", units=4)
    )
    assert (
        client.post(
            f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers
        ).status_code
        == 201
    )

    bad = put_draft(
        client, registrar, {"partitions": {"room_course_types": {"CHEM-LAB-1": ["CS"]}}}
    )
    assert "chemistry" in reasons_of(bad)

    good = put_draft(
        client, registrar, {"partitions": {"room_course_types": {"CHEM-LAB-1": ["CHEM101"]}}}
    )
    assert good.status_code == 200, good.text


# --- draft storage ------------------------------------------------------------


def test_malformed_draft_is_rejected_with_a_reason(client, registrar):
    unknown = put_draft(client, registrar, {"partitions": {"room_course_typ": {"B01-R1": ["CS"]}}})
    assert "room_course_typ" in reasons_of(unknown)

    wrong_type = put_draft(client, registrar, {"faculty": [{"id": "F1", "courses": "CS101"}]})
    assert "courses" in reasons_of(wrong_type)


def test_draft_roundtrips_through_the_api(client, registrar, valid_setup):
    stored = put_draft(client, registrar, valid_setup)
    assert stored.status_code == 200, stored.text

    body = client.get("/api/setup/draft", headers=registrar.headers).json()
    assert body["partitions"]["room_course_types"] == {"B01-LAB1": ["PHY"], "B01-R1": ["CS", "PHY"]}
    assert body["study_plans"]["P1"]["3"] == ["CS101"]
    assert [faculty["id"] for faculty in body["faculty"]] == ["F1", "F2"]


def test_get_draft_prefills_faculty_from_ib(client, registrar, term_fixture):
    body = client.get(
        f"/api/setup/draft?term_id={term_fixture.term_id}", headers=registrar.headers
    ).json()
    assert body["faculty"] == [
        {"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12},
        {"id": "F2", "courses": ["PHY101"], "contact_hour_limit": 10},
    ]
    # IB holds no partitions or study plans: those stay empty until entered.
    assert body["partitions"]["building_campuses"] == {}
    assert body["study_plans"] == {}


# --- publishing ---------------------------------------------------------------


def test_publish_creates_immutable_version(client, registrar, valid_setup):
    v1 = publish(client, registrar, valid_setup)
    original = get_version(client, registrar, v1)

    v2 = publish(
        client,
        registrar,
        valid_setup | {"partitions": {"building_campuses": {"B01": ["C01", "C02"]}}},
    )

    assert v1 != v2
    assert get_version(client, registrar, v1) == original
    latest = get_version(client, registrar, v2)
    assert latest["version"] == original["version"] + 1
    assert latest["setup"]["partitions"]["building_campuses"] == {"B01": ["C01", "C02"]}
    # v1 still holds the partitions it was published with: versions never change.
    assert original["setup"]["partitions"]["building_campuses"] == {"B01": ["C01"]}
    assert original["published_by"] == registrar.actor_id


def test_publish_revalidates_against_the_snapshot(client, registrar, term_fixture):
    # Storable while no snapshot exists...
    stored = put_draft(
        client,
        registrar,
        {"faculty": [{"id": "F9", "courses": ["ZZ999"], "contact_hour_limit": 6}]},
    )
    assert stored.status_code == 200, stored.text
    assert (
        client.post(
            f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers
        ).status_code
        == 201
    )

    # ...but publishing validates against the snapshot and rejects it.
    resp = client.post("/api/setup/publish", headers=registrar.headers)
    assert "ZZ999" in reasons_of(resp)


def test_publish_without_a_draft_is_404(client, registrar):
    assert client.post("/api/setup/publish", headers=registrar.headers).status_code == 404


def test_unknown_setup_version_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.get(f"/api/setup/versions/{missing}", headers=registrar.headers).status_code == 404
    )


def test_publish_is_audited(client, registrar, valid_setup, audit_rows):
    version_id = publish(client, registrar, valid_setup)
    entry = audit_rows.last("SETUP_PUBLISHED")
    assert entry.entity_id == version_id
    assert entry.actor_id == registrar.actor_id
    assert entry.before is None
    assert entry.after["faculty"][0]["id"] == "F1"


def test_draft_edit_is_audited(client, registrar, valid_setup, audit_rows):
    put_draft(client, registrar, valid_setup)
    entry = audit_rows.last("SETUP_DRAFT_UPDATED")
    assert entry.actor_id == registrar.actor_id
    assert entry.after["partitions"]["building_campuses"] == {"B01": ["C01"]}


# --- CSV import ---------------------------------------------------------------


def test_csv_import_validates_rows(client, registrar, tmp_csv):
    resp = client.post(
        "/api/setup/import",
        files=tmp_csv("room,course_type\nB01-R1,CS\n,PHY\n"),
        headers=registrar.headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["loaded"] == 1
    assert body["rejected"][0]["reason"]
    assert body["rejected"][0]["row"] == 3  # file line number of ",PHY"

    draft = client.get("/api/setup/draft", headers=registrar.headers).json()
    assert draft["partitions"]["room_course_types"] == {"B01-R1": ["CS"]}


def test_csv_import_rejects_unknown_room(client, registrar, snapshot, tmp_csv):
    resp = client.post(
        "/api/setup/import",
        files=tmp_csv("room,course_type\nZZZ-R9,CS\nB01-R1,CS\n"),
        headers=registrar.headers,
    )
    body = resp.json()
    assert body["loaded"] == 1
    assert body["rejected"][0]["row"] == 2
    assert "ZZZ-R9" in body["rejected"][0]["reason"]


def test_csv_import_rejects_an_unrecognised_header(client, registrar, tmp_csv):
    resp = client.post(
        "/api/setup/import",
        files=tmp_csv("nonsense,columns\nA,B\n"),
        headers=registrar.headers,
    )
    body = resp.json()
    assert body["loaded"] == 0
    assert body["rejected"][0]["reason"]


# --- access control -----------------------------------------------------------


def test_setup_edit_requires_capability(client, non_registrar, tmp_csv):
    headers = non_registrar.headers
    assert client.get("/api/setup/draft", headers=headers).status_code == 403
    assert client.put("/api/setup/draft", json={}, headers=headers).status_code == 403
    assert client.post("/api/setup/publish", headers=headers).status_code == 403
    assert (
        client.post(
            "/api/setup/import",
            files=tmp_csv("room,course_type\nB01-R1,CS\n"),
            headers=headers,
        ).status_code
        == 403
    )


def test_setup_requires_actor(client):
    assert client.get("/api/setup/draft").status_code == 401
    assert client.put("/api/setup/draft", json={}).status_code == 401
