"""
B1 (founder decision of 2026-11-29: "Option 1a + Option 3b"): the PLATFORM-IDENTITY REPLACEMENT of the protected C3 full-engine harness.

WHY THIS FILE EXISTS. The protected harness (tests/test_c3_grch37_full_engine.py + tests/c3_grch37_full_engine_driver.py, both kept in the tree,
byte-identical, NOT retired and NOT hidden) feeds the engine a SITES-ONLY VCF (8 columns, no sample) and then calls the production
`signoff.approve`. The RPT-10 gate refuses to sign a run that names no sample identity (`sample_identity_missing`), and the founder decided to
keep that gate completely unchanged. So, with real dependencies, 17 of the protected tests error at the sign-off step. This module runs the SAME
replayed full-engine path with ONE difference in the INPUT: the VCF carries FORMAT and exactly ONE sample column equal to a platform-controlled
sample UUID, issued the way the platform issues it (a real organisation -> patient -> consent -> order -> received, QC-passed sample, created by
the real clinical `DataAccess` on a scratch PostgreSQL). The production `approve` then signs it through the normal sign-off process, the
RPT-10 gate untouched. Every assertion of the protected tests that can hold with a sample column is ported here, verbatim; the sample-specific
additions are in the classes at the end. docs/review/C3_REPLACEMENT_HARNESS.md maps every protected test id to its replacement.

WHY IT LIVES IN api/tests AND NOT IN tests/. Issuing a platform sample needs the clinical `DataAccess` with staff sessions, and the repository's
convention is that the production policies those calls pass through (AUTH-15 mandatory MFA, AUTH-14 password policy, D-09 key custody, DATA-11
tenant mode) are pinned OFF only in the two suite conftests, each with its own MonkeyPatch, and that structural tests prove the pins live nowhere
else. api/tests/conftest.py is the suite that carries them (and the disposable-database guard and the per-test signing key directory the driver
subprocess inherits), so this module sits next to the other tests that build the clinical service. No pin is added here and none is needed.

NO SKIP, NO BYPASS. Like the protected module, nothing here skips: with real `torch` absent the driver subprocess cannot import it and the
affected tests ERROR at set-up with the driver's output (locally, honestly); in CI `GEPER_REQUIRE_REAL_HEAVY_DEPS=1` makes a stubbed stack fail the
session and `CLINICAL_REQUIRE_DB=1` makes a missing database a failure. No argument or environment variable of this harness touches the RPT-10
gate: see tests/test_b1_rpt10_platform_identity_regression.py, which proves that for hostile inputs.

These are software-behaviour checks on real recorded records, not clinical validation.
"""

from __future__ import annotations

import copy
import csv
import datetime
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

import pytest
from pypdf import PdfReader

from clinical.data_access import DataAccess, SystemClock
from pipeline.ps1_pm5.decision import (
    IDENTITY_OWN,
    REASON_OWN_COORDINATES,
    REASON_OWN_VARIANT_LEVEL_UID,
)
from report import export_lims
from report.models import compute_content_hash, content_hash_version_of, verify_content_hash
from review import manifest_signing, signoff
from tests import c3_grch37_replay as R

_HERE = os.path.dirname(os.path.abspath(__file__))
_GEPER_ROOT = os.path.dirname(os.path.dirname(_HERE))
_TESTS = os.path.join(_GEPER_ROOT, "tests")
_FIXTURES = os.path.join(_TESTS, "fixtures")
_CAPTURE_DIR = os.path.join(_FIXTURES, "c3_grch37_brca1_capture")
_CAPTURE = os.path.join(_CAPTURE_DIR, "capture_minimized.jsonl.gz")
_DRIVER = os.path.join(_TESTS, "c3_platform_identity_driver.py")

RECORDS = R.load_capture(_CAPTURE)

with open(os.path.join(_FIXTURES, "c2_clinvar_record_types.json"), "r", encoding="utf-8") as _fh:
    _C2 = {c["key"]: c for c in json.load(_fh)["cases"]}
_C2_BRCA1 = {u: e for k, c in _C2.items() if k.startswith("BRCA1") for u, e in c["entries"].items()}

# ---- the four validation queries, the allowed hosts and the flags: the protected module's, as a copy that a structural test compares with it ----

# ---- the four validation queries: ClinVar's own placements (never converted) -------------------------
QUERIES = {
    "V1": dict(
        hgvs="c.70T>A p.Cys24Ser",
        hgvs_c37="ENST00000471181:c.70T>A",
        p37=(41276044, "A", "T"),
        p38=(43124027, "A", "T"),
        own="VCV000638952",
        ps1=("not_triggered", []),
        pm5=("triggered", ["VCV000055674", "VCV000055678", "VCV000649351"]),
    ),
    "V2": dict(
        hgvs="c.71G>A p.Cys24Tyr",
        hgvs_c37="ENST00000471181:c.71G>A",
        p37=(41276043, "C", "T"),
        p38=(43124026, "C", "T"),
        own="VCV000055678",
        ps1=("not_triggered", []),
        pm5=("triggered", ["VCV000055674", "VCV000638952", "VCV000649351"]),
    ),
    "V3": dict(
        hgvs="c.71G>C p.Cys24Ser",
        hgvs_c37="ENST00000471181:c.71G>C",
        p37=(41276043, "C", "G"),
        p38=(43124026, "C", "G"),
        own="VCV000868780",
        ps1=("triggered", ["VCV000638952"]),
        pm5=("triggered", ["VCV000055674", "VCV000055678", "VCV000649351"]),
    ),
    "V4": dict(
        hgvs="c.70T>C p.Cys24Arg",
        hgvs_c37="ENST00000471181:c.70T>C",
        p37=(41276044, "A", "G"),
        p38=(43124027, "A", "G"),
        own="VCV000055674",
        ps1=("not_triggered", []),
        pm5=("triggered", ["VCV000055678", "VCV000638952", "VCV000649351"]),
    ),
}
BY_COORD = {"GRCh37": {q["p37"]: k for k, q in QUERIES.items()}, "GRCh38": {q["p38"]: k for k, q in QUERIES.items()}}
ALLOWED_HOSTS = {"grch37.rest.ensembl.org", "rest.ensembl.org", "eutils.ncbi.nlm.nih.gov"}

# the supported flags that switch unrelated evidence stages off (see the module docstring)
_FLAGS = {
    "GEPER_ENSEMBL_AUTO_FETCH": "false",
    "GEPER_MANE_AUTO_FETCH": "false",
    "GEPER_CLINGEN_AUTO_FETCH": "false",
    "GEPER_HPO_AUTO_FETCH": "false",
    "GEPER_ORPHANET_AUTO_FETCH": "false",
    "GEPER_UNIPROT_AUTO_FETCH": "false",
    "GEPER_CLINGEN_OFFLINE": "true",
    **{
        f"GEPER_ENABLE_{n}": "false"
        for n in (
            "1000GENOMES_SAS",
            "ALPHAFOLD",
            "ALPHAMISSENSE",
            "BORZOI",
            "CONSERVATION",
            "ENFORMER",
            "FUNCTIONAL_EVIDENCE",
            "GNOMAD",
            "HPO",
            "INDIGENOMES",
            "INTERPRO",
            "MMSPLICE",
            "ORPHANET",
            "SPIP",
            "SPLICEBERT",
            "SPLICEFORMER",
            "UNIPROT",
        )
    },
}


def read_outputs(run_dir):
    out = {}
    with open(os.path.join(run_dir, "geper_results.json"), "r", encoding="utf-8") as fh:
        out["document"] = json.load(fh)
    for name, fname in (
        ("markdown", "geper_report_reviewed.md"),  # the signed document rendered by the production ReportGenerator
        ("markdown_production", "geper_report.md"),  # the file the production run itself wrote
        ("lims_json_text", "lims.json"),
        ("lims_csv_text", "lims.csv"),
    ):
        with open(os.path.join(run_dir, fname), "r", encoding="utf-8") as fh:
            out[name] = fh.read()
    out["lims_json"] = json.loads(out["lims_json_text"])
    out["lims_csv"] = list(csv.DictReader(io.StringIO(out["lims_csv_text"])))
    for name, fname in (("pdf_full", "geper_report_full.pdf"), ("pdf_short", "geper_report_short.pdf")):
        out[name] = " ".join((p.extract_text() or "") for p in PdfReader(os.path.join(run_dir, fname)).pages).replace(
            "\n", " "
        )
    return out


def assert_isolated_run(test, status, bypassed=False):
    """The driver completed on recorded data only: nothing unrecorded, no network access, no proxy, no disk cache."""
    test.assertIsNone(status["aborted"])
    test.assertEqual(status["unrecorded"], [])
    test.assertEqual(status["network_escapes"], [])
    test.assertEqual(status["proxy_variables_left"], [])
    test.assertEqual(status["proxy_variables_removed"], [])  # the test already started it without any
    test.assertIs(status["own_uid_shortcut_bypassed"], bypassed)
    test.assertTrue(status["cache_disk_paths"])
    test.assertEqual(set(status["cache_disk_paths"].values()), {""})
    test.assertTrue(status["cache_dir"] and status["cache_dir"].startswith(tempfile.gettempdir()))


def rule(variant, code):
    ir = variant["interpretation_result"]
    return next(
        r for r in ir["triggered_rules"] + ir["not_triggered_rules"] + ir["not_evaluated_rules"] if r["code"] == code
    )


def accessions(rows):
    return sorted(a["accession"] for a in rows)


def body(url_part, **params):
    for r in RECORDS:
        if url_part in r["url"] and all((r["params"] or {}).get(k) == v for k, v in params.items()):
            return json.loads(r["body"])
    raise KeyError((url_part, params))


def variant_by_coord(document, build):
    out = {}
    for v in document["variants"]:
        key = BY_COORD[build][(v["variant"]["pos"], v["variant"]["ref"], v["variant"]["alt"])]
        out[key] = v
    return out


# ---------------------------------------------------------------------------------------------------
# the platform-controlled sample identity, issued by the REAL clinical data-access layer
# ---------------------------------------------------------------------------------------------------


class _PlainHasher:
    """The clinical layer's hasher protocol without bcrypt (the same stand-in api/tests/test_signoff_clinical_link.py uses for its staff)."""

    def hash(self, plaintext: str) -> str:
        return "plain$" + plaintext

    def verify(self, plaintext: str, hashed: str) -> bool:
        return hashed == "plain$" + plaintext


def issue_platform_sample(dao, conn):
    """organisation -> staff -> test -> patient -> consent -> order -> placed -> sample RECEIVED -> QC passed, every step through the real
    `DataAccess` methods (raw SQL only for the role assignments and the test catalogue row, exactly as the existing clinical fixtures do).
    Returns the facts a test may assert: the sample's UUID is `DataAccess.receive_sample`'s own `uuid.uuid4()`."""
    now = datetime.datetime(2026, 11, 29, 9, 0, 0, tzinfo=datetime.timezone.utc)
    org_id = dao.create_organisation("C3 platform identity harness")
    admin_id = dao.create_user(org_id, "lab@c3-harness.test", "password")
    test_id = uuid.uuid4()
    with conn.cursor() as cur:
        for role in ("Administrator", "Orderer", "Lab technician"):
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, %s)",
                (admin_id, org_id, role, admin_id, now),
            )
        cur.execute(
            "INSERT INTO tests (test_id, org_id, name, assembly, status, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
            (test_id, org_id, "BRCA1 codon 24 panel", "GRCh37", "active", now),
        )
    conn.commit()
    admin = dao.login("lab@c3-harness.test", org_id, "password")
    patient_id = dao.create_patient(admin, "Validation Harness Patient", datetime.date(1990, 1, 1), "F")
    consent_id = dao.record_consent(admin, patient_id, "testing")
    order_id = dao.create_order(
        admin,
        patient_id=patient_id,
        test_id=test_id,
        required_scope="testing",
        consent_id=consent_id,
        priority="routine",
        clinical_indication="C3 platform-identity harness (synthetic, no real patient)",
    )
    dao.place_order(admin, order_id)
    sample_id = dao.receive_sample(admin, order_id, "blood")
    dao.record_qc(admin, sample_id, "passed")
    row = dao.get_sample(admin, sample_id)
    assert isinstance(sample_id, uuid.UUID) and row is not None
    return {
        "dao": dao,
        "org_id": org_id,
        "order_id": order_id,
        "sample_id": sample_id,
        "read_back": {
            "sample_id": str(row["sample_id"]),
            "order_id": str(row["order_id"]),
            "qc_status": row["qc_status"],
        },
    }


@pytest.fixture
def platform_sample(clinical_conn):
    dao = DataAccess(clinical_conn, clock=SystemClock(), password_hasher=_PlainHasher())
    return issue_platform_sample(dao, clinical_conn)


# ---------------------------------------------------------------------------------------------------
# the driver subprocess (same contract as the protected module's `run_driver`; one run per (build, tag) per module)
# ---------------------------------------------------------------------------------------------------

_RUNS: dict = {}
_FACTS: dict = {}
_TMP: list = []


@pytest.fixture(scope="module", autouse=True)
def _remove_the_runs_directories():
    yield
    for tmp in _TMP:
        shutil.rmtree(tmp, ignore_errors=True)
    _RUNS.clear()
    _FACTS.clear()
    _TMP.clear()


def driver_environment():
    """The driver's environment: no `GEPER_*` variable except the flags below, and no proxy variable of any spelling. (The process environment
    is otherwise passed on, as the protected harness does: that is how the per-test signing key directory reaches the sign-off in the driver.)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GEPER_") and not k.lower().endswith("_proxy")}
    env.update(_FLAGS)
    return env


def run_driver(request, build, capture=_CAPTURE, tag=None, extra_args=(), sites_only=False):
    """Run the driver once per (build, tag, sites_only) (cached for the module). Fails with the driver's output when it does not complete.
    A run that carries a platform identity first issues a sample UUID through the real clinical data-access layer (the `platform_sample`
    fixture, requested lazily so a cached run needs no database)."""
    key = (build, tag, sites_only)
    if key in _RUNS:
        return _RUNS[key]
    sample = None if sites_only else request.getfixturevalue("platform_sample")
    tmp = tempfile.mkdtemp(prefix=f"c3pi_{build}_")
    _TMP.append(tmp)
    env = driver_environment()
    env.update(PYTHONDONTWRITEBYTECODE="1", GEPER_CACHE_DIR=os.path.join(tmp, "cache"))
    if build == "GRCh38":
        from tests.test_ensembl_provider import (
            _build_real_dataset,
        )  # the real GRCh38 Ensembl GTF/CDS fixtures -> dataset file

        dataset = os.path.join(tmp, "ensembl_dataset.jsonl")
        _build_real_dataset(dataset)
        env["GEPER_ENSEMBL_LOCAL_FILE"] = dataset
    identity_args = ["--sites-only"] if sites_only else ["--sample-id", str(sample["sample_id"])]
    proc = subprocess.run(
        [
            sys.executable,
            _DRIVER,
            "--build",
            build,
            "--out",
            os.path.join(tmp, "out"),
            "--capture",
            capture,
            "--geper-root",
            _GEPER_ROOT,
            *identity_args,
            *extra_args,
        ],
        env=env,
        cwd=tmp,  # the logger writes ./logs relative to the working directory: keep it out of the repository
        capture_output=True,
        text=True,
        timeout=1200,
    )
    status_path = os.path.join(tmp, "out", "driver_status.json")
    if proc.returncode != 0 or not os.path.exists(status_path):
        raise AssertionError(
            f"driver for {build} failed (exit {proc.returncode}):\n{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}"
        )
    with open(status_path, "r", encoding="utf-8") as fh:
        status = json.load(fh)
    run_dir = os.path.join(tmp, "out", "run")
    facts = {"sample": None, "signature": None}
    if sample is not None:
        facts["sample"] = {
            "sample_id": str(sample["sample_id"]),
            "read_back": sample["read_back"],
            # the clinical service's own D-02 check, on the VCF the driver wrote (the exact function the submission path calls)
            "d02_vcf_check": sample["dao"].validate_vcf_sample_column(status["input_vcf_path"], sample["sample_id"]),
        }
        if status["signoff"] and status["signoff"]["outcome"] == "signed":
            # the signing key directory the subprocess used is this process's (inherited): the manifest it wrote verifies against it
            check = manifest_signing.verify_manifest_file(run_dir)
            with open(os.path.join(run_dir, "geper_results.json"), "r", encoding="utf-8") as fh:
                signed_document = json.load(fh)
            facts["signature"] = {
                # whether the manifest, both PDFs and the results JSON agree, judged against the key directory the sign-off used
                "publication_problems": signoff._publication_problems(run_dir, signed_document),
                "key_id": check.key_id,
                "key_status": check.key_status,
                "warnings": list(check.warnings),
                "key_dir_outside_the_run_directory": not manifest_signing._is_inside(
                    manifest_signing.configured_key_dir() or "", run_dir
                ),
            }
    _RUNS[key] = (status, run_dir)
    _FACTS[key] = facts
    return _RUNS[key]


class _PlatformIdentityCase(unittest.TestCase):
    """unittest-style test cases (so the protected assertions are ported verbatim, `self.assert*` and `subTest` included) whose per-test set-up
    runs inside pytest's function scope: after the conftest pins, with the disposable database and the per-test signing key directory."""

    @pytest.fixture(autouse=True)
    def _inject(
        self,
        request,
        _legacy_tenant_mode,
        _staff_mfa_is_off_for_the_in_process_service,
        _password_policy_is_off_for_the_in_process_service,
        _manifest_signing_key_dir,
    ):
        self._request = request
        self.setUpRun()

    def setUpRun(self):  # overridden
        pass

    def run_driver(self, build, **kw):
        return run_driver(self._request, build, **kw)

    def facts(self, build="GRCh37", tag=None, sites_only=False):
        return _FACTS[(build, tag, sites_only)]


# ---------------------------------------------------------------------------------------------------
# 1. the full engine on GRCh37, with the platform sample identity (ported from the protected TestGrch37FullEngine: assertions verbatim)
# ---------------------------------------------------------------------------------------------------


class TestPlatformIdentityGrch37FullEngine(_PlatformIdentityCase):
    def setUpRun(self):
        self.status, self.run_dir = self.run_driver("GRCh37")
        self.out = read_outputs(self.run_dir)
        self.variants = variant_by_coord(self.out["document"], "GRCh37")

    def test_the_run_completed_on_recorded_data_only(self):
        assert_isolated_run(self, self.status)
        self.assertTrue(self.status["served"])
        self.assertTrue({s[1].split("/")[2] for s in self.status["served"]} <= ALLOWED_HOSTS)
        self.assertTrue(
            set(self.status["served_kinds"])
            <= {"exact", "slice", "esummary(subset of recorded)", "efetch(subset of recorded)"}
        )  # nothing derived
        self.assertEqual(self.status["derived_responses"], [])

    def test_document_level_facts(self):
        doc = self.out["document"]
        self.assertEqual((doc["assembly"], doc.get("assembly_note"), len(doc["variants"])), ("GRCh37", None, 4))
        self.assertEqual(set(self.variants), {"V1", "V2", "V3", "V4"})
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                pos, ref, alt = q["p37"]
                self.assertEqual(
                    v["normalization"]["hgvs_g"], f"NC_000017.10:g.{pos}{ref}>{alt}"
                )  # the GRCh37 accession, not NC_000017.11
                transcript = v["transcript"]
                self.assertTrue(transcript["found"])
                self.assertEqual(
                    (
                        transcript["assembly"],
                        transcript["transcript"]["transcript_id"],
                        transcript["transcript"]["strand"],
                        transcript["transcript"]["protein_length"],
                    ),
                    ("GRCh37", "ENST00000471181", -1, 1884),
                )
                self.assertEqual(
                    transcript["transcript"]["source"], "ensembl_api"
                )  # the live-API path (replayed), not the GRCh38 local cache
                codon = v["clinvar_codon_matches"]
                self.assertEqual(
                    (
                        codon["assembly"],
                        codon["match_schema"],
                        codon["codon_number"],
                        codon.get("error"),
                        codon.get("incomplete"),
                    ),
                    ("GRCh37", 2, 24, None, False),
                )
                self.assertEqual(len(codon["matches"]), 9)
                self.assertTrue(
                    all(isinstance(m["pos_by_build"], dict) and "GRCh37" in m["pos_by_build"] for m in codon["matches"])
                )
                # the variant-level lookup confirmed exactly this variant's own record
                own = [r for r in v["clinvar"]["records"] if r.get("variant_match") is True]
                self.assertEqual([r["accession"] for r in own], [q["own"]])
        findings = {
            (f["variant"]["position"], f["variant"]["reference_allele"], f["variant"]["alternate_allele"]): f
            for f in self.out["lims_json"]["findings"]
        }
        self.assertEqual(len(findings), 4)
        for key, q in QUERIES.items():
            pos, ref, alt = q["p37"]
            with self.subTest(query=key):
                self.assertEqual(findings[q["p37"]]["variant"]["genomic_hgvs"], f"NC_000017.10:g.{pos}{ref}>{alt}")

    def test_ps1_pm5_status_anchors_and_explicit_own_record_exclusion(self):
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                ps1, pm5 = rule(v, "PS1"), rule(v, "PM5")
                self.assertEqual((ps1["status"], accessions(ps1["details"]["matched_anchors"])), q["ps1"])
                self.assertEqual((pm5["status"], accessions(pm5["details"]["matched_anchors"])), q["pm5"])
                excluded = {e["accession"]: e for e in ps1["details"]["excluded_records"]}
                self.assertEqual(set(excluded), {q["own"]})
                # the default run: the own record is caught by the variant-level UID safeguard (the coordinate path is
                # validated by TestGrch37RecordIdentityOnRecordedRecords and TestGrch37FullEngineCoordinateIdentityPath)
                self.assertEqual(excluded[q["own"]]["reason_code"], REASON_OWN_VARIANT_LEVEL_UID)
                self.assertEqual(excluded[q["own"]]["verdict"], IDENTITY_OWN)
                # PM5 never reaches the identity check for the own record: it shares the query's amino acid change, so it is
                # not a PM5 candidate at all; it is in no PM5 anchor list.
                self.assertNotIn(q["own"], accessions(pm5["details"]["matched_anchors"]))
                self.assertNotIn(q["own"], accessions(pm5["details"].get("rejected_anchors", [])))

    def test_the_own_record_is_not_independent_evidence_in_the_structured_result(self):
        for key, v in self.variants.items():
            own = QUERIES[key]["own"]
            with self.subTest(query=key):
                for code in ("PS1", "PM5"):
                    r = rule(v, code)
                    self.assertNotIn(own, " ".join(r.get("supporting_evidence") or []), code)
                    self.assertNotIn(
                        own,
                        accessions(r["details"].get("matched_anchors", []))
                        + accessions(r["details"].get("rejected_anchors", [])),
                        code,
                    )
                for field in ("candidate_interpretation", "clinical_report"):
                    block = v.get(field) or {}
                    for text in (block.get("supporting_evidence") or []) + (block.get("conflicting_evidence") or []):
                        self.assertNotRegex(text, rf"ClinVar:\s+{own}\s+--")
                ir = v["interpretation_result"]
                for text in (ir.get("supporting_evidence") or []) + (ir.get("conflicting_evidence") or []):
                    self.assertNotRegex(text, rf"ClinVar:\s+{own}\s+--")

    def _expected_anchor_use(self, accession):
        return sum(1 for q in QUERIES.values() if accession in q["ps1"][1] or accession in q["pm5"][1])

    def _check_markdown(self, text):
        sections = re.split(r"(?m)^## (?=Variant \d+:)", text)[1:]
        self.assertEqual(len(sections), 4)
        seen = set()
        for section in sections:
            m = re.search(r"17:(\d+) (\w)>(\w)", section.splitlines()[0])
            key = BY_COORD["GRCh37"][(int(m.group(1)), m.group(2), m.group(3))]
            seen.add(key)
            own = QUERIES[key]["own"]
            with self.subTest(query=key):
                self.assertEqual(len(re.findall(rf"ClinVar:\s+{own}\s+--", section)), 0)
                for line in section.splitlines():
                    if (
                        own in line
                    ):  # the only places the variant's own record may appear: its own ClinVar block and the BP6 row about it
                        self.assertTrue("**this variant**" in line or line.startswith("| BP6 |"), line[:160])
                ps_rows = [ln for ln in section.splitlines() if ln.startswith("| PS1 |") or ln.startswith("| PM5 |")]
                self.assertTrue(ps_rows)
                for row in ps_rows:
                    self.assertNotIn(own, row)
                self.assertIn(f"| PS1 | {QUERIES[key]['ps1'][0]} |", section)
                self.assertIn(f"| PM5 | {QUERIES[key]['pm5'][0]} |", section)
        self.assertEqual(seen, set(QUERIES))
        for q in QUERIES.values():  # each accession is an anchor line exactly as often as the expected anchors say
            self.assertEqual(
                len(re.findall(rf"ClinVar:\s+{q['own']}\s+--", text)),
                self._expected_anchor_use(q["own"]),
            )

    def test_the_reviewed_markdown_never_presents_the_own_record_as_an_anchor(self):
        self._check_markdown(self.out["markdown"])

    def test_the_production_geper_report_md_never_presents_the_own_record_as_an_anchor(self):
        """`geper_report.md` as the production run wrote it (sign-off does not re-render it)."""
        self._check_markdown(self.out["markdown_production"])
        rows = lambda text: sorted(  # noqa: E731
            ln for ln in text.splitlines() if ln.startswith("| PS1 |") or ln.startswith("| PM5 |")
        )
        self.assertEqual(rows(self.out["markdown_production"]), rows(self.out["markdown"]))

    def test_pdfs_never_present_the_own_record_as_an_anchor(self):
        for key, q in QUERIES.items():
            with self.subTest(pdf="full", query=key):
                self.assertEqual(
                    len(re.findall(rf"ClinVar:\s+{q['own']}\s+--", self.out["pdf_full"])),
                    self._expected_anchor_use(q["own"]),
                )
        self.assertIn("PS1", self.out["pdf_full"])
        # The short PDF lists no criteria and no ClinVar anchors (observed); any anchor line it ever carries must equal
        # the full report's count, i.e. never an extra (own-record) citation.
        short = self.out["pdf_short"]
        for key, q in QUERIES.items():
            with self.subTest(pdf="short", query=key):
                self.assertIn(
                    len(re.findall(rf"ClinVar:\s+{q['own']}\s+--", short)), (0, self._expected_anchor_use(q["own"]))
                )
        for q in QUERIES.values():  # the short PDF is this run's report: every query position is in it
            self.assertIn(str(q["p37"][0]), short)

    def test_lims_json_and_csv(self):
        self.assertEqual(self.out["lims_csv"] and list(self.out["lims_csv"][0].keys()), list(export_lims._CSV_COLUMNS))
        from tests.test_clinvar_record_types import _CSV_COLUMNS_ON_MASTER

        self.assertEqual(export_lims._CSV_COLUMNS, _CSV_COLUMNS_ON_MASTER)  # the header is the pinned one
        findings = {
            (f["variant"]["position"], f["variant"]["reference_allele"], f["variant"]["alternate_allele"]): f
            for f in self.out["lims_json"]["findings"]
        }
        rows = {(int(r["position"]), r["reference_allele"], r["alternate_allele"]): r for r in self.out["lims_csv"]}
        for key, q in QUERIES.items():
            f, row = findings[q["p37"]], rows[q["p37"]]
            expected = ";".join(c for c, s in (("PS1", q["ps1"][0]), ("PM5", q["pm5"][0])) if s == "triggered")
            with self.subTest(query=key):
                self.assertEqual(row["triggered_acmg_criteria"], expected)
                self.assertEqual([c["code"] for c in f["classification"]["triggered_criteria"]], expected.split(";"))
                for text in (f["supporting_evidence"] or []) + (f["conflicting_evidence"] or []):
                    self.assertNotRegex(text, rf"ClinVar:\s+{q['own']}\s+--")
                self.assertNotIn(q["own"], row["evidence_sources"])
                self.assertEqual(row["reference_assembly"], "GRCh37")
                pos, ref, alt = q["p37"]
                self.assertEqual(row["genomic_hgvs"], f"NC_000017.10:g.{pos}{ref}>{alt}")

    def test_the_exclusion_reason_is_recorded_in_the_json_document(self):
        """Required: the signed JSON document records each own-record exclusion with its reason. NOT asserted: whether
        the Markdown/PDF/LIMS outputs mention the exclusion (today they do not; see PS1_PM5_ASSEMBLY_IDENTITY.md)."""
        for key, v in self.variants.items():
            with self.subTest(query=key):
                excluded = rule(v, "PS1")["details"]["excluded_records"]
                self.assertEqual(
                    [(e["accession"], e["verdict"], e["reason_code"]) for e in excluded],
                    [(QUERIES[key]["own"], IDENTITY_OWN, REASON_OWN_VARIANT_LEVEL_UID)],
                )

    def test_sign_off_content_hash_and_determinism(self):
        doc = self.out["document"]
        # DIFFERENCE FROM THE PROTECTED TEST (documented in docs/review/C3_REPLACEMENT_HARNESS.md): the protected test pins the content-hash
        # version at 2. It has never been able to reach this line since RPT-20 raised `CONTENT_HASH_VERSION` to 3 (every NEW approval writes 3,
        # the first version that binds the printed patient block), because its run stops at the sign-off. The same assertion is kept with the
        # version the production `approve` writes now; nothing else in this test is changed.
        self.assertEqual((doc["review_status"], content_hash_version_of(doc)), ("reviewed", 3))
        self.assertTrue(verify_content_hash(doc, doc["content_hash"]))
        self.assertEqual(compute_content_hash(doc), doc["content_hash"])
        self.assertEqual(compute_content_hash(copy.deepcopy(doc)), compute_content_hash(json.loads(json.dumps(doc))))
        tampered = copy.deepcopy(doc)
        v3 = variant_by_coord(tampered, "GRCh37")["V3"]
        block = v3.get("candidate_interpretation") or v3.get("clinical_report")
        index = next(i for i, t in enumerate(block["supporting_evidence"]) if "VCV000638952" in t)
        block["supporting_evidence"][index] = block["supporting_evidence"][index].replace(
            "VCV000638952", "VCV000638953"
        )
        self.assertFalse(verify_content_hash(tampered, doc["content_hash"]))  # the PS1 anchor of V3 is sealed

    def test_hgvs_c_is_reported_on_the_ensembl_transcript_not_on_nm_007294(self):
        """Characterisation of the transcript-scope finding (documented, not fixed): exact values, for every query."""
        f = {
            (f["variant"]["position"], f["variant"]["reference_allele"], f["variant"]["alternate_allele"]): f
            for f in self.out["lims_json"]["findings"]
        }
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                self.assertEqual(v["normalization"]["hgvs_c"], q["hgvs_c37"])
                self.assertEqual(f[q["p37"]]["variant"]["coding_hgvs"], q["hgvs_c37"])
                self.assertEqual(
                    q["hgvs_c37"].split(":")[1], q["hgvs"].split()[0]
                )  # same c. change as ClinVar's NM_007294


# ---------------------------------------------------------------------------------------------------
# 2. the coordinate identity path (ported from the protected TestGrch37FullEngineCoordinateIdentityPath: assertions verbatim)
# ---------------------------------------------------------------------------------------------------


class TestPlatformIdentityGrch37FullEngineCoordinateIdentityPath(_PlatformIdentityCase):
    """A second GRCh37 run in which `ACMGRuleEngine._own_clinvar_uids` returns nothing (test-only patch, driver flag
    `--bypass-own-uid-shortcut`): PS1/PM5 must recognise each variant's own record from its GRCh37 coordinates alone.
    Everything else is the default run's set-up. With the pre-C3 comparison (GRCh38 positions on a GRCh37 run) the own
    record becomes a PS1 anchor of V1, V2 and V4 and this class fails."""

    def setUpRun(self):
        self.status, self.run_dir = self.run_driver(
            "GRCh37", tag="no-uid-shortcut", extra_args=("--bypass-own-uid-shortcut",)
        )
        with open(os.path.join(self.run_dir, "geper_results.json"), "r", encoding="utf-8") as fh:
            self.variants = variant_by_coord(json.load(fh), "GRCh37")
        self.default_variants = variant_by_coord(read_outputs(self.run_driver("GRCh37")[1])["document"], "GRCh37")

    def test_the_run_completed_on_recorded_data_only(self):
        assert_isolated_run(self, self.status, bypassed=True)
        self.assertEqual(self.status["derived_responses"], [])

    def test_the_own_record_is_excluded_on_its_grch37_coordinates(self):
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                # the variant-level lookup still found the own record; only the shortcut into PS1/PM5 is bypassed
                self.assertEqual(
                    [r["accession"] for r in v["clinvar"]["records"] if r.get("variant_match") is True], [q["own"]]
                )
                excluded = rule(v, "PS1")["details"]["excluded_records"]
                self.assertEqual(
                    [(e["accession"], e["verdict"], e["reason_code"]) for e in excluded],
                    [(q["own"], IDENTITY_OWN, REASON_OWN_COORDINATES)],
                )

    def test_ps1_pm5_outcomes_equal_the_predictions_and_the_default_run(self):
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                ps1, pm5 = rule(v, "PS1"), rule(v, "PM5")
                self.assertEqual((ps1["status"], accessions(ps1["details"]["matched_anchors"])), q["ps1"])
                self.assertEqual((pm5["status"], accessions(pm5["details"]["matched_anchors"])), q["pm5"])
                for code in ("PS1", "PM5"):
                    self.assertNotIn(q["own"], accessions(rule(v, code)["details"].get("matched_anchors", [])))
                    self.assertNotIn(q["own"], " ".join(rule(v, code).get("supporting_evidence") or []))
                self.assertEqual(
                    v["interpretation_result"]["acmg_classification"],
                    self.default_variants[key]["interpretation_result"]["acmg_classification"],
                )


# ---------------------------------------------------------------------------------------------------
# 3. the GRCh38 control (ported from the protected TestGrch38Control: assertions verbatim)
# ---------------------------------------------------------------------------------------------------


class TestPlatformIdentityGrch38Control(_PlatformIdentityCase):
    def setUpRun(self):
        self.status, self.run_dir = self.run_driver("GRCh38")
        self.out = read_outputs(self.run_dir)
        self.variants = variant_by_coord(self.out["document"], "GRCh38")
        _, run37 = self.run_driver("GRCh37")
        self.variants37 = variant_by_coord(read_outputs(run37)["document"], "GRCh37")

    def test_the_control_completed_and_used_only_the_declared_sources(self):
        assert_isolated_run(self, self.status)
        derived = self.status["derived_responses"]
        self.assertEqual(len(derived), self.status["served_kinds"].get("esearch(DERIVED)"))
        self.assertTrue(derived)
        esearch = next(r for r in RECORDS if r["url"].endswith("/esearch.fcgi"))
        expected_params = {
            k: v for k, v in R._norm(esearch["params"]).items() if k != "term"
        }  # same normalisation as the replay
        for entry in derived:
            self.assertEqual(entry["method"], "GET")
            self.assertRegex(entry["term"], r"^17\[chr\] AND 4312402[5-7]\[chrpos38\]$")
            self.assertEqual({k: v for k, v in entry["params"].items() if k != "term"}, expected_params)
            self.assertIn("SNV records", entry["rule"])
            self.assertTrue(set(entry["ids"]) <= set(_C2_BRCA1))
        self.assertTrue(
            set(self.status["served_kinds"])
            <= {"slice", "esearch(DERIVED)", "esummary(frozen c2 records)", "efetch(subset of recorded)"}
        )

    def test_same_ps1_pm5_outcomes_as_grch37_and_as_the_predictions(self):
        doc = self.out["document"]
        self.assertEqual((doc["assembly"], len(doc["variants"])), ("GRCh38", 4))
        for key, v in self.variants.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                self.assertEqual(
                    v["normalization"]["hgvs_g"], f"NC_000017.11:g.{q['p38'][0]}{q['p38'][1]}>{q['p38'][2]}"
                )
                self.assertEqual(
                    (
                        v["transcript"]["assembly"],
                        v["transcript"]["transcript"]["transcript_id"],
                        v["transcript"]["transcript"]["source"],
                    ),
                    ("GRCh38", "ENST00000357654", "ensembl_gtf_cache"),
                )
                self.assertEqual(v["clinvar_codon_matches"]["assembly"], "GRCh38")
                ps1, pm5 = rule(v, "PS1"), rule(v, "PM5")
                self.assertEqual((ps1["status"], accessions(ps1["details"]["matched_anchors"])), q["ps1"])
                self.assertEqual((pm5["status"], accessions(pm5["details"]["matched_anchors"])), q["pm5"])
                ex = ps1["details"]["excluded_records"]
                self.assertEqual(
                    [(e["accession"], e["verdict"], e["reason_code"]) for e in ex],
                    [(q["own"], IDENTITY_OWN, REASON_OWN_VARIANT_LEVEL_UID)],
                )
                # the same decision as the GRCh37 run
                other = self.variants37[key]
                for code in ("PS1", "PM5"):
                    a, b = rule(v, code), rule(other, code)
                    self.assertEqual(
                        (a["status"], accessions(a["details"]["matched_anchors"])),
                        (b["status"], accessions(b["details"]["matched_anchors"])),
                    )
                self.assertEqual(
                    v["interpretation_result"]["acmg_classification"],
                    other["interpretation_result"]["acmg_classification"],
                )

    def test_reports_do_not_present_the_own_record_as_an_anchor_in_grch38_either(self):
        for name in ("markdown", "markdown_production", "pdf_full"):
            for q in QUERIES.values():
                n = len(re.findall(rf"ClinVar:\s+{q['own']}\s+--", self.out[name]))
                with self.subTest(output=name, record=q["own"]):
                    self.assertEqual(
                        n, sum(1 for x in QUERIES.values() if q["own"] in x["ps1"][1] or q["own"] in x["pm5"][1])
                    )
        self.assertEqual(list(self.out["lims_csv"][0].keys()), list(export_lims._CSV_COLUMNS))
        doc = self.out["document"]
        self.assertTrue(verify_content_hash(doc, doc["content_hash"]))


# ---------------------------------------------------------------------------------------------------
# 4. an unrecorded request stops the real engine (ported from the protected TestAnUnrecordedRequestStopsTheRealEngine: assertions verbatim)
# ---------------------------------------------------------------------------------------------------


class TestAnUnrecordedRequestStopsTheRealEnginePlatformIdentity(_PlatformIdentityCase):
    def test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request(self):
        kept = [r for r in RECORDS if not ("esearch.fcgi" in r["url"] and "41276044" in r["params"]["term"])]
        self.assertEqual(len(kept), len(RECORDS) - 1)
        tmp = tempfile.mkdtemp(prefix="c3_missing_")
        _TMP.append(tmp)
        path = os.path.join(tmp, "capture_missing_one.jsonl.gz")
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            for r in kept:
                fh.write(json.dumps(r) + "\n")
        status, _ = self.run_driver("GRCh37", capture=path, tag="missing-esearch")
        self.assertTrue(status["aborted"].startswith("UnrecordedRequest"))
        self.assertEqual(len(status["unrecorded"]), 1)
        self.assertIn("41276044[chrpos37]", status["unrecorded"][0][2])


# ---------------------------------------------------------------------------------------------------
# 5. WHAT THE PROTECTED SITES-ONLY HARNESS CANNOT SHOW: the platform sample identity itself (new, sample-specific)
# ---------------------------------------------------------------------------------------------------


class TestThePlatformIdentityOfTheSignedRun(_PlatformIdentityCase):
    """The default GRCh37 run, looked at for what is NEW compared with the protected harness: the sample identity and the key directory."""

    def setUpRun(self):
        self.status, self.run_dir = self.run_driver("GRCh37")
        self.out = read_outputs(self.run_dir)
        self.doc = self.out["document"]
        self.sample = self.facts()["sample"]
        self.sample_id = self.sample["sample_id"]

    def test_the_sample_uuid_was_issued_by_the_real_clinical_data_access_layer(self):
        parsed = uuid.UUID(self.sample_id)
        self.assertEqual(
            (str(parsed), parsed.version), (self.sample_id, 4)
        )  # canonical lower-case text, a uuid4 (receive_sample's own)
        self.assertEqual(self.sample["read_back"]["sample_id"], self.sample_id)  # `DataAccess.get_sample` finds it
        self.assertEqual(self.sample["read_back"]["qc_status"], "passed")

    def test_the_input_vcf_is_in_the_d02_shape_the_clinical_service_enforces(self):
        with open(self.status["input_vcf_path"], "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        header = next(ln for ln in lines if ln.startswith("#CHROM")).split("\t")
        self.assertEqual(header[:9], ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO", "FORMAT"])
        self.assertEqual(header[9:], [self.sample_id])  # exactly ONE sample column, named by the platform UUID
        records = [ln.split("\t") for ln in lines if ln and not ln.startswith("#")]
        self.assertEqual(len(records), 4)
        self.assertTrue(all(len(r) == 10 and r[8] == "GT" and r[9] == "0/1" for r in records))
        # the clinical service's own validator (`DataAccess.validate_vcf_sample_column`, called by the submission path), on that file
        self.assertEqual(self.sample["d02_vcf_check"], "sample_column_ok")

    def test_the_signed_document_names_the_sample_identity(self):
        doc = self.doc
        self.assertEqual(doc["vcf_samples"], [self.sample_id])
        self.assertEqual((doc["run_complete"], doc["assembly"], doc["review_status"]), (True, "GRCh37", "reviewed"))
        self.assertEqual(
            signoff.structural_completeness_problems(doc), []
        )  # the RPT-10 gate, as it is, finds nothing wrong
        self.assertEqual(doc["reviewed_by"].split(",")[0], "Dr. Validation Reviewer")

    def test_the_reports_and_the_lims_export_carry_the_sample_identity(self):
        self.assertIn(self.sample_id, self.out["pdf_full"])
        self.assertIn(
            self.sample_id, self.out["pdf_short"].replace(" ", "")
        )  # the short PDF wraps the 36-character id across two lines
        self.assertEqual(self.out["lims_json"]["run"]["sample_id"], self.sample_id)
        self.assertEqual({row["sample_id"] for row in self.out["lims_csv"]}, {self.sample_id})
        self.assertEqual(len(self.out["lims_csv"]), 4)

    def test_the_signing_key_directory_works_for_the_drivers_subprocess(self):
        """The driver subprocess inherited the per-test key directory (outside the run directory) and its sign-off wrote a signed manifest that
        verifies against that registry (verified in this process after the run, against the same directory)."""
        signature = self.facts()["signature"]
        self.assertIsNotNone(signature)
        self.assertEqual(signature["key_status"], "active")
        self.assertEqual(signature["warnings"], [])
        self.assertTrue(signature["key_dir_outside_the_run_directory"])
        with open(os.path.join(self.run_dir, "geper_signoff_manifest.json"), "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["signature"]["key_id"], signature["key_id"])
        self.assertEqual(manifest["content_hash"], self.doc["content_hash"])
        self.assertEqual(
            (manifest["identity_source"], manifest["clinician_name"]), ("typed_in", "Dr. Validation Reviewer")
        )
        self.assertEqual(signature["publication_problems"], [])  # the manifest, both PDFs and the JSON agree

    def test_the_run_is_unlinked_and_was_signed_through_the_normal_process(self):
        """The same unlinked, typed-identity call the protected driver makes: no clinical link, the production `approve`, nothing bypassed."""
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, signoff.CLINICAL_LINK_FILENAME)))
        self.assertEqual(self.status["signoff"], {"outcome": "signed", "message": None})
        self.assertTrue(os.path.exists(os.path.join(self.run_dir, "geper_signoff_audit.log")))


class TestAnUnlinkedSitesOnlyRunIsStillRefusedByTheRealEngine(_PlatformIdentityCase):
    """The protected harness's own input (the 8-column sites-only VCF) through the SAME real engine and the production `approve`: refused for the
    sample identity, nothing written. This is the proof (with real dependencies) that the gate was not bypassed to make the replacement pass."""

    def setUpRun(self):
        self.status, self.run_dir = self.run_driver("GRCh37", sites_only=True)
        with open(os.path.join(self.run_dir, "geper_results.json"), "r", encoding="utf-8") as fh:
            self.doc = json.load(fh)

    def test_the_engine_completed_on_recorded_data_only_and_the_run_is_complete_but_has_no_sample(self):
        assert_isolated_run(self, self.status)
        self.assertEqual(
            (self.doc["run_complete"], self.doc["assembly"], len(self.doc["variants"])), (True, "GRCh37", 4)
        )
        self.assertEqual(self.doc["vcf_samples"], [])  # what the engine's parser reads from a sites-only VCF
        self.assertEqual(
            signoff.structural_completeness_problems(self.doc), ["sample_identity_missing"]
        )  # and that alone

    def test_the_vcf_is_the_protected_drivers_vcf(self):
        expected = (
            '##fileformat=VCFv4.2\n##reference=GRCh37\n##INFO=<ID=GENE,Number=1,Type=String,Description="Gene symbol hint">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            + "".join(
                f"17\t{pos}\t.\t{ref}\t{alt}\t.\t.\tGENE=BRCA1\n"
                for pos, ref, alt in sorted((q["p37"] for q in QUERIES.values()), key=lambda c: c[0])
            )
        )
        with open(self.status["input_vcf_path"], "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), expected)

    def test_the_sign_off_is_refused_with_sample_identity_missing_and_changes_nothing(self):
        self.assertEqual(self.status["signoff"]["outcome"], "refused")
        message = self.status["signoff"]["message"]
        self.assertIn("sample_identity_missing", message)
        self.assertIn("not a complete engine result", message)
        self.assertIn("Nothing has been changed", message)
        self.assertNotIn(",", message.split("(")[1].split(")")[0])  # the ONLY problem named
        self.assertIs(
            self.status["signoff_refusal_leaves_run_unchanged"], True
        )  # byte-identical directory across the refusal
        self.assertEqual((self.doc["review_status"], self.doc["reviewed_by"]), ("draft", None))
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "geper_signoff_manifest.json")))
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "lims.json")))

    def test_the_refusal_is_about_identity_only_the_engine_result_is_the_same_as_with_a_sample_column(self):
        sites_only = variant_by_coord(self.doc, "GRCh37")
        for key, v in sites_only.items():
            q = QUERIES[key]
            with self.subTest(query=key):
                self.assertEqual(
                    (rule(v, "PS1")["status"], accessions(rule(v, "PS1")["details"]["matched_anchors"])), q["ps1"]
                )
                self.assertEqual(
                    (rule(v, "PM5")["status"], accessions(rule(v, "PM5")["details"]["matched_anchors"])), q["pm5"]
                )


# ---------------------------------------------------------------------------------------------------
# 6. THE REPLACEMENT STAYS HONEST (no engine, no database: these run wherever the module is collected)
# ---------------------------------------------------------------------------------------------------

_REPO = os.path.dirname(_GEPER_ROOT)
_PROTECTED_DRIVER = os.path.join(_TESTS, "c3_grch37_full_engine_driver.py")
_APPROVE_CALL = 'signoff.approve(outdir, "Dr. Validation Reviewer", "REG-VALIDATION-0", "Validation Laboratory")'

#: the eight protected C3 files, as they were when the founder decided B1 (2026-11-29): they must stay byte-identical. Pinned so that a
#: change to any of them is a deliberate, visible act (an edit needs the founder's authorisation and then a new pin here).
_PROTECTED_FILE_SHA256 = {
    "geper/tests/test_c3_grch37_full_engine.py": "caa18c8c1a322e1113f5236fe6956a463fa433144372c0759592eca47747ba01",
    "geper/tests/c3_grch37_replay.py": "0bd7de87ff920d2cb04eac60dbfd892cb0cf175006bb5a9bd79dea280bc69f87",
    "geper/tests/c3_grch37_full_engine_driver.py": "a322fb86537f58df292216f97e1999afdfb4779aa36a14e31aa16c321240e048",
    "geper/PS1_PM5_ASSEMBLY_IDENTITY.md": "d062a01e89a613c62fd480b0b1c68e641778e1a7666b3c566949c91b0f01ffcf",
    "geper/tests/fixtures/c3_grch37_brca1_capture/PROVENANCE.md": "2a9fbce2d8719401354b336d6e2680ab067d0c4df80a36284d199b05172fd97d",
    "geper/tests/fixtures/c3_grch37_brca1_capture/capture_minimized.jsonl.gz": "36228def7612fa19458f6262c66832708b0c4aa79a0b9a7280da44453a82e506",
    "geper/tests/fixtures/c3_grch37_brca1_capture/minimize_capture.py": "873d903e189d2b13b147d904f90f3c316a61d784e0b6f82687b53df73d39e2d0",
    "geper/tests/fixtures/c3_grch37_brca1_capture/provenance.json": "24470024b2b1e26ad6c06c2348dfefbdf71e6db3eead238e02eca3ade4cdda5e",
}


def _block(text, start, end=None):
    """The lines of `text` from the first line that starts with `start` up to (not including) the first later line that starts with `end` (or the
    end of the text), without trailing blank lines."""
    lines = text.split("\n")
    first = next(i for i, ln in enumerate(lines) if ln.startswith(start))
    last = len(lines) if end is None else next(i for i, ln in enumerate(lines) if i > first and ln.startswith(end))
    return "\n".join(lines[first:last]).rstrip()


# (protected anchors, replacement anchors) of the three blocks that are the protected driver's text, character for character
_SHARED_BLOCKS = {
    "replay set-up and every disclosed deviation": (
        ("PROXY_VARIABLES = sorted(", "os.makedirs(a.out"),
        ("PROXY_VARIABLES = sorted(", "os.makedirs(a.out"),
    ),
    "engine construction and run": (
        ("outdir = os.path.join(a.out", 'if status["aborted"] is None:'),
        ("outdir = os.path.join(a.out", "def _snapshot("),
    ),
    "status report": (("status.update(", None), ("status.update(", None)),
}


class TestTheReplacementDriverStaysInStepWithTheProtectedDriver(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(_PROTECTED_DRIVER, "r", encoding="utf-8") as fh:
            cls.protected = fh.read()
        with open(_DRIVER, "r", encoding="utf-8") as fh:
            cls.replacement = fh.read()

    def test_the_three_shared_blocks_are_the_protected_drivers_text_character_for_character(self):
        for name, ((p_start, p_end), (r_start, r_end)) in _SHARED_BLOCKS.items():
            with self.subTest(block=name):
                protected = _block(self.protected, p_start, p_end)
                self.assertGreater(len(protected.split("\n")), 10)
                self.assertEqual(_block(self.replacement, r_start, r_end), protected)

    def test_the_comparison_detects_drift(self):
        """Negative control of the comparer: change one character on either side and the blocks differ."""
        for name, ((p_start, p_end), (r_start, r_end)) in _SHARED_BLOCKS.items():
            with self.subTest(block=name):
                drifted = self.replacement.replace(
                    _block(self.replacement, r_start, r_end), _block(self.replacement, r_start, r_end) + "\nx = 1", 1
                )
                self.assertNotEqual(_block(drifted, r_start, r_end), _block(self.protected, p_start, p_end))

    def test_the_sign_off_call_is_the_protected_drivers_call_and_the_only_signoff_function_used(self):
        self.assertEqual(self.protected.count(_APPROVE_CALL), 1)
        self.assertEqual(
            self.replacement.count(_APPROVE_CALL), 2
        )  # the signing branch, and the sites-only branch that records the refusal
        self.assertEqual(sorted(set(re.findall(r"\bsignoff\.(\w+)", self.replacement))), ["approve"])
        for forbidden in (
            "structural_completeness",
            "_require_structurally_complete",
            "mock.patch.object(signoff",
        ):
            self.assertNotIn(forbidden, self.replacement, forbidden)
        self.assertEqual(
            self.replacement.count("mock.patch"), self.protected.count("mock.patch")
        )  # no patch the protected driver lacks

    def test_the_corrected_protected_driver_writes_the_d02_vcf_and_makes_the_same_production_call(self):
        """QA-BUG-005 (owner-approved fixture correction): the protected driver's VCF now carries FORMAT and one UUID-named sample column, so
        its production `approve` succeeds. The sign-off gate itself is unchanged; the sites-only refusal is still characterised below
        (`TestTheProtectedHarnessInputStillRefused`-style class using `--sites-only`)."""
        self.assertIn("FORMAT\\t{C3_SAMPLE_ID}", self.protected)
        self.assertIn("##FORMAT=<ID=GT", self.protected)
        self.assertEqual(self.protected.count(_APPROVE_CALL), 1)

    def test_the_queries_flags_and_hosts_are_the_protected_modules(self):
        from tests import test_c3_grch37_full_engine as protected

        self.assertEqual(QUERIES, protected.QUERIES)
        self.assertEqual(BY_COORD, protected.BY_COORD)
        self.assertEqual(_FLAGS, protected._FLAGS)
        self.assertEqual(ALLOWED_HOSTS, protected.ALLOWED_HOSTS)

    def test_every_protected_driver_test_has_a_replacement_of_the_same_name(self):
        from tests import test_c3_grch37_full_engine as protected

        pairs = {
            "TestGrch37FullEngine": TestPlatformIdentityGrch37FullEngine,
            "TestGrch37FullEngineCoordinateIdentityPath": TestPlatformIdentityGrch37FullEngineCoordinateIdentityPath,
            "TestGrch38Control": TestPlatformIdentityGrch38Control,
            "TestAnUnrecordedRequestStopsTheRealEngine": TestAnUnrecordedRequestStopsTheRealEnginePlatformIdentity,
        }
        covered = 0
        for name, replacement in pairs.items():
            theirs = sorted(n for n in dir(getattr(protected, name)) if n.startswith("test_"))
            ours = sorted(n for n in dir(replacement) if n.startswith("test_"))
            with self.subTest(protected_class=name):
                self.assertEqual(ours, theirs)
            covered += len(theirs)
        self.assertEqual(covered, 18)  # the 18 protected baseline ids: 11 + 3 + 3 + 1

    def test_the_eight_protected_c3_files_are_byte_identical_to_the_state_the_founder_decided_on(self):
        for relative, digest in _PROTECTED_FILE_SHA256.items():
            with self.subTest(file=relative), open(os.path.join(_REPO, relative), "rb") as fh:
                self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), digest)
