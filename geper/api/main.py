"""
api/main.py
────────────
Bij AI variant-interpretation component (GEPER) structural-annotation FastAPI application.

Endpoints
---------
GET /structures/{accession}  — AlphaFold DB structural annotation for one
                                 variant's mapped residue (the 3D viewer's
                                 data endpoint)

Scope, deliberately narrow: this app exists to serve the one endpoint above.
No health-check surface has been added beyond what that endpoint itself
needs to run -- still an open, separately-owned question (see the
2026-08-23 hive design/implementation dispatch).

Auth/CORS (2026-09-02): ported from kim_pipeline/api/main.py's fail-to-start
control (that app's GAP 2 / FIX #3) so both FastAPI apps in this monorepo
share one posture -- refuses to start without GEPER_API_KEYS +
GEPER_CORS_ORIGINS unless GEPER_DEV_INSECURE=1 is set explicitly. This app
had been left fail-open since the 2026-08-23 dispatch above: when this app
was split out as Option A, auth/CORS were deferred as an open question here
rather than reusing the control kim_pipeline had already shipped -- nobody
revisited it when this app was stood up, not a considered decision to run
without one.

Architecture note (why this lives in geper/, not kim_pipeline/api/): ruled
2026-08-23 as Option A. kim_pipeline/api/main.py is the monorepo's only
other FastAPI app, but kim_pipeline has no structural code and geper/ and
kim_pipeline/ run as separate subprocesses with no shared Python process
(see bridge/combined_pipeline.py's own docstring) -- serving this from
kim_pipeline would mean either creating an in-process dependency that does
not exist, or geper persisting structural data for kim_pipeline to read,
which is what today's pass-through design avoids. This endpoint lives next
to the data, the mapping gate, and the provenance that produce it.

RESOLVED (2026-08-26, human ruling, route c): `mapping_status` splits two
distinct causes of "found, but no residue-level confidence" --
`NO_POSITION` (no protein position was ever resolved for this variant) vs.
`NOT_MAPPABLE` (a real position existed but the mapping gate rejected it on
the merits: out of span / not modelled / fragment-numbering mismatch) --
using the raw result's own `protein_position` field: `None` means
NO_POSITION, non-None means NOT_MAPPABLE. This needed no `mapping_gate.py`
change and no reason-string pattern-matching, because `protein_position` is
echoed unconditionally by `provider.py::_build_annotation` regardless of the
gate's verdict -- the only two constructors reached along the `found=True`
path (`LocalDatasetAlphaFoldProvider.query`, `LiveAPIAlphaFoldProvider.query`)
both pass it through. The two non-echoing constructors,
`AlphaFoldAnnotation.not_found`/`.from_error`, never reach this branch at
all: they set `found=False`, which is handled above and mapped to
`EntryStatus.NOT_FOUND`/`ERROR` before `mapping_status` is ever considered.
Confirmed by execution, not by reading alone, before this was implemented
(constructed the case: a non-None `protein_position` the gate rejects for a
non-NO_POSITION reason, e.g. out-of-span -- the raw dict's `protein_position`
stayed the non-None value, never collapsed to `None`). See
`tests/test_api_structures.py`'s `TestMapToResponseFoundNoPosition`/
`TestMapToResponseFoundNotMappable` for the pinned fixtures.
"""

from __future__ import annotations

import enum
from contextlib import asynccontextmanager
import json
import logging
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Path as PathParam, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from component_identity import COMPONENT_NAME, SHORT_NAME
from pipeline.alphafold.lookup import AlphaFoldLookup
from pipeline.assembly_validator import canonical_assembly

from . import service_health
from .submission_store import SubmissionKeyConflictError, SubmissionStore
from .vcf_paths import VcfPathError, resolve_vcf_path

logger = logging.getLogger("geper.structures_api")

# ─── API key authentication (ported from kim_pipeline/api/main.py's fail-to-
# start control -- see that module's GAP 2 / FIX #3 for the original) ────────


def _parse_api_keys(raw: str) -> Optional[Dict[str, uuid.UUID]]:
    """Parse GEPER_API_KEYS: comma-separated `key:org_uuid` entries.

    2026-09-12 (D0, "build the link"): every key is bound to ONE clinical
    organisation, and a submission belongs to the organisation of the key
    that made it. Before this the value was a bare key list and every
    submission was filed under the literal string "default" -- which is not
    an organisation, and which the worker's exception path then crashed
    parsing as a UUID. The organisation is deliberately NOT a request field:
    any key holder could then write into any tenant.

    Returns None when nothing is configured (dev mode). Raises ValueError on
    any malformed entry -- a bare key (the old format), an empty key, an
    organisation that is not a UUID, or one key bound to two organisations
    -- rather than dropping the entry or binding it to nothing. The message
    never contains a key.
    """
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    if not entries:
        return None
    keys: Dict[str, uuid.UUID] = {}
    for position, entry in enumerate(entries, start=1):
        key, sep, org = entry.partition(":")
        key, org = key.strip(), org.strip()
        if not sep or not key or not org:
            raise ValueError(f"GEPER_API_KEYS entry {position} is not in the form key:org_uuid")
        try:
            org_id = uuid.UUID(org)
        except ValueError:
            raise ValueError(f"GEPER_API_KEYS entry {position}: the organisation is not a UUID") from None
        if key in keys and keys[key] != org_id:
            raise ValueError(f"GEPER_API_KEYS entry {position}: this key is already bound to another organisation")
        keys[key] = org_id
    return keys


def _load_api_keys() -> Optional[Dict[str, uuid.UUID]]:
    """Load GEPER_API_KEYS; refuse to start on a malformed value.

    Returns None if not set (dev mode -- the structures endpoint allows all
    requests; submissions are refused, since there is no organisation to own
    them).
    """
    try:
        return _parse_api_keys(os.getenv("GEPER_API_KEYS", ""))
    except ValueError as exc:
        sys.stderr.write(
            f"ERROR: refusing to start -- {exc}. Each GEPER_API_KEYS entry must be "
            "key:org_uuid, binding the key to the clinical organisation its submissions "
            "belong to.\n"
        )
        sys.exit(1)


_API_KEYS: Optional[Dict[str, uuid.UUID]] = _load_api_keys()
_CORS_ORIGINS_ENV: Optional[str] = os.getenv("GEPER_CORS_ORIGINS")  # None if unset; "*" applied later


def _parse_cors_origins(raw: Optional[str]) -> List[str]:
    """OPS-N09: comma-separated origins, whitespace-tolerant, empties dropped. `"a, b"` used to leave `" b"` (never matching)
    and `""` used to count as "set" and then become `"*"`."""
    return [origin.strip() for origin in (raw or "").split(",") if origin.strip()]


_CORS_ORIGIN_LIST: List[str] = _parse_cors_origins(_CORS_ORIGINS_ENV)
_DEV_INSECURE: bool = os.getenv("GEPER_DEV_INSECURE", "") == "1"

if _API_KEYS is None:
    logger.warning(
        "GEPER_API_KEYS is not set — running in dev mode with no authentication. "
        "Set GEPER_API_KEYS=key1:org_uuid1,key2:org_uuid2 before deploying to production."
    )


def _refuse_insecure_defaults_unless_opted_in() -> None:
    """A startup warning is not a control -- it arrives after the decision to
    run without auth/CORS restriction has already been made. Refuse to start
    with the insecure defaults (no auth, CORS "*") unless GEPER_DEV_INSECURE=1
    is set explicitly, so a deployer who simply forgets GEPER_API_KEYS/
    GEPER_CORS_ORIGINS gets a hard failure instead of a log line that's easy
    to miss on a deploy console.

    Same control kim_pipeline/api/main.py has shipped (FIX #3); this app
    never had it because its own docstring deferred auth/CORS as an "open
    question" when it was stood up (2026-08-23) rather than porting
    kim_pipeline's already-shipped fix -- see the divergence note sent to
    god alongside this diff.
    """
    if _DEV_INSECURE:
        return
    missing = [
        name
        for name, value in (
            ("GEPER_API_KEYS", _API_KEYS),
            # OPS-N09: an empty/blank value is "not set", not a wildcard.
            ("GEPER_CORS_ORIGINS", _CORS_ORIGIN_LIST or None),
        )
        if value is None
    ]
    if not missing and "*" in _CORS_ORIGIN_LIST:
        sys.stderr.write(
            "ERROR: refusing to start with GEPER_CORS_ORIGINS containing '*' (any website could call this API with the "
            "caller's credentials). List the real origins, or set GEPER_DEV_INSECURE=1 to run insecurely on purpose "
            "(dev/test only).\n"
        )
        sys.exit(1)
    if missing:
        sys.stderr.write(
            "ERROR: refusing to start with insecure defaults -- "
            f"{' and '.join(missing)} not set. Set them before a real deployment, "
            "or set GEPER_DEV_INSECURE=1 to run insecurely on purpose (dev/test only).\n"
        )
        sys.exit(1)


_refuse_insecure_defaults_unless_opted_in()


async def _require_api_key(x_api_key: str = Header(default="")) -> None:
    """FastAPI dependency: validate X-Api-Key header against GEPER_API_KEYS.

    If GEPER_API_KEYS is not set, allows all requests (dev mode).
    Raises HTTP 401 if an invalid or missing key is supplied in protected mode.
    """
    if _API_KEYS is None:
        # Dev mode — no auth required
        return
    if not x_api_key or x_api_key not in _API_KEYS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key. Provide a valid key in the X-Api-Key header.",
            headers={"WWW-Authenticate": "ApiKey"},
        )


async def _require_organisation(x_api_key: str = Header(default="")) -> uuid.UUID:
    """FastAPI dependency for the /interpretations endpoints: the clinical
    organisation the presented key is bound to.

    Unlike `_require_api_key`, dev mode does NOT pass: with no keys
    configured there is no organisation, and a submission must belong to
    one (it becomes an org-scoped clinical record). The old code filed such
    submissions under the string "default".
    """
    if _API_KEYS is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Interpretation submissions need an API key bound to a clinical organisation "
                "(GEPER_API_KEYS=key:org_uuid); none are configured, so there is no organisation "
                "to own this submission."
            ),
            headers={"WWW-Authenticate": "ApiKey"},
        )
    org_id = _API_KEYS.get(x_api_key) if x_api_key else None
    if org_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key. Provide a valid key in the X-Api-Key header.",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return org_id


# Scoped 2026-09-12: this app serves only GEPER (AlphaFold structure lookups,
# and VCF submissions that api/submission_worker.py runs through geper/main.py).
# w132 fix A, applied here as well as on the clinical service and for the same
# reason: FastAPI mounts /openapi.json, /docs, /docs/oauth2-redirect and /redoc
# by default, nobody declared them, so nobody decided they were public. This
# app's disclosure is smaller than the clinical one -- structure lookups, not
# patient data -- but /openapi.json still publishes the whole submission API,
# including the routes behind _require_organisation, to a caller with no key.
# Consistency is itself the point: one house rule, two apps, so that "are the
# docs public here?" has one answer rather than two.
#
# `app.openapi()` still builds the schema on demand (geper/tests/
# test_geper_component_naming.py reads it that way), so nothing about the
# documentation is deleted -- only the anonymous route is unmounted.
_DOCS_ENV = "GEPER_ENABLE_DOCS"
_DOCS_ENABLED = os.environ.get(_DOCS_ENV, "").strip().lower() in {"1", "true", "yes"}


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Refuse to start serving with a configuration that would silently weaken the storage policy
    (api/service_health.py). Not applied in explicit dev mode (GEPER_DEV_INSECURE=1)."""
    if not _DEV_INSECURE:
        problems = service_health.validate("api")
        if problems:
            raise RuntimeError("; ".join(f"{code}: {message}" for code, message in problems))
    yield


app = FastAPI(
    lifespan=_lifespan,
    title=f"{COMPONENT_NAME} Structures API",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

# CORS — restrict origins in production via GEPER_CORS_ORIGINS env var
_cors_origins = _CORS_ORIGIN_LIST or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class EntryStatus(str, enum.Enum):
    """
    Whether an AlphaFold DB structural entry exists for the queried
    accession at all -- the same shape as
    `pipeline/stage_schemas.py::StageStatus`, applied one layer up: "never
    queried" (NOT_RUN), "queried, don't know" (ERROR), "queried, confirmed
    absent" (NOT_FOUND), and "queried, exists" (FOUND) are four different
    claims, not one collapsed absence.
    """

    NOT_RUN = "not_run"
    ERROR = "error"
    NOT_FOUND = "not_found"
    FOUND = "found"


class MappingStatus(str, enum.Enum):
    """
    Only meaningful when `entry_status == FOUND` -- there is no residue to
    map onto a protein that was never found. `NO_POSITION` and
    `NOT_MAPPABLE` split "found, not mapped" by cause; see this module's own
    docstring for how the split is derived.
    """

    MAPPED = "mapped"
    NO_POSITION = "no_position"
    NOT_MAPPABLE = "not_mappable"


# OPS-14: bounds on the free-text fields of a submission. Generous (an identifier, a path, a reference), but finite, so
# an authenticated caller cannot make the service store or forward an arbitrarily large or control-character string.
_MAX_KEY_CHARS = 256
_MAX_REF_CHARS = 256
_MAX_PATH_CHARS = 4096
_MAX_STRUCTURED_BYTES = 64 * 1024
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")

# The UniProt accession format (https://www.uniprot.org/help/accession_numbers), upper-case.
_UNIPROT_ACCESSION = re.compile(r"^([OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9]([A-Z][A-Z0-9]{2}[0-9]){1,2})$")


class InterpretationSubmissionRequest(BaseModel):
    """Request body for POST /interpretations."""

    submission_key: str = Field(min_length=1, max_length=_MAX_KEY_CHARS)
    vcf_path: str = Field(max_length=_MAX_PATH_CHARS)
    assembly: str
    sample_ref: str = Field(max_length=_MAX_REF_CHARS)
    consent_ref: str = Field(max_length=_MAX_REF_CHARS)
    # The clinical order and sample this run interprets (2026-09-12, D0).
    # Required: the worker writes the result as a clinical interpretation of
    # this sample, and a run it cannot attribute to one is not run. The
    # organisation is NOT here -- it comes from the API key.
    order_id: uuid.UUID
    sample_id: uuid.UUID
    hpo_terms: Optional[Dict[str, Any]] = None
    qc_metrics: Optional[Dict[str, Any]] = None
    # The variant caller's completion MANIFEST (optional, additive; schema geper-caller-manifest/1, docs/CALLER_MANIFEST.md). It is
    # EVIDENCE the worker validates against the VCF it was submitted with, not a verdict: only a zero-record VCF with resolved QC
    # AND a manifest that validates reaches the negative-result pathway; it has no effect on a VCF that carries variants. Absent =
    # not attested (fail closed).
    caller_manifest: Optional[Dict[str, Any]] = None
    # Per-case inputs for the analysis workflow (optional, additive; docs/engines/ANALYSIS_WORKFLOW_WEB.md): which layers were ordered
    # for this sample, its declared sex, and organisation-relative paths to idxstats / chrM pileup / PED / parental-VCF files. Absent =
    # only the small-variant layer is ordered (every submission before this existed). Files are resolved inside the organisation's
    # directory at submission; a path outside it is refused (400) and nothing is stored.
    analysis_inputs: Optional[Dict[str, Any]] = None
    # REMOVED: the boolean `variant_caller_completed` is a self-declaration, not evidence. Any value is refused with a pointer to
    # `caller_manifest` so a client written against the old contract learns immediately instead of silently never reaching the
    # negative pathway.
    variant_caller_completed: Optional[Any] = None

    @field_validator("variant_caller_completed")
    @classmethod
    def _boolean_attestation_is_removed(cls, value: Any) -> Any:
        if value is not None:
            raise ValueError(
                "variant_caller_completed is no longer accepted: a completion flag is not evidence. Send caller_manifest "
                "(geper-caller-manifest/1) produced by the variant-calling stage."
            )
        return value

    @field_validator("analysis_inputs")
    @classmethod
    def _analysis_inputs_have_a_valid_shape(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if value is None:
            return value
        if len(json.dumps(value, default=str)) > 65536:
            raise ValueError("analysis_inputs is too large (limit 64 KiB)")
        from .analysis_workflow_step import validate_inputs_shape
        from bridge.genomic_analysis import CaseInputError

        try:
            validate_inputs_shape(value)
        except CaseInputError as exc:
            raise ValueError(str(exc)) from None
        return value

    @field_validator("caller_manifest")
    @classmethod
    def _manifest_is_bounded(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if value is not None and len(json.dumps(value, default=str)) > 262144:
            raise ValueError("caller_manifest is too large (limit 256 KiB)")
        return value

    @field_validator("submission_key", "vcf_path", "sample_ref", "consent_ref")
    @classmethod
    def _no_control_characters(cls, value: str) -> str:
        if _CONTROL_CHARACTERS.search(value):
            raise ValueError("must not contain control characters")
        return value

    @field_validator("assembly")
    @classmethod
    def _assembly_is_recognised(cls, value: str) -> str:
        # The value is stored as given (a replay of the same submission_key must stay a replay); only a value the engine
        # would refuse (EVD-06) is refused here, at the door, instead of failing the job later.
        if canonical_assembly(value) is None:
            raise ValueError("assembly must be GRCh37 or GRCh38 (or a recognised spelling of one)")
        return value

    @field_validator("hpo_terms", "qc_metrics")
    @classmethod
    def _structured_input_is_bounded(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if value is not None and len(json.dumps(value, default=str)) > _MAX_STRUCTURED_BYTES:
            raise ValueError(f"must not exceed {_MAX_STRUCTURED_BYTES} bytes when serialised")
        return value


class InterpretationSubmissionResponse(BaseModel):
    """Response for POST /interpretations."""

    id: str
    status: str
    interpretation_id: Optional[str] = None


class InterpretationStatusResponse(BaseModel):
    """Response for GET /interpretations/{id}."""

    id: str
    status: str
    interpretation_id: Optional[str] = None
    error_message: Optional[str] = None
    # The clinical reason code of a failed or cancelled run (e.g. `vcf_sample_mismatch`), so a caller can tell a failure the
    # service retries by itself from one that needs a corrected request. None while the run has not failed.
    failure_code: Optional[str] = None


class StructureAnnotationResponse(BaseModel):
    """
    The wire contract for `GET /structures/{accession}`.

    `accession`, `pdb_url`, `mapped_residue`, `mapping_confidence_band`,
    and `model_version` are the five payload fields fixed by the human's
    ruling -- untouched here, no sixth data field added. Every other field
    is status/reason envelope around them, added because the ruling fixed
    the DATA shape, not the absence of a way to say why the data isn't
    there (see the design dispatch's requirement that the response "carry
    THE REASON").
    """

    entry_status: EntryStatus
    entry_status_reason: Optional[str] = None

    accession: Optional[str] = None
    pdb_url: Optional[str] = None
    model_version: Optional[str] = None

    mapping_status: Optional[MappingStatus] = None
    mapping_unavailable_reason: Optional[str] = None

    mapped_residue: Optional[int] = None
    mapping_confidence_band: Optional[str] = None


_lookup_singleton: Optional[AlphaFoldLookup] = None
_submission_store: Optional[SubmissionStore] = None


def _get_submission_store_path() -> Path:
    """Get path to submission store database.

    Uses GEPER_SUBMISSION_STORE_PATH env var, defaults to geper/.submissions.db
    """
    env_path = os.getenv("GEPER_SUBMISSION_STORE_PATH")
    if env_path:
        return Path(env_path)
    return Path(__file__).parent / ".submissions.db"


def get_submission_store() -> SubmissionStore:
    """FastAPI dependency, overridable in tests via `app.dependency_overrides`."""
    global _submission_store
    if _submission_store is None:
        # The API never executes a job, so opening the store here must not reclassify a job a worker is running.
        _submission_store = SubmissionStore(_get_submission_store_path(), reconcile_on_open=False)
    return _submission_store


def get_alphafold_lookup() -> AlphaFoldLookup:
    """FastAPI dependency, overridable in tests via `app.dependency_overrides`."""
    global _lookup_singleton
    if _lookup_singleton is None:
        _lookup_singleton = AlphaFoldLookup()
    return _lookup_singleton


def _map_to_response(raw: Dict[str, Any]) -> StructureAnnotationResponse:
    """
    Pure mapping from `AlphaFoldLookup.query_variant`'s raw dict to the
    ratified response shape. Every branch below is grounded in a specific,
    real code path in pipeline/alphafold/lookup.py and provider.py -- see
    tests/test_api_structures.py's fixtures, each copied from reading that
    source directly, not invented.
    """
    if raw.get("skipped"):
        # lookup.py's `_SKIPPED_RESULT` -- CONFIG.alphafold.ENABLED is
        # False. Returned before `accession` is computed, so it may be
        # absent from `raw` entirely; `.get` handles that as None.
        return StructureAnnotationResponse(
            entry_status=EntryStatus.NOT_RUN,
            entry_status_reason=raw.get("reason"),
            accession=raw.get("accession"),
        )

    if not raw.get("found"):
        error = raw.get("error")
        if error is not None:
            # AlphaFoldAnnotation.from_error(...).to_dict() -- the AlphaFold
            # DB query itself failed. "We don't know," distinct from
            # NOT_FOUND's "we know there's nothing."
            return StructureAnnotationResponse(
                entry_status=EntryStatus.ERROR,
                entry_status_reason=error,
                accession=raw.get("accession"),
            )

        reason = raw.get("reason")
        if reason is not None:
            # lookup.py's "no UniProt accession available" early return --
            # a second NOT_RUN cause (nothing to query), not an entry-level
            # error and not a 404. Checked after `error` deliberately:
            # AlphaFoldAnnotation.to_dict() never sets a "reason" key, so
            # this can only fire for the two NOT_RUN-shaped dicts.
            return StructureAnnotationResponse(
                entry_status=EntryStatus.NOT_RUN,
                entry_status_reason=reason,
                accession=raw.get("accession"),
            )

        # AlphaFoldAnnotation.not_found(...).to_dict() -- a clean 404.
        # "We know there's nothing," no reason needed beyond the status itself.
        return StructureAnnotationResponse(
            entry_status=EntryStatus.NOT_FOUND,
            accession=raw.get("accession"),
        )

    # found == True. Entry-level facts (pdb_url, model_version) are true of
    # the protein regardless of the residue-level outcome below -- see
    # provider.py::_build_annotation's own comment on this.
    accession = raw.get("accession")
    pdb_url = raw.get("pdb_url")
    model_version = raw.get("model_version")

    if raw.get("affected_residue_plddt") is not None:
        return StructureAnnotationResponse(
            entry_status=EntryStatus.FOUND,
            accession=accession,
            pdb_url=pdb_url,
            model_version=model_version,
            mapping_status=MappingStatus.MAPPED,
            mapped_residue=raw.get("protein_position"),
            mapping_confidence_band=raw.get("affected_residue_band"),
        )

    # Found, but the gate did not approve a residue-level value. Split by
    # cause using `raw`'s own `protein_position`: it is echoed
    # unconditionally by provider.py::_build_annotation regardless of the
    # gate's verdict (see this module's docstring), so None here means no
    # position was ever resolved, and non-None means a real position was
    # rejected on the merits. mapped_residue and mapping_confidence_band
    # stay None either way -- never populated from `protein_position` here,
    # even when it's present in `raw` (the position that was REJECTED, not
    # one that may be reported).
    mapping_status = MappingStatus.NO_POSITION if raw.get("protein_position") is None else MappingStatus.NOT_MAPPABLE
    return StructureAnnotationResponse(
        entry_status=EntryStatus.FOUND,
        accession=accession,
        pdb_url=pdb_url,
        model_version=model_version,
        mapping_status=mapping_status,
        mapping_unavailable_reason=raw.get("mapping_unavailable_reason"),
    )


@app.get("/healthz", tags=["health"], summary="Liveness probe", include_in_schema=False)
def healthz() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz", tags=["health"], summary="Readiness probe", include_in_schema=False)
def readyz(response: Response) -> Dict[str, Any]:
    """200 only when the configuration the API needs to take a submission safely is in place. Reports problem CODES
    only: this route is unauthenticated, and the messages name paths."""
    problems = service_health.validate("api")
    # JOB-11: what configuration cannot see (a queue nobody is working, a worker that stopped beating, a full volume), as codes.
    codes = [code for code, _message in problems] + service_health.runtime_problems()
    if codes:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "problems": codes}
    return {"status": "ready"}


@app.get(
    "/structures/{accession}",
    response_model=StructureAnnotationResponse,
    tags=["structures"],
    summary="AlphaFold DB structural annotation for one variant's mapped residue",
)
def get_structure_annotation(
    accession: str = PathParam(max_length=16),
    protein_position: Optional[int] = None,
    lookup: AlphaFoldLookup = Depends(get_alphafold_lookup),
    _auth: None = Depends(_require_api_key),
) -> StructureAnnotationResponse:
    """
    `protein_position` is optional: omitting it is a valid request (the
    viewer wants the whole structure with no residue highlight) and is not
    an error -- it produces `mapping_status: no_position` with a reason
    naming exactly that.
    """
    # OPS-14: the accession goes into an upstream URL, so it must BE an accession and nothing else (no path segments,
    # query strings or encoded separators). Case is normalised first, as the lookup does.
    if not _UNIPROT_ACCESSION.match(accession.strip().upper()):
        raise HTTPException(status_code=422, detail="accession is not a valid UniProt accession")
    raw = lookup.query_variant({"accession": accession}, protein_position=protein_position)
    return _map_to_response(raw)


@app.post(
    "/interpretations",
    response_model=InterpretationSubmissionResponse,
    status_code=202,
    tags=["interpretations"],
    summary=f"Submit a VCF for interpretation by the {COMPONENT_NAME}",
)
def post_interpretation(
    req: InterpretationSubmissionRequest,
    response: Response,
    store: SubmissionStore = Depends(get_submission_store),
    org_id: uuid.UUID = Depends(_require_organisation),
) -> InterpretationSubmissionResponse:
    """
    Submit a VCF for interpretation by the Bij AI variant-interpretation component (GEPER).

    Returns:
    - 202 when this request CREATED the submission (queued for the worker)
    - 200 when this request REPLAYED one: this organisation's `submission_key`
      was already on file, and the body is the submission that already exists

    Fixed 2026-09-13 (wave 117). Both branches used to answer 202 -- the
    "existing complete submission" branch below set no status code of its own,
    so the route's `status_code=202` stood -- and this docstring told clients
    "should not branch on status code", which conceded the distinction had
    been collapsed rather than intending it. 202 Accepted means "I have taken
    this and not yet acted on it"; answering it to a submission that is
    already complete states something false about what the server just did.
    A client that retries after a timeout can now learn whether its first
    attempt landed, without a second GET.

    The body shape is unchanged: both branches return the same
    `InterpretationSubmissionResponse`, and `status` remains the field that
    says where the run has got to. A client that reads only the body behaves
    exactly as before.

    Not a replay: another organisation sending the same `submission_key`. The
    idempotency key is UNIQUE(org_id, submission_key), so that request creates
    its own submission and gets its own 202.
    """
    try:
        approved_vcf = resolve_vcf_path(req.vcf_path, org_id)
    except VcfPathError as exc:
        # Refused before anything is stored: a row for a path outside the approved directory is never created.
        raise HTTPException(
            status_code=503 if exc.code == "vcf_root_not_configured" else 400, detail=exc.public_message
        ) from None

    resolved_inputs = None
    if req.analysis_inputs is not None:
        from .analysis_workflow_step import resolve_inputs
        from bridge.genomic_analysis import CaseInputError

        try:
            resolved_inputs = resolve_inputs(req.analysis_inputs, str(org_id))
        except VcfPathError as exc:
            raise HTTPException(status_code=503 if exc.code == "vcf_root_not_configured" else 400, detail=exc.public_message) from None
        except CaseInputError as exc:
            # Refused before anything is stored. The reason names the input, never a path outside the organisation's directory.
            raise HTTPException(status_code=400, detail=f"analysis_inputs refused: {exc}") from None

    try:
        submission, replayed = store.create_or_replay_submission(
            org_id=str(org_id),
            order_id=str(req.order_id),
            sample_id=str(req.sample_id),
            submission_key=req.submission_key,
            vcf_path=str(approved_vcf),
            assembly=req.assembly,
            sample_ref=req.sample_ref,
            consent_ref=req.consent_ref,
            hpo_terms=req.hpo_terms,
            qc_metrics=req.qc_metrics,
            caller_manifest=req.caller_manifest,
            analysis_inputs=resolved_inputs,
        )
    except SubmissionKeyConflictError as exc:
        # JOB-05: a key replayed with DIFFERENT work is a client error, not an idempotent replay.
        raise HTTPException(status_code=409, detail=str(exc)) from None

    if replayed:
        # Already on file for this organisation: nothing was accepted here, so
        # 200, not 202. Decided by the store inside the same transaction as the
        # existence check, not by re-reading `submission.status` -- a replayed
        # submission that is still `queued` or `running` is just as much a
        # replay as a `complete` one, which the old status-based branch missed.
        response.status_code = 200

    return InterpretationSubmissionResponse(
        id=submission.id,
        status=submission.status,
        interpretation_id=submission.interpretation_id,
    )


@app.get(
    "/interpretations/{submission_id}",
    response_model=InterpretationStatusResponse,
    tags=["interpretations"],
    summary=f"Get {SHORT_NAME} interpretation status",
)
def get_interpretation_status(
    submission_id: str,
    store: SubmissionStore = Depends(get_submission_store),
    org_id: uuid.UUID = Depends(_require_organisation),
) -> InterpretationStatusResponse:
    """Get status of an interpretation submission.

    Org-scoped: another organisation's submission answers 404, the same as
    an id that does not exist, so a key cannot probe other tenants' ids.
    """
    submission = store.get_submission(submission_id)
    if not submission or submission.org_id != str(org_id):
        raise HTTPException(status_code=404, detail="Submission not found")

    return InterpretationStatusResponse(
        id=submission.id,
        status=submission.status,
        interpretation_id=submission.interpretation_id,
        error_message=submission.error_message,
        failure_code=store.failure_code_of(submission.id) if submission.status in ("failed", "cancelled") else None,
    )
