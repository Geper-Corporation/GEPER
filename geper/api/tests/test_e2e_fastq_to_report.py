"""
api/tests/test_e2e_fastq_to_report.py
─────────────────────────────────────
WS6: the backend chain, automated end to end, from a paired FASTQ to a persisted, retrievable, tenant-isolated, audited
draft report -- on SIMULATED, deterministic data, with a real PostgreSQL.

    synthetic paired FASTQ
      -> REAL `bridge.combined_pipeline.run_combined` -> REAL Kim `analyze --mode vcf_only` (real FASTQ validator, real QCStage,
         real checkpoint / input manifest)  -- aligner + variant caller are labelled stand-ins (bridge/tests/e2e_synthetic.py)
      -> REAL QC translation (qc_metrics_from_kim_checkpoint -> sidecar) and REAL `##assembly=` declaration
      -> the Kim VCF (REAL file, its sample column = the platform sample id) submitted through the REAL API
      -> REAL SubmissionStore, REAL InterpretationWorker (preflight, consent / identity / QC / VCF checks, D-02 sample column,
         `_qc_metrics_validated`, output validation, persistence) against a REAL PostgreSQL
      -> the engine: a REAL subprocess through the real `spawn_tracked`, running the labelled stand-in
         `e2e_engine.py` (REAL VCF parser, REAL `_parse_qc_metrics`, REAL JSONResultBuilder; NO AI models, placeholder
         interpretation) -- `geper/main.py` cannot run without the model stack
      -> the persisted interpretation + draft report, read back through the REAL clinical HTTP service (real FastAPI app,
         real DataAccess, real RLS-scoped queries, real audit log)

NOT COVERED, STATED PLAINLY: alignment and variant-calling accuracy (stand-ins); the interpretation (stand-in); the full
`GeperPipeline` (cannot be imported without the model stack -- its negative-result wiring is in
`geper/tests/test_negative_result_orchestrator.py`, skipped here, and the negative-result DOCUMENT is covered in
bridge/tests/test_e2e_fastq_to_vcf_bridge.py by calling `report/negative_result.py` directly); a real sequencer, real LIMS,
real IdP, real TLS, real volumes. This is a software integration test, not a clinical or hospital validation.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import pytest

from api import submission_worker
from api.submission_worker import InterpretationWorker, validate_engine_output
from api.tests import e2e_engine
from api.tests import test_processing_handoff as _h
from bridge.combined_pipeline import BridgeError, run_combined
from bridge.tests import e2e_synthetic as syn
from api.tests.conftest import place_vcf

api = _h.api
dao = _h.dao
store = _h.store
store_path = _h.store_path
output_root = _h.output_root
service = _h.service
org_a = _h.org_a
org_b = _h.org_b
_cleanup_overrides = _h._cleanup_overrides
KEY_A, KEY_B = _h.KEY_A, _h.KEY_B
NOTHING_RECORDED = _h.NOTHING_RECORDED
clinical_counts = _h.clinical_counts
exception_codes = _h.exception_codes
process = _h.process
q = _h.q
submit = _h.submit
make_org = _h.make_org

ENGINE = Path(e2e_engine.__file__)
STAFF_COOKIE = "clinical_session"
PASSWORD = "password"


# ═══ rig ═══


@pytest.fixture
def e2e_env(monkeypatch):
    """The worker's engine is the labelled e2e stand-in (OPS-N08: the explicit smoke-test flag), and the simulated caller
    reports one variant unless a test says otherwise."""
    monkeypatch.setenv("BIJ_AI_CLI_PATH", str(ENGINE))
    monkeypatch.setenv("GEPER_ALLOW_STANDIN_ENGINE", "1")
    monkeypatch.setenv(syn.ENV_FLAVOUR, "normal")
    for k, v in syn.vcf_records_env([1000]).items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def worker(e2e_env, store, dao, output_root):
    # built AFTER the environment: the worker reads BIJ_AI_CLI_PATH when it is constructed
    return InterpretationWorker(store, dao)


class KimRun:
    """What the real bridge + real Kim left behind for one sample."""

    def __init__(self, base: Path, sample_id, result, error):
        self.sample = str(sample_id)
        self.work = base / "kim" / self.sample
        self.result = result
        self.error = error

    @property
    def vcf(self) -> Path:
        return self.work / "variant_calling" / "filtered_variants.assembly.vcf"

    @property
    def sidecar(self) -> dict:
        return json.loads((self.work / "qc_metrics.json").read_text())


def kim_run(
    base: Path, sample_id, monkeypatch, positions=(1000,), n_pairs=400, quality="I", flavour="normal"
) -> KimRun:
    """FASTQ -> Kim -> QC sidecar -> VCF through the real bridge, with the Kim sample id = the platform sample id (so the VCF's
    one sample column is what the clinical D-02 check demands). A zero-record VCF makes the engine stage abort (documented
    default), after Kim and the sidecar are complete: that error is returned, not raised."""
    base.mkdir(parents=True, exist_ok=True)
    ref = syn.write_reference(base)
    r1, r2 = syn.write_paired_fastq(base, n_pairs=n_pairs, quality_char=quality)
    for k, v in syn.vcf_records_env(positions).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(syn.ENV_FLAVOUR, flavour)
    result = error = None
    try:
        result = run_combined(
            r1,
            ref,
            str(base / "kim"),
            str(base / "geper"),
            str(sample_id),
            fastq_r2=r2,
            kim_root=syn.write_kim_shim(base),
            geper_root=syn.write_engine_shim(base),
            assembly="GRCh38",
        )
    except BridgeError as exc:
        error = exc
    return KimRun(base, sample_id, result, error)


def put_vcf(vcf_root, org, source: Path, name="kim.vcf", text=None) -> str:
    return place_vcf(vcf_root, org["org_id"], text if text is not None else Path(source).read_text(), name)


def sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def login_cookie(service, org, tag):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    email = f"admin@{org['name'].lower().replace(' ', '-')}.test"
    response = service.post("/auth/login", json={"email": email, "org_id": str(org["org_id"]), "password": PASSWORD})
    assert response.status_code == 204, response.text
    cookie = {STAFF_COOKIE: response.headers.get_list("set-cookie")[0].split("=", 1)[1].split(";", 1)[0]}
    # The login answer sets `clinical_session` in the SHARED client's jar. Every tenant uses that one name, so a later
    # `cookies={STAFF_COOKIE: ...}` would be sent ALONGSIDE the jar's copy -- two `clinical_session` cookies in one
    # request -- and which one the server honours is left to the HTTP stack. That made these tests read tenant A's
    # request as the tenant that logged in last (A's own report answered 404, and A's reads were audited under B).
    # Clearing the jar here leaves the per-request cookie the only one, so each request speaks for exactly one tenant.
    service.cookies.clear()
    return cookie


def grant_interpreter(conn, org):
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM users WHERE org_id = %s", (org["org_id"],))
        (user_id,) = cur.fetchone()
        cur.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) "
            "VALUES (%s, %s, 'Interpreter', %s, now())",
            (user_id, org["org_id"], user_id),
        )
    conn.commit()


def audit_rows(conn, org_id=None):
    sql = "SELECT action, outcome, resource_type, resource_id, details::text, org_id, user_id FROM audit_log"
    rows = q(conn, sql + (" WHERE org_id = %s" if org_id else "") + " ORDER BY log_id", (org_id,) if org_id else ())
    return rows


def persisted(conn, org_id):
    return q(
        conn,
        "SELECT r.id, r.state, i.id, i.run_document, v.vcf_path, v.content_hash FROM reports r "
        "JOIN interpretations i ON i.org_id = r.org_id AND i.id = r.interpretation_id "
        "JOIN vcfs v ON v.org_id = i.org_id AND v.id = i.vcf_id WHERE r.org_id = %s",
        (org_id,),
    )


# ═══ (1) a valid sample with variants, persisted and retrievable ═══


def test_valid_paired_fastq_to_a_persisted_draft_report_retrievable_over_http(
    api, worker, store, dao, clinical_conn, service, org_a, vcf_root, tmp_path, monkeypatch, output_root
):
    """REAL: bridge, Kim validator + QCStage + checkpoint, QC translation, assembly declaration, API, store, worker,
    preflight (consent, identity, QC status, VCF header/build/sample column), `_qc_metrics_validated`, output validation,
    PostgreSQL persistence, clinical HTTP service. SIMULATED: aligner, caller, engine interpretation (see module docstring)."""
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    assert kim.error is None and kim.result.success
    sidecar = kim.sidecar
    assert sidecar["mean_coverage_depth"]["status"] == "found" and sidecar["q30_score"]["status"] == "found"
    vcf = put_vcf(vcf_root, org_a, kim.vcf)

    client = api(org_a["org_id"], KEY_A)
    sub_id = submit(
        client, org_a, vcf, qc_metrics=sidecar
    )  # the integrator posts the bridge sidecar verbatim (rich form)
    done = process(worker, store, sub_id)
    assert done.status == "complete", done.error_message

    # persisted, linked to the right patient/order/sample, hash of the file the Kim chain produced
    ((report_id, state, interpretation_id, document, recorded_path, recorded_hash),) = persisted(
        clinical_conn, org_a["org_id"]
    )
    document = json.loads(document) if isinstance(document, str) else document
    assert state == "draft" and recorded_path == vcf and recorded_hash == sha256(vcf)
    assert validate_engine_output(document, vcf) == []
    assert document["run_complete"] is True and document["variant_count"] == 1
    assert [(v["variant"]["chrom"], v["variant"]["pos"]) for v in document["variants"]] == [("chr17", 1000)]
    assert document["vcf_samples"] == [str(org_a["sample_id"])]
    assert document["qc_metrics"]["mean_coverage_depth"]["value"] == 40.0  # Kim's computed depth survived to the record
    assert document["qc_metrics"]["bases_at_20x"]["status"] == "not_run"  # and so did the honest 'not computed'
    assert document["code_version"] == "e2e-simulated-engine" and "input_vcf_absolute_path" in document
    assert clinical_counts(clinical_conn, org_a["org_id"]) == {k: 1 for k in NOTHING_RECORDED}
    assert exception_codes(clinical_conn, org_a["order_id"]) == []

    # retrievable through the clinical HTTP service, as a reviewer of the same organisation
    grant_interpreter(clinical_conn, org_a)
    cookie = login_cookie(service, org_a, "a")
    status = service.get(f"/review/reports/{report_id}", cookies=cookie)
    assert status.status_code == 200
    body = status.json()
    assert body["report_id"] == str(report_id) and body["interpretation_id"] == str(interpretation_id)
    assert body["state"] == "draft" and body["is_retracted"] is False
    signoff = service.get(f"/review/reports/{report_id}/signoff-state", cookies=cookie)
    assert signoff.status_code == 200 and signoff.json()["claims"] == []  # nothing signed: waiting for a human


# ═══ (2) negative sample on the platform path ═══
#
# OWNER DECISION (supersedes the earlier pinned behaviour "a zero-variant order is refused with `vcf_no_variants`"): a VALID
# zero-variant sample is routed to the negative-result pathway and persisted as a DRAFT report awaiting human sign-off --
# but only when QC and analysis completeness are ESTABLISHED. Established means: the VCF is intact, well formed and has zero
# records; the LIMS QC status is `passed`; all three run-level QC metrics are FOUND and meet EXPLICITLY configured thresholds
# (GEPER_QC_*_PASS_MIN); and the submitter attested that the variant caller completed. Everything else keeps the exception
# (`vcf_no_variants`, or the existing QC / VCF reason) and records nothing.

# TEST-ONLY threshold configuration: NOT approved clinical values (placeholders chosen so the gate can be exercised).
THRESHOLDS = {
    "GEPER_QC_MEAN_COVERAGE_DEPTH_PASS_MIN": "30",
    "GEPER_QC_BASES_AT_20X_PASS_MIN": "90",
    "GEPER_QC_Q30_SCORE_PASS_MIN": "85",
}
# All three metrics measured (legacy flat shape, kept compatible). With the stand-in alignment used in this module Kim's sidecar has no bases_at_20x (the real measurement is in test_e2e_real_engine.py).
GOOD_QC = {"mean_coverage_depth": 40.0, "bases_at_20x": 95.0, "q30_score": 90.0}


@pytest.fixture
def configured_thresholds(monkeypatch):
    for name, value in THRESHOLDS.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def unconfigured_thresholds(monkeypatch):
    for name in THRESHOLDS:
        monkeypatch.delenv(name, raising=False)


def attest(vcf, tmp_path, **kw):
    """The submission fields that carry a REAL caller manifest for `vcf` (sealed over its actual bytes). The manifest's sample is
    the sample the VCF names, and `sample_ref` is set to that same name (the worker requires them equal)."""
    from tests.support_caller_manifest import make_manifest, vcf_sample

    sample = vcf_sample(str(vcf))
    return {
        "caller_manifest": make_manifest(str(vcf), str(tmp_path / "manifest"), sample=sample, **kw),
        "sample_ref": sample,
    }


def zero_vcf(vcf_root, org, tmp_path, monkeypatch, name="kim.vcf"):
    """Kim chain up to a REAL zero-record VCF (the default engine aborts after Kim finished); returns (kim, vcf path)."""
    kim = kim_run(tmp_path / "run", org["sample_id"], monkeypatch, positions=())
    assert kim.error is not None and kim.error.stage == "geper"
    vcf = put_vcf(vcf_root, org, kim.vcf, name=name)
    assert "#CHROM" in Path(vcf).read_text() and not [
        line for line in Path(vcf).read_text().splitlines() if line and not line.startswith("#")
    ]
    return kim, vcf


def test_a_valid_zero_variant_sample_is_persisted_as_a_negative_draft_awaiting_sign_off(
    api, worker, store, dao, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds, service
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    sid = submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path))
    done = process(worker, store, sid)
    assert done.status == "complete" and done.interpretation_id, done.error_message
    ((report_id, state, interpretation_id, document, recorded_path, recorded_hash),) = persisted(
        clinical_conn, org_a["org_id"]
    )
    document = json.loads(document) if isinstance(document, str) else document
    assert state == "draft" and recorded_path == vcf and recorded_hash == sha256(vcf)
    assert validate_engine_output(document, vcf) == []
    neg = document["negative_result"]
    assert neg["outcome"] == "no_variants_in_validated_scope" and neg["reasons"] == []
    assert neg["analysis"]["variant_caller_completion_attested"] is True and neg["analysis"]["vcf_records_read"] == 0
    assert neg["qc"]["overall"] == "pass"
    assert "not evidence that the person has no genetic condition" in neg["clearance_statement"]
    assert document["run_complete"] is True and document["variant_count"] == 0 and document["variants"] == []
    assert document["review_status"] == "draft" and document["reviewed_by"] is None and document["reviewed_at"] is None
    assert clinical_counts(clinical_conn, org_a["org_id"]) == {k: 1 for k in NOTHING_RECORDED}
    assert exception_codes(clinical_conn, org_a["order_id"]) == []

    # retrievable by a reviewer of the same organisation, and NOT signed: waiting for a human
    grant_interpreter(clinical_conn, org_a)
    cookie = login_cookie(service, org_a, "a")
    status = service.get(f"/review/reports/{report_id}", cookies=cookie)
    assert status.status_code == 200 and status.json()["state"] == "draft"
    signoff = service.get(f"/review/reports/{report_id}/signoff-state", cookies=cookie)
    assert signoff.status_code == 200 and signoff.json()["claims"] == []

    # the final (signed) rendering of the stored document works and states the negative's limits in both PDFs
    from pypdf import PdfReader
    from report import final_render_cli

    out = tmp_path / "final"
    meta = final_render_cli.render(
        {
            "document": document,
            "overrides": [],
            "signer": {"full_name": "Dr Test", "registration_number": "R-1", "hospital": "Hospital"},
            "reviewed_at": "2026-01-01T00:00:00+00:00",
            "revision": {},
        },
        str(out),
    )
    assert len(meta["content_hash"]) == 64
    for pdf in ("full.pdf", "short.pdf"):
        text = " ".join(page.extract_text() or "" for page in PdfReader(str(out / pdf)).pages).replace("\n", " ")
        assert "No variants were detected within the analysed scope" in text, pdf
        assert "not evidence that the person has no genetic condition" in text, pdf


def test_the_negative_pathway_flags_are_passed_to_the_engine_only_for_the_proven_case(
    api, worker, store, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    seen = []
    real_spawn = submission_worker.spawn_tracked

    def spy(cmd, **kw):
        seen.append(list(cmd))
        return real_spawn(cmd, **kw)

    monkeypatch.setattr(submission_worker, "spawn_tracked", spy)
    process(worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path)))
    assert (
        len(seen) == 1
        and "--negative-result-report" in seen[0]
        and "--caller-manifest" in seen[0]
        and "--variant-caller-completed" not in seen[0]
    )


@pytest.mark.parametrize(
    "extra, why",
    [
        ({"qc_metrics": GOOD_QC}, "completion not attested (field absent)"),
        ({"qc_metrics": GOOD_QC, "attested": False}, "completion explicitly not attested"),
        ({"attested": True}, "no QC measurements at all"),
        ({"qc_metrics": {"mean_coverage_depth": 40.0}, "attested": True}, "two metrics missing"),
        (
            {
                "qc_metrics": dict(
                    GOOD_QC, bases_at_20x={"status": "not_run", "value": None, "reason": "never computed"}
                ),
                "attested": True,
            },
            "a metric not run",
        ),
        (
            {
                "qc_metrics": dict(GOOD_QC, q30_score={"status": "error", "value": None, "reason": "stage failed"}),
                "attested": True,
            },
            "a metric errored",
        ),
    ],
)
def test_qc_unresolved_or_completion_not_attested_keeps_the_exception_and_records_nothing(
    api,
    worker,
    store,
    clinical_conn,
    org_a,
    vcf_root,
    tmp_path,
    monkeypatch,
    output_root,
    configured_thresholds,
    extra,
    why,
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    extra = dict(extra)
    fields = attest(vcf, tmp_path) if extra.pop("attested", False) else {}
    done = process(worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, **extra, **fields))
    assert done.status == "failed" and done.interpretation_id is None, why
    assert exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_no_variants"], why
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
    assert not (output_root / done.id / "geper_results.json").exists(), "the engine must not have run"


def test_kims_own_qc_sidecar_can_never_establish_a_negative_because_bases_at_20x_is_never_computed(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    assert kim.sidecar["bases_at_20x"]["status"] == "not_run"
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=kim.sidecar, **attest(vcf, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_no_variants"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_with_no_explicitly_configured_threshold_no_negative_is_ever_produced(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, unconfigured_thresholds
):
    """All three metrics measured and excellent, completion attested, LIMS passed -- but nothing says what 'good enough' is,
    and a placeholder default is never used to decide that. UNRESOLVED."""
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_no_variants"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


@pytest.mark.parametrize("bad", ["q30_score", "mean_coverage_depth", "bases_at_20x"])
def test_a_measurement_below_a_configured_threshold_contradicts_lims_passed_and_blocks_with_qc_failed(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds, output_root, bad
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    done = process(
        worker,
        store,
        submit(
            api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=dict(GOOD_QC, **{bad: 1.0}), **attest(vcf, tmp_path)
        ),
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
    assert not (output_root / done.id / "geper_results.json").exists()


def test_a_contradicted_lims_pass_also_blocks_a_run_that_has_variants(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds, output_root
):
    """Conservative rule for the VARIANT pathway: LIMS says passed, a found measurement violates a configured threshold ->
    the measurement wins, existing reason code `qc_failed`, no engine run, nothing recorded."""
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    vcf = put_vcf(vcf_root, org_a, kim.vcf)
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=dict(GOOD_QC, q30_score=10.0))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
    assert not (output_root / done.id / "geper_results.json").exists()


def test_the_lims_qc_status_failed_still_blocks_a_zero_variant_sample(
    api, worker, store, dao, clinical_conn, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    org = make_org(dao, clinical_conn, "Org Zero QC Failed", qc="failed")
    kim, vcf = zero_vcf(vcf_root, org, tmp_path, monkeypatch)
    done = process(
        worker, store, submit(api(org["org_id"], KEY_A), org, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org["org_id"]) == NOTHING_RECORDED


def test_a_headerless_zero_record_vcf_never_gets_a_negative_report(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    """No `#CHROM` line, with everything else established (QC resolved, completion attested)."""
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    text = Path(vcf).read_text()
    no_header = "\n".join(line for line in text.splitlines() if not line.startswith("#CHROM")) + "\n"
    bad = put_vcf(vcf_root, org_a, None, text=no_header, name="noheader.vcf")
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, bad, qc_metrics=GOOD_QC, **attest(bad, tmp_path))
    )
    assert done.status == "failed" and done.interpretation_id is None
    codes = exception_codes(clinical_conn, org_a["order_id"])
    assert len(codes) == 1 and codes[0] != "vcf_no_variants"  # refused as a malformed VCF, not routed anywhere
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_a_truncated_gzip_zero_record_vcf_never_gets_a_negative_report(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    import gzip
    import os

    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    header = Path(vcf).read_text()
    noise = "".join(
        f"##contig=<ID=c{n},length={n * 7919}>\n" for n in range(4000)
    )  # incompressible-ish padding header lines
    blob = gzip.compress((header.split("#CHROM")[0] + noise + "#CHROM" + header.split("#CHROM")[1]).encode())
    target = Path(vcf).parent / "cut.vcf.gz"
    target.write_bytes(blob[: int(len(blob) * 0.6)])
    assert os.path.getsize(target) > 100
    done = process(
        worker,
        store,
        submit(api(org_a["org_id"], KEY_A), org_a, target, qc_metrics=GOOD_QC, **attest(target, tmp_path)),
    )
    assert done.status == "failed" and done.interpretation_id is None
    assert exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_unreadable"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_a_zero_record_vcf_for_another_sample_never_gets_a_negative_report(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    wrong = put_vcf(
        vcf_root,
        org_a,
        None,
        text=Path(vcf).read_text().replace(str(org_a["sample_id"]), str(uuid.uuid4())),
        name="w.vcf",
    )
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, wrong, qc_metrics=GOOD_QC, **attest(wrong, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_sample_mismatch"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_attesting_completion_changes_nothing_for_a_vcf_that_has_variants(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    """Unchanged behaviour: the attestation is irrelevant to a VCF with records. It runs the DEFAULT pathway (no negative
    block in the document), and QC resolved is recorded for the reviewer."""
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    vcf = put_vcf(vcf_root, org_a, kim.vcf)
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path))
    )
    assert done.status == "complete"
    ((_r, state, _i, document, _p, _h2),) = persisted(clinical_conn, org_a["org_id"])
    document = json.loads(document) if isinstance(document, str) else document
    assert state == "draft" and "negative_result" not in document and document["variant_count"] == 1
    assert document["qc_assessment"]["overall"] == "pass"


def test_the_worker_rejects_an_engine_document_that_does_not_establish_the_negative():
    """Defence in depth: whatever the engine wrote, a negative-result block that is not an established negative is an audit
    document, never a recordable interpretation."""
    from report import negative_result as nr

    qc_bad = {k: {"status": "found", "value": 1.0, "reason": None} for k in nr.QC_METRICS}
    for qc in (None, qc_bad):
        doc = nr.build_negative_result_document(
            input_vcf="/v/in.vcf",
            assembly="GRCh38",
            assembly_note=None,
            vcf_samples=["s"],
            vcf_record_count=0,
            qc_metrics=qc,
            variant_caller_completed=True,
            pipeline_version="t",
        )
        problems = validate_engine_output(doc, "/v/in.vcf")
        assert "negative_result_not_established" in problems and "run_incomplete" in problems


# ═══ (3) QC failure ═══


def test_a_sample_whose_lims_qc_failed_never_reaches_the_engine_or_the_record(
    api, worker, store, dao, clinical_conn, vcf_root, tmp_path, monkeypatch, output_root
):
    """The platform's hard QC stop is the LIMS sample QC status (`failed`), checked before the engine. REAL preflight."""
    org = make_org(dao, clinical_conn, "Org QC Failed", qc="failed")
    kim = kim_run(tmp_path / "run", org["sample_id"], monkeypatch)
    vcf = put_vcf(vcf_root, org, kim.vcf)
    done = process(worker, store, submit(api(org["org_id"], KEY_A), org, vcf, qc_metrics=kim.sidecar))
    assert done.status == "failed" and "see clinical exception" in done.error_message
    assert exception_codes(clinical_conn, org["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org["org_id"]) == NOTHING_RECORDED
    assert not (output_root / done.id / "geper_results.json").exists()  # the engine never ran


def test_below_threshold_run_metrics_with_no_configured_threshold_are_unresolved_and_flagged_but_not_blocked(
    api, worker, store, dao, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, unconfigured_thresholds
):
    """UPDATED to the owner-decided QC gating (this test used to pin 'the platform accepts QC when LIMS passed' and say
    nothing more). With NO explicitly configured threshold, a Kim sidecar saying 20x is neither passed nor failed against a
    placeholder: it is UNRESOLVED. The VARIANT pathway still proceeds (no hard block) but the document now carries an
    explicit reviewer-visible `qc_assessment`; the PASS/WARNING row keeps its placeholder caveat and the draft needs human
    sign-off."""
    from report.clinical_report_builder import _qc_status

    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch, n_pairs=200)  # 200 pairs / 2 kb = 20x
    assert kim.error is None and kim.sidecar["mean_coverage_depth"]["value"] == 20.0
    vcf = put_vcf(vcf_root, org_a, kim.vcf)
    done = process(worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=kim.sidecar))
    assert done.status == "complete"
    ((_rid, state, _iid, document, _p, _h2),) = persisted(clinical_conn, org_a["org_id"])
    document = json.loads(document) if isinstance(document, str) else document
    recorded = document["qc_metrics"]["mean_coverage_depth"]
    assert recorded["value"] == 20.0 and _qc_status("mean_coverage_depth", recorded["value"]) == "WARNING"
    assessment = document["qc_assessment"]
    assert assessment["overall"] == "not_assessed" and assessment["failed"] == []  # unresolved, NOT failed
    assert assessment["metrics"]["mean_coverage_depth"]["threshold_configured"] is False
    from report import negative_result as nr

    assert nr.qc_unresolved_caveat_text(document).startswith("QC unresolved")
    assert state == "draft" and document["review_status"] == "draft" and document["reviewed_by"] is None


# ═══ (4) malformed inputs fail closed on the platform path ═══


@pytest.mark.parametrize(
    "bad_qc",
    [
        {"depth": 40},
        {"mean_coverage_depth": {"status": "found", "value": None, "reason": None}},
        {"mean_coverage_depth": {"status": "not_run", "value": 12.0, "reason": "x"}},
        {"mean_coverage_depth": "42"},  # a flat value must be a number, not text
        {"q30_score": {"status": "weird", "value": None}},
    ],
)
def test_a_malformed_qc_payload_fails_the_submission_before_the_engine_and_records_nothing(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, bad_qc
):
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    vcf = put_vcf(vcf_root, org_a, kim.vcf)
    done = process(worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=bad_qc))
    assert done.status == "failed", "a malformed QC payload must not become a draft report"
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_a_vcf_with_a_malformed_record_is_refused_by_the_engines_real_parser_and_records_nothing(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch
):
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    text = Path(kim.vcf).read_text()
    broken = text.replace("\t1000\t", "\tONE-THOUSAND\t")
    assert broken != text
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, put_vcf(vcf_root, org_a, None, text=broken))
    )
    assert done.status == "failed" and "exit code 1" in done.error_message
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_a_vcf_without_a_column_header_or_for_another_sample_is_refused_by_the_preflight(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch
):
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    text = Path(kim.vcf).read_text()
    no_header = "\n".join(line for line in text.splitlines() if not line.startswith("#CHROM")) + "\n"
    first = process(
        worker,
        store,
        submit(api(org_a["org_id"], KEY_A), org_a, put_vcf(vcf_root, org_a, None, text=no_header, name="a.vcf")),
    )
    assert first.status == "failed"
    wrong_sample = text.replace(str(org_a["sample_id"]), str(uuid.uuid4()))
    second = process(
        worker,
        store,
        submit(
            api(org_a["org_id"], KEY_A),
            org_a,
            put_vcf(vcf_root, org_a, None, text=wrong_sample, name="b.vcf"),
            key="k-2",
        ),
    )
    assert second.status == "failed"
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


# ═══ (5) retry / recovery with the existing worker machinery ═══


def test_a_transient_engine_hang_is_retried_by_the_scheduler_and_ends_in_exactly_one_draft(
    api, worker, store, dao, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch
):
    """The first engine run hangs (stand-in fault): the worker's REAL timeout kills it, records `bij_ai_timeout`, the REAL
    retry scheduler re-queues, the second run succeeds. One draft report; the failure stays on record."""
    monkeypatch.setattr(submission_worker, "INTERPRETATION_TIMEOUT_SECONDS", 3)
    kim = kim_run(
        tmp_path / "run", org_a["sample_id"], monkeypatch
    )  # (the bridge's own engine stage runs BEFORE the hook is set)
    monkeypatch.setenv("E2E_ENGINE_HANG_ONCE", str(tmp_path / "hang-marker"))
    sub_id = submit(api(org_a["org_id"], KEY_A), org_a, put_vcf(vcf_root, org_a, kim.vcf), qc_metrics=kim.sidecar)
    first = process(worker, store, sub_id)
    assert first.status == "failed" and "timed out" in first.error_message
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
    _h._make_retry_due(clinical_conn, org_a["order_id"])
    _h._run_retry_scheduler(dao, store, org_a)
    assert store.get_submission(sub_id).status == "queued"
    done = process(worker, store, sub_id)
    assert done.status == "complete", done.error_message
    assert clinical_counts(clinical_conn, org_a["org_id"]) == {k: 1 for k in NOTHING_RECORDED}
    ((reason, *_),) = _h.exception_rows(clinical_conn, org_a["order_id"])
    assert reason == "bij_ai_timeout"


def test_after_the_input_is_repaired_an_operator_requeue_completes_and_the_stale_output_is_not_reused(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, output_root
):
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    good = Path(kim.vcf).read_text()
    path = put_vcf(vcf_root, org_a, None, text=good.replace("\t1000\t", "\tONE-THOUSAND\t"))
    sub_id = submit(api(org_a["org_id"], KEY_A), org_a, path)
    assert process(worker, store, sub_id).status == "failed"
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
    Path(path).write_text(good, encoding="utf-8")  # the faulty VCF is replaced by the correct one
    assert store.requeue(sub_id) is True
    done = process(worker, store, sub_id)
    assert done.status == "complete", done.error_message
    assert clinical_counts(clinical_conn, org_a["org_id"]) == {k: 1 for k in NOTHING_RECORDED}
    ((_r, _s, _i, document, _p, recorded_hash),) = persisted(clinical_conn, org_a["org_id"])
    assert (
        recorded_hash == sha256(path)
        and (json.loads(document) if isinstance(document, str) else document)["variant_count"] == 1
    )


# ═══ (6) multi-tenant isolation and (7) audit ═══

NOT_FOUND = {"detail": "Not found."}


@pytest.fixture
def two_tenants(api, worker, store, dao, clinical_conn, service, org_a, org_b, vcf_root, tmp_path, monkeypatch):
    """Tenant A has a persisted pipeline result (a draft report); tenant B has its own order and sample and no result."""
    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    sub_id = submit(api(org_a["org_id"], KEY_A), org_a, put_vcf(vcf_root, org_a, kim.vcf), qc_metrics=kim.sidecar)
    assert process(worker, store, sub_id).status == "complete"
    ((report_id, _s, interpretation_id, _d, _p, _h2),) = persisted(clinical_conn, org_a["org_id"])
    for org in (org_a, org_b):
        grant_interpreter(clinical_conn, org)
    with clinical_conn.cursor() as cur:
        cur.execute("SELECT patient_id FROM orders WHERE order_id = %s", (org_a["order_id"],))
        a_patient = cur.fetchone()[0]
    clinical_conn.commit()
    return {
        "report": str(report_id),
        "interpretation": str(interpretation_id),
        "a_patient": str(a_patient),
        "a": login_cookie(service, org_a, "a"),
        "b": login_cookie(service, org_b, "b"),
    }


def test_tenant_b_cannot_read_tenant_as_persisted_result_and_the_answer_is_the_same_404_as_for_nothing(
    service, org_a, org_b, two_tenants
):
    t = two_tenants
    unknown = str(uuid.uuid4())
    for suffix in ("", "/revision", "/signoff-state"):
        mine = service.get(f"/review/reports/{t['report']}{suffix}", cookies=t["a"])
        assert mine.status_code == 200, (suffix, mine.text)
        foreign = service.get(f"/review/reports/{t['report']}{suffix}", cookies=t["b"])
        absent = service.get(f"/review/reports/{unknown}{suffix}", cookies=t["b"])
        assert foreign.status_code == absent.status_code == 404, suffix
        assert foreign.content == absent.content and foreign.json() == NOT_FOUND, suffix  # unchanged: no oracle
    for suffix in ("/final-report-record", "/review-history", "/disagreements"):
        foreign = service.get(f"/review/reports/{t['report']}{suffix}", cookies=t["b"])
        assert foreign.status_code in (403, 404), (suffix, foreign.status_code)
        assert t["interpretation"] not in foreign.text and "SIMULATED-ENGINE" not in foreign.text


def test_tenant_b_cannot_read_tenant_as_records_and_the_audit_log_records_denied(
    service, clinical_conn, org_a, org_b, two_tenants
):
    t = two_tenants
    reads = [
        (f"/clinic/patients/{t['a_patient']}", "staff_patient_read", t["a_patient"]),
        (f"/clinic/orders/{org_a['order_id']}", "staff_order_read", str(org_a["order_id"])),
        (f"/lab/samples/{org_a['sample_id']}", "staff_sample_read", str(org_a["sample_id"])),
    ]
    for path, action, supplied in reads:
        mine = service.get(path, cookies=t["a"])
        assert mine.status_code == 200, path
        foreign = service.get(path, cookies=t["b"])
        absent = service.get(path.replace(supplied, str(uuid.uuid4())), cookies=t["b"])
        assert foreign.status_code == absent.status_code == 404 and foreign.json() == NOT_FOUND == absent.json(), path
        rows = [r for r in audit_rows(clinical_conn) if r[0] == action]
        by_org = {}
        for r in rows:
            by_org.setdefault(r[5], []).append(r)
        assert [r[1] for r in by_org[org_a["org_id"]]] == ["success"], action  # A's own read: success
        denied = by_org[org_b["org_id"]]
        assert [r[1] for r in denied] == ["denied", "denied"], action  # B's foreign + absent lookups: denied
        assert denied[0][3] == supplied  # the id B itself supplied
        assert denied[0][4] == "{}"  # no details
        assert denied[0][5] == org_b["org_id"] and denied[0][5] != org_a["org_id"]  # filed under B, never under A


def test_audit_has_no_foreign_data_and_no_phi_and_pipeline_writes_are_recorded_as_success(
    service, clinical_conn, org_a, org_b, two_tenants
):
    t = two_tenants
    for path in (
        f"/clinic/patients/{t['a_patient']}",
        f"/clinic/orders/{org_a['order_id']}",
        f"/lab/samples/{org_a['sample_id']}",
    ):
        service.get(path, cookies=t["b"])  # B probes A
        service.get(path, cookies=t["a"])
    rows = audit_rows(clinical_conn)
    dump_by_org = {
        org["org_id"]: json.dumps([r for r in rows if r[5] == org["org_id"]], default=str) for org in (org_a, org_b)
    }
    # B's rows never carry A's data; the only A identifiers in B's rows are ids B itself supplied
    for secret in ("Test Patient", "Test indication", "1990-01-01", "chr17", "SIMULATED-ENGINE", str(org_a["org_id"])):
        assert secret not in dump_by_org[org_b["org_id"]], secret
    # nobody's audit row holds PHI, genomic content or the VCF text
    for dump in dump_by_org.values():
        for secret in (
            "Test Patient",
            "Test indication",
            "1990-01-01",
            "chr17",
            "SIMULATED-ENGINE",
            "ONE-THOUSAND",
            PASSWORD,
        ):
            assert secret not in dump, secret
    # A's pipeline writes are in A's own trail, as the system principal, outcome success
    written = {r[0]: r for r in rows if r[0] in ("sequencing_run_created", "vcf_created", "interpretation_created")}
    assert set(written) == {"sequencing_run_created", "vcf_created", "interpretation_created"}
    assert {r[1] for r in written.values()} == {"success"} and {r[5] for r in written.values()} == {org_a["org_id"]}
    # RRA-01 (owner decision, replaces the former "a report read is not audited"): report reads ARE audited. B's cross-tenant probe of A's
    # report leaves `denied` rows under B (the id B supplied, no details) and never a `success` row; A's own read is `success` under A.
    before = len(audit_rows(clinical_conn))
    for suffix in ("", "/revision", "/signoff-state"):
        service.get(f"/review/reports/{t['report']}{suffix}", cookies=t["b"])  # B probes A's report
        service.get(f"/review/reports/{t['report']}{suffix}", cookies=t["a"])  # A reads its own
    actions = {"report_status_read", "report_revision_read", "signoff_state_read"}
    new = [r for r in audit_rows(clinical_conn)[before:] if r[0] in actions]
    by_org = {org["org_id"]: [r for r in new if r[5] == org["org_id"]] for org in (org_a, org_b)}
    assert [r[1] for r in by_org[org_b["org_id"]]] == ["denied"] * 3
    assert {r[3] for r in by_org[org_b["org_id"]]} == {t["report"]} and {r[4] for r in by_org[org_b["org_id"]]} == {
        "{}"
    }
    assert [r[1] for r in by_org[org_a["org_id"]]] == ["success"] * 3
    dump = json.dumps(new, default=str)
    for secret in (t["interpretation"], "SIMULATED-ENGINE", "chr17", "Test Patient"):
        assert secret not in dump, secret


# ═══ D4: QC / LIMS contradiction -- both sources preserved, blocked, never silently reconciled ═══

CONTRADICTION = "QC_CONTRADICTION_RECORD "


def _contradiction_records(conn, order_id):
    """Every contradiction record on the order's exceptions: the exception itself, and each event in its append-only history."""
    out = []
    for (msg,) in q(conn, "SELECT error_message FROM exceptions WHERE order_id = %s ORDER BY created_at", (order_id,)):
        out += _parse_records(msg)
    for (note,) in q(
        conn,
        "SELECT e.action_note FROM exception_events e JOIN exceptions x ON x.org_id = e.org_id AND x.id = e.exception_id "
        "WHERE x.order_id = %s ORDER BY e.timestamp, e.id",
        (order_id,),
    ):
        out += _parse_records(note)
    return out


def _parse_records(text):
    if not text or CONTRADICTION not in text:
        return []
    return [json.loads(text[text.index(CONTRADICTION) + len(CONTRADICTION) :])]


def test_lims_passed_measured_failed_records_both_sources_and_blocks(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds, output_root
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    done = process(
        worker,
        store,
        submit(
            api(org_a["org_id"], KEY_A),
            org_a,
            vcf,
            qc_metrics=dict(GOOD_QC, bases_at_20x=12.5),
            **attest(vcf, tmp_path),
        ),
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED  # no negative-result report, no record
    assert not (output_root / done.id / "geper_results.json").exists()  # never reached the engine
    records = _contradiction_records(clinical_conn, org_a["order_id"])
    assert records, "the contradiction must be recorded, not only blocked"
    rec = records[0]
    assert rec["direction"] == "lims_passed_measured_failed" and rec["lims_qc_status"] == "passed"
    assert rec["failed_metrics"] == ["bases_at_20x"] and rec["resolution"] == "blocked_pending_authorized_review"
    # the MEASUREMENT is preserved with its threshold and verdict, next to the LIMS status; nothing is averaged or replaced
    bases = rec["measured"]["bases_at_20x"]
    assert bases["value"] == 12.5 and bases["verdict"] == "fail" and bases["threshold"] == 90.0
    assert rec["measured"]["q30_score"]["verdict"] == "pass"
    # no variant content, no identity, no credentials in the record
    flat = json.dumps(rec)
    assert str(org_a["org_id"]) not in flat and "chr" not in flat and "password" not in flat.lower()


def test_lims_failed_measured_passed_is_also_a_recorded_contradiction_and_still_blocks(
    api, worker, store, dao, clinical_conn, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    org = make_org(dao, clinical_conn, "Org Contradict Reverse", qc="failed")
    kim, vcf = zero_vcf(vcf_root, org, tmp_path, monkeypatch)
    done = process(
        worker, store, submit(api(org["org_id"], KEY_A), org, vcf, qc_metrics=GOOD_QC, **attest(vcf, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org["org_id"]) == NOTHING_RECORDED
    (rec, *_) = _contradiction_records(clinical_conn, org["order_id"])
    assert rec["direction"] == "lims_failed_measured_passed" and rec["lims_qc_status"] == "failed"
    assert rec["measured_overall"] == "pass" and rec["measured"]["bases_at_20x"]["value"] == 95.0


def test_missing_measurements_are_not_a_contradiction_and_are_never_read_as_agreement(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    qc = {"mean_coverage_depth": 40.0, "q30_score": 90.0}  # bases_at_20x not measured
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, qc_metrics=qc, **attest(vcf, tmp_path))
    )
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["vcf_no_variants"]
    assert _contradiction_records(clinical_conn, org_a["order_id"]) == []  # nothing to contradict, nothing to reconcile
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


def test_repeated_updates_append_one_record_each_and_never_rewrite_the_earlier_ones(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    fields = attest(vcf, tmp_path)
    for n, value in enumerate((12.5, 40.0)):
        done = process(
            worker,
            store,
            submit(
                api(org_a["org_id"], KEY_A),
                org_a,
                vcf,
                key=f"k-rep-{n}",
                qc_metrics=dict(GOOD_QC, bases_at_20x=value),
                **fields,
            ),
        )
        assert done.status == "failed"
    assert exception_codes(clinical_conn, org_a["order_id"]) == ["qc_failed"]  # one open exception, reopened
    records = _contradiction_records(clinical_conn, org_a["order_id"])
    values = [
        r["measured"]["bases_at_20x"]["value"] for r in records if r["direction"] == "lims_passed_measured_failed"
    ]
    # the exception text keeps the FIRST measurement; the append-only events keep EVERY update, including the first
    assert values.count(12.5) >= 1 and values.count(40.0) >= 1
    events = [
        r[0]
        for r in q(
            clinical_conn,
            "SELECT action FROM exception_events WHERE org_id = %s ORDER BY timestamp, id",
            (org_a["org_id"],),
        )
    ]
    assert events.count("open") == 1 and events.count("reopen") == 1


def test_resolving_the_exception_does_not_override_the_measurement_the_gate_blocks_again(
    api, worker, store, dao, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds
):
    """The authorized-review resolution state is the exception's own (role-gated `resolve_exception`, recorded with actor and
    note). Resolving it records a decision about the exception; it never turns a failed measurement into a pass: the next
    attempt is judged from the measurements again, so an unchanged failing value is blocked again."""
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    fields = attest(vcf, tmp_path)
    qc = dict(GOOD_QC, bases_at_20x=12.5)
    process(worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, key="k-res-1", qc_metrics=qc, **fields))
    ((exception_id, _code, _status),) = q(
        clinical_conn, "SELECT id, reason_code, status FROM exceptions WHERE order_id = %s", (org_a["order_id"],)
    )
    admin = _h.admin_session(dao, org_a)
    dao.resolve_exception(
        admin, exception_id, "retry_check", "reviewed the contradiction; re-run requested", str(admin.user_id)
    )
    ((status, resolver, note),) = q(
        clinical_conn, "SELECT status, last_resolved_by, resolution_note FROM exceptions WHERE id = %s", (exception_id,)
    )
    assert status == "resolved" and resolver == str(admin.user_id) and "reviewed" in note  # who decided, what, when
    done = process(
        worker, store, submit(api(org_a["org_id"], KEY_A), org_a, vcf, key="k-res-2", qc_metrics=qc, **fields)
    )
    assert done.status == "failed"  # still blocked: the resolution did not change the measurement
    rows = q(
        clinical_conn,
        "SELECT reason_code, status FROM exceptions WHERE order_id = %s ORDER BY created_at",
        (org_a["order_id"],),
    )
    assert [r[0] for r in rows] == ["qc_failed", "qc_failed"] and rows[-1][1] == "open"
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED


@pytest.mark.parametrize(
    "override",
    [
        {"lims_status": "passed"},
        {"qc_override": True},
        {"qc_status": "passed", "force": True},
    ],
)
def test_a_submission_cannot_override_the_measured_qc_through_extra_fields(
    api, worker, store, clinical_conn, org_a, vcf_root, tmp_path, monkeypatch, configured_thresholds, override
):
    """The API does not reject unknown fields; it ignores them, and nothing downstream reads them. No input a submitter can add
    makes a LIMS-side claim outrank the measurement: the order is still blocked on the measured value."""
    kim, vcf = zero_vcf(vcf_root, org_a, tmp_path, monkeypatch)
    client = api(org_a["org_id"], KEY_A)
    vcf = _h._in_callers_directory(client, vcf)
    body = {
        "submission_key": "k-ovr",
        "vcf_path": str(vcf),
        "assembly": "GRCh38",
        "sample_ref": "sample-ref",
        "consent_ref": "consent-ref",
        "order_id": str(org_a["order_id"]),
        "sample_id": str(org_a["sample_id"]),
        "qc_metrics": dict(GOOD_QC, bases_at_20x=1.0),
        **override,
    }
    response = client.post("/interpretations", json=body)
    assert response.status_code == 202, response.text
    done = process(worker, store, store.get_submission(response.json()["id"]).id)
    assert done.status == "failed" and exception_codes(clinical_conn, org_a["order_id"]) == ["qc_failed"]
    assert clinical_counts(clinical_conn, org_a["org_id"]) == NOTHING_RECORDED
