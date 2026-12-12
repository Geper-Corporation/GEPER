"""
INDIA-READINESS item 1: `annotation/genome_india.py` -- the licence-gated, local-file-only GenomeIndia (GI-DB) provider.

Pinned: every gate condition fails closed with a stated reason and without reading the file; a file that does not hash to the
attested SHA-256 is refused (including one replaced after a first successful check); GRCh37 is refused; the exact allele is
matched (never position alone, per-ALT values on a multi-allelic record); every answer carries the licence and dataset
provenance; and the module contains no network client at all (the IndiGenomes lesson). `tabix` is replaced by a recorded
runner, so this runs without htslib.
"""

import ast
import hashlib
import json
import os
import pathlib
import time

import pytest

from annotation import genome_india as gi

RECORDS = (
    "chr1\t1000\t.\tA\tG\t.\tPASS\tAC=12;AN=19544;AF=0.000614\n"
    "chr1\t1000\t.\tA\tT\t.\tPASS\tAC=1;AN=19544;AF=0.0000512\n"
    "chr2\t5000\t.\tC\tCA,CT\t.\tPASS\tAC=30,4;AN=19000;AF=0.00158,0.00021\n"
)


class _Runner:
    """Answers `tabix <file> <region>` from RECORDS, and records every call."""

    def __init__(self, code=0):
        self.calls = []
        self.code = code

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        contig, span = cmd[2].split(":")
        pos = int(span.split("-")[0])
        lines = [r for r in RECORDS.splitlines(True) if r.split("\t")[0] == contig and int(r.split("\t")[1]) == pos]
        return self.code, "".join(lines), "" if self.code == 0 else "boom"


@pytest.fixture
def licensed(tmp_path):
    vcf = tmp_path / "genomeindia.sites.vcf.gz"
    vcf.write_bytes(b"pretend-bgzip-bytes")
    (tmp_path / "genomeindia.sites.vcf.gz.tbi").write_bytes(b"index")
    env = {
        gi.ENV_ENABLED: "true",
        gi.ENV_SITES_VCF: str(vcf),
        gi.ENV_SHA256: hashlib.sha256(vcf.read_bytes()).hexdigest(),
        gi.ENV_RELEASE: "GI-AF-2025.1",
        gi.ENV_LICENCE_REFERENCE: "DBT/PERMISSION/EXAMPLE-001",
        gi.ENV_LICENCE_GRANTED_BY: "Example custodian",
        gi.ENV_COMMERCIAL_CLINICAL: "yes",
        gi.ENV_MANIFEST: str(tmp_path / "manifest.json"),
    }
    _write_manifest(env)
    return env, vcf


def _write_manifest(env, **overrides):
    manifest = {
        "schema": "geper.population_dataset_manifest/1",
        "release": env[gi.ENV_RELEASE],
        "file": {"sha256": env[gi.ENV_SHA256]},
        "valid": True,
        "checks": [],
    }
    manifest.update(overrides)
    with open(env[gi.ENV_MANIFEST], "w", encoding="utf-8") as handle:
        json.dump(manifest, handle)


@pytest.mark.parametrize(
    "change, fragment",
    [
        ({gi.ENV_ENABLED: "false"}, "disabled"),
        ({gi.ENV_ENABLED: "TRUE"}, "disabled"),
        ({gi.ENV_LICENCE_REFERENCE: ""}, "GEPER_GENOME_INDIA_LICENCE_REFERENCE not set"),
        ({gi.ENV_LICENCE_GRANTED_BY: " "}, "GEPER_GENOME_INDIA_LICENCE_GRANTED_BY not set"),
        ({gi.ENV_RELEASE: ""}, "GEPER_GENOME_INDIA_RELEASE not set"),
        ({gi.ENV_COMMERCIAL_CLINICAL: "true"}, "commercial clinical use"),
        ({gi.ENV_COMMERCIAL_CLINICAL: ""}, "commercial clinical use"),
        ({gi.ENV_SHA256: "abc"}, "64-character"),
    ],
)
def test_every_gate_condition_fails_closed_without_reading_the_file(licensed, change, fragment):
    env, _ = licensed
    env.update(change)
    runner = _Runner()
    out = gi.GenomeIndiaLookup(env, runner).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] is True and out["found"] is False
    assert fragment in out["reason"]
    assert runner.calls == []


def test_the_default_environment_is_disabled():
    out = gi.GenomeIndiaLookup({}, _Runner()).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] is True and "disabled" in out["reason"]


def test_grch37_is_refused(licensed):
    env, _ = licensed
    runner = _Runner()
    out = gi.GenomeIndiaLookup(env, runner).query_variant("1", 1000, "A", "G", "GRCh37")
    assert out["skipped"] is True and "GRCh38 only" in out["reason"] and runner.calls == []


def test_a_missing_index_or_file_is_refused(licensed):
    env, vcf = licensed
    os.remove(str(vcf) + ".tbi")
    out = gi.GenomeIndiaLookup(env, _Runner()).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] and "no tabix index" in out["reason"]
    env[gi.ENV_SITES_VCF] = str(vcf) + ".absent"
    out = gi.GenomeIndiaLookup(env, _Runner()).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] and "does not exist" in out["reason"]


def test_a_file_that_is_not_the_attested_release_is_refused(licensed):
    env, _ = licensed
    env[gi.ENV_SHA256] = "0" * 64
    runner = _Runner()
    out = gi.GenomeIndiaLookup(env, runner).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] and "does not match the attested" in out["reason"] and runner.calls == []


def test_a_file_replaced_after_a_successful_check_is_refused(licensed):
    env, vcf = licensed
    lookup = gi.GenomeIndiaLookup(env, _Runner())
    assert lookup.query_variant("1", 1000, "A", "G", "GRCh38")["found"] is True
    time.sleep(0.01)
    vcf.write_bytes(b"different-bytes-entirely")
    out = lookup.query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] and "does not match the attested" in out["reason"]


def test_an_exact_allele_match_carries_frequency_and_provenance(licensed):
    env, _ = licensed
    out = gi.GenomeIndiaLookup(env, _Runner()).query_variant("chr1", 1000, "A", "T", "GRCh38")
    assert out["found"] is True
    assert (out["af"], out["ac"], out["an"]) == (0.0000512, 1, 19544)
    assert out["source"] == gi.SOURCE_NAME
    assert out["release"] == "GI-AF-2025.1"
    assert out["licence_reference"] == "DBT/PERMISSION/EXAMPLE-001"
    assert out["dataset_sha256"] == env[gi.ENV_SHA256]


def test_a_multiallelic_record_returns_this_alts_own_values(licensed):
    env, _ = licensed
    out = gi.GenomeIndiaLookup(env, _Runner()).query_variant("2", 5000, "C", "CT", "GRCh38")
    assert (out["af"], out["ac"], out["an"]) == (0.00021, 4, 19000)


def test_position_alone_is_never_a_match(licensed):
    env, _ = licensed
    out = gi.GenomeIndiaLookup(env, _Runner()).query_variant("1", 1000, "A", "C", "GRCh38")
    assert out["skipped"] is False and out["found"] is False
    assert "af" not in out and "error" not in out


def test_a_tabix_failure_is_an_error_not_an_absence(licensed):
    env, _ = licensed
    out = gi.GenomeIndiaLookup(env, _Runner(code=2)).query_variant("1", 1000, "A", "G", "GRCh38")
    assert out["found"] is False and "error" in out and out["skipped"] is False


def test_the_module_has_no_network_client():
    """The IndiGenomes lesson: a live client of a research-only service was built, then had to be retired for licensing."""
    source = pathlib.Path(gi.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint({"requests", "urllib", "http", "httpx", "socket", "aiohttp", "urllib3"}), imported


def test_indigenomes_stays_disabled_by_default():
    from config import CONFIG

    if os.environ.get("GEPER_ENABLE_INDIGENOMES") is None:
        assert CONFIG.indigenomes.ENABLED is False


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"valid": False, "checks": [{"name": "sites_only", "passed": False}]}, "failed validation (sites_only)"),
        ({"file": {"sha256": "0" * 64}}, "different file"),
        ({"release": "GI-OTHER"}, "release 'GI-OTHER'"),
        ({"schema": "something/1"}, "population_dataset_manifest"),
    ],
)
def test_a_file_without_a_passing_validation_manifest_is_never_read(licensed, overrides, reason):
    env, _ = licensed
    _write_manifest(env, **overrides)
    runner = _Runner()
    out = gi.GenomeIndiaLookup(environ=env, runner=runner).query_variant("chr1", 1000, "A", "G", "GRCh38")
    assert out["skipped"] is True and reason in out["reason"]
    assert runner.calls == []


def test_a_missing_manifest_setting_stops_at_the_licence_gate(licensed):
    env, _ = licensed
    env = {k: v for k, v in env.items() if k != gi.ENV_MANIFEST}
    licence, reason = gi.resolve_licence(env)
    assert licence is None and gi.ENV_MANIFEST in reason
