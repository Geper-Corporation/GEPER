# ruff: noqa: E402  (the imports must follow the environment set-up and the patches below)
"""Subprocess driver for the PLATFORM-IDENTITY replacement of the protected C3 full-engine harness (B1, founder decision of 2026-11-29:
Option 1a + Option 3b). See tests/test_c3_grch37_full_engine_platform_identity.py (api/tests) and docs/review/C3_REPLACEMENT_HARNESS.md.

WHAT IT IS. The same replayed full-engine run as the protected `c3_grch37_full_engine_driver.py` (which stays in the tree, unchanged), with ONE
difference in the INPUT: the VCF carries FORMAT and exactly ONE sample column whose name is a platform-controlled sample UUID (the D-02 shape
the clinical service enforces: `DataAccess.validate_vcf_sample_column(vcf, platform_sample_id)`), passed in with `--sample-id`. The engine
therefore writes `vcf_samples == [<uuid>]` into the results document and the PRODUCTION `signoff.approve` signs it through the normal sign-off
process, through the RPT-10 gate that is NOT touched, bypassed or relaxed here.

WHAT IT SHARES WITH THE PROTECTED DRIVER, VERBATIM, AND HOW THAT IS KEPT TRUE. Three blocks are the protected driver's text, character for
character (the replay set-up and every disclosed deviation; the engine construction and run; the status report). They are not imported (the
protected driver is a script with side effects at import) and not edited in place: a structural test
(`TestReplacementDriverStaysInStepWithTheProtectedDriver`) compares them with the protected file and fails if either side drifts.

`--sites-only` writes the 8-column sites-only VCF the protected driver used to write (no FORMAT, no sample) and records what `signoff.approve` then does
(the RPT-10 refusal `sample_identity_missing`, and that the run directory is byte-identical across the refusal). It exists so that the
refusal of an unlinked sites-only run is shown through the REAL engine, not only through a hand-made document; it never signs.
"""

import argparse
import hashlib
import json
import os
import sys
import traceback

ap = argparse.ArgumentParser()
ap.add_argument("--build", required=True, choices=["GRCh37", "GRCh38"])
ap.add_argument("--out", required=True)
ap.add_argument("--capture", required=True)
ap.add_argument("--geper-root", required=True)
ap.add_argument("--discover", action="store_true")
ap.add_argument("--bypass-own-uid-shortcut", action="store_true")
ap.add_argument("--sample-id", help="the platform sample UUID: the name of the VCF's one sample column (D-02)")
ap.add_argument(
    "--sites-only",
    action="store_true",
    help="write the protected driver's 8-column VCF (no sample) and record the refusal",
)
a = ap.parse_args()
if a.sites_only == bool(a.sample_id):
    ap.error("exactly one of --sample-id and --sites-only is required")

PROXY_VARIABLES = sorted(k for k in os.environ if k.lower().endswith("_proxy"))
for k in PROXY_VARIABLES:
    del os.environ[k]
sys.path.insert(0, a.geper_root)
sys.path.insert(0, os.path.join(a.geper_root, "tests"))
import c3_grch37_replay as R
from unittest import mock

QUERIES = {  # label: (GRCh37 pos, ref, alt), (GRCh38 pos, ref, alt) -- ClinVar's own placements, never converted
    "V1": ((41276044, "A", "T"), (43124027, "A", "T")),
    "V2": ((41276043, "C", "T"), (43124026, "C", "T")),
    "V3": ((41276043, "C", "G"), (43124026, "C", "G")),
    "V4": ((41276044, "A", "G"), (43124027, "A", "G")),
}
idx = 0 if a.build == "GRCh37" else 1
records = R.load_capture(a.capture)
fx = os.path.join(a.geper_root, "tests", "fixtures")
derived = override = None
if a.build == "GRCh38":
    with open(os.path.join(fx, "c2_clinvar_record_types.json"), encoding="utf-8") as fh:
        frozen = {}
        for case in json.load(fh)["cases"]:
            if case["key"].startswith("BRCA1"):
                frozen.update(case["entries"])
    override = frozen
    derived = R.derived_snv_esearch(frozen, "GRCh38", "chrpos38")
rp = R.Replay(records, derived_esearch=derived, esummary_override=override)
rp.discover = a.discover
rp.install()
R.install_network_guard(rp)

from config import CONFIG
from database.dbsnp_client import DbSNPClient
from utils.exceptions import ModelLoadError
import pipeline.orchestrator as orch

# --- disclosed deviations (listed in the test module's docstring) ---
# dbSNP: stubbed "not found". Consequence: the engine's ClinVar lookup by rsID (`{rsid}[rs]`) never runs, so the
# variant-level ClinVar record set (and the own-record ids PS1/PM5 use) comes from the positional search alone.
mock.patch.object(
    DbSNPClient,
    "lookup_variant",
    lambda self, variant, assembly=None: {
        "rsid": None,
        "found": False,
        "skipped": True,
        "reason": "dbSNP was not recorded for this validation",
    },
).start()
mock.patch.object(
    orch,
    "capture_ensembl_release",
    lambda *args, **kw: {
        "version": None,
        "releases": [],
        "endpoint": "not recorded",
        "error": "Ensembl release lookup was not recorded for this validation",
    },
).start()
object.__setattr__(CONFIG.api, "ENSEMBL_ENABLE_BATCH_PREFETCH", False)
object.__setattr__(CONFIG.routing, "DEFAULT_FLANK_SIZE", 200)

if a.bypass_own_uid_shortcut:
    from pipeline.acmg_rules import ACMGRuleEngine

    mock.patch.object(ACMGRuleEngine, "_own_clinvar_uids", staticmethod(lambda clinvar_result: [])).start()


def _no_weights(self):
    raise ModelLoadError("AI model weights are not loaded in this validation")


for cls in set(orch.MODEL_REGISTRY.values()):
    mock.patch.object(cls, "_load_impl", _no_weights).start()


os.makedirs(a.out, exist_ok=True)
vcf = os.path.join(a.out, "input.vcf")
if a.sites_only:  # the sites-only shape the protected driver wrote BEFORE the QA-BUG-005 correction: 8 columns, no FORMAT, no sample
    header = f'##fileformat=VCFv4.2\n##reference={a.build}\n##INFO=<ID=GENE,Number=1,Type=String,Description="Gene symbol hint">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
    suffix = ""
else:  # D-02: FORMAT and exactly one sample column, named by the platform sample UUID
    header = (
        f'##fileformat=VCFv4.2\n##reference={a.build}\n##INFO=<ID=GENE,Number=1,Type=String,Description="Gene symbol hint">\n'
        f'##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{a.sample_id}\n'
    )
    suffix = "\tGT\t0/1"
with open(vcf, "w", encoding="utf-8") as fh:
    fh.write(header)
    for label, coords in sorted(QUERIES.items(), key=lambda kv: kv[1][idx][0]):
        pos, ref, alt = coords[idx]
        fh.write(f"17\t{pos}\t.\t{ref}\t{alt}\t.\t.\tGENE=BRCA1{suffix}\n")

outdir = os.path.join(a.out, "run")
status = {"aborted": None}
try:
    from pipeline.orchestrator import GeperPipeline

    p = GeperPipeline(
        assembly=a.build,
        output_dir=outdir,
        ai_only=True,  # BLAST off (no NCBI BLAST submission, no local blastn): AI-only mode
        enable_profiling=False,
        blast_disk_cache=False,
        blast_enable_prefetch=False,
        mmsplice_enable_prefetch=False,
    )
    p.run(vcf, resume=False)
except BaseException as exc:  # noqa: BLE001 -- including UnrecordedRequest, which must reach the test
    status["aborted"] = f"{type(exc).__name__}: {str(exc)[:400]}"
    traceback.print_exc(limit=8)


def _snapshot(directory):
    """Every file under `directory` and the SHA-256 of its bytes (what a refusal must leave unchanged)."""
    out = {}
    for root, _dirs, files in os.walk(directory):
        for name in sorted(files):
            full = os.path.join(root, name)
            with open(full, "rb") as handle:
                out[os.path.relpath(full, directory)] = hashlib.sha256(handle.read()).hexdigest()
    return out


status["input_vcf_sample_column"] = None if a.sites_only else a.sample_id
status["input_vcf_path"] = vcf
status["signoff"] = None
status["signoff_refusal_leaves_run_unchanged"] = None
if status["aborted"] is None:
    from review import signoff
    from report import export_lims
    from report.report_generator import ReportGenerator
    from utils.exceptions import SignoffError

    if a.sites_only:
        # The protected driver's call, exactly. It is REFUSED (RPT-10, sample_identity_missing) and must change nothing.
        before = _snapshot(outdir)
        try:
            signoff.approve(outdir, "Dr. Validation Reviewer", "REG-VALIDATION-0", "Validation Laboratory")
            status["signoff"] = {"outcome": "signed", "message": None}
        except SignoffError as exc:
            status["signoff"] = {"outcome": "refused", "message": str(exc)}
        status["signoff_refusal_leaves_run_unchanged"] = _snapshot(outdir) == before
    else:
        # The production sign-off, through the same call and the same kinds of arguments as the protected driver (an unlinked run, the
        # typed identity). It rewrites geper_results.json and regenerates both PDFs; it does not re-render geper_report.md (the
        # orchestrator's render). geper_report_reviewed.md is an extra render of the signed document by the production ReportGenerator.
        signoff.approve(outdir, "Dr. Validation Reviewer", "REG-VALIDATION-0", "Validation Laboratory")
        status["signoff"] = {"outcome": "signed", "message": None}
        with open(os.path.join(outdir, "geper_results.json"), encoding="utf-8") as fh:
            document = json.load(fh)
        ReportGenerator().write(document, os.path.join(outdir, "geper_report_reviewed.md"))
        export_lims.export_lims_json(
            document, os.path.join(outdir, "lims.json"), run_id="C3-VALIDATION", run_dir=outdir
        )
        export_lims.export_lims_csv(document, os.path.join(outdir, "lims.csv"), run_id="C3-VALIDATION", run_dir=outdir)

status.update(
    served=[list(s[:1]) + [s[1]] for s in rp.served],
    derived_responses=rp.derived,  # every response that was DERIVED rather than recorded (GRCh38 control esearch only)
    served_kinds={},
    unrecorded=[list(map(str, u)) for u in rp.unrecorded],
    network_escapes=list(rp.network_escapes),
    proxy_variables_removed=PROXY_VARIABLES,
    proxy_variables_left=sorted(k for k in os.environ if k.lower().endswith("_proxy")),
    own_uid_shortcut_bypassed=a.bypass_own_uid_shortcut,
    cache_dir=os.environ.get("GEPER_CACHE_DIR"),
    cache_disk_paths={
        name: getattr(CONFIG, name).CACHE_DISK_PATH
        for name in vars(CONFIG)
        if hasattr(getattr(CONFIG, name), "CACHE_DISK_PATH")
    },
)
for kind, *_ in rp.served:
    status["served_kinds"][kind] = status["served_kinds"].get(kind, 0) + 1
with open(os.path.join(a.out, "driver_status.json"), "w", encoding="utf-8") as fh:
    json.dump(status, fh, indent=1)
print(
    "DRIVER STATUS:",
    json.dumps({k: status[k] for k in ("aborted", "served_kinds", "own_uid_shortcut_bypassed")}),
    "unrecorded:",
    len(status["unrecorded"]),
    "network escapes:",
    len(status["network_escapes"]),
)
