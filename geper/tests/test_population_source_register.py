"""
annotation/population_source_register.py is held to the code: a population source cannot be queried by the clinical pipeline
unless the register records it as in use, and the licence-gated and retired sources stay unreachable.
"""

import ast
import os

from annotation import population_source_register as reg

_GEPER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _source(rel):
    with open(os.path.join(_GEPER, rel), encoding="utf-8") as handle:
        return handle.read()


def test_every_entry_has_a_known_status_and_stated_evidence():
    assert len({s.source_id for s in reg.REGISTER}) == len(reg.REGISTER)
    for source in reg.REGISTER:
        assert source.status in (reg.IN_USE, reg.LICENCE_GATED, reg.RETIRED, reg.NOT_INTEGRATED)
        assert source.evidence and source.commercial_use and source.what_it_needs


def test_the_india_specific_cohorts_are_not_in_use_without_a_licence():
    assert reg.by_id("genome_india").status == reg.LICENCE_GATED
    assert reg.by_id("indigenomes").status == reg.RETIRED
    assert reg.by_id("genomeasia_100k").status == reg.NOT_INTEGRATED
    assert reg.by_id("sage").status == reg.NOT_INTEGRATED


def test_the_orchestrator_never_imports_the_licence_gated_genome_india_provider():
    tree = ast.parse(_source("pipeline/orchestrator.py"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "annotation.genome_india" not in modules


def test_the_retired_indigenomes_stage_is_never_called():
    tree = ast.parse(_source("pipeline/orchestrator.py"))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "_run_indigenomes_stage"
    ]
    assert calls == []


def test_in_use_sources_point_at_code_that_exists():
    for source in reg.REGISTER:
        if source.status == reg.IN_USE and source.module and source.module.endswith(".py"):
            assert os.path.exists(os.path.join(_GEPER, source.module)), source.module
