"""geper/engines/sample_qc: configuration validation and streaming VCF reading (gzip, malformed lines, naming). SYNTHETIC data."""

from __future__ import annotations

import gzip
import pathlib

import pytest

from engines.sample_qc import config as qc_config
from engines.sample_qc import vcf as qc_vcf
from engines.sample_qc.config import ConfigError, SampleQcConfig
from engines.sample_qc.metrics import VariantStats
from tests.test_engine_sample_qc_support import FIXTURES, FULL_CFG, TEST_SOURCE, full_cfg, sv

# ── configuration ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_full_config_round_trips() -> None:
    cfg = SampleQcConfig.from_mapping(FULL_CFG)
    assert SampleQcConfig.from_mapping(cfg.to_mapping()).to_mapping() == cfg.to_mapping()
    assert cfg.metric("titv_ratio") is not None and cfg.metric("titv_ratio").required is True  # type: ignore[union-attr]
    assert cfg.filter_policy == "pass_only"


def test_empty_metrics_is_allowed_and_nothing_is_configured() -> None:
    cfg = SampleQcConfig.from_mapping({"metrics": {}})
    assert all(cfg.metric(n) is None for n in qc_config.METRIC_NAMES)


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ({"metrics": {}, "extra": 1}, "unknown top-level"),
        ({"metrics": {"titv": {"threshold_source": "x"}}}, "unknown metric"),
        ({"metrics": {"titv_ratio": {"min": 2.0, "threshold_source": "x", "mn": 1}}}, "unknown keys"),
        ({"metrics": {"titv_ratio": {"min": 2.0}}}, "threshold_source"),
        ({"metrics": {"titv_ratio": {"min": 2.0, "threshold_source": " "}}}, "threshold_source"),
        ({"metrics": {"titv_ratio": {"min": 2.5, "max": 2.0, "threshold_source": "x"}}}, "min must be <= max"),
        ({"metrics": {"titv_ratio": {"min": "2", "threshold_source": "x"}}}, "number"),
        ({"metrics": {"titv_ratio": {"min": float("nan"), "threshold_source": "x"}}}, "finite"),
        ({"metrics": {"titv_ratio": {"min": True, "threshold_source": "x"}}}, "number"),
        ({"metrics": {"titv_ratio": {"min_sites": 1.5, "threshold_source": "x"}}}, "integer"),
        ({"metrics": {"titv_ratio": {"required": "yes", "threshold_source": "x"}}}, "required"),
        ({"metrics": {"contamination": {"max": 0.02, "threshold_source": "x"}}}, "min_sites is required"),
        ({"metrics": {"contamination": {"max": 2.0, "min_sites": 1, "threshold_source": "x"}}}, "[0, 1]"),
        (
            {"metrics": {"fingerprint": {"min_sites": 5, "absent_site_policy": "guess", "threshold_source": "x"}}},
            "one of",
        ),
        ({"metrics": {"genetic_sex": {"x_het_min_xx": 0.3, "threshold_source": "x"}}}, "configured together"),
        (
            {"metrics": {"genetic_sex": {"x_het_min_xx": 0.1, "x_het_max_xy": 0.3, "threshold_source": "x"}}},
            "must be <",
        ),
        (
            {"metrics": {"genetic_sex": {"x_het_min_xx": 0.3, "x_het_max_xy": 0.1, "threshold_source": "x"}}},
            "min_x_sites",
        ),
        (
            {"metrics": {"genetic_sex": {"y_ratio_min_xy": 0.2, "y_ratio_max_xx": 0.05, "threshold_source": "x"}}},
            "min_autosomal_reads",
        ),
        ({"metrics": {}, "vcf": {"filter_policy": "anything"}}, "filter_policy"),
        ({"metrics": {}, "vcf": {"other": 1}}, "unknown keys"),
        ({"metrics": []}, "mapping"),
        ([], "mapping"),
    ],
)
def test_invalid_config_is_refused(raw: object, fragment: str) -> None:
    with pytest.raises(ConfigError) as exc:
        SampleQcConfig.from_mapping(raw)
    assert fragment in str(exc.value)


def test_metric_lookup_rejects_unknown_names() -> None:
    with pytest.raises(KeyError):
        SampleQcConfig.from_mapping(full_cfg()).metric("nonsense")


def test_config_records_threshold_source() -> None:
    cfg = SampleQcConfig.from_mapping(full_cfg())
    assert all(m.threshold_source == TEST_SOURCE for m in cfg.metrics.values())


# ── genotype parsing ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "gt, kind",
    [
        ("0/0", qc_vcf.HOM_REF),
        ("0|0", qc_vcf.HOM_REF),
        ("0/1", qc_vcf.HET),
        ("1|0", qc_vcf.HET),
        ("1/1", qc_vcf.HOM_ALT),
        ("./.", qc_vcf.MISSING),
        (".", qc_vcf.MISSING),
        ("", qc_vcf.MISSING),
        ("0/.", qc_vcf.MISSING),
        ("1", qc_vcf.HAPLOID),
        ("0/2", qc_vcf.OTHER),
        ("0/1/1", qc_vcf.OTHER),
        ("A/B", qc_vcf.UNPARSEABLE),
        ("x", qc_vcf.UNPARSEABLE),
    ],
)
def test_classify_gt(gt: str, kind: str) -> None:
    assert qc_vcf.classify_gt(gt) == kind


@pytest.mark.parametrize(
    "ref, alt, vtype",
    [
        ("A", "G", qc_vcf.SNV),
        ("a", "g", qc_vcf.SNV),
        ("A", "AT", qc_vcf.INDEL),
        ("AT", "A", qc_vcf.INDEL),
        ("A", "G,T", qc_vcf.MULTIALLELIC),
        ("A", "<DEL>", qc_vcf.OTHER_TYPE),
        ("AC", "GT", qc_vcf.OTHER_TYPE),
        ("A", ".", qc_vcf.NO_ALT),
        ("N", "A", qc_vcf.OTHER_TYPE),
    ],
)
def test_variant_type(ref: str, alt: str, vtype: str) -> None:
    assert qc_vcf.variant_type(ref, alt) == vtype


def test_info_value() -> None:
    assert qc_vcf.info_value("DP=3;AF=0.25;DB", "AF") == "0.25"
    assert qc_vcf.info_value("DP=3;AF=0.25;DB", "DB") == ""
    assert qc_vcf.info_value("DP=3", "AF") is None
    assert qc_vcf.info_value(".", "AF") is None


# ── streaming reader ───────────────────────────────────────────────────────────────────────────────────────────────────────


def _stats(path: str, assembly: str = "GRCh38") -> VariantStats:
    st = VariantStats()
    qc_vcf.scan(path, assembly=assembly, filter_policy="pass_only", consumers=[st])
    return st


def test_gzip_and_plain_inputs_give_identical_counts(tmp_path: pathlib.Path) -> None:
    v = sv.single_sample(n_auto=2000, n_x=100, n_par=20, seed=5)
    plain = _stats(sv.write_vcf(str(tmp_path / "a.vcf"), v))
    gz = _stats(sv.write_vcf(str(tmp_path / "a.vcf.gz"), v))
    assert plain.__dict__ == gz.__dict__
    assert plain.snv > 1000


def test_bare_chromosome_names_are_read(tmp_path: pathlib.Path) -> None:
    v = sv.single_sample(n_auto=500, n_x=10, n_par=5, seed=5)
    a = _stats(sv.write_vcf(str(tmp_path / "chr.vcf"), v, prefix="chr"))
    b = _stats(sv.write_vcf(str(tmp_path / "bare.vcf"), v, prefix=""))
    assert a.__dict__ == b.__dict__


def test_malformed_record_is_refused_with_line_number() -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(str(FIXTURES / "malformed_short_record.vcf"))
    assert exc.value.reasons[0].startswith("vcf_record_malformed:malformed_short_record.vcf:line6")


def _write(path: pathlib.Path, body: str, samples: str = "S1") -> str:
    head = (
        "##fileformat=VCFv4.2\n##SYNTHETIC=test\n##contig=<ID=chr1,length=248956422>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{samples}\n"
    )
    path.write_text(head + body, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    "line, code",
    [
        ("chr1\tX\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n", "vcf_position_invalid"),
        ("chr1\t0\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n", "vcf_position_invalid"),
        ("chr1\t10\t.\t\tG\t50\tPASS\t.\tGT\t0/1\n", "vcf_ref_invalid"),
        ("chr1\t10\t.\tA*\tG\t50\tPASS\t.\tGT\t0/1\n", "vcf_ref_invalid"),
        ("chr1\t10\t.\tA\t\t50\tPASS\t.\tGT\t0/1\n", "vcf_alt_empty"),
        ("chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\n", "vcf_record_malformed"),
        ("1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\nchr1\t20\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n", "chromosome_naming_mixed"),
    ],
)
def test_structurally_malformed_lines_refuse(tmp_path: pathlib.Path, line: str, code: str) -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(_write(tmp_path / "m.vcf", line))
    assert exc.value.reasons[0].startswith(code)


def test_unparseable_genotypes_are_counted_not_skipped(tmp_path: pathlib.Path) -> None:
    body = "".join(
        [
            "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
            "chr1\t20\t.\tA\tG\t50\tPASS\t.\tGT\tA/B\n",
            "chr1\t30\t.\tA\tG\t50\tPASS\t.\tGT\t1\n",
            "chr1\t40\t.\tA\tG\t50\tPASS\t.\tGT\t./.\n",
            "chr1\t50\t.\tA\tG\t50\tLowQual\t.\tGT\t0/1\n",
            "chr1\t60\t.\tA\tG,T\t50\tPASS\t.\tGT\t1/2\n",
        ]
    )
    st = _stats(_write(tmp_path / "g.vcf", body))
    assert st.snv == 1
    assert st.exclusions() == {
        "records_failing_filter_policy": 1,
        "multiallelic_records": 1,
        "gt_missing": 1,
        "gt_haploid": 1,
        "gt_other_ploidy_or_allele": 0,
        "gt_unparseable": 1,
    }


def test_filter_policy_pass_or_missing_accepts_dot(tmp_path: pathlib.Path) -> None:
    p = _write(tmp_path / "d.vcf", "chr1\t10\t.\tA\tG\t50\t.\t.\tGT\t0/1\n")
    st = VariantStats()
    qc_vcf.scan(p, assembly="GRCh38", filter_policy="pass_only", consumers=[st])
    assert st.snv == 0 and st.filtered_records == 1
    st = VariantStats()
    qc_vcf.scan(p, assembly="GRCh38", filter_policy="pass_or_missing", consumers=[st])
    assert st.snv == 1


def test_header_contradicting_assembly_is_refused(tmp_path: pathlib.Path) -> None:
    p = sv.write_vcf(str(tmp_path / "a.vcf"), sv.single_sample(n_auto=20, n_x=2, n_par=2), assembly="GRCh37")
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(p, assembly="GRCh38")
    assert any(r.startswith("contig_length_contradicts_GRCh38") for r in exc.value.reasons)


def test_missing_header_is_refused(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "nohead.vcf"
    p.write_text("chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n", encoding="utf-8")
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(str(p))
    assert exc.value.reasons == ["vcf_header_missing"]


def test_gzip_without_suffix_and_truncated_gzip_are_refused(tmp_path: pathlib.Path) -> None:
    src = sv.write_vcf(str(tmp_path / "a.vcf.gz"), sv.single_sample(n_auto=3000, n_x=10, n_par=5))
    data = pathlib.Path(src).read_bytes()
    nosuffix = tmp_path / "a.vcf"
    nosuffix.write_bytes(data)
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(str(nosuffix))
    assert exc.value.reasons[0].startswith("gzip_file_without_gz_suffix")
    trunc = tmp_path / "t.vcf.gz"
    trunc.write_bytes(data[: len(data) // 2])
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        _stats(str(trunc))
    assert exc.value.reasons[0].startswith("vcf_unreadable")


def test_unknown_sample_and_filter_policy_are_refused(tmp_path: pathlib.Path) -> None:
    p = _write(tmp_path / "s.vcf", "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n")
    with pytest.raises(qc_vcf.SampleQcRefusal):
        qc_vcf.scan(p, assembly="GRCh38", filter_policy="pass_only", consumers=[], samples=["NOPE"])
    with pytest.raises(qc_vcf.SampleQcRefusal):
        qc_vcf.scan(p, assembly="GRCh38", filter_policy="all", consumers=[])


def test_crlf_lines_are_read(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "crlf.vcf.gz"
    head = "##fileformat=VCFv4.2\r\n##SYNTHETIC=test\r\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\r\n"
    with gzip.open(p, "wt", encoding="utf-8", newline="") as fh:
        fh.write(head + "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\r\n")
    st = _stats(str(p))
    assert st.snv == 1 and st.het == 1
