"""
The offline data bundle built end to end from small sample files in the REAL input formats, read back with the REAL `tabix`.

`test_offline_bundle.py` builds its bundle in-process from plain-text inputs and reads dbSNP through a stand-in for `tabix`. This
file closes the gap between that and a site build, without downloading anything:

* every input is in the format the download gives: a gzipped `variant_summary.txt.gz`, a bgzipped dbSNP VCF with RefSeq contig
  names and its `.tbi` made by `tabix -p vcf`, a bgzipped phase 3 VCF with the sample panel, and an uncompressed FASTA;
* each source is added with the command line a site uses (`python build_offline_bundle.py ...` in a subprocess), and the bundle is
  checked with `verify`, then once more after one file is changed (it must fail);
* the readers are the real clients, with offline mode on and `tabix` the real binary.

It needs `bgzip` and `tabix` (htslib). The geper-tests CI job installs the shipped htslib, so there it must run: when the binaries
are missing under GitHub Actions the test FAILS instead of skipping. On a developer machine without htslib it skips.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock

import build_offline_bundle as builder
import config
from pipeline import offline_bundle
from pipeline.offline_bundle import OfflineDataError
from pipeline.vcf_parser import Variant

GEPER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILDER = os.path.join(GEPER_DIR, "build_offline_bundle.py")
BGZIP = shutil.which("bgzip")
TABIX = shutil.which("tabix")

# 200 bases of chromosome 1, 60 per line, as Ensembl writes it.
CHR1 = ("ACGTTGCA" * 25)[:200]

VS_HEADER = [
    "#AlleleID", "Type", "Name", "GeneID", "GeneSymbol", "HGNC_ID", "ClinicalSignificance", "ClinSigSimple", "LastEvaluated",
    "RS# (dbSNP)", "nsv/esv (dbVar)", "RCVaccession", "PhenotypeIDS", "PhenotypeList", "Origin", "OriginSimple", "Assembly",
    "ChromosomeAccession", "Chromosome", "Start", "Stop", "ReferenceAllele", "AlternateAllele", "Cytogenetic", "ReviewStatus",
    "NumberSubmitters", "Guidelines", "TestedInGTR", "OtherIDs", "SubmitterCategories", "VariationID", "PositionVCF",
    "ReferenceAlleleVCF", "AlternateAlleleVCF",
]


def _vs_row(**values) -> str:
    row = {name: "-" for name in VS_HEADER}
    row.update(values)
    return "\t".join(row[name] for name in VS_HEADER)


def _variant(chrom="1", pos=10, ref="G", alt="A") -> Variant:
    return Variant(chrom=chrom, pos=pos, variant_id=".", ref=ref, alt=alt, qual=None, filter_status=None)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, BUILDER, *args], cwd=GEPER_DIR, capture_output=True, text=True, timeout=120)


def _ok(*args: str) -> str:
    done = _run(*args)
    assert done.returncode == 0, f"build_offline_bundle.py {args[0]} failed:\n{done.stdout}\n{done.stderr}"
    return done.stdout


def _bgzip(path: str) -> str:
    subprocess.run([BGZIP, "-f", path], check=True, timeout=60)
    return path + ".gz"


@contextmanager
def _offline(bundle_dir: str):
    settings = dataclasses.replace(config.CONFIG.offline, ENABLED=True, BUNDLE_DIR=bundle_dir, TABIX_BINARY=TABIX)
    patched = dataclasses.replace(config.CONFIG, offline=settings)
    offline_bundle.reset_bundle()
    with (
        mock.patch("pipeline.offline_bundle.CONFIG", patched),
        mock.patch("pipeline.provenance.CONFIG", patched),
        mock.patch("utils.service_health.CONFIG", patched),
    ):
        try:
            yield
        finally:
            offline_bundle.reset_bundle()


@unittest.skipIf(sys.platform == "win32", "htslib is not part of the Windows setup")
class TestBundleFromRealFormats(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (BGZIP and TABIX):
            if os.environ.get("GITHUB_ACTIONS") == "true":
                raise AssertionError("bgzip/tabix are missing in CI; the geper-tests job installs htslib, so this must run there")
            raise unittest.SkipTest("bgzip and tabix (htslib) are not installed")
        cls._tmp = tempfile.TemporaryDirectory()
        root = cls._tmp.name
        cls.bundle = os.path.join(root, "bundle")
        inputs = os.path.join(root, "inputs")
        os.makedirs(inputs)
        recent = (_dt.date.today() - _dt.timedelta(days=5)).isoformat()

        # 1. reference: uncompressed FASTA, 60 bases a line
        fasta = os.path.join(inputs, "Homo_sapiens.GRCh38.dna.primary_assembly.fa")
        with open(fasta, "w", encoding="utf-8") as handle:
            handle.write(">1 dna:chromosome chromosome:GRCh38:1:1:200:1 REF\n")
            for i in range(0, len(CHR1), 60):
                handle.write(CHR1[i : i + 60] + "\n")
        cls.out_reference = _ok("reference", "--bundle", cls.bundle, "--build", "GRCh38", "--fasta", fasta,
                                "--release", "GRCh38 sample", "--release-date", "2024-10-01")

        # 2. ClinVar: gzipped variant_summary.txt.gz
        rows = [
            "\t".join(VS_HEADER),
            _vs_row(**{"Type": "single nucleotide variant", "Name": "NM_TEST.1(TEST):c.1G>A",
                               "ClinicalSignificance": "Likely pathogenic", "LastEvaluated": "Mar 02, 2025", "RS# (dbSNP)": "111",
                               "Assembly": "GRCh38", "ChromosomeAccession": "NC_000001.11", "Chromosome": "1", "Start": "10",
                               "ReviewStatus": "criteria provided, single submitter", "VariationID": "7001",
                               "PositionVCF": "10", "ReferenceAlleleVCF": "G", "AlternateAlleleVCF": "A"}),
        ]
        vs = os.path.join(inputs, "variant_summary.txt.gz")
        with gzip.open(vs, "wt", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
        _ok("clinvar", "--bundle", cls.bundle, "--variant-summary", vs, "--release-date", recent)

        # 3. dbSNP: bgzipped VCF with RefSeq contig names, indexed by the real tabix
        dbsnp = os.path.join(inputs, "GCF_000001405.40")
        with open(dbsnp, "w", encoding="utf-8") as handle:
            handle.write("##fileformat=VCFv4.2\n##contig=<ID=NC_000001.11>\n")
            handle.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
            handle.write("NC_000001.11\t10\trs111\tG\tA,T\t.\t.\tRS=111\n")
            handle.write("NC_000001.11\t10\trs222\tG\tC\t.\t.\tRS=222\n")
            handle.write("NC_000001.11\t50\trs333\tA\tG\t.\t.\tRS=333\n")
        dbsnp_gz = _bgzip(dbsnp)
        subprocess.run([TABIX, "-f", "-p", "vcf", dbsnp_gz], check=True, timeout=60)
        _ok("dbsnp", "--bundle", cls.bundle, "--vcf", dbsnp_gz, "--tbi", dbsnp_gz + ".tbi",
            "--release", "dbSNP sample", "--release-date", recent)

        # 4. 1000 Genomes SAS: bgzipped phase 3 VCF and the sample panel
        panel = os.path.join(inputs, "integrated_call_samples_v3.20130502.ALL.panel")
        with open(panel, "w", encoding="utf-8") as handle:
            handle.write("sample\tpop\tsuper_pop\tgender\t\t\nS1\tGIH\tSAS\tmale\nS2\tPJL\tSAS\tfemale\nS3\tGBR\tEUR\tmale\n")
        phase3 = os.path.join(inputs, "ALL.chr1.phase3_shapeit2_mvncall_integrated_v5b.20130502.genotypes.vcf")
        with open(phase3, "w", encoding="utf-8") as handle:
            handle.write("##fileformat=VCFv4.1\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\tS3\n")
            handle.write("1\t1010\trs111\tG\tA\t100\tPASS\tAC=5;AN=6\tGT\t0|1\t1|1\t1|1\n")
        phase3_gz = _bgzip(phase3)
        _ok("sas", "--bundle", cls.bundle, "--build", "GRCh37", "--panel", panel, "--vcf", phase3_gz)

        # 5. functional evidence comes from two web services, so it is added the way the builder records it, without the fetch
        for source in ("clingen_erepo", "mavedb"):
            path = os.path.join(builder._source_dir(cls.bundle, source), f"{source}.sqlite")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE gene_index (gene TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            conn.execute("INSERT INTO gene_index VALUES (?, ?)", ("TEST", json.dumps({})))
            conn.commit()
            conn.close()
            builder.set_source(cls.bundle, source, release=f"{source} sample", release_date=recent,
                               files={f"{source}.sqlite": path}, extra={"genes": ["TEST"]})

    @classmethod
    def tearDownClass(cls) -> None:
        offline_bundle.reset_bundle()
        cls._tmp.cleanup()

    def test_verify_passes_on_the_built_bundle(self):
        out = _ok("verify", "--bundle", self.bundle)
        self.assertIn("bundle verified", out)

    def test_verify_fails_when_a_file_changes(self):
        copy = os.path.join(self._tmp.name, "changed-bundle")
        shutil.copytree(self.bundle, copy)
        target = os.path.join(copy, "dbsnp", "GRCh38.vcf.gz.tbi")
        self.assertTrue(os.path.isfile(target), os.listdir(os.path.join(copy, "dbsnp")))
        with open(target, "ab") as handle:
            handle.write(b"x")
        done = _run("verify", "--bundle", copy)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("CHANGED", done.stdout)

    def test_reference_reads_back_across_line_breaks(self):
        with _offline(self.bundle):
            fasta, _ = offline_bundle.reference_fasta("GRCh38")
            self.assertEqual(fasta.fetch("1", 55, 70), CHR1[54:70])
            self.assertEqual(fasta.fetch("1", 1, 200), CHR1)

    def test_clinvar_from_the_gzipped_summary(self):
        from database.clinvar_client import ClinVarClient

        client = ClinVarClient()
        with _offline(self.bundle), mock.patch.object(client, "_esearch", side_effect=AssertionError("went online")):
            result = client.query_variant(_variant(), assembly="GRCh38")
        self.assertEqual([r["accession"] for r in result["matched_records"]], ["VCV000007001"])

    def test_dbsnp_through_the_real_tabix(self):
        from database.dbsnp_client import DbSNPClient

        with _offline(self.bundle):
            hit = DbSNPClient().lookup_variant(_variant(alt="T"), assembly="GRCh38")
            miss = DbSNPClient().lookup_variant(_variant(pos=11, alt="T"), assembly="GRCh38")
        self.assertTrue(hit["found"])
        self.assertEqual(hit["rsid"], "rs111")
        self.assertEqual(hit["source"], "offline_bundle")
        self.assertFalse(miss["found"])

    def test_dbsnp_with_a_missing_index_is_an_error_not_a_miss(self):
        from database.dbsnp_client import DbSNPClient

        copy = os.path.join(self._tmp.name, "no-index-bundle")
        shutil.copytree(self.bundle, copy)
        os.remove(os.path.join(copy, "dbsnp", "GRCh38.vcf.gz.tbi"))
        with _offline(copy):
            with self.assertRaises(OfflineDataError):
                DbSNPClient().lookup_variant(_variant(alt="T"), assembly="GRCh38")

    def test_sas_counts_from_the_bgzipped_phase3_vcf(self):
        from annotation import thousand_genomes_sas as sas

        with _offline(self.bundle):
            rsid = sas._resolve_rsid("1", 1010, "G", "A", "GRCh37")
            freqs = sas._fetch_population_frequencies(rsid, "A")
        self.assertEqual(rsid, "rs111")
        self.assertEqual(freqs["SAS"], {"af": 0.75, "ac": 3, "an": 4})
        self.assertNotIn("GBR", freqs)
