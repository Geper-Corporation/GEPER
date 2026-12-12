"""
ClinVar audit C3 -- GRCh37 full-engine validation of PS1/PM5 assembly identity (BRCA1 codon 24, real recorded data).

WHAT RUNS. The real engine class `pipeline.orchestrator.GeperPipeline` (the class `main.py` constructs; the validation brief
calls it "Orchestrator") with `assembly="GRCh37"`, from a GRCh37 VCF to the Markdown, PDF, JSON, sign-off, content hash and
LIMS JSON/CSV outputs: assembly validation -> variant normalisation (C1 reference check) -> sequence context -> ClinVar
variant-level lookup -> ClinGen gene resolution -> GRCh37 transcript lookup -> ClinVar codon lookup -> ACMG rules (PS1/PM5 with
the REAL `_ps1_pm5_query_context`, nothing stubbed) -> reports -> `review.signoff.approve` (content hash) -> `export_lims`.
It runs in a subprocess (`c3_grch37_full_engine_driver.py`) so the supported `GEPER_*` flags take effect before the config is
read. A GRCh38 control run uses the same driver.

WHAT IS REAL. Every HTTP response is a recorded REAL response (`fixtures/c3_grch37_brca1_capture/`, provenance there; the
ClinVar efetch XML is minimised to what `parse_vcv_submitters` reads, with no submitter free text) or a
lossless slice of one (a sub-range of a recorded sequence window, of which only `seq` and `query` differ from the recorded
body; the requested UIDs out of a recorded ClinVar esummary/efetch union, only when every requested UID is recorded and none
is repeated). Exact matches require the same HTTP method. Any other request raises `UnrecordedRequest` (a BaseException) and
fails the test; the driver reports the list and every derived response.

NETWORK ISOLATION. The driver subprocess starts without any `*_proxy` variable (and removes any it still sees), and
`install_network_guard` refuses every TCP/UDP connection and name lookup in that process, so a request that bypasses
`requests` (`urllib`, `http.client`, `httpx`, raw sockets) aborts the run instead of reaching the network. Every run asserts
that no request was unrecorded and no network access was attempted.

WHICH PS1/PM5 IDENTITY PATH IS VALIDATED. `identify_record` first excludes a record whose ClinVar UID the variant-level
lookup confirmed (`own_record_confirmed_by_variant_level_lookup`), and only then compares coordinates in the run's build
(`own_record_same_position_and_alleles`). In the default run every own record is caught by the first path. The GRCh37
coordinate path is validated separately, on the same recorded data: (a) offline, by `identify_record` on the real recorded
codon matches with no UID shortcut, and (b) end to end, by a second GRCh37 run in which `ACMGRuleEngine._own_clinvar_uids`
is patched to return nothing (`--bypass-own-uid-shortcut`; a test-only patch). Comparing GRCh38 positions on a GRCh37 run
(the pre-C3 defect) makes both fail.

DISCLOSED DEVIATIONS (none is a production change):
  * Unrelated evidence stages are switched off with the existing flags (see `_FLAGS`); ClinGen runs in its offline mode.
  * `GeperPipeline(ai_only=True)`: BLAST is off (no NCBI BLAST submission, no local blastn); also `blast_disk_cache=False`,
    `blast_enable_prefetch=False`, `mmsplice_enable_prefetch=False`, and the Ensembl batch sequence prefetch is off
    (`CONFIG.api.ENSEMBL_ENABLE_BATCH_PREFETCH`), so the batch `POST /sequence/region` path is not exercised.
  * `GENE=BRCA1` is supplied in the VCF INFO. For a GRCh37 run the gene-overlap fallback queries the GRCh38 server
    (`ENSEMBL_REST_BASE`, a separate Phase 0 finding), and no gene-overlap response was recorded; the hint is a documented
    engine input that skips that lookup. The unhinted GRCh37 path is NOT validated here.
  * dbSNP has no flag and no response was recorded: `DbSNPClient.lookup_variant` is stubbed (not found). This DOES reach
    PS1/PM5's inputs: with no rsID the engine's ClinVar lookup by rsID (`{rsid}[rs]`) never runs, so the variant-level
    record set, and the own-record UIDs PS1/PM5 receive, come from the positional ClinVar search alone.
  * AI-model weights cannot be loaded offline: every registered model's `_load_impl` raises `ModelLoadError` (stage errors
    are recorded; AI evidence plays no role in PS1/PM5). Same purpose as `dry_run_harness.py`.
  * `capture_ensembl_release` (provenance only; `/info/data` was not recorded) is stubbed, and the sequence-context flank is
    200 bp (`CONFIG.routing.DEFAULT_FLANK_SIZE`, default 500) so that the window lies inside the recorded 508 bp window.
  * Caches: each run has a fresh `GEPER_CACHE_DIR` in a temporary directory, every other `GEPER_*` variable is removed (so
    every `*_CACHE_DISK_PATH`, including the PS1/PM5 codon cache's, is empty: in-memory caches only), and the run asserts
    that. Nothing is read from or written to a cache outside the run's temporary directory.
  * GRCh38 control only: (1) the transcript comes from a local Ensembl dataset built from the repository's real GRCh38
    GTF/CDS fixtures (`GEPER_ENSEMBL_LOCAL_FILE`, source `ensembl_gtf_cache`, ENST00000357654), not from the Ensembl API path
    the GRCh37 run takes (ENST00000471181); (2) the ClinVar `esearch` for one position is DERIVED from the frozen real
    esummary records (SNV records whose own GRCh38 placement equals the position). The same rule reproduces the real GRCh37
    esearch SNV results exactly (checked below); non-SNV records are therefore absent from the control. (3) The control's
    ClinVar records are the frozen c2 fixture (6 codon-24 records) rather than the 9 of the live GRCh37 capture. The control
    therefore shows build consistency at codon 24, with a different transcript source, not a like-for-like network path.
  * Reports: the production sign-off (`review.signoff.approve`) rewrites `geper_results.json` and regenerates both PDFs but
    does not re-render `geper_report.md`; the test checks that production file as written AND an extra render of the
    signed document by the production `ReportGenerator` (`geper_report_reviewed.md`, written by the driver).

TRANSCRIPT-SCOPE FINDING (documented, not fixed). On GRCh37 the engine selects ENST00000471181 (canonical, 1884 aa,
Ensembl xref NM_007300.3) while ClinVar numbers codons on NM_007294.4 (ENST00000357654, 1863 aa; GRCh38 MANE Select). The
two proteins are identical for residues 1-1452 and differ from 1453 (21 extra residues); this is verified here only for
codons 24, 372 and 411. Nothing is inferred beyond those codons. The engine also reports HGVS c. on the ENST accession.

These are software-behaviour checks on real records, not clinical validation.
"""

import copy
import csv
import difflib
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

from pypdf import PdfReader

from pipeline.ps1_pm5.decision import (
    IDENTITY_DIFFERENT,
    IDENTITY_OWN,
    REASON_DIFFERENT,
    REASON_OWN_COORDINATES,
    REASON_OWN_VARIANT_LEVEL_UID,
    identify_record,
)
from pipeline.ps1_pm5.utils import clinvar_codon_match_from_esummary
from report import export_lims
from report.models import compute_content_hash, content_hash_version_of, verify_content_hash
from tests import c3_grch37_replay as R

_HERE = os.path.dirname(os.path.abspath(__file__))
_GEPER_ROOT = os.path.dirname(_HERE)
_FIXTURES = os.path.join(_HERE, "fixtures")
_CAPTURE_DIR = os.path.join(_FIXTURES, "c3_grch37_brca1_capture")
_CAPTURE = os.path.join(_CAPTURE_DIR, "capture_minimized.jsonl.gz")
_DRIVER = os.path.join(_HERE, "c3_grch37_full_engine_driver.py")

# ---- fixture integrity pins -------------------------------------------------------------------------
ORIGINAL_CAPTURE_SHA256 = "b3b21e37e28894d74242e54589d62bbac138e72ca5a57800ad6665dc6c38108b"  # the unminimised capture (kept outside the repo)
ORIGINAL_EFETCH_SHA256 = "112967d6d46734d00cb0ca2dea7c273e73604ffd9c4a819742820766a88c56a6"
ORIGINAL_EFETCH_BYTES = 5565184
FIXTURE_GZ_SHA256 = "36228def7612fa19458f6262c66832708b0c4aa79a0b9a7280da44453a82e506"
FIXTURE_GZ_BYTES = 29282
FIXTURE_DECOMPRESSED_SHA256 = "31d866fd2a39041b5bf54e3760705b8128744a814ed663749c11bb76936eeefc"
MINIMIZED_EFETCH_SHA256 = "d384c192c33afeefd7db076d2c98d257ccbb807475c8e60a777af66ec1e7459e"
SUBMITTERS_PARSE_SHA256 = (
    "7abbf1f88e3b2b5f5240fe3374348cbc93df6d1236c0a1d61466889bec2f2bff"  # parse_vcv_submitters(original efetch)
)

RECORDS = R.load_capture(_CAPTURE)

with open(os.path.join(_FIXTURES, "c2_clinvar_record_types.json"), "r", encoding="utf-8") as _fh:
    _C2 = {c["key"]: c for c in json.load(_fh)["cases"]}
with open(os.path.join(_FIXTURES, "c1_clinvar_indel_reference_windows.json"), "r", encoding="utf-8") as _fh:
    _C1 = {r["accession"]: r for r in json.load(_fh)["records"]}
_C2_BRCA1 = {u: e for k, c in _C2.items() if k.startswith("BRCA1") for u, e in c["entries"].items()}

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

_RUNS = {}
_TMP = []


def driver_environment():
    """The driver's environment: no `GEPER_*` variable except the flags below, and no proxy variable of any spelling."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GEPER_") and not k.lower().endswith("_proxy")}
    env.update(_FLAGS)
    return env


def run_driver(build, capture=_CAPTURE, tag=None, extra_args=()):
    """Run the driver once per (build, tag) (cached for the module). Fails with the driver's output when it does not complete."""
    key = (build, tag)
    if key in _RUNS:
        return _RUNS[key]
    tmp = tempfile.mkdtemp(prefix=f"c3_{build}_")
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
    _RUNS[key] = (status, os.path.join(tmp, "out", "run"))
    return _RUNS[key]


def tearDownModule():
    import shutil

    for tmp in _TMP:
        shutil.rmtree(tmp, ignore_errors=True)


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


# ---------------------------------------------------------------------------------------------------
# 1. fixture integrity (Phase B)
# ---------------------------------------------------------------------------------------------------


class TestCaptureFixtureIntegrity(unittest.TestCase):
    def test_hashes_sizes_and_the_gzip_header(self):
        with open(_CAPTURE, "rb") as fh:
            gz = fh.read()
        self.assertEqual((hashlib.sha256(gz).hexdigest(), len(gz)), (FIXTURE_GZ_SHA256, FIXTURE_GZ_BYTES))
        raw = gzip.decompress(gz)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), FIXTURE_DECOMPRESSED_SHA256)
        # The header fields the documented encoding fixes (platform independent): gzip magic, deflate, no flags (so no
        # stored file name), mtime 0. The compressed bytes themselves depend on the zlib implementation, so re-compressing
        # is NOT compared here; the two SHA-256 pins above identify the shipped file and its content.
        self.assertEqual(gz[:4], b"\x1f\x8b\x08\x00")
        self.assertEqual(int.from_bytes(gz[4:8], "little"), 0)

    def test_every_recorded_body_matches_its_recorded_hash_and_the_provenance_file(self):
        with open(os.path.join(_CAPTURE_DIR, "provenance.json"), "r", encoding="utf-8") as fh:
            prov = json.load(fh)
        self.assertEqual(prov["original_capture"]["sha256"], ORIGINAL_CAPTURE_SHA256)
        self.assertEqual(prov["original_efetch"]["sha256"], ORIGINAL_EFETCH_SHA256)
        self.assertEqual(prov["original_efetch"]["bytes"], ORIGINAL_EFETCH_BYTES)
        self.assertEqual(prov["minimized_fixture"]["sha256"], FIXTURE_GZ_SHA256)
        self.assertEqual(prov["minimized_fixture"]["bytes"], FIXTURE_GZ_BYTES)
        self.assertEqual(prov["minimized_fixture"]["decompressed_sha256"], FIXTURE_DECOMPRESSED_SHA256)
        self.assertEqual(prov["minimized_efetch"]["sha256"], MINIMIZED_EFETCH_SHA256)
        self.assertEqual(len(RECORDS), len(prov["records"]))
        self.assertEqual(len(RECORDS), 18)
        self.assertEqual(len(prov["excluded"]["records"]), 4)  # ping x2, assembly info, einfo: listed, not shipped
        for rec, entry in zip(RECORDS, prov["records"]):
            with self.subTest(url=rec["url"]):
                self.assertEqual(hashlib.sha256(rec["body"].encode("utf-8")).hexdigest(), rec["body_sha256"])
                self.assertEqual(len(rec["body"].encode("utf-8")), rec["body_bytes"])
                self.assertEqual(rec["body_sha256"], entry["body_sha256"])
                self.assertEqual(
                    (rec["url"], rec["params"], rec["status"]), (entry["url"], entry["params"], entry["status"])
                )
                self.assertEqual(rec["status"], 200)
                self.assertIn(rec["url"].split("/")[2], ALLOWED_HOSTS)
                self.assertNotIn("email", rec["params"] or {})  # no contact data was sent
                self.assertNotIn("final_url", rec)
                self.assertNotIn("elapsed_s", rec)
        for name in ("PROVENANCE.md", "minimize_capture.py"):
            self.assertTrue(os.path.exists(os.path.join(_CAPTURE_DIR, name)), name)

    def test_the_minimized_clinvar_efetch_keeps_what_the_code_reads_and_nothing_else(self):
        from utils.ncbi_eutils import parse_vcv_submitters

        record = next(r for r in RECORDS if "efetch.fcgi" in r["url"])
        xml = record["body"]
        self.assertEqual(hashlib.sha256(xml.encode("utf-8")).hexdigest(), MINIMIZED_EFETCH_SHA256)
        self.assertEqual(record["minimization"]["original_body_sha256"], ORIGINAL_EFETCH_SHA256)
        self.assertEqual(record["minimization"]["original_body_bytes"], ORIGINAL_EFETCH_BYTES)
        self.assertLess(len(xml.encode("utf-8")), ORIGINAL_EFETCH_BYTES // 50)
        # the only consumer of this XML returns exactly what it returned for the original response
        parsed = parse_vcv_submitters(xml)
        self.assertEqual(len(parsed), 26)
        self.assertEqual(sum(len(v) for v in parsed.values()), 190)
        self.assertEqual(
            hashlib.sha256(json.dumps(parsed, sort_keys=True).encode("utf-8")).hexdigest(), SUBMITTERS_PARSE_SHA256
        )
        # nothing else survives: no submitter free text, citations or contact details
        import xml.etree.ElementTree as ET

        root = ET.fromstring(xml)
        self.assertEqual(
            {e.tag for e in root.iter()},
            {
                "ClinVarResult-Set",
                "VariationArchive",
                "ClassifiedRecord",
                "ClinicalAssertionList",
                "ClinicalAssertion",
                "ClinVarAccession",
            },
        )
        self.assertEqual({e.tag for e in root.iter("ClinVarAccession")}, {"ClinVarAccession"})
        self.assertEqual([c for e in root.iter("ClinVarAccession") for c in e], [])  # no children
        self.assertEqual([e.text for e in root.iter() if (e.text or "").strip()], [])  # no free text at all
        self.assertNotIn("@", xml)
        for r in RECORDS:
            self.assertNotRegex(r["body"], r"[\w.+-]+@[\w-]+\.[\w.]+", r["url"])
        # every consumed identifier is still there: the 26 variation ids requested by the engine
        wanted = {re.search(r"VCV0*(\d+)", a).group(1) for a in (q["own"] for q in QUERIES.values())}
        self.assertTrue(wanted <= set(parsed))

    def test_the_replay_layer_refuses_anything_unrecorded(self):
        replay = R.Replay(RECORDS)
        with self.assertRaises(R.UnrecordedRequest):
            replay.respond("GET", "https://rest.ensembl.org/info/data", {"content-type": "application/json"})
        with self.assertRaises(R.UnrecordedRequest):  # a region outside every recorded window cannot be sliced
            replay.respond(
                "GET",
                "https://rest.ensembl.org/sequence/region/human/17:41270000-41270100",
                {"coord_system_version": "GRCh37", "content-type": "application/json"},
            )
        self.assertEqual(len(replay.unrecorded), 2)
        self.assertEqual(replay.served, [])


class TestReplayLayerStrictness(unittest.TestCase):
    """The replay layer never answers with partial, re-shaped or derived data it was not explicitly allowed to produce."""

    MISSING = "999999999"  # not a UID of any recorded record

    def setUp(self):
        self.esummary = next(r for r in RECORDS if r["url"].endswith("/esummary.fcgi"))
        self.efetch = next(r for r in RECORDS if r["url"].endswith("/efetch.fcgi"))
        self.uids = json.loads(self.esummary["body"])["result"]["uids"]
        self.vids = re.findall(r'<VariationArchive VariationID="(\d+)"', self.efetch["body"])
        self.assertEqual((len(self.uids), len(self.vids)), (26, 26))

    def _params(self, record, ids):
        return {
            **{k: v for k, v in record["params"].items() if k != "id"},
            "id": ",".join(ids),
            "email": "x@example.com",
        }

    def test_esummary_with_one_missing_uid_is_refused_on_the_recorded_path(self):
        replay = R.Replay(RECORDS)
        ids = self.uids[:2] + [self.MISSING]
        with self.assertRaises(R.UnrecordedRequest) as ctx:
            replay.respond("GET", self.esummary["url"], self._params(self.esummary, ids))
        self.assertIn(self.MISSING, str(ctx.exception))
        self.assertEqual(len(replay.unrecorded), 1)
        self.assertEqual(replay.served, [])

    def test_esummary_with_one_missing_uid_is_refused_on_the_frozen_override_path(self):
        frozen = {u: e for u, e in _C2_BRCA1.items()}
        replay = R.Replay(RECORDS, esummary_override=frozen)
        ids = sorted(frozen)[:2] + [self.MISSING]
        with self.assertRaises(R.UnrecordedRequest) as ctx:
            replay.respond("GET", self.esummary["url"], self._params(self.esummary, ids))
        self.assertIn(self.MISSING, str(ctx.exception))
        self.assertEqual(replay.served, [])

    def test_efetch_with_one_missing_variation_id_is_refused(self):
        for override in (None, dict(_C2_BRCA1)):  # the efetch path is the same for both builds
            replay = R.Replay(RECORDS, esummary_override=override)
            ids = self.vids[:3] + [self.MISSING]
            with self.subTest(override=override is not None), self.assertRaises(R.UnrecordedRequest) as ctx:
                replay.respond("GET", self.efetch["url"], self._params(self.efetch, ids))
            self.assertIn(self.MISSING, str(ctx.exception))
            self.assertEqual(replay.served, [])

    def test_a_complete_request_is_answered_with_exactly_the_requested_records(self):
        from utils.ncbi_eutils import parse_vcv_submitters

        replay = R.Replay(RECORDS)
        ids = [self.uids[5], self.uids[0], self.uids[11]]
        _, body, _ = replay.respond("GET", self.esummary["url"], self._params(self.esummary, ids))
        result = json.loads(body)["result"]
        recorded = json.loads(self.esummary["body"])["result"]
        self.assertEqual(result["uids"], ids)
        self.assertEqual({u: result[u] for u in ids}, {u: recorded[u] for u in ids})
        vids = [self.vids[2], self.vids[7]]
        _, xml, _ = replay.respond("GET", self.efetch["url"], self._params(self.efetch, vids))
        self.assertEqual(set(parse_vcv_submitters(xml)), set(vids))
        full = parse_vcv_submitters(self.efetch["body"])
        self.assertEqual(parse_vcv_submitters(xml), {v: full[v] for v in vids})
        # the frozen-override path: complete request, recorded entries returned unchanged
        frozen = dict(_C2_BRCA1)
        replay = R.Replay(RECORDS, esummary_override=frozen)
        ids = sorted(frozen)[:3]
        _, body, _ = replay.respond("GET", self.esummary["url"], self._params(self.esummary, ids))
        self.assertEqual(json.loads(body)["result"], {"uids": ids, **{u: frozen[u] for u in ids}})
        self.assertEqual(replay.unrecorded, [])

    def test_an_unexpected_method_for_an_otherwise_matching_request_is_refused(self):
        lookup = next(r for r in RECORDS if "lookup/symbol" in r["url"])
        replay = R.Replay(RECORDS)
        replay.respond("GET", lookup["url"], lookup["params"])  # recorded method: answered
        for method in ("POST", "PUT", "HEAD"):
            with self.subTest(method=method), self.assertRaises(R.UnrecordedRequest):
                replay.respond(method, lookup["url"], lookup["params"])
        with self.assertRaises(R.UnrecordedRequest):  # also on the id-list and slice paths
            replay.respond("POST", self.esummary["url"], self._params(self.esummary, self.uids[:1]))
        region = next(
            r
            for r in RECORDS
            if "/sequence/region/" in r["url"]
            and (r["params"] or {}).get("coord_system_version") == "GRCh37"
            and r["url"].startswith("https://rest.ensembl.org")
        )
        with self.assertRaises(R.UnrecordedRequest):
            replay.respond(
                "POST", "https://rest.ensembl.org/sequence/region/human/17:41276043-41276043", region["params"]
            )
        self.assertEqual(len(replay.unrecorded), 5)

    def test_a_derived_grch38_esearch_requires_exactly_the_recorded_request_shape(self):
        esearch = next(r for r in RECORDS if r["url"].endswith("/esearch.fcgi"))
        url = esearch["url"]
        good = {**esearch["params"], "term": "17[chr] AND 43124027[chrpos38]", "email": "x@example.com"}
        bad = {
            "retmax changed": {**good, "retmax": "20"},
            "extra parameter": {**good, "sort": "relevance"},
            "other database": {**good, "db": "snp"},
            "missing retmode": {k: v for k, v in good.items() if k != "retmode"},
            "GRCh37 field in a GRCh38 control": {**good, "term": "17[chr] AND 43124027[chrpos37]"},
            "range term": {**good, "term": "17[chr] AND 43124026:43124028[chrpos38]"},
            "other chromosome": {**good, "term": "13[chr] AND 43124027[chrpos38]"},
        }
        for label, params in bad.items():
            replay = R.Replay(RECORDS, derived_esearch=R.derived_snv_esearch(dict(_C2_BRCA1), "GRCh38", "chrpos38"))
            with self.subTest(case=label), self.assertRaises(R.UnrecordedRequest):
                replay.respond("GET", url, params)
            self.assertEqual(replay.derived, [], label)
        replay = R.Replay(RECORDS, derived_esearch=R.derived_snv_esearch(dict(_C2_BRCA1), "GRCh38", "chrpos38"))
        with self.assertRaises(R.UnrecordedRequest):
            replay.respond("POST", url, good)
        _, body, _ = replay.respond("GET", url, good)
        ids = json.loads(body)["esearchresult"]["idlist"]
        self.assertEqual(
            ids, ["55674", "638952", "649351"]
        )  # the three frozen SNV records ClinVar places at GRCh38 43124027
        self.assertEqual(len(replay.derived), 1)
        entry = replay.derived[0]
        self.assertEqual((entry["method"], entry["term"], entry["ids"]), ("GET", good["term"], ids))
        self.assertIn("SNV records", entry["rule"])

    def test_without_a_derivation_rule_no_esearch_is_ever_derived(self):
        esearch = next(r for r in RECORDS if r["url"].endswith("/esearch.fcgi"))
        replay = R.Replay(RECORDS)
        with self.assertRaises(R.UnrecordedRequest):
            replay.respond("GET", esearch["url"], {**esearch["params"], "term": "17[chr] AND 43124027[chrpos38]"})
        self.assertEqual(replay.derived, [])

    def test_a_repeated_query_parameter_is_refused_not_merged(self):
        lookup = next(r for r in RECORDS if "lookup/symbol" in r["url"])
        query = "&".join(f"{k}={v}" for k, v in lookup["params"].items())
        replay = R.Replay(RECORDS)
        status, _, _ = replay.handle("GET", f"{lookup['url']}?{query}")  # the recorded request, as a URL: answered
        self.assertEqual(status, 200)
        for url in (f"{lookup['url']}?{query}&expand=1", f"{lookup['url']}?expand=0&{query}"):
            with self.subTest(url=url), self.assertRaises(R.UnrecordedRequest) as ctx:
                replay.handle("GET", url)
            self.assertIn("repeated query parameter", str(ctx.exception))
        self.assertEqual(len(replay.unrecorded), 2)
        self.assertEqual(len(replay.served), 1)

    def test_an_inverted_sequence_range_is_refused(self):
        region = next(
            r
            for r in RECORDS
            if "/sequence/region/" in r["url"] and (r["params"] or {}).get("coord_system_version") == "GRCh37"
        )
        host = "/".join(region["url"].split("/")[:3])
        replay = R.Replay(RECORDS)
        with self.assertRaises(R.UnrecordedRequest) as ctx:
            replay.respond("GET", f"{host}/sequence/region/human/17:41276044-41276043", region["params"])
        self.assertIn("inverted", str(ctx.exception))
        self.assertEqual((len(replay.unrecorded), replay.served), (1, []))

    def test_a_slice_differs_from_the_recorded_window_only_in_seq_and_query(self):
        region = next(
            r
            for r in RECORDS
            if r["url"].startswith("https://rest.ensembl.org/sequence/region/")
            and (r["params"] or {}).get("coord_system_version") == "GRCh37"
        )
        start = int(re.search(r"/17:(\d+)-", region["url"]).group(1))
        recorded = json.loads(region["body"])
        replay = R.Replay(RECORDS)
        _, text, _ = replay.respond(
            "GET", "https://rest.ensembl.org/sequence/region/human/17:41276042-41276044:1", region["params"]
        )
        sliced = json.loads(text)
        self.assertEqual(sliced["seq"], recorded["seq"][41276042 - start : 41276044 - start + 1])
        # forward strand 41276042..41276044 = complement of BRCA1 c.72, c.71, c.70 (codon 24 = TGT on the minus strand)
        self.assertEqual(sliced["seq"], "ACA")
        self.assertEqual(
            {k: v for k, v in sliced.items() if k not in ("seq", "query")},
            {k: v for k, v in recorded.items() if k not in ("seq", "query")},
        )
        self.assertEqual([kind for kind, *_ in replay.served], ["slice"])

    def test_a_repeated_id_in_an_id_list_is_refused(self):
        for record, ids in (
            (self.esummary, [self.uids[0], self.uids[1], self.uids[0]]),
            (self.efetch, [self.vids[2]] * 2),
        ):
            replay = R.Replay(RECORDS)
            with self.subTest(url=record["url"]), self.assertRaises(R.UnrecordedRequest) as ctx:
                replay.respond("GET", record["url"], self._params(record, ids))
            self.assertIn("repeated id", str(ctx.exception))
            self.assertEqual((len(replay.unrecorded), replay.served), (1, []))

    def test_a_missing_or_ambiguous_recorded_id_list_response_is_refused_and_logged(self):
        params = self._params(self.esummary, self.uids[:1])
        cases = {
            "missing": [r for r in RECORDS if r is not self.esummary],
            "ambiguous": RECORDS + [self.esummary],
        }
        for label, records in cases.items():
            replay = R.Replay(records)
            with self.subTest(case=label), self.assertRaises(R.UnrecordedRequest) as ctx:
                replay.respond("GET", self.esummary["url"], params)
            self.assertIn("no single recorded /esummary.fcgi response", str(ctx.exception))
            self.assertEqual(len(replay.unrecorded), 1, label)

    def test_the_network_guard_refuses_every_connection_outside_the_replay(self):
        """In a separate interpreter (the guard is process-wide): urllib, http.client, raw sockets and DNS are refused and
        recorded; a Unix-domain socket pair (local IPC) still works."""
        probe = (
            "import json, socket, sys, urllib.request, http.client\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import c3_grch37_replay as R\n"
            "rp = R.Replay([])\n"
            "R.install_network_guard(rp)\n"
            "results = {}\n"
            "attempts = {\n"
            "    'urllib': lambda: urllib.request.urlopen('http://192.0.2.1/', timeout=1),\n"
            "    'http.client': lambda: http.client.HTTPConnection('192.0.2.1', 80, timeout=1).request('GET', '/'),\n"
            "    'socket.connect': lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(('192.0.2.1', 80)),\n"
            "    'socket.connect_ex': lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect_ex(('192.0.2.1', 80)),\n"
            "    'dns': lambda: socket.getaddrinfo('example.org', 443),\n"
            "}\n"
            "for name, attempt in attempts.items():\n"
            "    try:\n"
            "        attempt()\n"
            "        results[name] = 'NOT REFUSED'\n"
            "    except R.NetworkEscape:\n"
            "        results[name] = 'refused'\n"
            "    except BaseException as exc:\n"
            "        results[name] = 'other: ' + type(exc).__name__\n"
            "a, b = socket.socketpair(socket.AF_UNIX)\n"
            "a.sendall(b'x')\n"
            "results['unix_socketpair'] = b.recv(1).decode()\n"
            "print(json.dumps({'results': results, 'escapes': len(rp.network_escapes)}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe, _HERE],
            env=driver_environment(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(
            out["results"],
            {
                "urllib": "refused",
                "http.client": "refused",
                "socket.connect": "refused",
                "socket.connect_ex": "refused",
                "dns": "refused",
                "unix_socketpair": "x",
            },
        )
        self.assertEqual(out["escapes"], 5)

    def test_the_driver_environment_has_no_proxy_and_no_inherited_geper_setting(self):
        env = driver_environment()
        self.assertEqual([k for k in env if k.lower().endswith("_proxy")], [])
        self.assertEqual({k: v for k, v in env.items() if k.startswith("GEPER_")}, _FLAGS)


# ---------------------------------------------------------------------------------------------------
# 2. offline checks on the recorded data (no subprocess, no network)
# ---------------------------------------------------------------------------------------------------


class TestOfflineChecksOnRecordedData(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pipeline.pvs1.lookup import TranscriptLookup
        from pipeline.pvs1.utils import transcript_context_from_ensembl

        cls.gene = body("lookup/symbol/homo_sapiens/BRCA1", expand="1")
        cls.cds = {e: body(f"sequence/id/{e}", type="cds")["seq"] for e in ("ENST00000471181", "ENST00000357654")}
        cls.chosen = TranscriptLookup._choose_transcript(cls.gene["Transcript"])
        cls.ctx = {}
        for enst in cls.cds:
            raw = next(t for t in cls.gene["Transcript"] if t["id"] == enst)
            cls.ctx[enst] = transcript_context_from_ensembl(
                raw, gene_symbol="BRCA1", source="ensembl_api", cds_sequence=cls.cds[enst]
            )

    def test_engine_transcript_choice_and_its_refseq_cross_references(self):
        self.assertEqual(self.gene["assembly_name"], "GRCh37")
        self.assertEqual((self.gene["seq_region_name"], self.gene["strand"]), ("17", -1))
        self.assertEqual(
            (self.chosen["id"], self.chosen["version"], self.chosen["Translation"]["length"]),
            ("ENST00000471181", 2, 1884),
        )
        self.assertEqual(self.chosen["Translation"]["id"], "ENSP00000418960")
        other = next(t for t in self.gene["Transcript"] if t["id"] == "ENST00000357654")
        self.assertEqual(
            (other["version"], other["Translation"]["length"], bool(other.get("is_canonical"))), (3, 1863, False)
        )
        x = lambda enst, db: [r["display_id"] for r in body(f"xrefs/id/{enst}", external_db=db)]  # noqa: E731
        self.assertEqual(x("ENST00000471181", "RefSeq_mRNA"), ["NM_007300.3"])
        self.assertEqual(x("ENST00000357654", "RefSeq_mRNA"), ["NM_007294.3"])
        self.assertEqual(self.ctx["ENST00000471181"].protein_length, 1884)

    def test_cds_and_codon_24_genomic_positions_on_both_transcripts(self):
        for enst, ctx in self.ctx.items():
            with self.subTest(transcript=enst):
                self.assertEqual(self.cds[enst][:3], "ATG")
                self.assertEqual(self.cds[enst][69:72], "TGT")  # codon 24 = Cys
                self.assertEqual(ctx.strand, -1)
                self.assertEqual(ctx.genomic_positions_for_codon(24), [41276044, 41276043, 41276042])

    def test_transcript_derived_consequence_equals_clinvars_protein_change(self):
        from pipeline.ps1_pm5.utils import parse_protein_change
        from pipeline.pvs1.utils import coding_consequence_detail

        es = body("esummary.fcgi")["result"]
        controls = [("4856562", (41246432, "C", "G")), ("41804", (41246315, "A", "C"))]  # p.Trp372Cys, p.Asp411Glu
        cases = [(q["own"][3:].lstrip("0"), q["p37"]) for q in QUERIES.values()] + controls
        for uid, (pos, ref, alt) in cases:
            parsed = parse_protein_change(
                (es.get(uid) or _C2_BRCA1[uid])["title"]
            )  # the two controls come from the frozen c2 records
            for enst, ctx in self.ctx.items():
                with self.subTest(uid=uid, transcript=enst):
                    detail = coding_consequence_detail(ctx, pos, ref, alt)
                    self.assertEqual(detail.category, "missense")
                    self.assertEqual(
                        (detail.codon_number, detail.ref_aa, detail.alt_aa),
                        (parsed["codon_number"], parsed["ref_aa"], parsed["alt_aa"]),
                    )

    def test_the_pipelines_sequence_route_returns_true_grch37_bases(self):
        rec = _C1["VCV005021116"]
        w37, w38 = rec["GRCh37"], rec["GRCh38"]
        route = [r for r in RECORDS if "/sequence/region/" in r["url"]]
        self.assertEqual(len(route), 5)
        by = {
            (r["url"].split("/")[2], (r["params"] or {}).get("coord_system_version")): json.loads(r["body"])["seq"]
            for r in route
        }
        self.assertEqual(
            by[("rest.ensembl.org", "GRCh37")], w37["window"]
        )  # the pipeline's own route: GRCh38 host + parameter
        self.assertEqual(by[("grch37.rest.ensembl.org", "GRCh37")], w37["window"])
        self.assertEqual(by[("grch37.rest.ensembl.org", None)], w37["window"])
        self.assertEqual(by[("rest.ensembl.org", "GRCh38")], w38["window"])
        bare = [
            json.loads(r["body"])["seq"]
            for r in route
            if r["url"].startswith("https://rest.ensembl.org") and "coord_system_version" not in (r["params"] or {})
        ]
        self.assertEqual(len(bare), 1)
        self.assertNotEqual(
            bare[0], w37["window"]
        )  # without the parameter the GRCh38 host returns different (GRCh38) bases
        # the REF alleles of the four queries in the recorded GRCh37 window
        start = w37["window_start"]
        for q in QUERIES.values():
            pos, ref, _ = q["p37"]
            self.assertEqual(w37["window"][pos - start], ref)

    def test_real_chrpos37_clinvar_records_agree_with_the_frozen_fixtures(self):
        es = body("esummary.fcgi")["result"]
        shared = [u for u in es["uids"] if u in _C2_BRCA1]
        self.assertEqual((len(es["uids"]), len(shared)), (26, 20))
        for u in shared:
            a, b = es[u], _C2_BRCA1[u]
            self.assertEqual(
                (
                    a["germline_classification"]["description"],
                    a["germline_classification"]["review_status"],
                    a["title"],
                    a["variation_set"][0]["canonical_spdi"],
                ),
                (
                    b["germline_classification"]["description"],
                    b["germline_classification"]["review_status"],
                    b["title"],
                    b["variation_set"][0]["canonical_spdi"],
                ),
            )
            self.assertEqual(
                {loc["assembly_name"]: loc["start"] for loc in a["variation_set"][0]["variation_loc"]},
                {loc["assembly_name"]: loc["start"] for loc in b["variation_set"][0]["variation_loc"]},
            )

    def test_the_derived_esearch_rule_used_for_the_grch38_control_reproduces_the_real_grch37_snv_results(self):
        es = body("esummary.fcgi")["result"]
        entries = {u: es[u] for u in es["uids"]}
        derive = R.derived_snv_esearch(entries, "GRCh37", "chrpos37")
        snv = {u for u, e in entries.items() if e["obj_type"] == "single nucleotide variant"}
        checked = 0
        for r in RECORDS:
            if "esearch.fcgi" in r["url"]:
                term = r["params"]["term"]
                real = set(json.loads(r["body"])["esearchresult"]["idlist"]) & snv
                self.assertEqual(set(derive(term)), real, term)
                checked += len(real)
        self.assertEqual(checked, 12)

    def test_codon_24_records_in_the_real_capture(self):
        from pipeline.ps1_pm5.utils import clinvar_codon_match_from_esummary

        es = body("esummary.fcgi")["result"]
        got = {}
        for u in es["uids"]:
            m = clinvar_codon_match_from_esummary(u, es[u])
            if m is not None and m.codon_number == 24:
                got[u] = (m.ref_aa, m.alt_aa, m.clinical_significance, m.star_rating)
        self.assertEqual(
            sorted(got),
            sorted(["55674", "55678", "638952", "649351", "652430", "868780", "868781", "868782", "868783"]),
        )
        self.assertEqual(got["638952"], ("C", "S", "Likely pathogenic", 3))
        self.assertEqual(got["868780"], ("C", "S", "Likely pathogenic", 1))

    def test_transcript_scope_finding_the_two_isoforms_agree_for_residues_1_to_1452_only(self):
        """Documents (does not fix) the finding: ENST00000471181 (engine choice) vs ENST00000357654 (NM_007294 numbering)."""
        from Bio.Seq import Seq

        p_engine = str(Seq(self.cds["ENST00000471181"]).translate()).rstrip("*")
        p_clinvar = str(Seq(self.cds["ENST00000357654"]).translate()).rstrip("*")
        self.assertEqual((len(p_engine), len(p_clinvar)), (1884, 1863))
        ops = [
            (op, i1 + 1, i2, j1 + 1, j2)
            for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, p_engine, p_clinvar, autojunk=False).get_opcodes()
            if op != "equal"
        ]
        self.assertEqual(
            ops, [("replace", 1453, 1474, 1453, 1453)]
        )  # one 21-residue difference, starting at residue 1453
        # identical residues 1-1452 (from the two recorded CDS translations); that the ENGINE's consequence equals
        # ClinVar's protein change is checked only at codons 24, 372 and 411 (test_transcript_derived_consequence_...)
        self.assertEqual(p_engine[:1452], p_clinvar[:1452])


class TestGrch37RecordIdentityOnRecordedRecords(unittest.TestCase):
    """The GRCh37 coordinate identity path of `identify_record`, on the real recorded codon-24 records, with NO variant-level
    UID shortcut (`own_uids=None`): the own record must be recognised from its own GRCh37 placement alone. Comparing the
    record's GRCh38 SPDI position instead (the pre-C3 defect) makes every own-record assertion here fail."""

    @classmethod
    def setUpClass(cls):
        es = body("esummary.fcgi")["result"]
        cls.matches = {}
        for uid in es["uids"]:
            m = clinvar_codon_match_from_esummary(uid, es[uid])
            if m is not None and m.codon_number == 24:
                cls.matches[m.accession] = m.to_dict()
        cls.placements = {
            es[u]["accession"]: {
                loc["assembly_name"]: int(loc["start"]) for loc in es[u]["variation_set"][0]["variation_loc"]
            }
            for u in es["uids"]
        }

    def test_the_recorded_matches_carry_clinvars_own_placements_in_both_builds(self):
        self.assertEqual(len(self.matches), 9)
        for accession, match in self.matches.items():
            with self.subTest(accession=accession):
                self.assertEqual(match["pos_by_build"], self.placements[accession])
                self.assertEqual(match["pos"], self.placements[accession]["GRCh38"])  # SPDI position = GRCh38
                self.assertNotEqual(
                    match["pos"], match["pos_by_build"]["GRCh37"]
                )  # so the two builds are distinguishable
        for q in QUERIES.values():
            self.assertIn(q["own"], self.matches)

    def test_grch37_coordinates_alone_identify_exactly_the_own_record(self):
        for key, q in QUERIES.items():
            for accession, match in self.matches.items():
                with self.subTest(query=key, record=accession):
                    got = identify_record(match, "GRCh37", *q["p37"], own_uids=None)
                    if accession == q["own"]:
                        self.assertEqual((got.verdict, got.reason_code), (IDENTITY_OWN, REASON_OWN_COORDINATES))
                    else:
                        self.assertEqual((got.verdict, got.reason_code), (IDENTITY_DIFFERENT, REASON_DIFFERENT))

    def test_grch38_coordinates_on_a_grch37_run_never_identify_the_own_record(self):
        """The GRCh38 placement of the same variant is a different position in GRCh37 coordinates."""
        for key, q in QUERIES.items():
            with self.subTest(query=key):
                got = identify_record(self.matches[q["own"]], "GRCh37", *q["p38"], own_uids=None)
                self.assertEqual((got.verdict, got.reason_code), (IDENTITY_DIFFERENT, REASON_DIFFERENT))

    def test_the_same_records_on_grch38_coordinates_in_a_grch38_run(self):
        for key, q in QUERIES.items():
            with self.subTest(query=key):
                got = identify_record(self.matches[q["own"]], "GRCh38", *q["p38"], own_uids=None)
                self.assertEqual((got.verdict, got.reason_code), (IDENTITY_OWN, REASON_OWN_COORDINATES))

    def test_the_uid_shortcut_is_a_separate_path_with_its_own_reason(self):
        for key, q in QUERIES.items():
            match = self.matches[q["own"]]
            with self.subTest(query=key):
                got = identify_record(match, "GRCh37", *q["p37"], own_uids=[match["uid"]])
                self.assertEqual((got.verdict, got.reason_code), (IDENTITY_OWN, REASON_OWN_VARIANT_LEVEL_UID))


class TestAnUnrecordedRequestStopsTheRealEngine(unittest.TestCase):
    def test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request(self):
        kept = [r for r in RECORDS if not ("esearch.fcgi" in r["url"] and "41276044" in r["params"]["term"])]
        self.assertEqual(len(kept), len(RECORDS) - 1)
        tmp = tempfile.mkdtemp(prefix="c3_missing_")
        _TMP.append(tmp)
        path = os.path.join(tmp, "capture_missing_one.jsonl.gz")
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            for r in kept:
                fh.write(json.dumps(r) + "\n")
        status, _ = run_driver("GRCh37", capture=path, tag="missing-esearch")
        self.assertTrue(status["aborted"].startswith("UnrecordedRequest"))
        self.assertEqual(len(status["unrecorded"]), 1)
        self.assertIn("41276044[chrpos37]", status["unrecorded"][0][2])


# ---------------------------------------------------------------------------------------------------
# 3. the full engine on GRCh37
# ---------------------------------------------------------------------------------------------------


def variant_by_coord(document, build):
    out = {}
    for v in document["variants"]:
        key = BY_COORD[build][(v["variant"]["pos"], v["variant"]["ref"], v["variant"]["alt"])]
        out[key] = v
    return out


class TestGrch37FullEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.status, cls.run_dir = run_driver("GRCh37")
        cls.out = read_outputs(cls.run_dir)
        cls.variants = variant_by_coord(cls.out["document"], "GRCh37")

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
        self.assertEqual((doc["review_status"], content_hash_version_of(doc)), ("reviewed", 3))  # QA-BUG-005: the corrected driver's VCF names a sample, and a document that names one is sealed under hash version 3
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


class TestGrch37FullEngineCoordinateIdentityPath(unittest.TestCase):
    """A second GRCh37 run in which `ACMGRuleEngine._own_clinvar_uids` returns nothing (test-only patch, driver flag
    `--bypass-own-uid-shortcut`): PS1/PM5 must recognise each variant's own record from its GRCh37 coordinates alone.
    Everything else is the default run's set-up. With the pre-C3 comparison (GRCh38 positions on a GRCh37 run) the own
    record becomes a PS1 anchor of V1, V2 and V4 and this class fails."""

    @classmethod
    def setUpClass(cls):
        cls.status, cls.run_dir = run_driver("GRCh37", tag="no-uid-shortcut", extra_args=("--bypass-own-uid-shortcut",))
        with open(os.path.join(cls.run_dir, "geper_results.json"), "r", encoding="utf-8") as fh:
            cls.variants = variant_by_coord(json.load(fh), "GRCh37")
        cls.default_variants = variant_by_coord(read_outputs(run_driver("GRCh37")[1])["document"], "GRCh37")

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
# 4. GRCh38 control
# ---------------------------------------------------------------------------------------------------


class TestGrch38Control(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.status, cls.run_dir = run_driver("GRCh38")
        cls.out = read_outputs(cls.run_dir)
        cls.variants = variant_by_coord(cls.out["document"], "GRCh38")
        _, run37 = run_driver("GRCh37")
        cls.variants37 = variant_by_coord(read_outputs(run37)["document"], "GRCh37")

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


if __name__ == "__main__":
    unittest.main()
