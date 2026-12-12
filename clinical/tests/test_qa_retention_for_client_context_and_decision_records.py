"""
Retention policy for the records this work adds: the client IP and User-Agent on audit rows (QA-OBS-004) and the decision records of QA-BUG-010
(QC correction requests and decisions) and QA-BUG-002 (duplicate-patient decisions).

THE POLICY THAT APPLIES, AND WHAT IS DELIBERATELY NOT DECIDED. Ruling D7 (retention.py): `audit_log` "is EXEMPT from retention and is never a purge target";
`docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md` LP-2 records that no period exists for the audit log (or for patient records) and that choosing one
is Legal/Privacy's decision, ratified by the founder. This change therefore INVENTS NO PERIOD. It does the corresponding, enforceable thing: the new
columns and tables inherit D7 -- append-only for every application role, no purge path for any of them, no retention class, no period constant -- and each
is listed in LP-2 as "no period decided; retention follows D7 until LP-2 is decided". When LP-2 is decided, deleting or redacting these records is a
separate, audited operation that this change does not pre-empt, and the tests below are what would have to be changed deliberately for it.

Pinned here: (1) no purge implementation or retention class names any of them; (2) no application role can UPDATE or DELETE them (the retention role has
no write at all on the new tables and cannot touch the audit columns); (3) no period or retention setting exists for them in the code; (4) the register
and the audit-integrity document state the position.
"""

from __future__ import annotations

import pathlib
import re
from datetime import datetime, timezone

import pytest

from clinical import retention as retention_module
from clinical.data_access import RETENTION_ARTEFACT_CLASSES
from clinical.tests import test_w162_registration_and_consent as _w162

clinical_dsn = _w162.clinical_dsn
conn = _w162.conn

CLINICAL = pathlib.Path(__file__).resolve().parents[1]
REPO = CLINICAL.parent

NEW_TABLES = (
    "sample_qc_correction_requests",
    "sample_qc_correction_decisions",
    "patient_duplicate_decisions",
)
AUDIT_CLIENT_COLUMNS = ("ip_address", "user_agent")
WRITE_ROLES = ("clinical_web", "clinical_worker", "clinical_app", "clinical_retention", "clinical_platform")


def _roles(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(WRITE_ROLES),))
        found = {r[0] for r in cur.fetchall()}
    conn.rollback()
    return found


class TestNoPurgePathNamesThem:
    def test_the_retention_classes_are_unchanged_and_name_none_of_them(self):
        assert tuple(RETENTION_ARTEFACT_CLASSES) == ("vcf",)

    @pytest.mark.parametrize("artefact_class", ["audit_log", *NEW_TABLES, "audit_client_context"])
    def test_purge_expired_has_no_implementation_for_them(self, artefact_class):
        purger = retention_module.RetentionPrincipal.__new__(retention_module.RetentionPrincipal)
        with pytest.raises(ValueError, match="no purge implementation"):
            purger.purge_expired(None, artefact_class, now=datetime.now(timezone.utc))

    def test_the_retention_module_never_touches_audit_log_or_the_new_tables(self):
        source = (CLINICAL / "retention.py").read_text(encoding="utf-8")
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        for name in NEW_TABLES:
            assert name not in code, name
        # `user_agent` is never named. `ip_address` appears only as a column of the module's own INSERT of a purge audit row (D7), never read,
        # updated or cleared.
        assert "user_agent" not in code
        for match in re.finditer(r"ip_address", code):
            window = code[max(0, match.start() - 400) : match.start()]
            assert "INSERT INTO audit_log" in window, "retention.py uses ip_address other than to insert its own audit row"
        # the only audit_log statements the retention module may contain are INSERTs of its own purge audit rows (D7)
        for match in re.finditer(r"(UPDATE|DELETE\s+FROM)\s+(public\.)?audit_log", code, flags=re.I):
            raise AssertionError(f"retention.py rewrites or deletes audit rows: {match.group(0)}")

    def test_no_period_or_setting_exists_in_code_for_them(self):
        code = (CLINICAL / "data_access.py").read_text(encoding="utf-8") + (CLINICAL / "retention.py").read_text(encoding="utf-8")
        for needle in (
            "AUDIT_RETENTION_DAYS",
            "AUDIT_LOG_RETENTION",
            "USER_AGENT_RETENTION",
            "DECISION_RETENTION",
            "DUPLICATE_DECISION_RETENTION",
            "QC_CORRECTION_RETENTION",
        ):
            assert needle not in code, needle


class TestNoApplicationRoleCanRewriteOrDeleteThem:
    def test_the_new_tables_are_append_only_for_every_role(self, conn):
        roles = _roles(conn)
        assert {"clinical_web", "clinical_worker"} <= roles
        with conn.cursor() as cur:
            for role in roles:
                for table in NEW_TABLES:
                    for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                        cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{table}", privilege))
                        assert cur.fetchone()[0] is False, (role, table, privilege)
        conn.rollback()

    def test_the_retention_role_has_no_write_on_the_new_tables(self, conn):
        if "clinical_retention" not in _roles(conn):
            pytest.skip("role clinical_retention is not present in this cluster")
        with conn.cursor() as cur:
            for table in NEW_TABLES:
                cur.execute("SELECT has_table_privilege('clinical_retention', %s, 'INSERT')", (f"public.{table}",))
                assert cur.fetchone()[0] is False, table
        conn.rollback()

    def test_no_role_can_update_or_delete_the_client_context_columns_of_audit_log(self, conn):
        with conn.cursor() as cur:
            for role in _roles(conn):
                for column in AUDIT_CLIENT_COLUMNS:
                    cur.execute("SELECT has_column_privilege(%s, 'public.audit_log', %s, 'UPDATE')", (role, column))
                    assert cur.fetchone()[0] is False, (role, column)
                cur.execute("SELECT has_table_privilege(%s, 'public.audit_log', 'DELETE')", (role,))
                assert cur.fetchone()[0] is False, role
        conn.rollback()


class TestThePositionIsWrittenDown:
    def test_the_decision_register_lists_the_new_record_classes_without_a_period(self):
        text = (REPO / "docs" / "review" / "B5_LEGAL_PRIVACY_DECISION_REGISTER.md").read_text(encoding="utf-8")
        for needle in (
            "Client IP address and User-Agent on audit rows",
            "QC correction requests and decisions",
            "Duplicate-patient decisions",
        ):
            assert needle in text, needle
        row = next(line for line in text.splitlines() if "Client IP address and User-Agent on audit rows" in line)
        assert "none decided" in row and "D7" in row

    def test_the_audit_integrity_document_states_the_retention_position(self):
        text = (REPO / "docs" / "AUDIT_LOG_INTEGRITY.md").read_text(encoding="utf-8")
        assert "Retention of the client context" in text and "ruling D7" in text
