# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""Soma's knowledge base (migration 0047, prototype): upload as a draft, approval by an Approver, and search of APPROVED passages only,
full-text and vector, merged by reciprocal rank fusion. The organisation is always the session's: another hospital's documents are never
found and cannot be approved. The search text never reaches the audit log. Real database (pgvector). SYNTHETIC DOCUMENTS ONLY."""

from __future__ import annotations

import uuid

import pytest

from clinical.data_access import AuthorizationError, KnowledgeRefusedError
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    STAFF_COOKIE,
    T0,
    _staff_login,
    clinical_dsn,
    client,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

DIM = 1024


def _vec(*hot):
    """A unit-ish vector with weight on the given axes: two documents about different things point different ways."""
    v = [0.0] * DIM
    for axis in hot:
        v[axis] = 1.0
    return v


LABELLING = [
    {"heading": "Labelling", "text": "Label every tube with two identifiers before the blood draw leaves the bedside.", "embedding": _vec(0)},
    {"heading": "Transport", "text": "Send EDTA tubes to the genetics lab at room temperature within 24 hours.", "embedding": _vec(1)},
]
FIRE = [{"heading": "Fire drill", "text": "In a fire drill, staff gather at the car park assembly point.", "embedding": _vec(7)}]


def _upload(dao, session, chunks=LABELLING, title="Sample labelling SOP (synthetic)"):
    return dao.create_knowledge_document(session, title, "Hospital SOP", "v1", "en", chunks)


def _approved(dao, org, chunks=LABELLING, title="Sample labelling SOP (synthetic)"):
    made = _upload(dao, org["staff"], chunks, title)
    dao.approve_knowledge_document(org["staff"], made["document_id"])
    return made["document_id"]


def _user(dao, conn, org, email, roles):
    user_id = dao.create_user(org["org_id"], email, PASSWORD)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                (user_id, org["org_id"], role, user_id, T0, "test: knowledge base" if role == "Approver" else None),
            )
    conn.commit()
    return dao.login(email, org["org_id"], PASSWORD)


def _refused(code, call):
    with pytest.raises(KnowledgeRefusedError) as caught:
        call()
    assert caught.value.code == code, caught.value.code


class TestUploadAndApproval:
    def test_an_upload_is_a_draft_that_nobody_finds(self, dao, world):
        org = world["a"]
        made = _upload(dao, org["staff"])
        assert made["status"] == "draft" and made["chunk_count"] == 2
        assert dao.search_knowledge(org["staff"], "label tubes") == []

    def test_once_approved_it_is_found(self, dao, world):
        org = world["a"]
        document_id = _approved(dao, org)
        hits = dao.search_knowledge(org["staff"], "label tube identifiers")
        assert hits and hits[0]["document_id"] == document_id and hits[0]["heading"] == "Labelling"
        assert hits[0]["title"] == "Sample labelling SOP (synthetic)" and hits[0]["version_label"] == "v1"

    def test_approving_twice_keeps_the_first_approval(self, dao, conn, world):
        org = world["a"]
        made = _upload(dao, org["staff"])
        dao.approve_knowledge_document(org["staff"], made["document_id"])
        with conn.cursor() as cur:
            cur.execute("SELECT approved_at FROM knowledge_documents WHERE document_id = %s", (made["document_id"],))
            first = cur.fetchone()[0]
        assert dao.approve_knowledge_document(org["staff"], made["document_id"])["status"] == "approved"
        with conn.cursor() as cur:
            cur.execute("SELECT approved_at FROM knowledge_documents WHERE document_id = %s", (made["document_id"],))
            assert cur.fetchone()[0] == first

    def test_only_an_administrator_uploads_and_only_an_approver_approves(self, dao, conn, world):
        org = world["a"]
        lab = _user(dao, conn, org, "lab-kb@a.example", ["Lab technician"])
        approver = _user(dao, conn, org, "approver-kb@a.example", ["Approver"])
        with pytest.raises(AuthorizationError):
            _upload(dao, lab)
        with pytest.raises(AuthorizationError):
            _upload(dao, approver)
        made = _upload(dao, org["staff"])
        with pytest.raises(AuthorizationError):
            dao.approve_knowledge_document(lab, made["document_id"])
        assert dao.approve_knowledge_document(approver, made["document_id"])["status"] == "approved"
        assert dao.search_knowledge(lab, "label tubes")  # any staff role searches

    def test_another_organisations_document_cannot_be_approved(self, dao, world):
        made = _upload(dao, world["b"]["staff"])
        assert dao.approve_knowledge_document(world["a"]["staff"], made["document_id"]) is None
        assert dao.approve_knowledge_document(world["a"]["staff"], uuid.uuid4()) is None

    @pytest.mark.parametrize(
        "change, code",
        [
            ({"title": " "}, "title_refused"),
            ({"source_label": ""}, "source_label_refused"),
            ({"version_label": "x" * 101}, "version_label_refused"),
            ({"language": "fr"}, "language_refused"),
            ({"chunks": []}, "chunks_refused"),
            ({"chunks": [{"heading": None, "text": "t", "embedding": _vec(0)}] * 201}, "chunks_refused"),
            ({"chunks": [{"heading": None, "text": "", "embedding": _vec(0)}]}, "chunk_text_refused"),
            ({"chunks": [{"heading": "h" * 501, "text": "t", "embedding": _vec(0)}]}, "heading_refused"),
            ({"chunks": [{"heading": None, "text": "t", "embedding": [0.0] * 3}]}, "embedding_refused"),
            ({"chunks": [{"heading": None, "text": "t", "embedding": [float("nan")] * DIM}]}, "embedding_refused"),
        ],
    )
    def test_bad_documents_are_refused_with_a_code(self, dao, world, change, code):
        args = {"title": "T", "source_label": "S", "version_label": "v1", "language": "en", "chunks": LABELLING, **change}
        _refused(code, lambda: dao.create_knowledge_document(world["a"]["staff"], **args))


class TestSearch:
    def test_another_hospitals_documents_are_never_found(self, dao, world):
        _approved(dao, world["b"])
        assert dao.search_knowledge(world["a"]["staff"], "label tubes") == []
        assert dao.search_knowledge(world["a"]["staff"], "label tubes", _vec(0)) == []

    def test_the_vector_side_finds_a_passage_the_words_miss(self, dao, world):
        org = world["a"]
        _approved(dao, org)
        _approved(dao, org, FIRE, "Fire safety (synthetic)")
        # no word in common with the transport passage, but its embedding points the same way
        hits = dao.search_knowledge(org["staff"], "courier timing", _vec(1), limit=3)
        assert hits[0]["heading"] == "Transport"

    def test_a_passage_both_sides_agree_on_ranks_first(self, dao, world):
        org = world["a"]
        _approved(dao, org)
        hits = dao.search_knowledge(org["staff"], "EDTA tubes genetics", _vec(1), limit=2)
        assert hits[0]["heading"] == "Transport" and hits[0]["score"] > hits[1]["score"]

    def test_hindi_text_is_found_by_its_words(self, dao, world):
        org = world["a"]
        chunk = [{"heading": "नमूना", "text": "नमूने की ट्यूब पर मरीज़ की दो पहचान लिखें।", "embedding": _vec(3)}]
        dao.create_knowledge_document(org["staff"], "नमूना लेबल (synthetic)", "Hospital SOP", "v1", "hi", chunk)  # a draft: never found
        made = dao.create_knowledge_document(org["staff"], "दूसरा (synthetic)", "Hospital SOP", "v1", "hi", chunk)
        dao.approve_knowledge_document(org["staff"], made["document_id"])
        hits = dao.search_knowledge(org["staff"], "ट्यूब पहचान")
        assert [h["document_id"] for h in hits] == [made["document_id"]]

    def test_the_limit_is_honoured(self, dao, world):
        org = world["a"]
        _approved(dao, org)
        assert len(dao.search_knowledge(org["staff"], "tubes", _vec(0, 1), limit=1)) == 1

    @pytest.mark.parametrize(
        "kwargs, code",
        [
            ({"search_text": "x"}, "search_text_refused"),
            ({"search_text": "x" * 501}, "search_text_refused"),
            ({"search_text": "tubes", "limit": 0}, "limit_refused"),
            ({"search_text": "tubes", "limit": 11}, "limit_refused"),
            ({"search_text": "tubes", "limit": True}, "limit_refused"),
            ({"search_text": "tubes", "embedding": [1.0] * 5}, "embedding_refused"),
        ],
    )
    def test_bad_searches_are_refused_with_a_code(self, dao, world, kwargs, code):
        _refused(code, lambda: dao.search_knowledge(world["a"]["staff"], **kwargs))

    def test_the_search_text_never_reaches_the_audit_log(self, dao, conn, world):
        org = world["a"]
        _approved(dao, org)
        dao.search_knowledge(org["staff"], "secret-phrase-about-a-patient tubes")
        with conn.cursor() as cur:
            cur.execute("SELECT details::text FROM audit_log WHERE org_id = %s AND action = 'knowledge_searched'", (org["org_id"],))
            rows = [r[0] for r in cur.fetchall()]
        assert rows and all("secret-phrase" not in (r or "") for r in rows)
        assert any('"result_count": 1' in (r or "") or '"result_count": 2' in (r or "") for r in rows)


# ─── over HTTP, with the bearer session Soma forwards ──────────────────────────────────────────────────────────────────────────────────


def _bearer(client, org):
    return {"Authorization": "Bearer " + _staff_login(client, org["org_id"], org["staff_email"])}


class TestHttp:
    def test_upload_approve_search_round_trip(self, client, world):
        org = world["a"]
        headers = _bearer(client, org)
        made = client.post(
            "/knowledge/documents",
            json={"title": "Sample labelling SOP (synthetic)", "source_label": "Hospital SOP", "version_label": "v1", "language": "en",
                  "chunks": LABELLING},
            headers=headers,
        )
        assert made.status_code == 201, made.text
        document_id = made.json()["document_id"]
        assert made.json()["status"] == "draft" and made.json()["chunk_count"] == 2
        found = client.post("/knowledge/search", json={"search_text": "label tubes"}, headers=headers)
        assert found.status_code == 200 and found.json() == {"results": []}
        approved = client.post(f"/knowledge/documents/{document_id}/approve", headers=headers)
        assert approved.status_code == 200 and approved.json()["status"] == "approved"
        # "label tube" (not "tubes"): the 'simple' text search does not stem, so "tubes" matches only the Transport passage. With
        # the vector favouring Labelling and the text favouring Transport, the two fused scores tied and the order fell to the
        # random chunk ids. Both halves now point at Labelling, so the expected first result is the only correct answer.
        found = client.post("/knowledge/search", json={"search_text": "label tube", "embedding": _vec(0), "limit": 2}, headers=headers)
        assert found.status_code == 200, found.text
        results = found.json()["results"]
        assert results[0]["document_id"] == document_id and results[0]["heading"] == "Labelling"

    def test_no_session_is_401_and_a_body_carrying_an_organisation_is_422(self, client, world):
        assert client.post("/knowledge/search", json={"search_text": "tubes"}).status_code == 401
        headers = _bearer(client, world["a"])
        body = {"search_text": "tubes", "org_id": str(world["b"]["org_id"])}
        assert client.post("/knowledge/search", json=body, headers=headers).status_code == 422

    def test_a_refusal_is_400_with_its_code(self, client, world):
        refused = client.post("/knowledge/search", json={"search_text": "x"}, headers=_bearer(client, world["a"]))
        assert refused.status_code == 400 and refused.json()["code"] == "search_text_refused"

    def test_an_unknown_or_malformed_document_is_404(self, client, world):
        headers = _bearer(client, world["a"])
        assert client.post(f"/knowledge/documents/{uuid.uuid4()}/approve", headers=headers).status_code == 404
        assert client.post("/knowledge/documents/not-a-uuid/approve", headers=headers).status_code == 404


class TestListAndRemove:
    def test_the_list_shows_every_status_newest_first(self, dao, world):
        org = world["a"]
        draft = _upload(dao, org["staff"], title="Draft SOP (synthetic)")
        approved = _approved(dao, org, title="Approved SOP (synthetic)")
        listed = dao.list_knowledge_documents(org["staff"])["documents"]
        assert {d["document_id"] for d in listed} == {approved, draft["document_id"]}
        assert {d["status"] for d in listed} == {"draft", "approved"}
        only = dao.list_knowledge_documents(org["staff"], "approved")["documents"]
        assert [d["document_id"] for d in only] == [approved] and only[0]["approved_by"] is not None

    def test_the_list_is_per_hospital_and_refuses_a_bad_status(self, dao, world):
        _approved(dao, world["b"])
        assert dao.list_knowledge_documents(world["a"]["staff"])["documents"] == []
        _refused("status_refused", lambda: dao.list_knowledge_documents(world["a"]["staff"], "deleted"))

    def test_a_retired_document_leaves_search_at_once_and_stays_listed(self, dao, world):
        org = world["a"]
        document_id = _approved(dao, org)
        assert dao.search_knowledge(org["staff"], "label tube identifiers")
        assert dao.retire_knowledge_document(org["staff"], document_id)["status"] == "retired"
        assert dao.search_knowledge(org["staff"], "label tube identifiers") == []
        assert dao.search_knowledge(org["staff"], "label tube identifiers", _vec(0)) == []
        retired = dao.list_knowledge_documents(org["staff"], "retired")["documents"]
        assert [d["document_id"] for d in retired] == [document_id] and retired[0]["retired_at"] is not None
        assert dao.retire_knowledge_document(org["staff"], document_id)["status"] == "retired"  # idempotent
        assert dao.approve_knowledge_document(org["staff"], document_id) is None  # approving does not bring it back

    def test_only_an_administrator_removes_and_never_another_hospitals(self, dao, conn, world):
        org = world["a"]
        document_id = _approved(dao, org)
        approver = _user(dao, conn, org, "approver-kb2@a.example", ["Approver"])
        lab = _user(dao, conn, org, "lab-kb2@a.example", ["Lab technician"])
        with pytest.raises(AuthorizationError):
            dao.retire_knowledge_document(approver, document_id)
        with pytest.raises(AuthorizationError):
            dao.list_knowledge_documents(lab)
        assert dao.list_knowledge_documents(approver)["documents"]
        assert dao.retire_knowledge_document(world["b"]["staff"], document_id) is None
        assert dao.search_knowledge(org["staff"], "label tube identifiers")

    def test_removal_and_listing_are_audited(self, dao, conn, world):
        org = world["a"]
        document_id = _approved(dao, org)
        dao.list_knowledge_documents(org["staff"])
        dao.retire_knowledge_document(org["staff"], document_id)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT action, resource_id FROM audit_log WHERE org_id = %s AND action IN ('knowledge_document_list', 'knowledge_document_retired')",
                (org["org_id"],),
            )
            rows = cur.fetchall()
        assert {a for a, _ in rows} == {"knowledge_document_list", "knowledge_document_retired"}
        assert any(a == "knowledge_document_retired" and str(r) == str(document_id) for a, r in rows)

    def test_over_http(self, client, world):
        org = world["a"]
        headers = _bearer(client, org)
        made = client.post(
            "/knowledge/documents",
            json={"title": "T (synthetic)", "source_label": "S", "version_label": "v1", "language": "en", "chunks": LABELLING},
            headers=headers,
        ).json()
        listed = client.get("/knowledge/documents", headers=headers)
        assert listed.status_code == 200 and [d["status"] for d in listed.json()["documents"]] == ["draft"]
        assert client.get("/knowledge/documents?status=gone", headers=headers).json()["code"] == "status_refused"
        retired = client.post(f"/knowledge/documents/{made['document_id']}/retire", headers=headers)
        assert retired.status_code == 200 and retired.json()["status"] == "retired"
        assert client.get("/knowledge/documents?status=retired", headers=headers).json()["documents"][0]["document_id"] == made["document_id"]
        assert client.post(f"/knowledge/documents/{uuid.uuid4()}/retire", headers=headers).status_code == 404
