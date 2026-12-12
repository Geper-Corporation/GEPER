"""
GenomeIndia (GI-DB) allele frequencies -- a LICENCE-GATED, LOCAL-FILE-ONLY provider.

INDIA-READINESS WORKSTREAM, item 1 (docs/india_readiness/01_GENOME_INDIA_GI_DB.md). Read that document before enabling this.

What this module is
=====================
A query layer over a GenomeIndia allele-frequency file the LABORATORY already holds under a licence or written permission that
covers commercial clinical use. It answers "what is this exact chrom/pos/ref/alt's allele frequency in the GenomeIndia cohort"
from that file, with the licence reference, the dataset release and the file's SHA-256 attached to every answer as provenance.

What this module deliberately is NOT
======================================
* NOT a client of any live GenomeIndia service. GI-DB (gidb.igib.res.in) documents a public query API, and the IBDC GenomeIndia
  page lists a summary allele-frequency download, but the GI-DB terms of use are reported to prohibit commercial exploitation
  "including product development or services" without explicit written permission from the DBT authorities and data
  custodians, and to restrict clinical decision-making on the data alone (wording UNVERIFIED: the hosts could not be reached
  from the development environment on 2026-12-08; see the workstream document). A live client would repeat exactly the
  IndiGenomes problem (annotation/indigenomes.py: built, then retired on 2026-08-08 for licensing). This module therefore has
  NO network code at all, and a test pins that.
* NOT wired into the ACMG rule engine or the report. Using a new population frequency as PM2/BA1/BS1 evidence changes
  classifications; that is a clinical-validation decision (docs/india_readiness/03_CLINICAL_VALIDATION_PROGRAMME.md), not a
  data-integration one. Until it is made, this provider can only be called directly.
* NOT a substitute for IndiGenomes, which stays disabled (CONFIG.indigenomes.ENABLED defaults to False and is not touched here).

Fail-closed gate
=================
`GenomeIndiaLookup.query_variant` returns `skipped` with a stated reason, and never reads the file, unless ALL of these hold:
  1. GEPER_GENOME_INDIA_ENABLED is exactly "true";
  2. a licence attestation is configured: GEPER_GENOME_INDIA_LICENCE_REFERENCE (the permission / agreement number),
     GEPER_GENOME_INDIA_LICENCE_GRANTED_BY (who granted it) and GEPER_GENOME_INDIA_COMMERCIAL_CLINICAL_USE_PERMITTED exactly
     "yes" (the person configuring it asserts the licence covers commercial clinical use -- this is a recorded attestation that
     Legal must back, not something software can verify);
  3. GEPER_GENOME_INDIA_RELEASE names the dataset release, and GEPER_GENOME_INDIA_SHA256 is the SHA-256 of the file;
  4. GEPER_GENOME_INDIA_SITES_VCF is a bgzip-compressed, tabix-indexed sites VCF whose bytes hash to that SHA-256 (checked once
     per file identity; a file replaced under a running process is re-hashed and refused if it no longer matches);
  5. the run's assembly is GRCh38 (GI-DB documents GRCh38/hg38; a GRCh37 query is refused rather than risk a coordinate
     collision).

The file format is a sites VCF carrying AC/AN/AF in INFO, the same shape gnomAD ships. The licensed delivery's own format is not
publicly documented; converting it into this shape is a one-off, recorded data-engineering step (the workstream document gives
the procedure), so that this module never has to guess at an undocumented format.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

SOURCE_NAME = "GenomeIndia (GI-DB)"

#: Every environment variable this provider reads, in one place (the workstream document lists the same names).
ENV_ENABLED = "GEPER_GENOME_INDIA_ENABLED"
ENV_SITES_VCF = "GEPER_GENOME_INDIA_SITES_VCF"
ENV_SHA256 = "GEPER_GENOME_INDIA_SHA256"
ENV_RELEASE = "GEPER_GENOME_INDIA_RELEASE"
ENV_LICENCE_REFERENCE = "GEPER_GENOME_INDIA_LICENCE_REFERENCE"
ENV_LICENCE_GRANTED_BY = "GEPER_GENOME_INDIA_LICENCE_GRANTED_BY"
ENV_COMMERCIAL_CLINICAL = "GEPER_GENOME_INDIA_COMMERCIAL_CLINICAL_USE_PERMITTED"
ENV_TABIX = "GEPER_GENOME_INDIA_TABIX"
#: The validation manifest written by annotation/population_dataset_validator.py for this exact file.
ENV_MANIFEST = "GEPER_GENOME_INDIA_MANIFEST"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_INFO_KV_RE = re.compile(r"(\w[\w.\-]*)=([^;]*)")

Runner = Callable[[Sequence[str]], Tuple[int, str, str]]


@dataclass(frozen=True)
class GenomeIndiaLicence:
    """The recorded attestation the gate requires. Every field is carried into each answer's provenance."""

    reference: str
    granted_by: str
    release: str
    sha256: str
    sites_vcf: str
    manifest: str = ""


def resolve_licence(environ: Optional[Mapping[str, str]] = None) -> Tuple[Optional[GenomeIndiaLicence], str]:
    """`(licence, "")` when every gate condition that does not need the file holds, else `(None, reason)`. Never raises."""
    env = os.environ if environ is None else environ
    if (env.get(ENV_ENABLED) or "").strip() != "true":
        return None, f"GenomeIndia integration disabled ({ENV_ENABLED} is not 'true')."
    missing = [
        name
        for name in (ENV_LICENCE_REFERENCE, ENV_LICENCE_GRANTED_BY, ENV_RELEASE, ENV_SHA256, ENV_SITES_VCF, ENV_MANIFEST)
        if not (env.get(name) or "").strip()
    ]
    if missing:
        return None, f"GenomeIndia licence attestation incomplete: {', '.join(missing)} not set."
    if (env.get(ENV_COMMERCIAL_CLINICAL) or "").strip() != "yes":
        return None, (
            f"GenomeIndia not enabled: {ENV_COMMERCIAL_CLINICAL} is not 'yes' -- no attestation that the licence covers "
            "commercial clinical use."
        )
    sha = (env.get(ENV_SHA256) or "").strip().lower()
    if not _SHA256_RE.match(sha):
        return None, f"{ENV_SHA256} is not a 64-character hexadecimal SHA-256."
    return (
        GenomeIndiaLicence(
            reference=env[ENV_LICENCE_REFERENCE].strip(),
            granted_by=env[ENV_LICENCE_GRANTED_BY].strip(),
            release=env[ENV_RELEASE].strip(),
            sha256=sha,
            sites_vcf=env[ENV_SITES_VCF].strip(),
            manifest=env[ENV_MANIFEST].strip(),
        ),
        "",
    )


def _default_runner(cmd: Sequence[str]) -> Tuple[int, str, str]:
    proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=30)  # noqa: S603 -- fixed argv, no shell
    return proc.returncode, proc.stdout, proc.stderr


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _manifest_problem(licence: GenomeIndiaLicence) -> str:
    """'' when the validation manifest (annotation/population_dataset_validator.py) passed every check for THIS file and
    release, else the reason. The manifest is the reviewed record of why the hash was trusted: GRCh38 contigs, sites-only
    (no individual genotypes), AF/AC/AN consistency, sorted, indexed."""
    try:
        with open(licence.manifest, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        return f"GenomeIndia validation manifest '{licence.manifest}' could not be read: {exc}"
    if not isinstance(manifest, dict) or manifest.get("schema") != "geper.population_dataset_manifest/1":
        return "GenomeIndia validation manifest is not a geper.population_dataset_manifest/1 document."
    if (manifest.get("file") or {}).get("sha256") != licence.sha256:
        return "GenomeIndia validation manifest was written for a different file (SHA-256 differs)."
    if manifest.get("release") != licence.release:
        return f"GenomeIndia validation manifest is for release '{manifest.get('release')}', not '{licence.release}'."
    if manifest.get("valid") is not True:
        failed = [c.get("name") for c in manifest.get("checks") or [] if not c.get("passed")]
        return f"GenomeIndia dataset failed validation ({', '.join(map(str, failed)) or 'unknown'}); it is not used."
    return ""


def _parse_af_ac_an(info: str) -> Dict[str, Any]:
    fields = dict(_INFO_KV_RE.findall(info or ""))

    def _num(key: str, cast: Callable[[str], Any]) -> Any:
        try:
            value = cast(fields[key].split(",")[0])
        except (KeyError, ValueError):
            return None
        return value

    return {"af": _num("AF", float), "ac": _num("AC", int), "an": _num("AN", int)}


class GenomeIndiaLookup:
    """Orchestrator-shaped facade (same result shape as `annotation.indigenomes.IndiGenomesLookup`). Never raises."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None, runner: Optional[Runner] = None) -> None:
        self._environ = environ
        self._runner = runner or _default_runner
        # (path, size, mtime_ns) -> verified digest; a replaced file has a new identity and is hashed again.
        self._verified: Dict[Tuple[str, int, int], str] = {}

    def _verify_file(self, licence: GenomeIndiaLicence) -> str:
        """'' when the file and its index are present and the file hashes to the attested SHA-256, else the reason."""
        path = licence.sites_vcf
        if not os.path.isfile(path):
            return f"GenomeIndia sites VCF '{path}' does not exist."
        if not (os.path.isfile(path + ".tbi") or os.path.isfile(path + ".csi")):
            return f"GenomeIndia sites VCF '{path}' has no tabix index (.tbi or .csi)."
        st = os.stat(path)
        identity = (path, st.st_size, st.st_mtime_ns)
        digest = self._verified.get(identity)
        if digest is None:
            try:
                digest = _sha256_file(path)
            except OSError as exc:
                return f"GenomeIndia sites VCF could not be read: {exc}"
            self._verified[identity] = digest
        if digest != licence.sha256:
            return (
                f"GenomeIndia sites VCF SHA-256 {digest} does not match the attested {licence.sha256}; the file is not the "
                "licensed dataset release and is not used."
            )
        return _manifest_problem(licence)

    def query_variant(self, chrom: str, pos: int, ref: str, alt: str, assembly: Optional[str]) -> Dict[str, Any]:
        licence, reason = resolve_licence(self._environ)
        if licence is None:
            return {"skipped": True, "found": False, "reason": reason}
        if (assembly or "").strip() not in ("GRCh38", "hg38"):
            return {
                "skipped": True,
                "found": False,
                "reason": f"GenomeIndia frequencies are GRCh38 only; this run's assembly is '{assembly}'.",
            }
        problem = self._verify_file(licence)
        if problem:
            return {"skipped": True, "found": False, "reason": problem}

        provenance = {
            "source": SOURCE_NAME,
            "release": licence.release,
            "dataset_sha256": licence.sha256,
            "licence_reference": licence.reference,
            "licence_granted_by": licence.granted_by,
        }
        bare = chrom[3:] if chrom.lower().startswith("chr") else chrom
        env = os.environ if self._environ is None else self._environ
        tabix = (env.get(ENV_TABIX) or "tabix").strip()
        results = []
        for contig in (f"chr{bare}", bare):
            try:
                code, out, err = self._runner([tabix, licence.sites_vcf, f"{contig}:{pos}-{pos}"])
            except (OSError, subprocess.SubprocessError) as exc:
                return {"skipped": False, "found": False, "error": f"tabix could not run: {type(exc).__name__}", **provenance}
            results.append((code, out, err))
            if code == 0 and out.strip():
                break
        code, out, err = results[-1]
        if code != 0:
            return {"skipped": False, "found": False, "error": f"tabix exit {code}: {(err or '').strip()[:200]}", **provenance}
        for line in out.splitlines():
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 8:
                continue
            try:
                record_pos = int(fields[1])
            except ValueError:
                continue
            alts = [a.upper() for a in fields[4].split(",")]
            # Exact allele match, never position alone (the discipline of every frequency source in this codebase).
            if record_pos != pos or fields[3].upper() != ref.upper() or alt.upper() not in alts:
                continue
            if len(alts) > 1:
                # A multi-allelic record's AC/AF are per-ALT lists; take this ALT's entry, never the first by default.
                index = alts.index(alt.upper())
                info = dict(_INFO_KV_RE.findall(fields[7]))
                parsed: Dict[str, Any] = {}
                for key, cast in (("AF", float), ("AC", int)):
                    values = (info.get(key) or "").split(",")
                    try:
                        parsed[key.lower()] = cast(values[index])
                    except (IndexError, ValueError):
                        parsed[key.lower()] = None
                parsed["an"] = _parse_af_ac_an(fields[7])["an"]
            else:
                parsed = _parse_af_ac_an(fields[7])
            return {"skipped": False, "found": True, **parsed, **provenance}
        return {"skipped": False, "found": False, **provenance}
