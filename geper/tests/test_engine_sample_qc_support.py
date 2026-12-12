"""Shared helpers for the sample-QC engine tests (geper/engines/sample_qc), plus a check that every fixture is SYNTHETIC.

All thresholds below are TEST-ONLY values chosen for SYNTHETIC data; they are not laboratory-approved acceptance criteria.
"""

from __future__ import annotations

import copy
import importlib.util
import pathlib
import sys
from types import ModuleType
from typing import Any, Dict

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "engine_sample_qc"
TEST_SOURCE = "TEST-ONLY values in geper/tests/test_engine_sample_qc_support.py (not laboratory-approved)"


def _load_synthetic() -> ModuleType:
    name = "engine_sample_qc_synthetic_vcf"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, FIXTURES / "synthetic_vcf.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sv = _load_synthetic()

SEX_CFG: Dict[str, Any] = {
    "min_x_sites": 50,
    "x_het_min_xx": 0.3,
    "x_het_max_xy": 0.1,
    "y_ratio_max_xx": 0.05,
    "y_ratio_min_xy": 0.15,
    "x_ratio_max_xy": 0.65,
    "x_ratio_min_xx": 0.85,
    "min_autosomal_reads": 1000,
    "required": True,
    "threshold_source": TEST_SOURCE,
}

FULL_CFG: Dict[str, Any] = {
    "config_id": "TEST-ONLY sample QC config",
    "vcf": {"filter_policy": "pass_only"},
    "metrics": {
        "titv_ratio": {"min": 1.8, "max": 2.3, "min_sites": 1000, "required": True, "threshold_source": TEST_SOURCE},
        "het_hom_alt_ratio": {"min": 0.5, "max": 5.0, "min_sites": 1000, "threshold_source": TEST_SOURCE},
        "snv_count": {"min": 1000, "threshold_source": TEST_SOURCE},
        "indel_count": {"max": 1000, "threshold_source": TEST_SOURCE},
        "genetic_sex": dict(SEX_CFG),
        "contamination": {
            "max": 0.03,
            "min_sites": 200,
            "min_depth": 10,
            "max_depth": 200,
            "min_gq": 20,
            "af_info_field": "AF",
            "required": True,
            "threshold_source": TEST_SOURCE,
        },
        "fingerprint": {"min_sites": 30, "min_concordance": 0.95, "threshold_source": TEST_SOURCE},
        "relatedness": {"min_sites": 1000, "threshold_source": TEST_SOURCE},
    },
}


def full_cfg(**metric_overrides: Any) -> Dict[str, Any]:
    cfg = copy.deepcopy(FULL_CFG)
    for k, v in metric_overrides.items():
        if v is None:
            cfg["metrics"].pop(k, None)
        else:
            cfg["metrics"][k] = v
    return cfg


def test_every_fixture_is_labelled_synthetic() -> None:
    files = [p for p in FIXTURES.iterdir() if p.is_file()]
    assert files
    for p in files:
        assert "SYNTHETIC" in p.read_text(encoding="utf-8"), p.name


def test_generated_vcf_carries_the_synthetic_label(tmp_path: pathlib.Path) -> None:
    path = sv.write_vcf(str(tmp_path / "s.vcf"), sv.single_sample(n_auto=10, n_x=2, n_par=2))
    assert "##SYNTHETIC=" in pathlib.Path(path).read_text(encoding="utf-8")
