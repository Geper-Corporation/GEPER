"""
Register of Indian and South Asian population allele-frequency sources: what each is, whether GEPER may use it commercially,
and what GEPER actually does with it. Tests (tests/test_population_source_register.py) hold the code to this register, so a
source cannot be switched on without first changing its recorded status here, where review sees it.

Status values
-------------
* ``in_use``: licence verified from the source's own terms (see `evidence`) and queried in the clinical pipeline.
* ``licence_gated``: built, but every query is refused until a recorded licence attestation is configured
  (annotation/genome_india.py). Never called by the orchestrator.
* ``retired``: was used; its terms conflict with commercial use. Code kept, never called.
* ``not_integrated``: investigated only. Integration needs an access or licence decision first.

Nothing here is legal advice. ``in_use`` rests on the evidence cited; Legal should confirm it before commercial launch.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

IN_USE = "in_use"
LICENCE_GATED = "licence_gated"
RETIRED = "retired"
NOT_INTEGRATED = "not_integrated"


@dataclass(frozen=True)
class PopulationSource:
    source_id: str
    name: str
    populations: str
    status: str
    commercial_use: str
    evidence: str
    module: Optional[str]
    what_it_needs: str


REGISTER: Tuple[PopulationSource, ...] = (
    PopulationSource(
        source_id="gnomad_sas",
        name="gnomAD (South Asian genetic ancestry group)",
        populations="South Asian ancestry group of gnomAD; includes, but is not limited to, Indian-origin individuals",
        status=IN_USE,
        commercial_use="Permitted: primary data under CC0 (gnomAD terms.md, as recorded in DATA_SOURCE_LICENSE_AUDIT.md)",
        evidence="geper/DATA_SOURCE_LICENSE_AUDIT.md, gnomAD row",
        module="annotation/gnomad (GnomadLookup); India priority via GEPER_GNOMAD_POPULATION_PRIORITY=sas",
        what_it_needs="Clinical sign-off before the sas priority is used in production (02 audit, F-1)",
    ),
    PopulationSource(
        source_id="thousand_genomes_sas",
        name="1000 Genomes Project phase 3 South Asian populations (GIH, PJL, BEB, STU, ITU), via Ensembl REST",
        populations="Gujarati (Houston), Punjabi (Lahore), Bengali (Bangladesh), Sri Lankan Tamil (UK), Indian Telugu (UK)",
        status=IN_USE,
        commercial_use=(
            "Open access: IGSR states all data are fully open, from samples with broad consent for open public release; "
            "IGSR asks users to check per-dataset reuse statements"
        ),
        evidence="https://www.internationalgenome.org/about; annotation/thousand_genomes_sas.py module docstring",
        module="annotation/thousand_genomes_sas.py",
        what_it_needs="Report already discloses small sample sizes and diaspora origin; Legal to confirm the reuse statement",
    ),
    PopulationSource(
        source_id="genome_india",
        name="GenomeIndia (DBT), GI-DB",
        populations="About 10,000 genomes from Indian population groups",
        status=LICENCE_GATED,
        commercial_use=(
            "Reported to require explicit written permission from DBT for commercial use, and to bar sole-basis clinical "
            "decisions (GI-DB terms; wording not verified from the live page)"
        ),
        evidence="docs/india_readiness/01_GENOME_INDIA_GI_DB.md",
        module="annotation/genome_india.py (+ annotation/population_dataset_validator.py for the delivered file)",
        what_it_needs="Written DBT permission (Founder + Legal); then V-4 validation before wiring into PM2/BA1/BS1",
    ),
    PopulationSource(
        source_id="indigenomes",
        name="IndiGenomes (CSIR-IGIB, IndiGen)",
        populations="1,029 Indian genomes",
        status=RETIRED,
        commercial_use="Terms state research purposes only; commercial use requires licensing (not obtained)",
        evidence="geper/DATA_SOURCE_LICENSE_AUDIT.md, IndiGenomes section (decided 2026-08-08)",
        module="annotation/indigenomes.py (kept, never called)",
        what_it_needs="A commercial licence from CSIR-IGIB; Founder + Legal",
    ),
    PopulationSource(
        source_id="genomeasia_100k",
        name="GenomeAsia 100K (pilot)",
        populations="1,739 individuals, 219 Asian population groups including South Asia",
        status=NOT_INTEGRATED,
        commercial_use="Controlled access through EGA (EGAS00001002921) and NBDC; NBDC lists a company-user limit",
        evidence="EGA study EGAS00001002921; NBDC hum0501",
        module=None,
        what_it_needs="Data access committee application; terms on commercial use and summary-statistic release (Legal)",
    ),
    PopulationSource(
        source_id="sage",
        name="SAGE: South Asian Genomes and Exomes (CSIR-IGIB)",
        populations="Compendium of South Asian whole genomes and exomes from several studies",
        status=NOT_INTEGRATED,
        commercial_use="No terms of use found; it aggregates datasets with their own terms",
        evidence="Database (Oxford) 2018, PMC6146123; clingen.igib.res.in/sage",
        module=None,
        what_it_needs="Written terms from CSIR-IGIB before any use (Legal)",
    ),
)


def by_id(source_id: str) -> PopulationSource:
    for source in REGISTER:
        if source.source_id == source_id:
            return source
    raise KeyError(source_id)
