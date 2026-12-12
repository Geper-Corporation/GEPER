"""
QA-BUG-002 regression: registering the same person twice (same normalised name, date of birth and sex) inside one organisation is DETECTED, and
the registering clinician must make a reasoned, AUDITED decision. Nothing is merged automatically and nothing is blocked for good.

Pinned here: the first registration is 201; the same identity again is a 409 that writes nothing and names only this organisation's candidates; the
decision "register anyway" (needs a reason) creates the second patient and records the decision; the decision "use existing" (needs a reason and a
genuine candidate) creates nothing and records the decision; both are audited; matching is organisation-scoped (another tenant's identical patient
is neither a candidate nor visible), case/punctuation/whitespace-insensitive, and different date of birth or sex is never a candidate; only an
Orderer decides; and the migration is reversible only while no decision exists.
"""

from __future__ import annotations

import datetime as dt
import pathlib

import psycopg
import pytest

from clinical.data_access import (
    AuthorizationError,
    NotFoundError,
    PossibleDuplicatePatientError,
    normalise_person_name,
)
from clinical.tests import test_w162_registration_and_consent as _w162
from clinical.tests.test_staff_read_endpoints import _cookie

client = _w162.client
clinical_dsn = _w162.clinical_dsn
conn = _w162.conn
dao = _w162.dao
reader = _w162.reader
reset_the_login_throttle = _w162.reset_the_login_throttle
world = _w162.world

MIGRATIONS = pathlib.Path(__file__).resolve().parents[1]
DOB = dt.date(1990, 5, 4)


def _patient_count(conn, org_id):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM patients WHERE org_id = %s", (org_id,))
        return cur.fetchone()[0]


def _decisions(conn, org_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT decision, patient_id, matched_patient_ids, reason, decided_by FROM patient_duplicate_decisions WHERE org_id = %s ORDER BY decided_at",
            (org_id,),
        )
        return cur.fetchall()


def _audit_count(conn, action):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM audit_log WHERE action = %s", (action,))
        return cur.fetchone()[0]


class TestTheNormalisedKey:
    @pytest.mark.parametrize(
        "a, b",
        [
            ("Asha Rao", "asha rao"),
            ("Asha  Rao", "Asha Rao"),
            ("  Asha Rao ", "Asha Rao"),
            ("Asha. Rao", "Asha Rao"),
            ("O'Brien", "O Brien"),
            ("ＡＳＨＡ Rao", "asha rao"),  # full-width letters (NFKC)
        ],
    )
    def test_these_are_the_same_person_key(self, a, b):
        assert normalise_person_name(a) == normalise_person_name(b)

    @pytest.mark.parametrize("a, b", [("Asha Rao", "Asha Rau"), ("Asha Rao", "Rao Asha"), ("José", "Jose")])
    def test_these_are_deliberately_not_the_same_key(self, a, b):
        assert normalise_person_name(a) != normalise_person_name(b)

    def test_devanagari_is_not_damaged(self):
        assert normalise_person_name("आशा राव") == "आशा राव"
        assert normalise_person_name("आशा राव") != normalise_person_name("आशा रव")


class TestDetection:
    def test_the_same_identity_again_is_detected_and_nothing_is_written(self, world, dao, conn):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        before = _patient_count(conn, a["org_id"])
        with pytest.raises(PossibleDuplicatePatientError) as caught:
            dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        assert [c["patient_id"] for c in caught.value.candidates] == [first]
        assert _patient_count(conn, a["org_id"]) == before
        assert _decisions(conn, a["org_id"]) == []

    def test_case_punctuation_and_spacing_do_not_hide_a_duplicate(self, world, dao):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        with pytest.raises(PossibleDuplicatePatientError):
            dao.create_patient(a["orderer"], "  ASHA   rao. ", DOB, "F")

    @pytest.mark.parametrize("dob, sex", [(dt.date(1990, 5, 5), "F"), (DOB, "M")])
    def test_a_different_date_of_birth_or_sex_is_not_a_candidate(self, world, dao, dob, sex):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        assert dao.create_patient(a["orderer"], "Asha Rao", dob, sex)

    def test_a_disabled_patient_is_not_a_candidate(self, world, dao, conn):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        with conn.cursor() as cur:
            cur.execute("UPDATE patients SET disabled = TRUE WHERE patient_id = %s", (first,))
        conn.commit()
        assert dao.create_patient(a["orderer"], "Asha Rao", DOB, "F") != first

    def test_matching_is_scoped_to_the_organisation(self, world, dao):
        dao.create_patient(world["b"]["orderer"], "Asha Rao", DOB, "F")
        # the same identity in ANOTHER organisation is neither a candidate nor a 409 here
        assert dao.create_patient(world["a"]["orderer"], "Asha Rao", DOB, "F")

    def test_the_ordinary_registration_audit_row_is_unchanged(self, world, dao, conn):
        before = _audit_count(conn, "patient_created")
        dao.create_patient(world["a"]["orderer"], "Plain Person", DOB, "F")
        assert _audit_count(conn, "patient_created") == before + 1


class TestRegisterAnyway:
    def test_a_reasoned_decision_registers_a_second_patient_and_records_it(self, world, dao, conn):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        second = dao.create_patient(
            a["orderer"],
            "Asha Rao",
            DOB,
            "F",
            duplicate_decision={"action": "register_anyway", "reason": "twin sister, confirmed with family"},
        )
        assert second != first
        (decision, patient_id, matched, reason, decided_by) = _decisions(conn, a["org_id"])[0]
        assert (decision, patient_id, matched, decided_by) == ("registered_anyway", second, [first], a["orderer_id"])
        assert reason == "twin sister, confirmed with family"

    def test_the_decision_is_audited(self, world, dao, conn):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        dao.create_patient(
            a["orderer"],
            "Asha Rao",
            DOB,
            "F",
            duplicate_decision={"action": "register_anyway", "reason": "different person"},
        )
        with conn.cursor() as cur:
            cur.execute("SELECT details FROM audit_log WHERE action = 'patient_created' ORDER BY log_id DESC LIMIT 1")
            details = cur.fetchone()[0]
        assert details == {"sex": "F", "duplicate_decision": "registered_anyway"}

    @pytest.mark.parametrize(
        "decision",
        [
            {"action": "register_anyway"},
            {"action": "register_anyway", "reason": "  "},
            {"action": "merge", "reason": "x"},
        ],
    )
    def test_a_decision_without_a_reason_or_with_an_unknown_action_is_refused(self, world, dao, conn, decision):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        before = _patient_count(conn, a["org_id"])
        with pytest.raises(ValueError):
            dao.create_patient(a["orderer"], "Asha Rao", DOB, "F", duplicate_decision=decision)
        assert _patient_count(conn, a["org_id"]) == before

    def test_a_decision_with_no_duplicate_is_harmless_and_records_nothing(self, world, dao, conn):
        a = world["a"]
        dao.create_patient(
            a["orderer"],
            "Unique Person",
            DOB,
            "F",
            duplicate_decision={"action": "register_anyway", "reason": "not needed"},
        )
        assert _decisions(conn, a["org_id"]) == []


class TestUseExisting:
    def test_the_existing_patient_is_used_and_no_row_is_created(self, world, dao, conn):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        before = _patient_count(conn, a["org_id"])
        got = dao.resolve_duplicate_patient(a["orderer"], "Asha Rao", DOB, "F", first, "same person; re-attending")
        assert got == first
        assert _patient_count(conn, a["org_id"]) == before
        assert _decisions(conn, a["org_id"])[0][:2] == ("used_existing", first)
        assert _audit_count(conn, "patient_duplicate_resolved") >= 1

    def test_a_patient_that_is_not_a_candidate_is_not_found(self, world, dao):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        other = dao.create_patient(a["orderer"], "Someone Else", DOB, "F")
        with pytest.raises(NotFoundError):
            dao.resolve_duplicate_patient(a["orderer"], "Asha Rao", DOB, "F", other, "attach to the wrong one")

    def test_another_organisations_patient_is_not_found(self, world, dao):
        theirs = dao.create_patient(world["b"]["orderer"], "Asha Rao", DOB, "F")
        dao.create_patient(world["a"]["orderer"], "Asha Rao", DOB, "F")
        with pytest.raises(NotFoundError):
            dao.resolve_duplicate_patient(world["a"]["orderer"], "Asha Rao", DOB, "F", theirs, "cross-tenant")

    def test_a_reason_is_required(self, world, dao):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        with pytest.raises(ValueError):
            dao.resolve_duplicate_patient(a["orderer"], "Asha Rao", DOB, "F", first, " ")


class TestRoles:
    @pytest.mark.parametrize("who", ["labtech", "admin", "auditor", "interpreter", "approver", "nobody"])
    def test_only_an_orderer_decides(self, world, dao, who):
        a = world["a"]
        first = dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        with pytest.raises(AuthorizationError):
            dao.resolve_duplicate_patient(a[who], "Asha Rao", DOB, "F", first, "not mine")
        with pytest.raises(AuthorizationError):
            dao.create_patient(
                a[who], "Asha Rao", DOB, "F", duplicate_decision={"action": "register_anyway", "reason": "not mine"}
            )


class TestOverHttp:
    def _register(self, client, world, name="Asha Rao", dob="1990-05-04", sex="F"):
        return client.post(
            "/clinic/patients", json={"name": name, "dob": dob, "sex": sex}, cookies=_cookie(client, world, "orderer")
        )

    def test_the_first_is_201_the_second_is_a_409_listing_only_this_organisation(self, client, world, dao):
        first = self._register(client, world)
        assert first.status_code == 201, first.text
        dao.create_patient(
            world["b"]["orderer"], "Asha Rao", DOB, "F"
        )  # another tenant's identical person must not appear
        second = self._register(client, world)
        assert second.status_code == 409, second.text
        body = second.json()["detail"]
        assert [c["patient_id"] for c in body["candidates"]] == [first.json()["patient_id"]]
        assert set(body["decisions"]) == {"register_anyway", "use_existing"}

    def test_register_anyway_over_http(self, client, world, conn):
        first = self._register(client, world).json()["patient_id"]
        response = client.post(
            "/clinic/patients/duplicate-registration",
            json={"name": "Asha Rao", "dob": "1990-05-04", "sex": "F", "reason": "twin"},
            cookies=_cookie(client, world, "orderer"),
        )
        assert response.status_code == 201, response.text
        assert response.json()["patient_id"] != first
        assert _decisions(conn, world["a"]["org_id"])[0][0] == "registered_anyway"

    def test_use_existing_over_http_returns_the_existing_id(self, client, world, conn):
        first = self._register(client, world).json()["patient_id"]
        response = client.post(
            "/clinic/patients/duplicate-resolution",
            json={"name": "Asha Rao", "dob": "1990-05-04", "sex": "F", "patient_id": first, "reason": "same person"},
            cookies=_cookie(client, world, "orderer"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["patient_id"] == first
        assert (
            _patient_count(conn, world["a"]["org_id"]) == 2
        )  # the world's own patient + this one: nothing was added by the resolution

    def test_a_missing_reason_is_a_400_and_a_wrong_candidate_is_a_404(self, client, world):
        first = self._register(client, world).json()["patient_id"]
        body = {"name": "Asha Rao", "dob": "1990-05-04", "sex": "F", "patient_id": first, "reason": " "}
        assert (
            client.post(
                "/clinic/patients/duplicate-resolution", json=body, cookies=_cookie(client, world, "orderer")
            ).status_code
            == 400
        )
        body.update(reason="ok", patient_id="00000000-0000-0000-0000-000000000000")
        assert (
            client.post(
                "/clinic/patients/duplicate-resolution", json=body, cookies=_cookie(client, world, "orderer")
            ).status_code
            == 404
        )

    def test_another_role_gets_the_generic_403(self, client, world):
        self._register(client, world)
        response = client.post(
            "/clinic/patients/duplicate-registration",
            json={"name": "Asha Rao", "dob": "1990-05-04", "sex": "F", "reason": "x"},
            cookies=_cookie(client, world, "labtech"),
        )
        assert response.status_code == 403


class TestTheMigration:
    def test_the_rollback_refuses_while_a_decision_exists(self, world, dao, conn):
        a = world["a"]
        dao.create_patient(a["orderer"], "Asha Rao", DOB, "F")
        dao.create_patient(
            a["orderer"], "Asha Rao", DOB, "F", duplicate_decision={"action": "register_anyway", "reason": "twin"}
        )
        rollback = (MIGRATIONS / "migrations_rollback" / "0036_patient_duplicate_decisions.rollback.sql").read_text()
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute(rollback)
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('patient_duplicate_decisions')")
            assert cur.fetchone()[0] is not None


class TestConcurrentRegistrations:
    """QA-BUG-002 follow-up: two requests registering the same person at the same moment used to both pass the duplicate check and both insert.
    The registration now takes a transaction-scoped advisory lock keyed on (organisation, normalised name, date of birth, sex) and re-checks
    under it. No unique constraint exists, so a reasoned 'register anyway' stays possible."""

    @staticmethod
    def _dao(clinical_dsn):
        from clinical.data_access import BcryptHasher, DataAccess

        connection = psycopg.connect(clinical_dsn, autocommit=False, connect_timeout=10)
        return DataAccess(connection, password_hasher=BcryptHasher(rounds=4)), connection

    def test_the_lock_key_is_per_person_and_per_organisation(self):
        from clinical.data_access import patient_registration_lock_key as key

        d = dt.date(1990, 5, 4)
        assert key("o1", d, "F", "Asha Rao") == key("o1", d, "F", " asha  RAO.")
        assert len({key("o1", d, "F", "Asha Rao"), key("o2", d, "F", "Asha Rao"), key("o1", d, "M", "Asha Rao"),
                    key("o1", dt.date(1990, 5, 5), "F", "Asha Rao"), key("o1", d, "F", "Asha Rau")}) == 5

    def test_a_registration_waits_for_the_lock_and_then_rechecks(self, world, clinical_dsn):
        import threading
        import time

        from clinical.data_access import patient_registration_lock_key

        a = world["a"]
        holder = psycopg.connect(clinical_dsn, autocommit=False, connect_timeout=10)
        racer, racer_conn = self._dao(clinical_dsn)
        outcome: dict = {}
        try:
            with holder.cursor() as cur:  # another request is mid-registration of this very person
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (patient_registration_lock_key(a["org_id"], DOB, "F", "Lock Wait"),),
                )

            def go():
                try:
                    outcome["id"] = racer.create_patient(a["orderer"], "Lock Wait", DOB, "F")
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = exc

            thread = threading.Thread(target=go)
            thread.start()
            time.sleep(1.0)
            assert thread.is_alive(), "the registration did not wait for the lock held by the other transaction"
            assert outcome == {}
            holder.rollback()  # the other transaction ends: the waiting registration proceeds
            thread.join(30)
            assert not thread.is_alive()
            assert "id" in outcome, outcome
        finally:
            holder.close()
            racer_conn.close()

    def test_a_registration_with_another_person_does_not_wait(self, world, clinical_dsn):
        from clinical.data_access import patient_registration_lock_key

        a = world["a"]
        holder = psycopg.connect(clinical_dsn, autocommit=False, connect_timeout=10)
        other, other_conn = self._dao(clinical_dsn)
        try:
            with holder.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (patient_registration_lock_key(a["org_id"], DOB, "F", "Held Person"),),
                )
                cur.execute("SET lock_timeout = 0")
            other_conn.execute("SET lock_timeout = '2s'")
            other.create_patient(a["orderer"], "Somebody Else", DOB, "F")  # no wait, no error
        finally:
            holder.rollback()
            holder.close()
            other_conn.close()

    def test_racing_identical_registrations_create_exactly_one_patient_and_one_conflict(self, world, clinical_dsn, conn):
        import threading

        a = world["a"]
        rounds = 6
        for n in range(rounds):
            name = f"Race Person {n}"
            barrier = threading.Barrier(2)
            results: list = []
            daos = [self._dao(clinical_dsn) for _ in range(2)]

            def go(dao_):
                barrier.wait(10)
                try:
                    results.append(("ok", dao_.create_patient(a["orderer"], name, DOB, "M")))
                except PossibleDuplicatePatientError as exc:
                    results.append(("duplicate", exc))

            threads = [threading.Thread(target=go, args=(d,)) for d, _ in daos]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            for _, c in daos:
                c.close()
            kinds = sorted(k for k, _ in results)
            assert kinds == ["duplicate", "ok"], (n, kinds)
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM patients WHERE org_id = %s AND name = %s", (a["org_id"], name))
                assert cur.fetchone()[0] == 1
            conn.rollback()

    def test_racing_reasoned_decisions_both_succeed_and_the_second_sees_the_first(self, world, clinical_dsn, conn):
        import threading

        a = world["a"]
        decision = {"action": "register_anyway", "reason": "twins registered together"}
        barrier = threading.Barrier(2)
        out: list = []
        daos = [self._dao(clinical_dsn) for _ in range(2)]

        def go(dao_):
            barrier.wait(10)
            out.append(dao_.create_patient(a["orderer"], "Twin Race", DOB, "F", duplicate_decision=decision))

        threads = [threading.Thread(target=go, args=(d,)) for d, _ in daos]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        for _, c in daos:
            c.close()
        assert len(out) == 2 and out[0] != out[1]  # a legitimate duplicate is never blocked
        with conn.cursor() as cur:
            cur.execute(
                "SELECT patient_id, matched_patient_ids FROM patient_duplicate_decisions WHERE org_id = %s", (a["org_id"],)
            )
            rows = cur.fetchall()
        conn.rollback()
        # the serialised second registration found the first as a candidate (the first, which ran with no candidate, recorded nothing)
        assert len(rows) == 1 and rows[0][0] in out and set(rows[0][1]) == {p for p in out if p != rows[0][0]}

    def test_there_is_still_no_unique_constraint_on_the_identity(self, conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT i.indexrelid::regclass, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "WHERE i.indrelid = 'patients'::regclass AND i.indisunique"
            )
            for _name, definition in cur.fetchall():
                assert "dob" not in definition and "sex" not in definition, definition
        conn.rollback()
