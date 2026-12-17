"""
ClinVarCodonLookup: the facade `pipeline/orchestrator.py` talks to for
PS1/PM5's shared evidence-gathering step -- every ClinVar record with a
parseable missense protein change at a given codon.

This is deliberately a *codon*-neighborhood search, not a
`database/clinvar_client.py::ClinVarClient.query_variant`-style
single-position lookup: PS1/PM5 both need every OTHER variant at the
same codon, which can differ from the query variant at any of the
codon's up to three genomic positions (and, for a "split codon"
straddling an exon-exon junction, those positions are not even
contiguous -- see `pipeline/pvs1/models.py::TranscriptContext.
genomic_positions_for_codon`'s docstring). Each position is queried
independently via NCBI's public E-utilities (the same `esearch`+
`esummary` shape `database/clinvar_client.py` already uses, with the
same retry/backoff/politeness conventions), and the results are merged
and de-duplicated by ClinVar UID.

Layering: ClinVarCodonLookup -> ClinVarCodonCache -> NCBI E-utilities.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any, Dict, List, Optional

import requests

from config import CONFIG
from pipeline.ps1_pm5.cache import ClinVarCodonCache
from pipeline.ps1_pm5.utils import GRCH37, canonical_build, clinvar_codon_match_from_esummary, dedupe_by_uid
from pipeline.pvs1.models import TranscriptContext
from utils.exceptions import ExternalAPIError
from utils.logger import get_logger
from utils.ncbi_eutils import (
    describe_request_error,
    ESEARCH_MAX_RECORDS,
    ESUMMARY_BATCH_SIZE,
    complete_esearch_idlist,
    lenient_json_loads,
    parse_retry_after,
    parse_vcv_submitters,
    validated_esummary_result,
    warn_if_placeholder_contact,
)

logger = get_logger(__name__)

# Version of the stored match shape (ClinVar audit C3: matches gained `pos_by_build`, results gained `assembly`).
# It is part of the cache key AND checked on every cache hit, so an entry written by an older version -- in
# memory or on disk -- is a miss and is never read as if its matches carried per-assembly positions.
MATCH_SCHEMA = 2

_SKIPPED_RESULT = {
    "skipped": True,
    "reason": "PS1/PM5 ClinVar codon lookup disabled via GEPER_ENABLE_PS1_PM5=false",
    "found": False,
}


def _cached_result_is_usable(cached: Any, build: str) -> bool:
    """
    Whether a cached codon result may be served for a query in `build` (ClinVar audit C3). Anything not provably
    written by the current code FOR THIS BUILD is a miss, so the lookup is repeated (and the entry overwritten in
    memory / appended on disk -- an existing cache file is never deleted or rewritten):

    * the stored match schema is not the current one (an older shape without per-assembly positions);
    * the stored result's `assembly` is not exactly this query's canonical build (another build's entry,
      or none);
    * `matches` is not a list of dicts that each carry a `pos_by_build` mapping (the per-assembly positions the
      identity decision needs; an entry without them could only ever yield "identity unverified").

    A hit therefore never contributes an anchor that was judged in another build's coordinates, and nothing falls
    back to GRCh38.
    """
    if not isinstance(cached, dict):
        return False
    if cached.get("match_schema") != MATCH_SCHEMA or cached.get("assembly") != build:
        return False
    matches = cached.get("matches")
    if not isinstance(matches, list):
        return False
    return all(isinstance(m, dict) and isinstance(m.get("pos_by_build"), dict) for m in matches)


class ClinVarCodonLookup:
    """High-level, cached ClinVar codon-neighborhood lookup used by the orchestrator's PS1/PM5 stage."""

    def __init__(self, cache: Optional[ClinVarCodonCache] = None):
        self.cache = cache or (
            ClinVarCodonCache(
                max_size=CONFIG.ps1_pm5.CACHE_MAX_SIZE,
                ttl_seconds=CONFIG.ps1_pm5.CACHE_TTL_SECS,
                disk_path=CONFIG.ps1_pm5.CACHE_DISK_PATH or None,
            )
            if CONFIG.ps1_pm5.CACHE_ENABLED
            else None
        )
        warn_if_placeholder_contact(CONFIG.api.NCBI_EMAIL, caller="ClinVarCodonLookup")

    def query_codon(self, transcript: TranscriptContext, codon_number: int, assembly: str = "GRCh38") -> Dict[str, Any]:
        """
        Every ClinVar record with a parseable missense protein change
        found at any genomic position of `codon_number` in `transcript`.
        Never raises: a network failure is reported inside the returned
        dict's `error` field, matching every other lookup in this
        codebase.

        `assembly` is canonicalised (GRCh37/GRCH37/hg19/b37 -> GRCh37, GRCh38/hg38/b38 -> GRCh38) for the
        Entrez position field, the cache key and the result's `assembly` key. Anything else (None, "37",
        "GRCh38.p14", ...) is UNRESOLVED: the lookup is not run -- it would have to guess a build -- and
        the result says so (`assembly_unresolved`), which makes PS1/PM5 "not evaluated" rather than
        quietly searching GRCh38 (ClinVar audit C3). The default argument is only for callers that really
        mean GRCh38; the pipeline always passes the run's own assembly.
        """
        if not CONFIG.ps1_pm5.ENABLED:
            return dict(_SKIPPED_RESULT)

        build = canonical_build(assembly)
        if build is None:
            return {
                "skipped": False,
                "found": False,
                "matches": [],
                "assembly": None,
                "assembly_unresolved": True,
                "assembly_input": None if assembly is None else str(assembly),
                "match_schema": MATCH_SCHEMA,
                "reason": (
                    "no genome assembly was provided for this run, so the ClinVar codon lookup was not run "
                    "(it would have to guess GRCh37 or GRCh38)."
                    if assembly is None
                    else (
                        f"the genome assembly of this run ({assembly!r}) is not a supported build "
                        "(GRCh37/hg19/b37 or GRCh38/hg38/b38), so the ClinVar codon lookup was not run."
                    )
                ),
            }

        positions = transcript.genomic_positions_for_codon(codon_number)
        if not positions:
            return {
                "skipped": False,
                "found": False,
                "matches": [],
                "reason": f"codon {codon_number} is out of range for transcript {transcript.transcript_id}.",
                "assembly": build,
                "match_schema": MATCH_SCHEMA,
            }

        key = f"codon:v{MATCH_SCHEMA}:{build}:{transcript.transcript_id}:{codon_number}"
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None and _cached_result_is_usable(cached, build):
                result = dict(cached)
                result["source"] = "cache"
                return result

        chrom = transcript.chrom
        position_field = "chrpos37" if build == GRCH37 else "chrpos38"

        all_matches = []
        errors = []
        for pos in positions:
            try:
                uids = self._esearch(f"{chrom}[chr] AND {pos}[{position_field}]")
                if uids:
                    all_matches.extend(self._esummary(uids))
            except ExternalAPIError as exc:
                errors.append(str(exc))
                logger.warning(
                    f"ClinVar codon lookup failed for {transcript.transcript_id} codon {codon_number} @ {chrom}:{pos}: {exc}"
                )

        matches = dedupe_by_uid(all_matches)
        if matches:
            # Round 30: submitting organisation(s) for every codon-match
            # record that can actually reach PS1/PM5's evidence trail --
            # see `database/clinvar_client.py::ClinVarClient._fetch_submitters`
            # for why this needs a second, separate request (submitter
            # identity isn't in the `esummary` JSON this class's own
            # `_esummary` already parses). Best-effort, same as that
            # method: a lookup failure leaves `submitters` unset rather
            # than blocking the PS1/PM5 evidence already gathered above.
            submitters_by_uid = self._fetch_submitters([m.uid for m in matches])
            matches = [dataclasses.replace(m, submitters=submitters_by_uid.get(m.uid)) for m in matches]
        # `matches` is the plain-dict form throughout -- the same
        # shape whether this result was just fetched or came back from
        # `self.cache` a moment ago, so `pipeline/ps1_pm5/decision.py`
        # never needs to know which. (An earlier version of this
        # method also carried the typed `ClinVarCodonMatch` objects
        # alongside the dicts for the fresh-fetch path only; that was
        # a real bug in waiting, since a cache hit -- the common case
        # for a hotspot codon queried by several variants in one run --
        # would have silently produced a result decision.py couldn't
        # read the same way as a fresh one.)
        result = {
            "skipped": False,
            "found": bool(matches),
            "source": "ncbi_eutils",
            "transcript_id": transcript.transcript_id,
            "codon_number": codon_number,
            # The canonical build the positions above and the Entrez field refer to -- the frame the
            # decision layer must judge record identity in (C3). `match_schema` versions the stored match
            # shape (see MATCH_SCHEMA).
            "assembly": build,
            "match_schema": MATCH_SCHEMA,
            "queried_positions": positions,
            "matches": [m.to_dict() for m in matches],
            "error": "; ".join(errors) if errors and not matches else None,
            # Priority 2 ClinVar remediation: some codon positions failed (or
            # their search was incomplete) while others returned records.
            # `error` stays None so the records that WERE retrieved can still
            # support a positive PS1/PM5 finding, but a negative conclusion
            # ("no qualifying record at this codon") cannot be drawn from a
            # partial search -- see `ACMGRuleEngine._ps1_pm5_lookup_gap`.
            # Carried in the cached copy too, so a cached partial result
            # stays labelled as partial.
            "incomplete": bool(errors) and bool(matches),
            "incomplete_reason": "; ".join(errors) if errors and matches else None,
        }
        if self.cache is not None and not errors:
            # Cache only a COMPLETE result. This used to cache a partial one
            # that "still found something" as well as a clean one; but the
            # partial result is now marked `incomplete` and makes PS1/PM5
            # not_evaluated, so caching it would keep PS1/PM5 degraded for the
            # whole TTL (6 h) after NCBI recovers (PR #51 round 2, F7). A
            # total failure was never cached, for the same reason.
            self.cache.put(key, dict(result))
        return result

    # ------------------------------------------------------------------
    # NCBI E-utilities (mirrors database/clinvar_client.py's shape)
    # ------------------------------------------------------------------

    def _esearch(self, term: str) -> List[str]:
        params = {
            "db": CONFIG.api.CLINVAR_DB,
            "term": term,
            "retmode": "json",
            # Was 50, read without checking `count`. Now the complete set is
            # requested and verified -- see `complete_esearch_idlist`.
            "retmax": ESEARCH_MAX_RECORDS,
            "tool": CONFIG.api.NCBI_TOOL_NAME,
            "email": CONFIG.api.NCBI_EMAIL,
        }
        if CONFIG.api.NCBI_API_KEY:
            params["api_key"] = CONFIG.api.NCBI_API_KEY
        payload = self._request_json(f"{CONFIG.api.NCBI_EUTILS_BASE}/esearch.fcgi", params)
        return complete_esearch_idlist(payload, source="ClinVarCodonLookup")

    def _esummary(self, uids: List[str]):
        matches = []
        for start in range(0, len(uids), ESUMMARY_BATCH_SIZE):
            matches.extend(self._esummary_batch(uids[start : start + ESUMMARY_BATCH_SIZE]))
        return matches

    def _esummary_batch(self, uids: List[str]):
        params = {
            "db": CONFIG.api.CLINVAR_DB,
            "id": ",".join(uids),
            "retmode": "json",
            "tool": CONFIG.api.NCBI_TOOL_NAME,
            "email": CONFIG.api.NCBI_EMAIL,
        }
        if CONFIG.api.NCBI_API_KEY:
            params["api_key"] = CONFIG.api.NCBI_API_KEY
        payload = self._request_json(f"{CONFIG.api.NCBI_EUTILS_BASE}/esummary.fcgi", params)
        # Error body / per-record error / short answer -> ExternalAPIError, collected by `query_codon` as a
        # failed position (not cached, never an empty-but-complete result) (EVD-04).
        result = validated_esummary_result(payload, uids, source="ClinVarCodonLookup")
        matches = []
        for uid in result.get("uids", []):
            match = clinvar_codon_match_from_esummary(uid, result.get(uid, {}))
            if match is not None:
                matches.append(match)
        return matches

    def _fetch_submitters(self, uids: List[str]) -> Dict[str, List[Dict[str, Optional[str]]]]:
        """
        Submitting organisation(s) for each ClinVar `uid` this codon
        query found, via a single batched `efetch&rettype=vcv` request.
        Mirrors `database/clinvar_client.py::ClinVarClient._fetch_submitters`
        (same reasoning: `parse_vcv_submitters`'s docstring has the full
        esummary-vs-efetch comparison) -- kept as its own copy rather
        than a shared method, matching this module's own docstring on
        why its NCBI request plumbing is intentionally mirrored, not
        centralized, across GEPER's eutils clients.

        Best-effort and never raises, for the same reason as that
        method: a submitter lookup is supplementary provenance, not
        something PS1/PM5's own comparison depends on.
        """
        if not uids:
            return {}
        params = {
            "db": CONFIG.api.CLINVAR_DB,
            "id": ",".join(uids),
            "rettype": "vcv",
            "is_variationid": "true",
            "tool": CONFIG.api.NCBI_TOOL_NAME,
            "email": CONFIG.api.NCBI_EMAIL,
        }
        if CONFIG.api.NCBI_API_KEY:
            params["api_key"] = CONFIG.api.NCBI_API_KEY
        try:
            response = requests.get(
                f"{CONFIG.api.NCBI_EUTILS_BASE}/efetch.fcgi", params=params, timeout=CONFIG.ps1_pm5.QUERY_TIMEOUT_SECS
            )
            response.raise_for_status()
            return parse_vcv_submitters(response.text)
        except Exception as exc:  # noqa: BLE001 -- deliberately broad; see docstring above.
            logger.warning(
                f"PS1/PM5 ClinVar submitter lookup failed for {len(uids)} record(s); submitters left unset: {exc}"
            )
            return {}

    def _request_json(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        GET `url` and return the parsed JSON body, retrying up to
        `CONFIG.ps1_pm5.MAX_RETRIES` times. Mirrors
        `database/clinvar_client.py::_request_json`'s two fixes: a 429
        honors NCBI's `Retry-After` header instead of guessing via the
        default exponential backoff, and the JSON body is parsed
        leniently (`lenient_json_loads`) so a raw control character
        inside a string value (observed live in a real ClinVar
        response) is recovered as the complete, valid data it is,
        rather than exhausting every retry attempt on a response that
        was never actually a network failure.
        """
        last_error: Optional[Exception] = None
        for attempt in range(1, CONFIG.ps1_pm5.MAX_RETRIES + 1):
            try:
                response = requests.get(url, params=params, timeout=CONFIG.ps1_pm5.QUERY_TIMEOUT_SECS)
                if response.status_code == 429:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    wait = retry_after if retry_after is not None else CONFIG.ps1_pm5.RETRY_BACKOFF_SECS * attempt
                    last_error = requests.HTTPError(f"429 Too Many Requests from '{url}'")
                    logger.warning(
                        f"PS1/PM5 ClinVar request attempt {attempt} rate-limited (429); waiting {wait:.1f}s "
                        f"({'NCBI Retry-After header' if retry_after is not None else 'default backoff'})."
                    )
                    if attempt < CONFIG.ps1_pm5.MAX_RETRIES:
                        time.sleep(wait)
                    continue
                response.raise_for_status()
                return lenient_json_loads(response.text, source=url)
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                logger.warning(f"PS1/PM5 ClinVar request attempt {attempt} failed: {describe_request_error(exc)}")
                if attempt < CONFIG.ps1_pm5.MAX_RETRIES:
                    time.sleep(CONFIG.ps1_pm5.RETRY_BACKOFF_SECS * attempt)
        logger.warning(
            f"PS1/PM5 ClinVar request to '{url}' failed after {CONFIG.ps1_pm5.MAX_RETRIES} attempts: "
            f"{describe_request_error(last_error) if last_error else 'no response'}"
        )
        # Round 27: the message actually raised reaches `errors.append(...)`
        # in `pipeline/orchestrator.py::_run_clinvar_codon_stage`, which is
        # (a) embedded verbatim in geper_results.json's top-level `errors`
        # key by `report/json_builder.py`, AND (b) rendered unconditionally
        # into every Markdown report's "### ⚠ Stage Warnings / Errors"
        # section by `report/report_generator.py` -- confirmed live, not
        # merely reachable, unlike round 26's clinvar_client.py finding
        # (JSON-only). The raised message must not embed `url`/`last_error`;
        # full detail goes to the log line above only. Same pattern rounds
        # 20-24, 26 applied to SpliceBERT/MMSplice/UniProt/InterPro/
        # ClinGen/AlphaFold DB/ClinVar client.
        raise ExternalAPIError(f"PS1/PM5 ClinVar request failed after {CONFIG.ps1_pm5.MAX_RETRIES} attempts")
