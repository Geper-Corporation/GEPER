"""
Offline reference-data bundle (`CONFIG.offline`, OFF by default).

A hospital that runs GEPER without internet access cannot reach the online services six lookups use. With
`GEPER_OFFLINE_MODE=on` those lookups read a dated local bundle instead:

=====================  ==========================================  ===============================================
bundle source          replaces                                    local format
=====================  ==========================================  ===============================================
reference              Ensembl `/sequence/region`                  FASTA + `.fai` index, one per build
clinvar                NCBI E-utilities (ClinVar)                  SQLite built from NCBI's `variant_summary.txt.gz`
dbsnp                  NCBI E-utilities (dbSNP)                    NCBI's own dbSNP VCF + `.tbi`, read with `tabix`
thousand_genomes_sas   Ensembl `/variation` (1000G SAS)            SQLite built from the 1000 Genomes phase 3 VCFs
clingen_erepo          ClinGen Evidence Repository API             SQLite of per-gene indexes, built by the online code
mavedb                 MaveDB API                                  SQLite of per-gene indexes, built by the online code
=====================  ==========================================  ===============================================

`build_offline_bundle.py` builds the bundle and writes `manifest.json`, which names each source's release, its release
date, when it was built, its files and their SHA-256. With offline mode OFF nothing in this module is used.

Failure is never silent. A source that the manifest does not list, whose file is missing, or whose release is older than
`CONFIG.offline.MAX_AGE_DAYS` raises `OfflineDataError` (an `ExternalAPIError`), which every caller already reports the
same way as an unreachable service: in the stage's error, in the report, in `geper_results.json`. With
`STALE_POLICY=warn` a too-old copy is used instead and recorded with `provenance.record_stale_fallback`, which the
report prints. The reference sequence and the 1000 Genomes phase 3 frequencies are never revised, so they have no age
limit.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from config import CONFIG
from utils.exceptions import ExternalAPIError
from utils.logger import get_logger

logger = get_logger(__name__)

BUNDLE_FORMAT = "geper-offline-bundle/1"
MANIFEST_NAME = "manifest.json"

REFERENCE = "reference"
CLINVAR = "clinvar"
DBSNP = "dbsnp"
THOUSAND_GENOMES_SAS = "thousand_genomes_sas"
CLINGEN_EREPO = "clingen_erepo"
MAVEDB = "mavedb"
SOURCES: Tuple[str, ...] = (REFERENCE, CLINVAR, DBSNP, THOUSAND_GENOMES_SAS, CLINGEN_EREPO, MAVEDB)

DISPLAY_NAMES: Dict[str, str] = {
    REFERENCE: "Reference sequence",
    CLINVAR: "ClinVar",
    DBSNP: "dbSNP",
    THOUSAND_GENOMES_SAS: "1000 Genomes SAS",
    CLINGEN_EREPO: "ClinGen ERepo",
    MAVEDB: "MaveDB",
}

# Never revised after release, so a copy cannot go out of date: no age limit.
STATIC_SOURCES = frozenset({REFERENCE, THOUSAND_GENOMES_SAS})

STALE_POLICIES = ("refuse", "warn")


class OfflineDataError(ExternalAPIError):
    """A lookup that offline mode cannot answer from the bundle. Reported like an unreachable service, never as 'not found'."""


def offline_enabled() -> bool:
    return bool(CONFIG.offline.ENABLED)


def canonical_build(assembly: Optional[str]) -> str:
    """GRCh37 for the spellings GEPER's clients already treat as GRCh37; GRCh38 otherwise (the clients' own default)."""
    if assembly and assembly.strip().upper().replace("-", "").replace("_", "") in {"GRCH37", "HG19", "B37"}:
        return "GRCh37"
    return "GRCh38"


def bare_chrom(chrom: str) -> str:
    """'chr17' -> '17'; every mitochondrial spelling -> 'MT' (the convention every client here already uses)."""
    from pipeline.contig_names import canonical_contig  # QA-F09: chrx / x were left lower-case

    return canonical_contig(chrom)


def _parse_date(value: Any, what: str) -> _dt.date:
    if not isinstance(value, str):
        raise OfflineDataError(f"Offline bundle manifest: {what} is missing or not a date.")
    try:
        return _dt.date.fromisoformat(value[:10])
    except ValueError:
        raise OfflineDataError(f"Offline bundle manifest: {what} {value!r} is not an ISO date.") from None


@dataclass(frozen=True)
class SourceEntry:
    name: str
    release: str
    release_date: _dt.date
    built_at: str
    files: Dict[str, str]
    sha256: Dict[str, str]
    details: Dict[str, Any] = field(default_factory=dict)
    stale: bool = False

    @property
    def display_name(self) -> str:
        return DISPLAY_NAMES[self.name]

    def file(self, key: str) -> str:
        path = self.files.get(key)
        if path is None:
            raise OfflineDataError(f"The offline bundle's {self.display_name} copy has no '{key}' file.")
        return path


class OfflineBundle:
    """The bundle at `root`, read through its manifest. Opening checks the manifest only; each source is checked on use."""

    def __init__(
        self,
        root: str,
        *,
        max_age_days: int,
        stale_policy: str,
        today: Optional[_dt.date] = None,
    ) -> None:
        if not root:
            raise OfflineDataError("Offline mode is on but GEPER_OFFLINE_BUNDLE_DIR is not set.")
        if stale_policy not in STALE_POLICIES:
            raise OfflineDataError(f"GEPER_OFFLINE_STALE_POLICY must be one of {STALE_POLICIES}, not {stale_policy!r}.")
        if max_age_days < 1:
            raise OfflineDataError("GEPER_OFFLINE_MAX_AGE_DAYS must be at least 1.")
        self.root = os.path.realpath(root)
        self.max_age_days = max_age_days
        self.stale_policy = stale_policy
        self.today = today or _dt.datetime.now(_dt.timezone.utc).date()
        manifest_path = os.path.join(self.root, MANIFEST_NAME)
        try:
            with open(manifest_path, encoding="utf-8") as handle:
                manifest = json.load(handle)
        except FileNotFoundError:
            raise OfflineDataError(f"Offline bundle at '{self.root}' has no {MANIFEST_NAME}.") from None
        except (OSError, ValueError) as exc:
            raise OfflineDataError(f"Offline bundle manifest could not be read: {type(exc).__name__}.") from None
        if not isinstance(manifest, dict) or manifest.get("format") != BUNDLE_FORMAT:
            raise OfflineDataError(f"Offline bundle manifest is not in the {BUNDLE_FORMAT} format.")
        sources = manifest.get("sources")
        if not isinstance(sources, dict):
            raise OfflineDataError("Offline bundle manifest has no 'sources' section.")
        self.manifest = manifest
        self._raw_sources: Dict[str, Any] = sources
        self._checked: Dict[str, SourceEntry] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ sources

    def _resolve(self, relative: Any, display: str) -> str:
        if not isinstance(relative, str) or not relative or os.path.isabs(relative):
            raise OfflineDataError(f"Offline bundle manifest names an invalid {display} file path.")
        path = os.path.realpath(os.path.join(self.root, relative))
        if os.path.commonpath([path, self.root]) != self.root:
            raise OfflineDataError(f"Offline bundle manifest names a {display} file outside the bundle.")
        return path

    def age_days(self, entry: SourceEntry) -> int:
        return (self.today - entry.release_date).days

    def source(self, name: str) -> SourceEntry:
        """The checked entry for `name`, or `OfflineDataError` saying exactly why the copy cannot be used."""
        with self._lock:
            cached = self._checked.get(name)
        if cached is not None:
            return cached
        display = DISPLAY_NAMES.get(name, name)
        raw = self._raw_sources.get(name)
        if not isinstance(raw, dict):
            raise OfflineDataError(f"The offline bundle has no {display} copy.")
        release = raw.get("release")
        if not isinstance(release, str) or not release.strip():
            raise OfflineDataError(f"The offline bundle's {display} copy does not name its release.")
        release_date = _parse_date(raw.get("release_date"), f"{display} release_date")
        raw_files = raw.get("files")
        if not isinstance(raw_files, dict) or not raw_files:
            raise OfflineDataError(f"The offline bundle's {display} copy lists no files.")
        files: Dict[str, str] = {}
        sha: Dict[str, str] = {}
        for key, spec in raw_files.items():
            if not isinstance(spec, dict):
                raise OfflineDataError(f"The offline bundle's {display} file '{key}' is malformed.")
            path = self._resolve(spec.get("path"), display)
            if not os.path.isfile(path):
                raise OfflineDataError(f"The offline bundle's {display} file '{key}' is missing.")
            files[str(key)] = path
            if isinstance(spec.get("sha256"), str):
                sha[str(key)] = spec["sha256"]
        entry = SourceEntry(
            name=name,
            release=release.strip(),
            release_date=release_date,
            built_at=str(raw.get("built_at") or self.manifest.get("built_at") or ""),
            files=files,
            sha256=sha,
            details={k: v for k, v in raw.items() if k not in ("release", "release_date", "built_at", "files")},
        )
        if name not in STATIC_SOURCES:
            age = self.age_days(entry)
            if age < 0:
                raise OfflineDataError(
                    f"The offline bundle's {display} copy is dated {entry.release_date.isoformat()}, after today."
                )
            if age > self.max_age_days:
                reason = (
                    f"The offline bundle's {display} copy ({entry.release}, released {entry.release_date.isoformat()}) "
                    f"is {age} days old, older than the {self.max_age_days}-day limit"
                )
                if self.stale_policy == "refuse":
                    raise OfflineDataError(f"{reason}; it was not used. Install a newer data bundle.")
                from pipeline.provenance import record_stale_fallback

                record_stale_fallback(
                    source=f"{display} (offline bundle)",
                    path=next(iter(files.values())),
                    reason=f"{reason}; used anyway because GEPER_OFFLINE_STALE_POLICY=warn.",
                )
                logger.warning(f"{reason}; used anyway because GEPER_OFFLINE_STALE_POLICY=warn.")
                entry = dataclasses.replace(entry, stale=True)
        with self._lock:
            self._checked[name] = entry
        return entry

    def provenance_entries(self) -> List[Dict[str, Any]]:
        """One description per listed source, for the run's provenance. Never raises; an unusable source says why."""
        out: List[Dict[str, Any]] = []
        for name in SOURCES:
            if name not in self._raw_sources:
                continue
            try:
                entry = self.source(name)
            except OfflineDataError as exc:
                out.append({"source": name, "usable": False, "reason": str(exc)})
                continue
            first_key = sorted(entry.files)[0]
            out.append(
                {
                    "source": name,
                    "usable": True,
                    "release": entry.release,
                    "release_date": entry.release_date.isoformat(),
                    "built_at": entry.built_at,
                    "stale": entry.stale,
                    "sha256": entry.sha256.get(first_key),
                    "path": entry.files[first_key],
                }
            )
        return out


_BUNDLE: Optional[OfflineBundle] = None
_BUNDLE_LOCK = threading.Lock()
_STORES: Dict[Tuple[str, str], Any] = {}


def get_bundle() -> OfflineBundle:
    """The configured bundle, opened once per process. Raises `OfflineDataError` when it cannot be opened."""
    global _BUNDLE
    with _BUNDLE_LOCK:
        if _BUNDLE is None:
            _BUNDLE = OfflineBundle(
                CONFIG.offline.BUNDLE_DIR,
                max_age_days=CONFIG.offline.MAX_AGE_DAYS,
                stale_policy=CONFIG.offline.STALE_POLICY,
            )
        return _BUNDLE


def reset_bundle() -> None:
    """Forget the opened bundle and its readers (tests, or after a new bundle is installed)."""
    global _BUNDLE
    with _BUNDLE_LOCK:
        _BUNDLE = None
        for store in _STORES.values():
            close = getattr(store, "close", None)
            if close:
                close()
        _STORES.clear()


def _store(kind: str, key: str, factory):
    with _BUNDLE_LOCK:
        store = _STORES.get((kind, key))
        if store is None:
            store = factory()
            _STORES[(kind, key)] = store
        return store


# =========================================================================== reference sequence


class ReferenceFasta:
    """Random access to an uncompressed FASTA through its samtools `.fai` index. Stdlib only."""

    def __init__(self, fasta_path: str, fai_path: str) -> None:
        self.fasta_path = fasta_path
        self._index: Dict[str, Tuple[int, int, int, int]] = {}
        with open(fai_path, encoding="ascii") as handle:
            for line in handle:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5:
                    continue
                name, length, offset, line_bases, line_width = parts[:5]
                self._index[name] = (int(length), int(offset), int(line_bases), int(line_width))

    def _contig(self, chrom: str) -> Tuple[str, Tuple[int, int, int, int]]:
        bare = bare_chrom(chrom)
        candidates = [bare, f"chr{bare}"] + (["chrM", "M"] if bare == "MT" else [])
        for name in candidates:
            if name in self._index:
                return name, self._index[name]
        raise OfflineDataError(f"The offline reference sequence has no contig '{bare}'.")

    def fetch(self, chrom: str, start: int, end: int) -> str:
        """Bases `start`..`end`, 1-based and inclusive, upper case."""
        name, (length, offset, line_bases, line_width) = self._contig(chrom)
        if start < 1 or end < start or end > length:
            raise OfflineDataError(
                f"Region {name}:{start}-{end} is outside the offline reference ({name} is {length} bp)."
            )
        first, last = start - 1, end - 1
        byte_start = offset + (first // line_bases) * line_width + first % line_bases
        byte_end = offset + (last // line_bases) * line_width + last % line_bases
        with open(self.fasta_path, "rb") as handle:
            handle.seek(byte_start)
            raw = handle.read(byte_end - byte_start + 1)
        sequence = raw.decode("ascii").replace("\n", "").replace("\r", "").upper()
        if len(sequence) != end - start + 1:
            raise OfflineDataError(f"The offline reference returned the wrong length for {name}:{start}-{end}.")
        return sequence


def reference_fasta(assembly: Optional[str]) -> Tuple[ReferenceFasta, SourceEntry]:
    entry = get_bundle().source(REFERENCE)
    build = canonical_build(assembly)
    fasta = entry.files.get(f"{build}.fa")
    fai = entry.files.get(f"{build}.fa.fai")
    if not fasta or not fai:
        raise OfflineDataError(f"The offline reference sequence has no {build} copy.")
    return _store("reference", build, lambda: ReferenceFasta(fasta, fai)), entry


# =========================================================================== SQLite-backed sources


class _SqliteStore:
    def __init__(self, path: str) -> None:
        # Read-only, and one connection per thread: the pipeline may query from worker threads.
        self._uri = f"file:{path}?mode=ro"
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._uri, uri=True, check_same_thread=False)
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


class ClinVarStore(_SqliteStore):
    """ClinVar records in the same shape as E-utilities `esummary` entries, so the client's own matching code runs on them."""

    def uids_at(self, build: str, chrom: str, lo: int, hi: int) -> List[str]:
        rows = self._conn().execute(
            "SELECT DISTINCT uid FROM position WHERE build=? AND chrom=? AND pos BETWEEN ? AND ? ORDER BY uid",
            (build, bare_chrom(chrom), lo, hi),
        )
        return [r[0] for r in rows]

    def uids_for_rsid(self, rsid: str) -> List[str]:
        rows = self._conn().execute("SELECT DISTINCT uid FROM rsid WHERE rsid=? ORDER BY uid", (rsid.lower(),))
        return [r[0] for r in rows]

    def esummary_result(self, uids: List[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"uids": []}
        conn = self._conn()
        for uid in uids:
            row = conn.execute("SELECT entry FROM record WHERE uid=?", (uid,)).fetchone()
            if row is None:
                continue
            result["uids"].append(uid)
            result[uid] = json.loads(row[0])
        return result


def clinvar_store() -> Tuple[ClinVarStore, SourceEntry]:
    entry = get_bundle().source(CLINVAR)
    path = entry.file("clinvar.sqlite")
    return _store("clinvar", path, lambda: ClinVarStore(path)), entry


class SasStore(_SqliteStore):
    """1000 Genomes phase 3 SAS and sub-population allele counts, keyed by rsID and ALT allele."""

    def frequencies(self, rsid: str, alt: str) -> Dict[str, Dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT code, ac, an FROM frequency WHERE rsid=? AND alt=?", (rsid.lower(), alt.upper())
        )
        return {code: {"af": (ac / an) if an else None, "ac": ac, "an": an} for code, ac, an in rows}

    def rsid_at(self, build: str, chrom: str, pos: int, ref: str, alt: str) -> Optional[str]:
        row = (
            self._conn()
            .execute(
                "SELECT rsid FROM site WHERE build=? AND chrom=? AND pos=? AND ref=? AND alt=? ORDER BY rsid LIMIT 1",
                (build, bare_chrom(chrom), pos, ref.upper(), alt.upper()),
            )
            .fetchone()
        )
        return row[0] if row else None


def sas_store() -> Tuple[SasStore, SourceEntry]:
    entry = get_bundle().source(THOUSAND_GENOMES_SAS)
    path = entry.file("sas.sqlite")
    return _store("sas", path, lambda: SasStore(path)), entry


class FunctionalEvidenceStore(_SqliteStore):
    """Per-gene indexes, exactly as the online provider built them when the bundle was made."""

    def gene_index(self, gene_symbol: str) -> Optional[Dict[str, Any]]:
        row = (
            self._conn()
            .execute("SELECT payload FROM gene_index WHERE gene=?", (gene_symbol.strip().upper(),))
            .fetchone()
        )
        return None if row is None else json.loads(row[0])


def functional_evidence_store(source: str) -> Tuple[FunctionalEvidenceStore, SourceEntry]:
    entry = get_bundle().source(source)
    path = entry.file(f"{source}.sqlite")
    return _store(source, path, lambda: FunctionalEvidenceStore(path)), entry


# =========================================================================== dbSNP (tabix)


@dataclass(frozen=True)
class DbSNPRow:
    accession: str
    pos: int
    rsid: str
    ref: str
    alts: Tuple[str, ...]

    def spdi(self) -> str:
        """The esummary `spdi` field's shape: one `seq:0-based-pos:ref:alt` per ALT, comma-joined."""
        return ",".join(f"{self.accession}:{self.pos - 1}:{self.ref}:{alt}" for alt in self.alts)


class DbSNPVcf:
    """NCBI's dbSNP VCF (RefSeq contig names), queried by region with the `tabix` CLI."""

    def __init__(self, vcf_path: str, tabix: str) -> None:
        self.vcf_path = vcf_path
        self.tabix = tabix

    def rows(self, accession: str, lo: int, hi: int) -> Iterator[DbSNPRow]:
        try:
            completed = subprocess.run(
                [self.tabix, self.vcf_path, f"{accession}:{max(1, lo)}-{hi}"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OfflineDataError(
                f"The offline dbSNP copy could not be read with tabix ({type(exc).__name__})."
            ) from None
        if completed.returncode != 0:
            raise OfflineDataError(
                f"The offline dbSNP copy could not be read with tabix (exit {completed.returncode})."
            )
        for line in completed.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 5 or not parts[2].startswith("rs"):
                continue
            try:
                pos = int(parts[1])
            except ValueError:
                continue
            alts = tuple(a.upper() for a in parts[4].split(",") if a and a != ".")
            for rsid in parts[2].split(";"):
                if rsid.startswith("rs"):
                    yield DbSNPRow(parts[0], pos, rsid, parts[3].upper(), alts)


def dbsnp_vcf(assembly: Optional[str]) -> Tuple[DbSNPVcf, SourceEntry, str]:
    """The bundle's dbSNP VCF for `assembly`'s build. The bundle builder writes GRCh38 only (see OFFLINE_MODE.md)."""
    entry = get_bundle().source(DBSNP)
    build = canonical_build(assembly)
    path = entry.files.get(f"{build}.vcf.gz")
    if not path or f"{build}.vcf.gz.tbi" not in entry.files:
        raise OfflineDataError(f"The offline dbSNP copy has no {build} file.")
    return _store("dbsnp", path, lambda: DbSNPVcf(path, CONFIG.offline.TABIX_BINARY)), entry, build


# =========================================================================== provenance


def _provenance_name(source: str) -> str:
    from pipeline import provenance

    return {
        REFERENCE: provenance.OFFLINE_SOURCE_REFERENCE,
        CLINVAR: "ClinVar",
        DBSNP: "dbSNP",
        THOUSAND_GENOMES_SAS: provenance.OFFLINE_SOURCE_SAS,
        CLINGEN_EREPO: "Functional evidence (ClinGen ERepo)",
        MAVEDB: "Functional evidence (MaveDB)",
    }[source]


def capture_offline_provenance(collector: Any) -> None:
    """
    Records each offline bundle source's release, release date and file hash
    in the run's provenance, so a report says exactly which dated local copy
    answered it. A source the bundle cannot serve (missing, malformed, too
    old under the refuse policy) is recorded as UNKNOWN with the reason, never
    as a version. A stale copy used under the warn policy is also listed as a
    stale fallback so the report shows the warning. Never raises.
    """
    from pipeline.provenance import VersionStatus, get_stale_fallbacks, record_stale_fallback

    try:
        bundle = get_bundle()
    except OfflineDataError as exc:
        for name in SOURCES:
            collector.record(_provenance_name(name), VersionStatus.UNKNOWN, notes=f"Offline mode: {exc}")
        return

    listed = set()
    for item in bundle.provenance_entries():
        name = item["source"]
        listed.add(name)
        label = _provenance_name(name)
        if not item["usable"]:
            collector.record(label, VersionStatus.UNKNOWN, notes=f"Offline mode: {item['reason']}")
            continue
        notes = f"Offline bundle copy built {item['built_at']}."
        if item["stale"]:
            notes += f" OLDER THAN THE {bundle.max_age_days}-DAY LIMIT; used because the stale policy is 'warn'."
            stale_label = f"{DISPLAY_NAMES[name]} (offline bundle)"
            already = any(f["source"] == stale_label for f in get_stale_fallbacks())
            if not already:
                record_stale_fallback(
                    source=stale_label,
                    path=item["path"],
                    reason=f"offline copy released {item['release_date']} is older than {bundle.max_age_days} days",
                )
        collector.record(
            label,
            VersionStatus.VERSION_KNOWN,
            version=item["release"],
            release_date=item["release_date"],
            content_hash=item["sha256"],
            hash_algorithm="sha256" if item["sha256"] else None,
            endpoint=f"file://{item['path']}",
            notes=notes,
        )
    for name in SOURCES:
        if name not in listed:
            collector.record(
                _provenance_name(name), VersionStatus.UNKNOWN, notes="Offline mode: not in the offline bundle."
            )
