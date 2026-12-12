# ruff: noqa: F811  (fixtures are imported from the w135 / genome test modules and re-used as parameters)
"""
clinical/tests/test_genomic_result_storage.py
─────────────────────────────────────────────
Migration 0026 (`genomic_result_documents`) through the real data layer and over HTTP, against PostgreSQL:

  1. the pipeline worker's System principal stores a batch of `geper-genomic-result/1` documents for a run it recorded, all or
     nothing, bound to the run's sample, and a clinician reads them back (list and per-layer document);
  2. refusals store nothing: a digest mismatch, a document for another sample, a repeated layer, a non-System caller, another
     organisation's run;
  3. re-analysis SUPERSEDES (one live row per run and layer); the same document again is a refused duplicate;
  4. the table is immutable even to the table owner's ordinary UPDATE / DELETE;
  5. the clinician routes are role-gated before any existence check, organisation-scoped, consent-gated and audited as
     `genome_read`; every entry carries `validation_state` and `research_use_only`; there is no portal route.

Row-level isolation for the REAL roles (clinical_web / clinical_worker / clinical_retention, bound to one organisation) is proved
for this table by the catalogue-derived matrix in test_verify_data11_tenant_matrix.py, which now counts 42 organisation tables.
Synthetic documents only (built with shared.genomic_result, which tests may import).
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid

import pytest

from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    DuplicateGenomicResultError,
    GenomicResultDocumentError,
    NotFoundError,
)
from clinical.tests.test_genome_analysis_endpoints import (  # noqa: F401
    _get,
    _staff_with_roles,
    _withdraw_every_consent,
)
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    STAFF_COOKIE,
    _staff_login,
    clinical_dsn,
    client,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)
from shared import genomic_result as gr

VS_TESTED = {"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED}
SHA = "b" * 64
_counter = iter(range(1, 10_000))


def _layer_document(layer: str, sample_id: str, run_id: str = "geper-run-1", **overrides) -> dict:
    kwargs = dict(
        analysis_type=layer,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": "synthetic-engine", "version": "0.0.1", "ruleset_version": "test/1"},
        validation_status=VS_TESTED,
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GCA_000001405.15", "assembly": "GRCh38"},
        inputs=[{"role": "calls", "name": "calls.vcf", "sha256": SHA, "size_bytes": 10}],
        completion={"status": gr.COMPLETION_COMPLETED, "attested_by": "caller_manifest"},
        qc={
            "verdict": gr.QC_PASS,
            "metrics": [
                {
                    "name": "mean_coverage_depth",
                    "value": 40.5,
                    "threshold": 30.0,
                    "comparison": ">=",
                    "threshold_source": "laboratory configuration",
                    "verdict": gr.QC_PASS,
                }
            ],
        },
        analysed_scope=[{"kind": "genome", "id": "GRCh38 primary assembly"}],
        findings=[],
        provenance=[{"source": "synthetic", "status": "version_known", "version": "1"}],
        limitations=["synthetic test document"],
    )
    kwargs.update(overrides)
    return gr.build_document(**kwargs)


def _record_run(dao, org, patient_key="first_patient", vcf_samples=None):
    """One order -> sample -> recorded pipeline run through the real writers (draft report). Returns (run_id, sample_id)."""
    import tempfile
    from pathlib import Path

    staff = org["staff"]
    patient_id = org[patient_key]
    consent_id = dao.record_consent(staff, patient_id, "testing")
    order_id = dao.create_order(
        staff,
        patient_id=patient_id,
        test_id=org["test_id"],
        required_scope="testing",
        consent_id=consent_id,
        priority="routine",
        clinical_indication="genomic results",
    )
    dao.place_order(staff, order_id)
    sample_id = dao.receive_sample(staff, order_id, "blood")
    dao.record_qc(staff, sample_id, "passed")
    path = Path(tempfile.mkdtemp()) / f"run{next(_counter)}.vcf"
    path.write_text(f"##fileformat=VCFv4.2\n#CHROM\tPOS\nchr1\t{next(_counter)}\n", encoding="utf-8")
    run_document = {"assembly": "GRCh38", "run_complete": True, "variants": []}
    if vcf_samples is not None:
        run_document["vcf_samples"] = vcf_samples
    system = dao._create_system_session(org["org_id"])
    result = dao.record_pipeline_result(
        system, sample_id, str(path), hashlib.sha256(path.read_bytes()).hexdigest(), run_document
    )
    return result.sequencing_run_id, sample_id


def _rows(conn, sql="SELECT analysis_type, supersedes_id IS NOT NULL FROM genomic_result_documents ORDER BY created_at, id"):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    conn.rollback()
    return rows


def _audit(conn, action):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT outcome, resource_type, resource_id, details::text FROM audit_log WHERE action = %s ORDER BY log_id",
            (action,),
        )
        rows = cur.fetchall()
    conn.rollback()
    return rows


def _results_url(patient_id, layer=None):
    return f"/clinic/patients/{patient_id}/genome/results" + (f"/{layer}" if layer else "")


# ─── 1. store and read ───────────────────────────────────────────────────────────────────────────────────────────────────────


class TestStoreAndRead:
    def test_a_batch_is_stored_and_read_back_by_a_clinician(self, dao, conn, world):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        docs = [
            _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id)),
            _layer_document(gr.SMALL_VARIANT, str(sample_id)),
            gr.not_tested_document(gr.RNA, sample_id=str(sample_id), run_id="geper-run-1", reason="not ordered", validation_status=VS_TESTED),
        ]
        system = dao._create_system_session(org["org_id"])
        stored = dao.record_genomic_result_documents(system, run_id, docs)
        assert [d["analysis_type"] for d in stored["documents"]] == ["copy_number_variant", "small_variant", "rna"]
        assert stored["sample_binding"] == "platform_sample_id"
        assert all(d["supersedes_id"] is None for d in stored["documents"])

        listed = dao.list_patient_genomic_results(org["staff"], org["first_patient"])
        by_layer = {e["analysis_type"]: e for e in listed}
        assert set(by_layer) == {"copy_number_variant", "small_variant", "rna"}
        assert by_layer["rna"]["section_state"] == "not_tested"
        assert by_layer["copy_number_variant"]["research_use_only"] is True
        assert by_layer["small_variant"]["research_use_only"] is False
        assert all(e["validation_state"] == "technically_tested" for e in listed)
        assert by_layer["copy_number_variant"]["digest_sha256"] == docs[0]["digest_sha256"]
        assert "document" not in by_layer["copy_number_variant"]

        (entry,) = dao.get_patient_genomic_results(org["staff"], org["first_patient"], "copy_number_variant")
        assert entry["integrity_verified"] is True and entry["integrity_problems"] == []
        assert entry["document"] == docs[0], "the document reads back equal, so its digest still verifies"
        assert entry["sequencing_run_id"] == run_id

        (ok,) = _audit(conn, "genomic_results_recorded")
        assert ok[0] == "success" and ok[1] == "sequencing_run" and ok[2] == str(run_id)
        details = json.loads(ok[3])
        assert details["analysis_types"] == ["copy_number_variant", "small_variant", "rna"]
        assert details["sample_binding"] == "platform_sample_id"
        assert str(sample_id) not in ok[3] and "geper-run-1" not in ok[3], "no document content in the audit row"

    def test_a_vcf_header_sample_name_is_also_a_binding(self, dao, conn, world):
        org = world["a"]
        run_id, _ = _record_run(dao, org, vcf_samples=["NA12878"])
        system = dao._create_system_session(org["org_id"])
        stored = dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.MITOCHONDRIAL, "NA12878")])
        assert stored["sample_binding"] == "vcf_header"

    def test_an_unknown_layer_name_is_not_found_and_an_empty_patient_lists_nothing(self, dao, world):
        org = world["a"]
        assert dao.list_patient_genomic_results(org["staff"], org["second_patient"]) == []
        with pytest.raises(NotFoundError):
            dao.get_patient_genomic_results(org["staff"], org["first_patient"], "karyotype")


# ─── 2. refusals store nothing ───────────────────────────────────────────────────────────────────────────────────────────────


class TestRefusalsStoreNothing:
    def test_a_digest_mismatch_refuses_the_whole_batch(self, dao, conn, world):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        good = _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id))
        damaged = copy.deepcopy(_layer_document(gr.STRUCTURAL_VARIANT, str(sample_id)))
        damaged["limitations"].append("edited after sealing")
        system = dao._create_system_session(org["org_id"])
        with pytest.raises(GenomicResultDocumentError) as err:
            dao.record_genomic_result_documents(system, run_id, [good, damaged])
        assert "documents[1]:digest_mismatch" in err.value.reasons
        assert _rows(conn) == []
        assert [r[0] for r in _audit(conn, "genomic_results_recorded")] == ["error"]

    @pytest.mark.parametrize(
        "make, reason",
        [
            (lambda s: [_layer_document(gr.RNA, "someone-else")], "sample_id_not_bound_to_run"),
            (lambda s: [_layer_document(gr.RNA, s), _layer_document(gr.RNA, s)], "analysis_type_repeated_in_batch"),
            (
                lambda s: [_layer_document(gr.RNA, s), _layer_document(gr.METHYLATION, s, run_id="geper-run-2")],
                "documents_disagree_on_run_id",
            ),
            (lambda s: [], "no_documents"),
            (lambda s: {"not": "a list"}, "documents_not_a_list"),
        ],
    )
    def test_a_batch_that_is_not_one_run_of_this_sample_is_refused(self, dao, conn, world, make, reason):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        system = dao._create_system_session(org["org_id"])
        with pytest.raises(GenomicResultDocumentError) as err:
            dao.record_genomic_result_documents(system, run_id, make(str(sample_id)))
        assert reason in err.value.reasons
        assert _rows(conn) == []

    def test_only_the_system_principal_may_store(self, dao, conn, world):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        with pytest.raises(AuthorizationError):
            dao.record_genomic_result_documents(org["staff"], run_id, [_layer_document(gr.RNA, str(sample_id))])
        assert _rows(conn) == []

    def test_another_organisations_run_is_not_found(self, dao, conn, world):
        a, b = world["a"], world["b"]
        run_id, sample_id = _record_run(dao, a)
        system_b = dao._create_system_session(b["org_id"])
        with pytest.raises(NotFoundError):
            dao.record_genomic_result_documents(system_b, run_id, [_layer_document(gr.RNA, str(sample_id))])
        system_b = dao._create_system_session(b["org_id"])
        with pytest.raises(NotFoundError):
            dao.record_genomic_result_documents(system_b, uuid.uuid4(), [_layer_document(gr.RNA, str(sample_id))])
        assert _rows(conn) == []

    def test_the_database_envelope_refuses_a_row_whose_columns_disagree_with_its_document(self, dao, conn, world):
        """Defence in depth below the data layer: the CHECK envelope of migration 0026."""
        import psycopg

        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        doc = _layer_document(gr.RNA, str(sample_id))
        conn.rollback()
        with conn.cursor() as cur:
            user_id = cur.execute("SELECT created_by FROM sequencing_runs WHERE id = %s", (run_id,)).fetchone()[0]
            for column, value in (("section_state", "positive"), ("analysis_type", "methylation"), ("pipeline_sample_id", "x")):
                row = {
                    "analysis_type": "rna",
                    "section_state": doc["section_state"],
                    "pipeline_sample_id": str(sample_id),
                    column: value,
                }
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute(
                        "INSERT INTO genomic_result_documents (org_id, sequencing_run_id, analysis_type, schema_version, "
                        "pipeline_sample_id, pipeline_run_id, section_state, validation_state, digest_sha256, document, created_at, created_by) "
                        "VALUES (%s, %s, %s, 'geper-genomic-result/1', %s, 'geper-run-1', %s, 'technically_tested', %s, %s, now(), %s)",
                        (
                            org["org_id"],
                            run_id,
                            row["analysis_type"],
                            row["pipeline_sample_id"],
                            row["section_state"],
                            doc["digest_sha256"],
                            json.dumps(doc),
                            user_id,
                        ),
                    )
                conn.rollback()
                cur = conn.cursor()


# ─── 3. supersede and duplicate ──────────────────────────────────────────────────────────────────────────────────────────────


class TestSupersedeAndDuplicate:
    def test_a_re_analysis_supersedes_and_only_the_live_row_is_read(self, dao, conn, world):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        system = dao._create_system_session(org["org_id"])
        first = dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id))])
        second_doc = _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id), run_id="geper-run-1", limitations=["re-analysed"])
        second = dao.record_genomic_result_documents(system, run_id, [second_doc])
        assert second["documents"][0]["supersedes_id"] == first["documents"][0]["id"]
        assert _rows(conn) == [("copy_number_variant", False), ("copy_number_variant", True)]
        (live,) = dao.list_patient_genomic_results(org["staff"], org["first_patient"])
        assert live["id"] == second["documents"][0]["id"] and live["supersedes_id"] == first["documents"][0]["id"]
        (entry,) = dao.get_patient_genomic_results(org["staff"], org["first_patient"], "copy_number_variant")
        assert entry["document"]["limitations"] == ["re-analysed"]

    def test_the_same_document_again_is_a_refused_duplicate_and_nothing_of_the_batch_is_stored(self, dao, conn, world):
        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        system = dao._create_system_session(org["org_id"])
        cnv = _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id))
        dao.record_genomic_result_documents(system, run_id, [cnv])
        with pytest.raises(DuplicateGenomicResultError) as err:
            dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.RNA, str(sample_id)), cnv])
        assert err.value.reasons == ("duplicate_of_stored_document:copy_number_variant",)
        assert _rows(conn) == [("copy_number_variant", False)]

    def test_the_database_allows_one_first_row_and_one_successor_per_row(self, dao, conn, world):
        """The supersede chain is linear even for a writer that bypasses the data layer."""
        import psycopg

        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        system = dao._create_system_session(org["org_id"])
        first = dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.RNA, str(sample_id))])
        dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.RNA, str(sample_id), limitations=["v2"])])
        conn.rollback()
        clone = (
            "INSERT INTO genomic_result_documents (org_id, sequencing_run_id, analysis_type, schema_version, pipeline_sample_id, "
            "pipeline_run_id, section_state, validation_state, digest_sha256, document, supersedes_id, created_at, created_by) "
            "SELECT org_id, sequencing_run_id, analysis_type, schema_version, pipeline_sample_id, pipeline_run_id, section_state, "
            "validation_state, digest_sha256, document, {sup}, now(), created_by FROM genomic_result_documents WHERE id = %s"
        )
        for sup in ("NULL", "%s"):
            with pytest.raises(psycopg.errors.UniqueViolation):
                args = (first["documents"][0]["id"],) if sup == "NULL" else (first["documents"][0]["id"], first["documents"][0]["id"])
                conn.execute(clone.format(sup=sup), args)
            conn.rollback()


# ─── 4. immutability ─────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestImmutability:
    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE genomic_result_documents SET section_state = 'negative'",
            "UPDATE genomic_result_documents SET document = document",
            "DELETE FROM genomic_result_documents",
        ],
    )
    def test_no_row_changes_or_leaves_even_for_the_owner(self, dao, conn, world, statement):
        import psycopg

        org = world["a"]
        run_id, sample_id = _record_run(dao, org)
        system = dao._create_system_session(org["org_id"])
        dao.record_genomic_result_documents(system, run_id, [_layer_document(gr.RNA, str(sample_id))])
        conn.rollback()
        with pytest.raises(psycopg.errors.RaiseException) as err:
            conn.execute(statement)
        assert "immutable" in str(err.value)
        conn.rollback()
        assert len(_rows(conn)) == 1

    def test_the_application_roles_hold_no_update_or_delete(self, conn, world):
        conn.rollback()
        for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_app", "clinical_auth"):
            for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                held = conn.execute(
                    "SELECT has_table_privilege(%s, 'public.genomic_result_documents', %s)", (role, privilege)
                ).fetchone()[0]
                assert held is False, (role, privilege)
            assert conn.execute(
                "SELECT has_any_column_privilege(%s, 'public.genomic_result_documents', 'UPDATE')", (role,)
            ).fetchone()[0] is False, role
        assert conn.execute(
            "SELECT has_any_column_privilege('clinical_web', 'public.genomic_result_documents', 'INSERT')"
        ).fetchone()[0] is False
        assert conn.execute(
            "SELECT has_column_privilege('clinical_worker', 'public.genomic_result_documents', 'document', 'INSERT')"
        ).fetchone()[0] is True
        conn.rollback()


# ─── 5. the clinician routes ─────────────────────────────────────────────────────────────────────────────────────────────────


def _store(dao, org, layers=(gr.COPY_NUMBER_VARIANT, gr.SMALL_VARIANT)):
    run_id, sample_id = _record_run(dao, org)
    system = dao._create_system_session(org["org_id"])
    docs = [_layer_document(layer, str(sample_id)) for layer in layers]
    dao.record_genomic_result_documents(system, run_id, docs)
    return run_id, docs


class TestClinicianRoutes:
    def test_the_list_and_the_layer_document_carry_validation_state_and_research_use_only(self, client, dao, world):
        org = world["a"]
        _, docs = _store(dao, org)
        cookie = _staff_login(client, org["org_id"], org["staff_email"])
        listing = _get(client, _results_url(org["first_patient"]), cookie, staff=True)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["patient_id"] == str(org["first_patient"]) and body["research_use_only_note"]
        by_layer = {e["analysis_type"]: e for e in body["results"]}
        assert by_layer["copy_number_variant"]["research_use_only"] is True
        assert by_layer["small_variant"]["research_use_only"] is False
        for entry in body["results"]:
            assert entry["validation_state"] == "technically_tested"
            assert {"section_state", "digest_sha256", "created_at", "id", "sequencing_run_id"} <= set(entry)
            assert "document" not in entry

        layer = _get(client, _results_url(org["first_patient"], "copy_number_variant"), cookie, staff=True)
        assert layer.status_code == 200, layer.text
        (entry,) = layer.json()["results"]
        assert entry["research_use_only"] is True and entry["validation_state"] == "technically_tested"
        assert entry["integrity_verified"] is True
        assert entry["document"]["digest_sha256"] == docs[0]["digest_sha256"]
        unknown = _get(client, _results_url(org["first_patient"], "karyotype"), cookie, staff=True)
        assert unknown.status_code == 404

    def test_the_role_gate_answers_before_any_existence_check(self, client, dao, conn, world):
        org = world["a"]
        _store(dao, org)
        for tag, roles in (("lab", ["Lab technician"]), ("adm", ["Administrator"]), ("aud", ["Auditor"])):
            _staff_with_roles(dao, conn, org["org_id"], f"{tag}@a.example", roles)
            cookie = _staff_login(client, org["org_id"], f"{tag}@a.example")
            responses = [
                _get(client, _results_url(org["first_patient"]), cookie, staff=True),
                _get(client, _results_url(org["first_patient"], "copy_number_variant"), cookie, staff=True),
                _get(client, _results_url(org["first_patient"], "karyotype"), cookie, staff=True),
                _get(client, _results_url(uuid.uuid4()), cookie, staff=True),
                _get(client, _results_url("not-a-uuid", "rna"), cookie, staff=True),
                _get(client, _results_url(world["b"]["first_patient"]), cookie, staff=True),
            ]
            assert {r.status_code for r in responses} == {403}, tag
            assert len({r.content for r in responses}) == 1, tag

    @pytest.mark.parametrize("role", ["Orderer", "Interpreter", "Approver"])
    def test_each_clinical_role_may_read(self, client, dao, conn, world, role):
        org = world["a"]
        _store(dao, org)
        _staff_with_roles(dao, conn, org["org_id"], "only@a.example", [role])
        cookie = _staff_login(client, org["org_id"], "only@a.example")
        assert _get(client, _results_url(org["first_patient"]), cookie, staff=True).status_code == 200
        assert _get(client, _results_url(org["first_patient"], "small_variant"), cookie, staff=True).status_code == 200

    def test_organisation_b_cannot_read_organisation_a_and_it_looks_like_nothing(self, client, dao, world):
        a, b = world["a"], world["b"]
        _store(dao, a)
        cookie_b = _staff_login(client, b["org_id"], b["staff_email"])
        foreign = _get(client, _results_url(a["first_patient"]), cookie_b, staff=True)
        invented = _get(client, _results_url(uuid.uuid4()), cookie_b, staff=True)
        foreign_layer = _get(client, _results_url(a["first_patient"], "copy_number_variant"), cookie_b, staff=True)
        assert foreign.status_code == invented.status_code == foreign_layer.status_code == 404
        assert foreign.content == invented.content == foreign_layer.content
        with pytest.raises(NotFoundError):
            DataAccess.list_patient_genomic_results(dao, b["staff"], a["first_patient"])
        own = _get(client, _results_url(b["first_patient"]), cookie_b, staff=True)
        assert own.status_code == 200 and own.json()["results"] == []

    def test_withdrawn_consent_withholds_the_layers(self, client, dao, conn, world):
        org = world["a"]
        _store(dao, org)
        assert _withdraw_every_consent(dao, conn, org, org["first_patient"])
        cookie = _staff_login(client, org["org_id"], org["staff_email"])
        for url in (_results_url(org["first_patient"]), _results_url(org["first_patient"], "small_variant")):
            response = _get(client, url, cookie, staff=True)
            assert response.status_code == 403
            assert response.json() == {"detail": DataAccess.GENOME_CONSENT_WITHHELD}

    def test_reads_are_audited_as_genome_read_on_the_patient_without_details(self, client, dao, conn, world):
        org = world["a"]
        _store(dao, org)
        cookie = _staff_login(client, org["org_id"], org["staff_email"])
        _get(client, _results_url(org["first_patient"]), cookie, staff=True)
        _get(client, _results_url(org["first_patient"], "copy_number_variant"), cookie, staff=True)
        rows = _audit(conn, "genome_read")
        assert [(r[0], r[1], r[2]) for r in rows] == [("success", "patient", str(org["first_patient"]))] * 2
        assert all(r[3] in (None, "{}", "null") for r in rows), rows

    def test_a_damaged_stored_document_is_withheld_not_shown(self, client, dao, conn, world):
        """Integrity on read: a row whose document no longer matches its digest (written around the triggers by the owner, which
        is the only way) is returned with integrity_verified False and NO document."""
        org = world["a"]
        _store(dao, org, layers=(gr.RNA,))
        conn.rollback()
        conn.execute("ALTER TABLE genomic_result_documents DISABLE TRIGGER trg_grd_immutable_update")
        conn.execute(
            "UPDATE genomic_result_documents SET document = jsonb_set(document, '{limitations}', '[\"tampered\"]'::jsonb)"
        )
        conn.execute("ALTER TABLE genomic_result_documents ENABLE TRIGGER trg_grd_immutable_update")
        conn.commit()
        cookie = _staff_login(client, org["org_id"], org["staff_email"])
        response = _get(client, _results_url(org["first_patient"], "rna"), cookie, staff=True)
        assert response.status_code == 200
        (entry,) = response.json()["results"]
        assert entry["integrity_verified"] is False and entry["document"] is None
        assert "digest_mismatch" in entry["integrity_problems"]
        assert "tampered" not in response.text

    def test_there_is_no_patient_route(self, client):
        from clinical.tests.test_w138_patient_portal_api import (
            TestThePatientSurfaceIsSixRoutesAndAcceptsNoPatientIdentifier as Census,
        )

        paths = {path for path, _ in Census._walk(list(client.app.routes))}
        assert len(paths) > 10, "the walk descended into the included routers"
        assert "/clinic/patients/{patient_id}/genome/results" in paths
        assert "/clinic/patients/{patient_id}/genome/results/{analysis_type}" in paths
        assert not [p for p in paths if p.startswith("/portal") and "result" in p and "genom" in p]
        assert client.get("/portal/me/genome/results").status_code == 404
