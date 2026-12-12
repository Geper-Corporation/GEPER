"""
Offline mode (GEPER_OFFLINE_MODE): the dated local data bundle and the six lookups that read it.

Each test builds a tiny bundle with `build_offline_bundle.py`'s own functions (so the builder and the readers are
tested against each other), then runs the real clients with offline mode switched on. dbSNP is read through a small
stand-in for `tabix` so the test needs no htslib.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import sqlite3
import stat
import sys
import tempfile
import textwrap
import unittest
from contextlib import contextmanager
from unittest import mock

import build_offline_bundle as builder
import config
from pipeline import offline_bundle
from pipeline.offline_bundle import OfflineBundle, OfflineDataError
from pipeline.vcf_parser import Variant

TODAY = _dt.date.today()
RECENT = (TODAY - _dt.timedelta(days=10)).isoformat()
OLD = (TODAY - _dt.timedelta(days=400)).isoformat()

# 120 bases of chromosome 1, 50 per line.
CHR1 = ("ACGT" * 30)[:120]

VARIANT_SUMMARY_HEADER = [
    "#AlleleID",
    "Type",
    "Name",
    "GeneID",
    "GeneSymbol",
    "HGNC_ID",
    "ClinicalSignificance",
    "ClinSigSimple",
    "LastEvaluated",
    "RS# (dbSNP)",
    "nsv/esv (dbVar)",
    "RCVaccession",
    "PhenotypeIDS",
    "PhenotypeList",
    "Origin",
    "OriginSimple",
    "Assembly",
    "ChromosomeAccession",
    "Chromosome",
    "Start",
    "Stop",
    "ReferenceAllele",
    "AlternateAllele",
    "Cytogenetic",
    "ReviewStatus",
    "NumberSubmitters",
    "Guidelines",
    "TestedInGTR",
    "OtherIDs",
    "SubmitterCategories",
    "VariationID",
    "PositionVCF",
    "ReferenceAlleleVCF",
    "AlternateAlleleVCF",
]


def _vs_row(**values):
    row = {name: "-" for name in VARIANT_SUMMARY_HEADER}
    row.update(values)
    return "\t".join(row[name] for name in VARIANT_SUMMARY_HEADER)


def _variant(chrom="1", pos=10, ref="G", alt="A") -> Variant:
    return Variant(chrom=chrom, pos=pos, variant_id=".", ref=ref, alt=alt, qual=None, filter_status=None)


def _write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


class BundleFixture:
    """A small bundle with every source, built in a temporary directory."""

    def __init__(self, root: str, clinvar_date: str = RECENT) -> None:
        self.root = root
        self.bundle = os.path.join(root, "bundle")
        self.inputs = os.path.join(root, "inputs")
        os.makedirs(self.inputs)
        os.makedirs(self.bundle)

        fasta = _write(
            os.path.join(self.inputs, "ref.fa"),
            ">1 test chromosome\n" + CHR1[:50] + "\n" + CHR1[50:100] + "\n" + CHR1[100:] + "\n>MT\nGATTACA\n",
        )
        builder.main(
            [
                "reference",
                "--bundle",
                self.bundle,
                "--build",
                "GRCh38",
                "--fasta",
                fasta,
                "--release",
                "test GRCh38",
                "--release-date",
                "2013-12-17",
            ]
        )

        summary = (
            "\n".join(
                [
                    "\t".join(VARIANT_SUMMARY_HEADER),
                    _vs_row(
                        **{
                            "Type": "single nucleotide variant",
                            "Name": "NM_TEST.1(TEST):c.1G>A",
                            "ClinicalSignificance": "Pathogenic",
                            "LastEvaluated": "Jun 11, 2024",
                            "RS# (dbSNP)": "111",
                            "PhenotypeList": "Test syndrome|not provided",
                            "Assembly": "GRCh38",
                            "ChromosomeAccession": "NC_000001.11",
                            "Chromosome": "1",
                            "Start": "10",
                            "ReviewStatus": "reviewed by expert panel",
                            "VariationID": "5001",
                            "PositionVCF": "10",
                            "ReferenceAlleleVCF": "G",
                            "AlternateAlleleVCF": "A",
                        }
                    ),
                    _vs_row(
                        **{
                            "Type": "single nucleotide variant",
                            "Name": "NM_TEST.1(TEST):c.1G>A",
                            "ClinicalSignificance": "Pathogenic",
                            "LastEvaluated": "Jun 11, 2024",
                            "RS# (dbSNP)": "111",
                            "Assembly": "GRCh37",
                            "ChromosomeAccession": "NC_000001.10",
                            "Chromosome": "1",
                            "Start": "1010",
                            "ReviewStatus": "reviewed by expert panel",
                            "VariationID": "5001",
                            "PositionVCF": "1010",
                            "ReferenceAlleleVCF": "G",
                            "AlternateAlleleVCF": "A",
                        }
                    ),
                    _vs_row(
                        **{
                            "Type": "Haplotype",
                            "Name": "haplotype",
                            "ClinicalSignificance": "drug response",
                            "Assembly": "GRCh38",
                            "ChromosomeAccession": "NC_000001.11",
                            "Chromosome": "1",
                            "Start": "10",
                            "ReviewStatus": "practice guideline",
                            "VariationID": "5002",
                        }
                    ),
                ]
            )
            + "\n"
        )
        vs = _write(os.path.join(self.inputs, "variant_summary.txt"), summary)
        builder.main(["clinvar", "--bundle", self.bundle, "--variant-summary", vs, "--release-date", clinvar_date])

        # dbSNP: a plain tab file read by a stand-in `tabix` (the bundle only checks that both files exist).
        dbsnp_rows = _write(
            os.path.join(self.inputs, "dbsnp.tsv"),
            "NC_000001.11\t10\trs111\tG\tA,T\nNC_000001.11\t10\trs222\tG\tC\nNC_000001.11\t50\trs333\tA\tG\n",
        )
        tbi = _write(os.path.join(self.inputs, "dbsnp.tsv.tbi"), "index")
        builder.main(
            [
                "dbsnp",
                "--bundle",
                self.bundle,
                "--vcf",
                dbsnp_rows,
                "--tbi",
                tbi,
                "--release",
                "dbSNP build 157",
                "--release-date",
                RECENT,
            ]
        )
        self.fake_tabix = _write(
            os.path.join(root, "fake_tabix.py"),
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import sys
                path, region = sys.argv[1], sys.argv[2]
                contig, span = region.split(":")
                lo, hi = (int(x) for x in span.split("-"))
                for line in open(path):
                    parts = line.rstrip("\\n").split("\\t")
                    if parts[0] == contig and lo <= int(parts[1]) <= hi:
                        print("\\t".join(parts))
                """
            ),
        )
        os.chmod(self.fake_tabix, os.stat(self.fake_tabix).st_mode | stat.S_IEXEC)

        panel = _write(
            os.path.join(self.inputs, "panel.tsv"),
            "sample\tpop\tsuper_pop\tgender\nS1\tGIH\tSAS\tmale\nS2\tPJL\tSAS\tfemale\nS3\tGBR\tEUR\tmale\n",
        )
        vcf = _write(
            os.path.join(self.inputs, "sas.vcf"),
            "##fileformat=VCFv4.1\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\tS3\n"
            "1\t1010\trs111\tG\tA\t.\tPASS\t.\tGT\t0|1\t1|1\t1|1\n",
        )
        builder.main(["sas", "--bundle", self.bundle, "--build", "GRCh37", "--panel", panel, "--vcf", vcf])

        for source, payload in (
            (
                "clingen_erepo",
                {
                    "NC_000001.11:g.10G>A": [
                        {
                            "source": "clingen_erepo",
                            "call": "PS3",
                            "strength": "strong",
                            "matched_hgvs": "NC_000001.11:g.10G>A",
                            "expert_panel": "Test VCEP",
                        }
                    ]
                },
            ),
            (
                "mavedb",
                {
                    "c.1G>A": {
                        "source": "mavedb",
                        "call": "BS3",
                        "strength": "supporting",
                        "matched_hgvs": "c.1G>A",
                        "score_set_urn": "urn:mavedb:00000001-a-1",
                    }
                },
            ),
        ):
            path = os.path.join(builder._source_dir(self.bundle, source), f"{source}.sqlite")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE gene_index (gene TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            conn.execute("INSERT INTO gene_index VALUES (?, ?)", ("TEST", json.dumps(payload)))
            conn.commit()
            conn.close()
            builder.set_source(
                self.bundle,
                source,
                release=f"{source} snapshot",
                release_date=RECENT,
                files={f"{source}.sqlite": path},
                extra={"genes": ["TEST"]},
            )


@contextmanager
def offline_on(bundle_dir: str, **overrides):
    settings = dataclasses.replace(config.CONFIG.offline, ENABLED=True, BUNDLE_DIR=bundle_dir, **overrides)
    patched = dataclasses.replace(config.CONFIG, offline=settings)
    offline_bundle.reset_bundle()
    with (
        mock.patch("pipeline.offline_bundle.CONFIG", patched),
        mock.patch("pipeline.provenance.CONFIG", patched),
        mock.patch("utils.service_health.CONFIG", patched),
    ):
        try:
            yield patched
        finally:
            offline_bundle.reset_bundle()


class OfflineBundleTestBase(unittest.TestCase):
    clinvar_date = RECENT

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fx = BundleFixture(self._tmp.name, clinvar_date=self.clinvar_date)

    def tearDown(self) -> None:
        offline_bundle.reset_bundle()
        self._tmp.cleanup()

    def offline(self, **overrides):
        overrides.setdefault("TABIX_BINARY", self.fx.fake_tabix)
        return offline_on(self.fx.bundle, **overrides)


class TestOffByDefault(unittest.TestCase):
    def test_offline_mode_is_off_by_default(self):
        self.assertFalse(config.CONFIG.offline.ENABLED)
        self.assertFalse(offline_bundle.offline_enabled())

    def test_online_clinvar_path_still_searches_ncbi(self):
        from database.clinvar_client import ClinVarClient

        client = ClinVarClient()
        with mock.patch.object(client, "_esearch", return_value=[]) as esearch:
            client.query_variant(_variant())
        self.assertTrue(esearch.called)

    def test_online_service_checks_unchanged(self):
        from utils.service_health import default_service_checks

        names = [c.name for c in default_service_checks()]
        self.assertIn("ClinVar", names)
        self.assertIn("dbSNP", names)


class TestManifest(OfflineBundleTestBase):
    def bundle(self, **kw):
        return OfflineBundle(
            self.fx.bundle, max_age_days=kw.pop("max_age_days", 45), stale_policy=kw.pop("stale_policy", "refuse"), **kw
        )

    def test_every_source_is_listed_with_release_date_and_hash(self):
        manifest = builder.load_manifest(self.fx.bundle)
        self.assertEqual(set(manifest["sources"]), set(offline_bundle.SOURCES))
        for entry in manifest["sources"].values():
            self.assertTrue(entry["release"])
            _dt.date.fromisoformat(entry["release_date"])
            for spec in entry["files"].values():
                self.assertEqual(len(spec["sha256"]), 64)

    def test_missing_bundle_dir_is_refused(self):
        with self.assertRaises(OfflineDataError):
            OfflineBundle("", max_age_days=45, stale_policy="refuse")
        with self.assertRaises(OfflineDataError):
            OfflineBundle(os.path.join(self.fx.root, "nowhere"), max_age_days=45, stale_policy="refuse")

    def test_missing_source_is_refused(self):
        manifest = builder.load_manifest(self.fx.bundle)
        del manifest["sources"]["clinvar"]
        builder.save_manifest(self.fx.bundle, manifest)
        with self.assertRaisesRegex(OfflineDataError, "no ClinVar copy"):
            self.bundle().source("clinvar")

    def test_missing_file_is_refused(self):
        os.remove(os.path.join(self.fx.bundle, "clinvar", "clinvar.sqlite"))
        with self.assertRaisesRegex(OfflineDataError, "missing"):
            self.bundle().source("clinvar")

    def test_path_outside_bundle_is_refused(self):
        manifest = builder.load_manifest(self.fx.bundle)
        manifest["sources"]["clinvar"]["files"]["clinvar.sqlite"]["path"] = "../inputs/variant_summary.txt"
        builder.save_manifest(self.fx.bundle, manifest)
        with self.assertRaisesRegex(OfflineDataError, "outside the bundle"):
            self.bundle().source("clinvar")

    def test_future_release_date_is_refused(self):
        bundle = self.bundle(today=TODAY - _dt.timedelta(days=30))
        with self.assertRaisesRegex(OfflineDataError, "after today"):
            bundle.source("clinvar")

    def test_reference_has_no_age_limit(self):
        entry = self.bundle(max_age_days=1).source("reference")
        self.assertEqual(entry.release_date.isoformat(), "2013-12-17")
        self.assertFalse(entry.stale)

    def test_verify_passes_then_catches_a_changed_file(self):
        builder.main(["verify", "--bundle", self.fx.bundle])
        with open(os.path.join(self.fx.bundle, "clinvar", "clinvar.sqlite"), "ab") as handle:
            handle.write(b"x")
        with self.assertRaises(SystemExit):
            builder.main(["verify", "--bundle", self.fx.bundle])


class TestStaleCopies(OfflineBundleTestBase):
    clinvar_date = OLD

    def test_refuse_policy_stops_with_the_reason(self):
        from database.clinvar_client import ClinVarClient

        with self.offline():
            with self.assertRaisesRegex(OfflineDataError, "older than the 45-day limit"):
                ClinVarClient().query_variant(_variant())

    def test_warn_policy_uses_the_copy_and_records_it(self):
        from database.clinvar_client import ClinVarClient
        from pipeline import provenance

        provenance.reset_stale_fallbacks()
        with self.offline(STALE_POLICY="warn"):
            result = ClinVarClient().query_variant(_variant())
        self.assertTrue(result["matched_records"])
        fallbacks = provenance.get_stale_fallbacks()
        self.assertEqual([f["source"] for f in fallbacks], ["ClinVar (offline bundle)"])
        self.assertIn("older than the 45-day limit", fallbacks[0]["reason"])

    def test_provenance_marks_stale_and_unusable_copies(self):
        from pipeline import provenance

        with self.offline():
            collector = provenance.RunProvenanceCollector()
            offline_bundle.capture_offline_provenance(collector)
            clinvar = collector.get("ClinVar")
        self.assertIs(clinvar.status, provenance.VersionStatus.UNKNOWN)
        self.assertIn("older than the 45-day limit", clinvar.notes)


class TestOfflineLookups(OfflineBundleTestBase):
    def test_reference_sequence_comes_from_the_fasta(self):
        from pipeline.sequence_context import SequenceContextGenerator

        with self.offline(), mock.patch("pipeline.sequence_context.requests") as requests_mod:
            generator = SequenceContextGenerator(assembly="GRCh38")
            self.assertEqual(generator._fetch_region("chr1", 48, 53), CHR1[47:53])
            self.assertEqual(generator._fetch_region("1", 1, 120), CHR1)
            self.assertEqual(generator._fetch_region("chrM", 2, 4), "ATT")
        # The constructor makes a Session; nothing may be requested through it or the module.
        self.assertEqual([c for c in requests_mod.mock_calls if c[0] != "Session"], [])
        self.assertEqual(requests_mod.Session.return_value.mock_calls, [])

    def test_reference_region_outside_contig_is_refused(self):
        with self.offline():
            fasta, _ = offline_bundle.reference_fasta("GRCh38")
            with self.assertRaises(OfflineDataError):
                fasta.fetch("1", 100, 121)
            with self.assertRaisesRegex(OfflineDataError, "GRCh37"):
                offline_bundle.reference_fasta("GRCh37")

    def test_fai_matches_samtools_layout(self):
        with open(os.path.join(self.fx.bundle, "reference", "GRCh38.fa.fai")) as handle:
            lines = [line.split("\t") for line in handle.read().splitlines()]
        self.assertEqual(lines[0], ["1", "120", "19", "50", "51"])
        self.assertEqual(lines[1][:2], ["MT", "7"])

    def test_clinvar_matches_the_single_allele_record_only(self):
        from database.clinvar_client import ClinVarClient

        client = ClinVarClient()
        with self.offline(), mock.patch.object(client, "_esearch", side_effect=AssertionError("online")):
            result = client.query_variant(_variant(), rsid="rs111", assembly="GRCh38")
        matched = result["matched_records"]
        self.assertEqual([r["accession"] for r in matched], ["VCV000005001"])
        self.assertEqual(
            matched[0]["clinical_significance"]
            if "clinical_significance" in matched[0]
            else matched[0].get("classification"),
            "Pathogenic",
        )
        self.assertEqual(result["primary_record"]["accession"], "VCV000005001")

    def test_clinvar_grch37_query_matches_through_the_grch37_position(self):
        from database.clinvar_client import ClinVarClient

        with self.offline():
            result = ClinVarClient().query_variant(_variant(pos=1010), assembly="GRCh37")
        self.assertEqual([r["accession"] for r in result["matched_records"]], ["VCV000005001"])

    def test_clinvar_other_allele_is_not_matched(self):
        from database.clinvar_client import ClinVarClient

        with self.offline():
            result = ClinVarClient().query_variant(_variant(alt="T"), assembly="GRCh38")
        self.assertEqual(result["matched_records"], [])

    def test_dbsnp_matches_by_allele(self):
        from database.dbsnp_client import DbSNPClient

        with self.offline():
            result = DbSNPClient().lookup_variant(_variant(alt="T"), assembly="GRCh38")
        self.assertTrue(result["found"])
        self.assertEqual(result["rsid"], "rs111")
        self.assertEqual(result["source"], "offline_bundle")
        self.assertEqual(result["record_count"], 2)

    def test_dbsnp_grch37_is_refused_offline(self):
        from database.dbsnp_client import DbSNPClient

        with self.offline():
            with self.assertRaisesRegex(OfflineDataError, "GRCh37"):
                DbSNPClient().lookup_variant(_variant(), assembly="GRCh37")

    def test_dbsnp_broken_tabix_is_an_error_not_a_miss(self):
        from database.dbsnp_client import DbSNPClient

        with self.offline(TABIX_BINARY=os.path.join(self.fx.root, "no-such-tabix")):
            with self.assertRaisesRegex(OfflineDataError, "tabix"):
                DbSNPClient().lookup_variant(_variant(), assembly="GRCh38")

    def test_sas_frequencies_from_genotype_counts(self):
        from annotation import thousand_genomes_sas as sas

        with self.offline():
            rsid = sas._resolve_rsid("1", 1010, "G", "A", "GRCh37")
            freqs = sas._fetch_population_frequencies(rsid, "A")
        self.assertEqual(rsid, "rs111")
        self.assertEqual(freqs["SAS"], {"af": 0.75, "ac": 3, "an": 4})
        self.assertEqual(freqs["GIH"], {"af": 0.5, "ac": 1, "an": 2})
        self.assertEqual(freqs["PJL"], {"af": 1.0, "ac": 2, "an": 2})
        self.assertNotIn("GBR", freqs)

    def test_functional_evidence_from_bundle(self):
        from pipeline.functional_evidence.lookup import FunctionalEvidenceLookup

        with self.offline():
            lookup = FunctionalEvidenceLookup()
            self.assertIsNone(lookup.cache)
            found = lookup.query_variant("TEST", hgvs_g="NC_000001.11:g.10G>A")
            mavedb = lookup.query_variant("TEST", hgvs_g="NC_000001.11:g.99C>T", hgvs_c="c.1G>A")
            uncovered = lookup.query_variant("BRCA1", hgvs_g="NC_000017.11:g.1A>G", hgvs_c="c.1A>G")
        self.assertTrue(found["found"])
        self.assertEqual(found["records"][0]["expert_panel"], "Test VCEP")
        self.assertTrue(mavedb["found"])
        self.assertEqual(mavedb["records"][0]["score_set_urn"], "urn:mavedb:00000001-a-1")
        self.assertFalse(uncovered["found"])
        self.assertIn("does not cover gene BRCA1", uncovered["error"])

    def test_service_checks_skip_bundle_sources(self):
        from utils.service_health import default_service_checks

        with self.offline():
            names = [c.name for c in default_service_checks()]
        for name in ("ClinVar", "dbSNP", "ClinGen ERepo", "MaveDB"):
            self.assertNotIn(name, names)
        self.assertIn("Ensembl", names)

    def test_provenance_records_each_release(self):
        from pipeline import provenance

        with self.offline():
            collector = provenance.RunProvenanceCollector()
            offline_bundle.capture_offline_provenance(collector)
        clinvar = collector.get("ClinVar")
        self.assertIs(clinvar.status, provenance.VersionStatus.VERSION_KNOWN)
        self.assertEqual(clinvar.release_date, RECENT)
        self.assertEqual(len(clinvar.content_hash), 64)
        reference = collector.get(provenance.OFFLINE_SOURCE_REFERENCE)
        self.assertEqual(reference.version, "GRCh38: test GRCh38")
        self.assertIs(collector.get(provenance.OFFLINE_SOURCE_SAS).status, provenance.VersionStatus.VERSION_KNOWN)

    def test_offline_only_sources_absent_from_online_provenance(self):
        from pipeline import provenance

        collector = provenance.RunProvenanceCollector()
        self.assertIsNone(collector.get(provenance.OFFLINE_SOURCE_REFERENCE))
        self.assertEqual(len(collector.to_list()), len(provenance.KNOWN_SOURCES))


class TestBuilderPieces(unittest.TestCase):
    def test_clinvar_date_conversion(self):
        self.assertEqual(builder._clinvar_date("Jun 11, 2024"), "2024/06/11 00:00")
        self.assertIsNone(builder._clinvar_date("-"))

    def test_uneven_fasta_lines_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            fasta = _write(os.path.join(tmp, "x.fa"), ">1\nACGT\nAC\nACGT\n")
            with self.assertRaises(SystemExit):
                builder.write_fai(fasta, fasta + ".fai")


if __name__ == "__main__":
    unittest.main()
