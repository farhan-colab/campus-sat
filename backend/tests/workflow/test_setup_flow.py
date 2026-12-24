"""Seam 1: one-time setup master data, exercised through FastAPI + FakeIB.

The setup draft is validated against the configured term's snapshot (when one
exists), published as an immutable version and edited through the same
validator as the CSV import.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from campus_sat.db.models import SetupDraftRow
from campus_sat.ib.contracts import CourseOfferingDTO, RoomDTO
from campus_sat.ib.fake_ib import FakeIB
from tests.fixtures.term_fixture import make_term_fixture


def put_draft(client, registrar, body, **params):
    return client.put("/api/setup/draft", json=body, params=params, headers=registrar.headers)


def publish(client, registrar, setup, **params) -> str:
    stored = put_draft(client, registrar, setup, **params)
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/setup/publish", params=params, headers=registrar.headers)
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


@pytest.fixture()
def two_terms(client, registrar, term_fixture):
    """Snapshots for two terms, the default term's taken last (so it is newest).

    Term B offers BIO201, which term A does not: a course that only exists in
    the older snapshot. Returns `(term_a, term_b, snapshot_a, snapshot_b)`.
    """
    term_b = make_term_fixture(term_id="2027-SPRING")
    term_b.course_offerings.append(
        CourseOfferingDTO(course_id="BIO201", title="Intro Biology", units=3)
    )

    def take_snapshot(term_id: str) -> dict:
        resp = client.post(f"/api/terms/{term_id}/snapshots", headers=registrar.headers)
        assert resp.status_code == 201, resp.text
        return resp.json()

    app_ib = client.app.state.ib
    client.app.state.ib = FakeIB(term_b)
    try:
        snapshot_b = take_snapshot(term_b.term_id)
    finally:
        client.app.state.ib = app_ib
    snapshot_a = take_snapshot(term_fixture.term_id)
    return term_fixture.term_id, term_b.term_id, snapshot_a, snapshot_b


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


def test_faculty_without_contact_hour_limit_means_no_limit(client, registrar):
    stored = put_draft(client, registrar, {"faculty": [{"id": "F1", "courses": ["CS101"]}]})
    assert stored.status_code == 200, stored.text
    draft = client.get("/api/setup/draft", headers=registrar.headers).json()
    assert draft["faculty"] == [
        {"id": "F1", "courses": ["CS101"], "contact_hour_limit": None}
    ]

    explicit_zero = put_draft(
        client,
        registrar,
        {"faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": 0}]},
    )
    assert explicit_zero.status_code == 200, explicit_zero.text
    draft = client.get("/api/setup/draft", headers=registrar.headers).json()
    assert draft["faculty"][0]["contact_hour_limit"] == 0


def test_study_plan_must_cover_every_level(client, registrar, snapshot, term_fixture):
    resp = put_draft(
        client,
        registrar,
        {"study_plans": {"P1": {"1": ["CS101"]}}},
        term_id=term_fixture.term_id,
    )
    reasons = reasons_of(resp)
    assert "level" in reasons and "2" in reasons


def test_study_plan_levels_above_a_programme_count_are_rejected(
    client, registrar, snapshot, term_fixture
):
    plan = {str(level): ["CS101"] for level in range(1, 5)} | {"5": ["CS101"]}
    resp = put_draft(
        client,
        registrar,
        {"study_plans": {"P1": plan}},
        term_id=term_fixture.term_id,
    )
    reasons = reasons_of(resp)
    assert "level 5" in reasons and "4" in reasons


def test_unit_caps_need_a_finite_zero_bottom_band(client, registrar):
    no_bottom = put_draft(
        client, registrar, {"unit_caps": [{"min_cgpa": 1.0, "max_units": 18}]}
    )
    reasons = reasons_of(no_bottom)
    assert "bottom" in reasons and "0.0" in reasons

    good = put_draft(
        client,
        registrar,
        {
            "unit_caps": [
                {"min_cgpa": 0.0, "max_units": 18},
                {"min_cgpa": 3.5, "max_units": 21},
            ]
        },
    )
    assert good.status_code == 200, good.text

    # httpx refuses to encode NaN JSON itself; send the raw body a client could.
    non_finite = client.put(
        "/api/setup/draft",
        content=b'{"unit_caps": [{"min_cgpa": NaN, "max_units": 18}]}',
        headers={**registrar.headers, "Content-Type": "application/json"},
    )
    assert "finite" in reasons_of(non_finite)


def test_faculty_must_be_on_the_snapshot_roster(client, registrar, snapshot, term_fixture):
    params = {"term_id": term_fixture.term_id}
    unknown = put_draft(
        client,
        registrar,
        {"faculty": [{"id": "F9", "courses": ["CS101"], "contact_hour_limit": 6}]},
        **params,
    )
    reasons = reasons_of(unknown)
    assert "F9" in reasons and "roster" in reasons

    known = put_draft(
        client,
        registrar,
        {"faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": 6}]},
        **params,
    )
    assert known.status_code == 200, known.text


def test_building_programs_must_reference_known_programs(client, registrar, snapshot, term_fixture):
    params = {"term_id": term_fixture.term_id}
    resp = put_draft(
        client,
        registrar,
        {"partitions": {"building_programs": {"B01": ["P1", "P9"]}}},
        **params,
    )
    reasons = reasons_of(resp)
    assert "P9" in reasons and "program" in reasons

    # A known program is accepted, so the check is membership, not blanket rejection.
    good = put_draft(
        client, registrar, {"partitions": {"building_programs": {"B01": ["P1"]}}}, **params
    )
    assert good.status_code == 200, good.text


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
    resp = client.post(
        "/api/setup/publish", params={"term_id": term_fixture.term_id}, headers=registrar.headers
    )
    assert "ZZ999" in reasons_of(resp)


def test_validation_pins_the_configured_terms_snapshot(
    client, registrar, two_terms, audit_rows
):
    term_a, term_b, _, snapshot_b = two_terms
    setup = {"faculty": [{"id": "F1", "courses": ["BIO201"], "contact_hour_limit": 6}]}

    # BIO201 is offered only in term B's snapshot, and term A's is the newest.
    other_term = put_draft(client, registrar, setup, term_id=term_a)
    assert "BIO201" in reasons_of(other_term)

    version_id = publish(client, registrar, setup, term_id=term_b)

    version = get_version(client, registrar, version_id)
    assert version["snapshot_id"] == snapshot_b["snapshot_id"]
    entry = audit_rows.last("SETUP_PUBLISHED")
    assert entry.after["snapshot_id"] == snapshot_b["snapshot_id"]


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


def test_draft_updated_at_advances_on_each_save(client, registrar, valid_setup, session_factory):
    assert put_draft(client, registrar, valid_setup).status_code == 200
    with session_factory() as session:
        first = session.scalar(select(SetupDraftRow)).updated_at
    time.sleep(0.01)
    changed = valid_setup | {"partitions": {"building_campuses": {"B01": ["C01", "C02"]}}}
    assert put_draft(client, registrar, changed).status_code == 200
    with session_factory() as session:
        second = session.scalar(select(SetupDraftRow)).updated_at
    assert second > first


def test_un_pinned_save_keeps_the_draft_snapshot_pin(client, registrar, snapshot, term_fixture):
    setup = {"faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12}]}
    pinned = put_draft(client, registrar, setup, term_id=term_fixture.term_id)
    assert pinned.status_code == 200, pinned.text

    # Saving again without naming a term or snapshot must not clear the pin.
    un_pinned = put_draft(client, registrar, setup)
    assert un_pinned.status_code == 200, un_pinned.text

    published = client.post("/api/setup/publish", headers=registrar.headers)
    assert published.status_code == 201, published.text
    version = get_version(client, registrar, published.json()["setup_version_id"])
    assert version["snapshot_id"] == snapshot["snapshot_id"]


def test_reading_the_draft_reuses_the_row_it_loaded(
    client, registrar, valid_setup, monkeypatch
):
    assert put_draft(client, registrar, valid_setup).status_code == 200

    from campus_sat.setup import service as setup_service

    real_get_draft = setup_service.get_draft
    service_lookups: list[int] = []

    def counting_get_draft(session):
        service_lookups.append(1)
        return real_get_draft(session)

    # The route's own bound `get_draft` reads the row once; `draft_payload`
    # must reuse that row instead of fetching it again through the service.
    monkeypatch.setattr(setup_service, "get_draft", counting_get_draft)
    resp = client.get("/api/setup/draft", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    assert service_lookups == []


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


def test_csv_import_rejects_unknown_room(client, registrar, snapshot, tmp_csv, term_fixture):
    resp = client.post(
        "/api/setup/import",
        files=tmp_csv("room,course_type\nZZZ-R9,CS\nB01-R1,CS\n"),
        params={"term_id": term_fixture.term_id},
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


def test_csv_import_uses_the_drafts_stored_pin(
    client, registrar, snapshot, term_fixture, tmp_csv
):
    setup = {"faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12}]}
    assert put_draft(client, registrar, setup, term_id=term_fixture.term_id).status_code == 200
    resp = client.post(
        "/api/setup/import",
        files=tmp_csv("room,course_type\nZZZ-R9,CS\nB01-R1,CS\n"),
        headers=registrar.headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["loaded"] == 1
    assert body["rejected"][0]["row"] == 2
    assert "ZZZ-R9" in body["rejected"][0]["reason"]


def test_non_utf8_csv_upload_is_rejected_with_a_reason(client, registrar):
    resp = client.post(
        "/api/setup/import",
        files={"csv": ("setup.csv", b"\xff\xfe\x00not-utf8", "text/csv")},
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text
    errors = resp.json()["errors"]
    assert errors[0]["path"] == "csv"
    assert "UTF-8" in errors[0]["reason"]


def test_prefill_unknown_term_is_404(client, registrar):
    resp = client.get("/api/setup/draft?term_id=NOPE", headers=registrar.headers)
    assert resp.status_code == 404, resp.text
    assert "NOPE" in resp.json()["detail"]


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
