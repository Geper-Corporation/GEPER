"""
dbSNP client.

Looks up rsID and population/frequency annotation for a variant using
NCBI's E-utilities (esearch against the 'snp' database) plus the NCBI
Variation Services REST API for richer per-rsID detail once an rsID is
known.

Allele-aware rsID selection
----------------------------
`_esearch`'s query term is position-based (`{chrom}[CHR] AND
{pos}[POSITION]`), same shape and same limitation as
`database/clinvar_client.py`'s positional ClinVar search: dbSNP UIDs
are frequently multi-allelic *and* a single position can host more
than one distinct rsID. Confirmed live: 17:43094298 (GRCh38) returns
two -- `rs397508848`, a 2bp deletion (`c.1232_1233del`), and
`rs80357024`, the SNV actually being analyzed (`c.1233T>G`, alongside
its A>G/A>T siblings under the same rsID). An earlier version of this
client took `uids[0]` unconditionally, which resolved `rs397508848`
for that position -- the wrong rsID, silently attributed to the
queried variant in report text ("Catalogued in dbSNP as
rs397508848") and (before `database/clinvar_client.py`'s own retrieval
fix) fed straight into a ClinVar rsID search that then couldn't find
the correct ClinVar record either, since it never had the right rsID
to search with.

This mirrors `database/clinvar_client.py::ClinVarClient`'s fix in
spirit -- classify every candidate with `variant_match`, report a
tri-state status, never guess -- but is deliberately its own
`DbSNPMatchStatus` enum rather than importing `ClinVarMatchStatus`
across modules: the two clients query unrelated NCBI resources with
independent lifecycles (`pipeline/stage_schemas.py::StageStatus` and
`pipeline/provenance.py::VersionStatus` are the same kind of
intentionally-separate-but-parallel pair in this codebase, for the
same reason). The dbSNP 'snp' db esummary conveniently returns an
`spdi` field in the *same* `seq:0-based-pos:ref:alt` format ClinVar's
`canonical_spdi` uses (comma-joined when one rsID covers multiple ALT
alleles), so `_variant_match` here is the same position+allele check,
just parsing a flatter field.
"""

import enum
import time
from typing import Any, Dict, List, Optional

import requests

from config import CONFIG
from pipeline import offline_bundle
from pipeline.variant_normalization import bare_spdi
from pipeline.vcf_parser import Variant
from utils.exceptions import ExternalAPIError
from utils.logger import get_logger
from utils.ncbi_eutils import (
    describe_request_error,
    ESEARCH_MAX_RECORDS,
    ESUMMARY_BATCH_SIZE,
    complete_esearch_idlist,
    lenient_json_loads,
    parse_retry_after,
    validated_esummary_result,
    warn_if_placeholder_contact,
)
from utils.service_health import HEALTH, is_transient_http_error

logger = get_logger(__name__)


def _entrez_chrom(chrom: str) -> str:
    """
    Strip an optional 'chr' prefix for NCBI Entrez's dbSNP `[CHR]`
    field -- which, for the mitochondrial contig specifically, wants
    'MT', never 'M'. Confirmed live (round 15): `MT[CHR]` returns
    hits, `M[CHR]` returns zero with an NCBI "phrase not found"
    warning. Mirrors `database/clinvar_client.py::_entrez_chrom`
    (kept as its own module-local copy, not shared, matching this
    codebase's existing per-module-utils convention).
    """
    bare = chrom[3:] if chrom.lower().startswith("chr") else chrom
    return "MT" if bare.upper() in ("M", "MT") else bare


# Set after the first GRCh37 previous-assembly candidate is skipped as "could not check", so the INFO line is logged once.
_PREV_ASSEMBLY_SKIP_LOGGED = False


def _parse_chrpos_prev_assm(value: Any) -> Optional[int]:
    """The 1-based GRCh37 position from esummary's `chrpos_prev_assm` (`chrom:pos`), or None when missing or malformed."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2 or not parts[0] or not parts[1].isascii() or not parts[1].isdigit():
        return None
    pos = int(parts[1])
    return pos if pos > 0 else None


class DbSNPMatchStatus(str, enum.Enum):
    """Mirrors `database/clinvar_client.py::ClinVarMatchStatus` -- see this module's docstring for why it's a separate type."""

    NOT_FOUND = "not_found"  # esearch returned nothing at this position at all
    POSITION_ONLY = "position_only"  # rsID(s) exist at this position, but none match this allele
    MATCHED = "matched"  # at least one rsID's allele (and position) matches the query variant

    def __bool__(self):
        raise TypeError(
            "DbSNPMatchStatus has no truth value -- every member of a `str` enum is truthy, "
            "so `if x:`/`if not x:` silently collapses NOT_FOUND, POSITION_ONLY and MATCHED "
            "into one answer, which is exactly the distinction this type exists to "
            "keep. Compare explicitly, e.g. `x is DbSNPMatchStatus.MATCHED`."
        )


class DbSNPClient:
    """Fetches rsID and variant annotation from NCBI dbSNP."""

    def __init__(self):
        self.eutils_base = CONFIG.api.NCBI_EUTILS_BASE
        self.variation_base = CONFIG.api.NCBI_VARIATION_BASE
        self.db = CONFIG.api.DBSNP_DB
        warn_if_placeholder_contact(CONFIG.api.NCBI_EMAIL, caller="DbSNPClient")

    def lookup_variant(self, variant: Variant, assembly: Optional[str] = None) -> Dict[str, Any]:
        """
        Find the rsID matching a chrom/pos/ref/alt, then fetch detail.

        `assembly` is the genome build the *input VCF's coordinates* are
        on (e.g. "GRCh37" or "GRCh38"), as resolved by the pipeline's
        assembly preflight. dbSNP's Entrez position search is
        build-specific -- the bare `[chrpos]`/`POSITION` field is always
        GRCh38 coordinates, regardless of what build the caller has in
        mind, and a GRCh37 coordinate must instead be searched with the
        distinct `POSITION_GRCH37` field. Passing a GRCh37 position
        through the GRCh38-only field silently returns zero hits for
        almost every variant (the two builds' coordinates only rarely
        coincide), which is indistinguishable from "not in dbSNP" unless
        this is accounted for explicitly.

        Returns `found=True` (and a non-None `rsid`/`primary_record`)
        only when a candidate's own allele/position match the *queried*
        variant -- never merely because the position search returned
        something (see this module's docstring). `records` is still
        the full, unfiltered, position-based candidate list, for
        callers that want to show other rsIDs catalogued at this
        position as context.
        """
        # If the VCF itself already carries an rsID (common: ID column
        # starts with 'rs'), skip the search step entirely. This is a
        # user/caller-asserted identifier, not independently verified
        # against ref/alt here (no position search was even run to
        # cross-check it against) -- trusted the same way it always
        # was, `variant_match: None` marks it as unverified rather than
        # silently implying it went through the same allele check as
        # an esearch-derived candidate.
        if variant.variant_id and variant.variant_id.startswith("rs"):
            rsid = variant.variant_id
            detail = self._fetch_variation_detail(rsid)
            record = {"rsid": rsid, "variant_match": None}
            return {
                "rsid": rsid,
                "found": True,
                "match_status": DbSNPMatchStatus.MATCHED.value,
                "source": "vcf_id_column",
                "detail": detail,
                "record_count": 1,
                "matched_record_count": 1,
                "records": [record],
                "matched_records": [record],
                "primary_record": record,
            }

        chrom = _entrez_chrom(variant.chrom)
        position_field = self._position_field(assembly)
        # Indels get a 3-position range (pos-1:pos+1), not a
        # single-point query -- same reasoning and same fix shape as
        # `database/clinvar_client.py::ClinVarClient._positional_search_term`,
        # applied here because dbSNP's own `POSITION` field has an
        # independent, differently-offset indexing convention.
        # Confirmed live: VHL c.422dup's own rsID (rs1553619976, `spdi`
        # NC_000003.12:10146593:AA:AAA, matching ClinVar's VCV000411979
        # exactly) is indexed by dbSNP's `POSITION` field at 10146593 --
        # one less than the variant's VCF/anchor position 10146594 --
        # while a plain SNV at the same locus (rs1064796570, A>G/A>T)
        # IS indexed at 10146594 itself. A single-point query at the
        # anchor position can therefore miss the correct rsID entirely
        # -- a retrieval gap, not an allele-matching one
        # (`_variant_match` still gates actual attribution, same as
        # ever). The range goes both directions (not just pos-1)
        # because ClinVar's analogous field was confirmed to offset in
        # the *other* direction for a deletion at a different locus --
        # there is no single fixed sign for this offset across sources
        # or indel types. SNVs are unaffected and keep the tighter
        # single-point query, since there's no anchor-base offset to
        # account for and widening it would just risk pulling in
        # unrelated neighboring rsIDs for no benefit.
        is_indel = len(variant.ref) != len(variant.alt)
        if is_indel and variant.pos > 1:
            term = f"{chrom}[CHR] AND {variant.pos - 1}:{variant.pos + 1}[{position_field}]"
        else:
            term = f"{chrom}[CHR] AND {variant.pos}[{position_field}]"
        offline = offline_bundle.offline_enabled()
        search_source = "offline_bundle" if offline else "esearch"
        offline_candidates: List[Dict[str, Any]] = []
        if offline:
            offline_candidates = self._offline_candidates(variant, assembly)
            uids = [c["uid"] for c in offline_candidates]
        else:
            uids = self._esearch(term)

        if not uids:
            logger.info(f"No dbSNP record found for '{term}'.")
            return {
                "rsid": None,
                "found": False,
                "match_status": DbSNPMatchStatus.NOT_FOUND.value,
                "source": search_source,
                "detail": None,
                "record_count": 0,
                "matched_record_count": 0,
                "records": [],
                "matched_records": [],
                "primary_record": None,
            }

        candidates = offline_candidates if offline else self._esummary(uids, variant, assembly)
        matched = [c for c in candidates if c.get("variant_match") is True]

        if matched:
            primary = self._select_primary(matched)
            match_status = DbSNPMatchStatus.MATCHED
            rsid = primary["rsid"]
            detail = self._fetch_variation_detail(rsid)
        else:
            primary = None
            match_status = DbSNPMatchStatus.POSITION_ONLY
            rsid = None
            detail = None
            logger.info(
                f"dbSNP returned {len(candidates)} record(s) for '{term}' but none match "
                f"{variant.chrom}:{variant.pos} {variant.ref}>{variant.alt} by allele -- reporting "
                "POSITION_ONLY, not attributing any of their rsIDs to this variant."
            )

        return {
            "rsid": rsid,
            "found": match_status == DbSNPMatchStatus.MATCHED,
            "match_status": match_status.value,
            "source": search_source,
            "detail": detail,
            "record_count": len(candidates),
            "matched_record_count": len(matched),
            "records": candidates,
            "matched_records": matched,
            "primary_record": primary,
        }

    @staticmethod
    def _select_primary(matched_records: "List[Dict[str, Any]]") -> Dict[str, Any]:
        """
        Picks one candidate when more than one allele-matched rsID
        exists for the query variant -- genuinely possible for dbSNP
        (unlike ClinVar's one-accession-per-allele consolidation),
        e.g. a deprecated/merged rsID still returned alongside its
        current replacement before NCBI's merge propagates everywhere.
        Unlike `ClinVarClient._select_primary`, there is no
        `last_evaluated`-equivalent revision-date signal to break ties
        with here, so this deterministically prefers the lowest
        numeric rsID -- NCBI's merge convention keeps the older,
        lower-numbered rsID as canonical and retires newer duplicates
        into it, so this is the closest available proxy for "the
        current one," not an arbitrary pick.
        """

        def sort_key(record: Dict[str, Any]) -> int:
            digits = (record.get("rsid") or "rs0").lstrip("rs")
            return int(digits) if digits.isdigit() else 0

        return min(matched_records, key=sort_key)

    @staticmethod
    def _variant_match(entry: Dict[str, Any], variant: Variant, assembly: Optional[str] = None) -> Optional[bool]:
        """
        PIPE-08 (default OFF; see `config.DbSNPConfig` and docs/review/PIPE08_GRCH37_DBSNP_PROPOSAL.md): with
        `CONFIG.dbsnp.GRCH37_PREV_ASSEMBLY_MATCH` ON and `assembly` a GRCh37 spelling (the same spellings
        `_position_field` sends to the `POSITION_GRCH37` search, so the match rule always follows the field the
        candidates were searched with), the entry is compared with `_variant_match_grch37_prev_assembly` instead. With the
        flag OFF, or any other / unspecified / unrecognised assembly, everything below runs exactly as it always did.

        Whether one dbSNP esummary entry's allele(s) match the queried
        variant, checked on both ref/alt and genomic position -- same
        principle as `database/clinvar_client.py::ClinVarClient.
        _variant_match`. The 'snp' db's `spdi` field lists every
        ALT allele the rsID covers as comma-joined SPDI strings (format
        `seq:0-based-pos:ref:alt`); an rsID matches if ANY of them
        agrees with the query's ref/alt at the query's position.

        Returns None (not False) when the entry carries no usable SPDI
        at all, so "checked, doesn't match" and "could not check" stay
        distinguishable -- same as `ClinVarMatchStatus`'s own reasoning.

        Both sides are reduced to SPDI's *bare* form (`pipeline/
        variant_normalization.bare_spdi` -- prefix/suffix trim with no
        anchor-base floor) before comparing alleles -- an SPDI's
        ref/alt is not guaranteed to use the same anchoring convention
        as the query `variant`'s VCF-style representation (see
        `database/clinvar_client.py::ClinVarClient._variant_match`'s
        docstring for the two real, confirmed-live mismatch shapes this
        closes; dbSNP's `spdi` field uses the same
        `seq:0-based-pos:ref:alt` shape, so the same mismatches apply
        here).
        """
        if DbSNPClient._prev_assembly_rule_active(assembly):
            return DbSNPClient._variant_match_grch37_prev_assembly(entry, variant)
        spdi_field = entry.get("spdi")
        if not spdi_field:
            return None
        ref, alt = variant.ref.upper(), variant.alt.upper()
        checked_any = False
        query_bare = bare_spdi(variant.pos, ref, alt)
        for spdi in str(spdi_field).split(","):
            spdi = spdi.strip()
            if spdi.count(":") < 3:
                continue
            checked_any = True
            _, pos_str, spdi_ref, spdi_alt = spdi.split(":", 3)
            try:
                pos_1based = int(pos_str) + 1
            except ValueError:
                continue
            if bare_spdi(pos_1based, spdi_ref.upper(), spdi_alt.upper()) == query_bare:
                return True
            if spdi_ref.upper() == ref and spdi_alt.upper() == alt and pos_1based == variant.pos:
                return True
        return False if checked_any else None

    @staticmethod
    def _prev_assembly_rule_active(assembly: Optional[str]) -> bool:
        """True only with the PIPE-08 flag ON and a GRCh37 run (same spellings `_position_field` maps to POSITION_GRCH37)."""
        return (
            bool(CONFIG.dbsnp.GRCH37_PREV_ASSEMBLY_MATCH) and DbSNPClient._position_field(assembly) == "POSITION_GRCH37"
        )

    @staticmethod
    def _variant_match_grch37_prev_assembly(entry: Dict[str, Any], variant: Variant) -> Optional[bool]:
        """
        GRCh37 allele+position match for one dbSNP esummary entry (PIPE-08; only reached with the flag ON on a GRCh37 run).

        dbSNP's `spdi` field is on the current assembly (GRCh38), so a GRCh37 query position can never equal an SPDI
        position. dbSNP's esummary carries the GRCh37 position separately in `chrpos_prev_assm` (`chrom:1-based-start`,
        the start of the reference allele). This keeps each SPDI ref/alt string, places it at that GRCh37 position, and
        compares its bare form with the query's bare form -- the same comparison `_variant_match` makes with the position
        swapped. Needing both the allele strings AND the position to agree, a site whose GRCh37 reference base differs
        from GRCh38's yields "no match", never a wrong attribution.

        Returns None ("could not check", never a guess) when `spdi` or a well-formed `chrpos_prev_assm` is missing; the
        first such skip in a process is logged once at INFO. `chrpos_prev_assm` is an NCBI response field, not a documented
        contract: if it disappears every GRCh37 candidate becomes "could not check" and the stage reports `position_only`,
        exactly as it does with the flag OFF.
        """
        global _PREV_ASSEMBLY_SKIP_LOGGED
        spdi_field = entry.get("spdi")
        prev_pos = _parse_chrpos_prev_assm(entry.get("chrpos_prev_assm"))
        if not spdi_field or prev_pos is None:
            if not _PREV_ASSEMBLY_SKIP_LOGGED:
                _PREV_ASSEMBLY_SKIP_LOGGED = True
                logger.info(
                    "dbSNP GRCh37 previous-assembly match: skipping a candidate as 'could not check' "
                    f"(uid {entry.get('uid')}: spdi={'present' if spdi_field else 'missing'}, "
                    f"chrpos_prev_assm={entry.get('chrpos_prev_assm')!r}). Further skips in this process are not logged."
                )
            return None
        query_bare = bare_spdi(variant.pos, variant.ref.upper(), variant.alt.upper())
        checked_any = False
        for spdi in str(spdi_field).split(","):
            spdi = spdi.strip()
            if spdi.count(":") < 3:
                continue
            checked_any = True
            _, _, spdi_ref, spdi_alt = spdi.split(":", 3)
            if bare_spdi(prev_pos, spdi_ref.upper(), spdi_alt.upper()) == query_bare:
                return True
        return False if checked_any else None

    @staticmethod
    def _position_field(assembly: Optional[str]) -> str:
        """
        Map a resolved genome build to dbSNP's Entrez position search
        field. GRCh37 needs the explicit legacy-assembly field;
        everything else (including an unresolved/unknown build) falls
        back to the current-assembly field, which is dbSNP's own
        default and the best guess absent better information.
        """
        if assembly and assembly.strip().upper().replace("-", "").replace("_", "") in {
            "GRCH37",
            "HG19",
            "B37",
        }:
            return "POSITION_GRCH37"
        return "POSITION"

    def _esearch(self, term: str) -> list:
        params = {
            "db": self.db,
            "term": term,
            "retmode": "json",
            # Was 5 when only `uids[0]` was ever read, then 10 read without checking `count`. The complete set
            # is now requested and verified (`complete_esearch_idlist`): a truncated candidate list is reported
            # as a failed lookup rather than silently dropping the correct rsID (EVD-17).
            "retmax": ESEARCH_MAX_RECORDS,
            "tool": CONFIG.api.NCBI_TOOL_NAME,
            "email": CONFIG.api.NCBI_EMAIL,
        }
        if CONFIG.api.NCBI_API_KEY:
            params["api_key"] = CONFIG.api.NCBI_API_KEY
        payload = self._request_json(f"{self.eutils_base}/esearch.fcgi", params)
        return complete_esearch_idlist(payload, source="DbSNPClient", database="dbSNP")

    def _esummary(self, uids: List[str], variant: Variant, assembly: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Summary (including the `spdi` allele field `_variant_match`
        needs) for every candidate UID a positional esearch returned --
        not just the one that used to be picked blindly. Batched like
        `database/clinvar_client.py::ClinVarClient._esummary`, so a large (complete) candidate set stays within
        URL limits.
        """
        records: List[Dict[str, Any]] = []
        for start in range(0, len(uids), ESUMMARY_BATCH_SIZE):
            records.extend(self._esummary_batch(uids[start : start + ESUMMARY_BATCH_SIZE], variant, assembly))
        return records

    def _esummary_batch(
        self, uids: List[str], variant: Variant, assembly: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        params = {
            "db": self.db,
            "id": ",".join(uids),
            "retmode": "json",
            "tool": CONFIG.api.NCBI_TOOL_NAME,
            "email": CONFIG.api.NCBI_EMAIL,
        }
        if CONFIG.api.NCBI_API_KEY:
            params["api_key"] = CONFIG.api.NCBI_API_KEY
        payload = self._request_json(f"{self.eutils_base}/esummary.fcgi", params)
        # Error body / per-record error / short answer -> ExternalAPIError (EVD-17), not "no candidates".
        result = validated_esummary_result(payload, uids, source="DbSNPClient", database="dbSNP")
        records = []
        for uid in result.get("uids", []):
            entry = result.get(uid, {})
            record = {
                "uid": uid,
                "rsid": f"rs{uid}",
                "spdi": entry.get("spdi"),
                "clinical_significance": entry.get("clinical_significance"),
                "genes": [g.get("name") for g in (entry.get("genes") or []) if isinstance(g, dict)],
                "variant_match": self._variant_match(entry, variant, assembly),
            }
            if self._prev_assembly_rule_active(assembly):
                # dbSNP's GRCh37 position (`chrom:pos`): the input of the PIPE-08 rule, kept so the decision is auditable.
                # Added only when the rule is active, so with the flag OFF (or any other build) records are unchanged.
                record["chrpos_prev_assm"] = entry.get("chrpos_prev_assm")
            records.append(record)
        return records

    def _offline_candidates(self, variant: Variant, assembly: Optional[str]) -> List[Dict[str, Any]]:
        """
        Offline mode: the candidates at the variant's position, read from the bundle's dbSNP VCF over the same window the
        online `esearch` uses (the position, or position +/-1 for an indel). Each candidate carries the `spdi` field in
        esummary's shape, so `_variant_match` decides the match exactly as it does online. The bundle holds GRCh38 only;
        a GRCh37 run gets an `OfflineDataError` (see OFFLINE_MODE.md: GRCh37 rsID attribution is the PIPE-08 question).
        """
        from pipeline.hgvs_utils import refseq_chrom_accession  # local: hgvs_utils pulls in PVS1/PS1 models

        vcf, _, build = offline_bundle.dbsnp_vcf(assembly)
        accession = refseq_chrom_accession(offline_bundle.bare_chrom(variant.chrom), build)
        if accession is None:
            raise offline_bundle.OfflineDataError(
                f"Contig '{variant.chrom}' has no {build} RefSeq accession, so the offline dbSNP copy cannot be searched."
            )
        lo, hi = variant.pos, variant.pos
        if len(variant.ref) != len(variant.alt) and variant.pos > 1:
            lo, hi = variant.pos - 1, variant.pos + 1
        spdis: Dict[str, List[str]] = {}
        for row in vcf.rows(accession, lo, hi):
            if lo <= row.pos <= hi and row.alts:
                spdis.setdefault(row.rsid, []).append(row.spdi())
        candidates: List[Dict[str, Any]] = []
        for rsid in sorted(spdis, key=lambda r: int(r[2:]) if r[2:].isdigit() else 0):
            entry = {"spdi": ",".join(spdis[rsid])}
            candidates.append(
                {
                    "uid": rsid[2:],
                    "rsid": rsid,
                    "spdi": entry["spdi"],
                    "clinical_significance": None,
                    "genes": [],
                    "variant_match": self._variant_match(entry, variant, assembly),
                }
            )
        return candidates

    def _fetch_variation_detail(self, rsid: str) -> Optional[Dict[str, Any]]:
        """Fetch richer detail (alleles, frequency, gene context) for a known rsID."""
        if offline_bundle.offline_enabled():
            # The Variation Services detail has no bulk equivalent in the bundle; offline it is left unset, the same
            # outcome as a failed online detail fetch. The dbSNP release is recorded in the run's provenance instead.
            return None
        numeric_id = rsid.lstrip("rs")
        url = f"{self.variation_base}/refsnp/{numeric_id}"
        try:
            payload = self._request_json(url, params={})
        except ExternalAPIError as exc:
            logger.warning(f"Could not fetch dbSNP variation detail for {rsid}: {exc}")
            return None

        primary_snapshot = payload.get("primary_snapshot_data", {})
        alleles = primary_snapshot.get("placements_with_allele", [])
        gene_names = set()
        for placement in alleles:
            for allele_annotation in placement.get("alleles", []):
                assembly_info = allele_annotation.get("hgvs", "")
                if assembly_info:
                    gene_names.add(assembly_info.split(":")[0])

        return {
            "rsid": rsid,
            "genes": sorted(gene_names) if gene_names else None,
            "mane_select": primary_snapshot.get("canonical_annotation") is not None,
            "raw_present": bool(primary_snapshot),
            # dbSNP's own real, source-published version identifier --
            # the build this record was last updated against (verified
            # live, e.g. 157). dbSNP itself has no "database-wide
            # release version" beyond the build number; this is the
            # honest, real signal, captured per-record since that's
            # what this endpoint returns it against. See
            # `pipeline/provenance.py`'s docstring for the full audit.
            "dbsnp_build": payload.get("last_update_build_id"),
        }

    def _request_json(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        GET `url` and return the parsed JSON body, retrying up to
        `CONFIG.api.MAX_RETRIES` times. Shared with `_fetch_variation_detail`
        (NCBI Variation Services, a different host/API from classic
        eutils) -- the retry/parse behavior below is generic HTTP
        robustness, not eutils-specific, so it applies to both call
        sites.

        A 429 (eutils' rate-limit response) honors NCBI's `Retry-After`
        header instead of guessing via the default exponential
        backoff -- see `database/clinvar_client.py::_request_json`'s
        docstring (this mirrors that fix). The JSON body is parsed
        leniently (`lenient_json_loads`) rather than via
        `response.json()`'s strict parser, for the same
        control-character reason documented there.
        """
        if HEALTH.is_offline("dbSNP"):
            HEALTH.note_skip("dbSNP")
            logger.warning(f"dbSNP request to '{url}' skipped: dbSNP was confirmed offline at startup.")
            # Round 28: the message actually raised reaches
            # `pipeline/orchestrator.py::_run_dbsnp_stage`'s
            # `errors.append(...)` (rendered unconditionally into every
            # Markdown report's "Stage Warnings / Errors" section) AND
            # its `{"error": str(exc)}` result, embedded verbatim under
            # geper_results.json's `dbsnp` key by `report/json_builder.py`.
            # Must not embed `url`; full detail goes to the log line
            # above only. Same pattern rounds 20-27 applied to the rest
            # of this leak class.
            raise ExternalAPIError("dbSNP request skipped: dbSNP was confirmed offline at startup.")

        last_error: Optional[Exception] = None
        for attempt in range(1, CONFIG.api.MAX_RETRIES + 1):
            try:
                response = requests.get(url, params=params, timeout=CONFIG.api.REQUEST_TIMEOUT_SECS)
                if response.status_code == 429:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    wait = retry_after if retry_after is not None else CONFIG.api.RETRY_BACKOFF_SECS * attempt
                    last_error = requests.HTTPError(f"429 Too Many Requests from '{url}'")
                    logger.warning(
                        f"dbSNP request attempt {attempt} rate-limited (429); waiting {wait:.1f}s "
                        f"({'NCBI Retry-After header' if retry_after is not None else 'default backoff'})."
                    )
                    if attempt < CONFIG.api.MAX_RETRIES:
                        time.sleep(wait)
                    continue
                response.raise_for_status()
                result = lenient_json_loads(response.text, source=url)
                HEALTH.note_success("dbSNP")
                return result
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                logger.warning(f"dbSNP request attempt {attempt} failed: {describe_request_error(exc)}")
                if not is_transient_http_error(exc):
                    break
                if attempt < CONFIG.api.MAX_RETRIES:
                    time.sleep(CONFIG.api.RETRY_BACKOFF_SECS * attempt)
        HEALTH.note_failure("dbSNP")
        logger.warning(
            f"dbSNP request to '{url}' failed after {CONFIG.api.MAX_RETRIES} attempts: "
            f"{describe_request_error(last_error) if last_error else 'no response'}"
        )
        raise ExternalAPIError(f"dbSNP request failed after {CONFIG.api.MAX_RETRIES} attempts")
