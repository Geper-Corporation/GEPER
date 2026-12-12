"""
RECORD PROVENANCE (migration 0045, `clinical/data_provenance.py`): where a record came from. The rules of the pure functions, and on a real
scratch PostgreSQL: no application role can write the table, an operator's record is read back, and the public hospital directory (0044)
marks an organisation synthetic once an operator has recorded it so.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import data_provenance as dp
from clinical.tests.onb_db_support import fresh_org
from clinical.tests.verify_data11_support import build_database

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

DIGEST = dp.facts_sha256(["Asha", "1990-01-01"])


class TestTheRules:
    def test_nothing_is_verified_by_default(self):
        assert dp.problem_with([]) == "has not been verified"

    def test_a_verification_stands_while_the_facts_are_the_same(self):
        assert dp.problem_with([("verified", DIGEST)], DIGEST) is None
        assert dp.problem_with([("verified", DIGEST)], dp.facts_sha256(["Asha", "1991-01-01"])) == "has changed since it was verified"

    def test_a_revocation_ends_it(self):
        assert dp.problem_with([("revoked", None), ("verified", DIGEST)], DIGEST) == "has had its verification revoked"

    def test_synthetic_once_is_synthetic_for_good(self):
        assert dp.problem_with([("verified", DIGEST), ("synthetic", None)], DIGEST) == "is recorded as synthetic data"
        assert dp.problem_with([("synthetic", None), ("verified", DIGEST)], DIGEST) == "is recorded as synthetic data"

    def test_the_command_refuses_without_the_administrative_dsn(self, monkeypatch):
        monkeypatch.delenv("CLINICAL_BOOTSTRAP_DSN", raising=False)
        assert dp.main(["status", "--org-id", str(uuid.uuid4()), "--subject", "organisation", "--id", str(uuid.uuid4())]) == 2


@pytest.fixture(scope="module")
def db():
    connection = build_database()
    yield connection
    connection.close()


class TestInTheDatabase:
    def test_no_application_role_can_write_it(self, db):
        for role in ("clinical_web", "clinical_worker", "clinical_platform", "clinical_directory"):
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert not db.execute("SELECT has_table_privilege(%s, 'record_provenance', %s)", (role, privilege)).fetchone()[0], (role, privilege)
        assert db.execute("SELECT has_table_privilege('clinical_web', 'record_provenance', 'SELECT')").fetchone()[0]
        assert not db.execute("SELECT has_table_privilege('clinical_directory', 'record_provenance', 'SELECT')").fetchone()[0]

    def test_an_operator_record_is_read_back_newest_first(self, db):
        org = fresh_org(db, admin=False)[0]
        dp.record(db, org_id=org, subject_type="organisation", subject_id=org, provenance="verified", method="checked", reference="OPS-1", recorded_by="A. Person")
        dp.record(db, org_id=org, subject_type="organisation", subject_id=org, provenance="revoked", method="withdrawn", reference="OPS-2", recorded_by="A. Person")
        history = db.execute(dp.HISTORY_SQL, (org, "organisation", org)).fetchall()
        assert [row[0] for row in history] == ["revoked", "verified"]
        assert dp.problem_with(history) == "has had its verification revoked"

    def test_a_synthetic_organisation_can_never_be_verified(self, db):
        org = fresh_org(db, admin=False)[0]
        dp.record(db, org_id=org, subject_type="organisation", subject_id=org, provenance="synthetic", method="seed", reference="SEED", recorded_by="A. Person")
        with pytest.raises(ValueError, match="synthetic"):
            dp.record(db, org_id=org, subject_type="organisation", subject_id=org, provenance="verified", method="checked", reference="OPS-1", recorded_by="A. Person")

    def test_the_directory_reads_it(self, db):
        org = fresh_org(db, admin=False)[0]
        assert db.execute("SELECT public._directory_synthetic(%s)", (org,)).fetchone()[0] is False
        dp.record(db, org_id=org, subject_type="organisation", subject_id=org, provenance="synthetic", method="seed", reference="SEED", recorded_by="A. Person")
        assert db.execute("SELECT public._directory_synthetic(%s)", (org,)).fetchone()[0] is True
