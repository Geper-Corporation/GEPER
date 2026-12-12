# ruff: noqa: E402  (the imports must follow the environment set-up and the patches below)
"""Subprocess driver for the GRCh37/GRCh38 full-engine validation (see tests/test_c3_grch37_full_engine.py for the contract).
Runs the real GeperPipeline (the engine class `main.py` constructs) end to end over REPLAYED recorded HTTP only.

Network isolation: every `requests` call is answered by the replay or refused, and `install_network_guard` refuses every
other network connection and name lookup in this process; proxy variables are removed from this process's environment
(the test also starts it without them). `--bypass-own-uid-shortcut` replaces `ACMGRuleEngine._own_clinvar_uids` with an
empty result so that PS1/PM5 must recognise the variant's own record from its coordinates alone (a test-only patch for the
identity-path run; the production default run does not use it)."""

import argparse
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
a = ap.parse_args()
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
# QA-BUG-005 (owner-approved correction of this protected fixture): the VCF carries FORMAT and exactly ONE sample column named by a
# platform-shaped sample UUID (the D-02 shape `DataAccess.validate_vcf_sample_column` enforces), so the engine records
# `vcf_samples == [<uuid>]` and the PRODUCTION `signoff.approve` below signs it through the unchanged RPT-10 gate. The gate is not
# touched, bypassed or patched; a sites-only VCF is still refused (see c3_platform_identity_driver.py --sites-only).
C3_SAMPLE_ID = "c3c3c3c3-c3c3-4c3c-8c3c-c3c3c3c3c3c3"
with open(vcf, "w", encoding="utf-8") as fh:
    fh.write(
        f'##fileformat=VCFv4.2\n##reference={a.build}\n##INFO=<ID=GENE,Number=1,Type=String,Description="Gene symbol hint">\n'
        f'##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{C3_SAMPLE_ID}\n'
    )
    for label, coords in sorted(QUERIES.items(), key=lambda kv: kv[1][idx][0]):
        pos, ref, alt = coords[idx]
        fh.write(f"17\t{pos}\t.\t{ref}\t{alt}\t.\t.\tGENE=BRCA1\tGT\t0/1\n")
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
if status["aborted"] is None:
    from review import signoff
    from report import export_lims
    from report.report_generator import ReportGenerator

    # The production sign-off. It rewrites geper_results.json and regenerates both PDFs; it does not re-render
    # geper_report.md (the orchestrator's render, checked by the test as written). geper_report_reviewed.md is an
    # extra render of the signed document by the production ReportGenerator, for the reviewed-document checks.
    signoff.approve(outdir, "Dr. Validation Reviewer", "REG-VALIDATION-0", "Validation Laboratory")
    with open(os.path.join(outdir, "geper_results.json"), encoding="utf-8") as fh:
        document = json.load(fh)
    ReportGenerator().write(document, os.path.join(outdir, "geper_report_reviewed.md"))
    export_lims.export_lims_json(document, os.path.join(outdir, "lims.json"), run_id="C3-VALIDATION", run_dir=outdir)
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
