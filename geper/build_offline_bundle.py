#!/usr/bin/env python3
"""
Builds or updates GEPER's dated offline reference-data bundle (see OFFLINE_MODE.md).

Each subcommand adds one source to the bundle directory and rewrites `manifest.json` with that source's release, release
date, build time, files and SHA-256. Run the subcommands you need, then `verify`, then copy the whole directory to the
hospital and point GEPER_OFFLINE_BUNDLE_DIR at it.

    python build_offline_bundle.py reference --bundle B --build GRCh38 --fasta GRCh38.fa \\
        --release "GRCh38.p14 primary assembly (Ensembl 113)" --release-date 2023-03-01
    python build_offline_bundle.py clinvar --bundle B --variant-summary variant_summary.txt.gz --release-date 2026-12-01
    python build_offline_bundle.py dbsnp --bundle B --vcf GCF_000001405.40.gz --tbi GCF_000001405.40.gz.tbi \\
        --release "dbSNP build 157" --release-date 2024-11-05
    python build_offline_bundle.py sas --bundle B --build GRCh37 --panel integrated_call_samples_v3.20130502.ALL.panel \\
        --vcf ALL.chr1.phase3_shapeit2_mvncall_integrated_v5b.20130502.genotypes.vcf.gz [--vcf ...]
    python build_offline_bundle.py functional-evidence --bundle B --source mavedb --genes genes.txt
    python build_offline_bundle.py verify --bundle B

The script reads files you have already downloaded; it only goes online for `functional-evidence`, which runs GEPER's
own ClinGen ERepo / MaveDB code for each listed gene. Standard library only (plus GEPER itself for that one command).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

BUNDLE_FORMAT = "geper-offline-bundle/1"
MANIFEST_NAME = "manifest.json"
BUILDS = ("GRCh37", "GRCh38")
SAS_CODES = ("SAS", "GIH", "PJL", "BEB", "STU", "ITU")

LICENCE_NOTES = {
    "reference": "Genome Reference Consortium assembly as distributed by Ensembl/NCBI: no restrictions on use or redistribution.",
    "clinvar": "NCBI ClinVar: public domain (US government work); redistribution allowed. Cite ClinVar.",
    "dbsnp": "NCBI dbSNP: public domain (US government work); redistribution allowed. Cite dbSNP.",
    "thousand_genomes_sas": (
        "1000 Genomes Project (IGSR) phase 3: released for free use under EMBL-EBI's terms; no restriction on "
        "redistributing these aggregate allele counts was found (IGSR pages re-read 2026-12-12). Cite the 1000 Genomes "
        "Project (Nature 2015) and IGSR. See docs/1000GENOMES_SAS_LICENCE_VERIFICATION.md, section (f)."
    ),
    "clingen_erepo": "ClinGen Evidence Repository: CC0. Redistribution allowed.",
    "mavedb": (
        "MaveDB: licence is set per score set. Only CC0, CC BY and CC BY-SA score sets are included (GEPER's online "
        "filter); CC BY and CC BY-SA require attribution, listed under score_sets."
    ),
}


# ============================================================================ manifest


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _iso_date(value: str) -> str:
    try:
        return _dt.date.fromisoformat(value).isoformat()
    except ValueError:
        raise SystemExit(f"error: {value!r} is not a date in YYYY-MM-DD form") from None


def load_manifest(bundle: str) -> Dict[str, Any]:
    path = os.path.join(bundle, MANIFEST_NAME)
    if not os.path.exists(path):
        return {"format": BUNDLE_FORMAT, "sources": {}}
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    if manifest.get("format") != BUNDLE_FORMAT:
        raise SystemExit(f"error: {path} is not a {BUNDLE_FORMAT} manifest")
    manifest.setdefault("sources", {})
    return manifest


def save_manifest(bundle: str, manifest: Dict[str, Any]) -> None:
    manifest["built_at"] = _now()
    path = os.path.join(bundle, MANIFEST_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def set_source(
    bundle: str,
    name: str,
    *,
    release: str,
    release_date: str,
    files: Dict[str, str],
    merge_files: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Records `name` in the manifest. `files` maps a key to a path inside the bundle; each is hashed now."""
    manifest = load_manifest(bundle)
    previous = manifest["sources"].get(name) or {}
    file_specs: Dict[str, Any] = dict(previous.get("files") or {}) if merge_files else {}
    for key, path in files.items():
        rel = os.path.relpath(path, bundle)
        if rel.startswith(".."):
            raise SystemExit(f"error: {path} is not inside the bundle directory")
        print(f"  hashing {rel} ...", flush=True)
        file_specs[key] = {"path": rel, "sha256": sha256_file(path), "bytes": os.path.getsize(path)}
    entry: Dict[str, Any] = dict(previous) if merge_files else {}
    entry.update(
        {
            "release": release,
            "release_date": release_date,
            "built_at": _now(),
            "files": file_specs,
            "licence": LICENCE_NOTES[name],
        }
    )
    entry.update(extra or {})
    manifest["sources"][name] = entry
    save_manifest(bundle, manifest)
    print(f"{name}: recorded release {release!r} dated {release_date}")


def _source_dir(bundle: str, name: str) -> str:
    path = os.path.join(bundle, name)
    os.makedirs(path, exist_ok=True)
    return path


def _open_text(path: str):
    return (
        gzip.open(path, "rt", encoding="utf-8", errors="replace")
        if path.endswith(".gz")
        else open(path, encoding="utf-8", errors="replace")
    )


def _fresh_sqlite(path: str) -> sqlite3.Connection:
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    return conn


def _bare_chrom(chrom: str) -> str:
    bare = chrom[3:] if chrom.lower().startswith("chr") else chrom
    return "MT" if bare.upper() in ("M", "MT") else bare.upper() if bare.upper() in ("X", "Y") else bare


# ============================================================================ reference


def write_fai(fasta_path: str, fai_path: str) -> None:
    """samtools-compatible `.fai` for an uncompressed FASTA whose lines within each sequence have equal length."""
    entries: List[Tuple[str, int, int, int, int]] = []
    with open(fasta_path, "rb") as handle:
        name: Optional[str] = None
        length = offset = line_bases = line_width = 0
        last_short = False
        position = 0
        for raw in handle:
            line_start = position
            position += len(raw)
            if raw.startswith(b">"):
                if name is not None:
                    entries.append((name, length, offset, line_bases, line_width))
                name = raw[1:].split()[0].decode("ascii")
                length = line_bases = line_width = 0
                offset = position
                last_short = False
                continue
            stripped = raw.rstrip(b"\r\n")
            if not stripped:
                continue
            if name is None:
                raise SystemExit("error: FASTA has sequence before its first '>' header")
            if last_short:
                raise SystemExit(f"error: sequence {name} has uneven line lengths; reformat it (e.g. samtools faidx)")
            if line_bases == 0:
                line_bases, line_width = len(stripped), len(raw)
                if offset != line_start:
                    offset = line_start
            elif len(stripped) != line_bases:
                last_short = True
            length += len(stripped)
        if name is not None:
            entries.append((name, length, offset, line_bases, line_width))
    with open(fai_path, "w", encoding="ascii") as out:
        for entry in entries:
            out.write("\t".join(str(v) for v in entry) + "\n")


def cmd_reference(args: argparse.Namespace) -> None:
    if args.fasta.endswith(".gz"):
        raise SystemExit("error: give an uncompressed FASTA (gunzip it first)")
    target_dir = _source_dir(args.bundle, "reference")
    fasta = os.path.join(target_dir, f"{args.build}.fa")
    fai = fasta + ".fai"
    print(f"copying {args.fasta} ...", flush=True)
    shutil.copyfile(args.fasta, fasta)
    print("indexing ...", flush=True)
    write_fai(fasta, fai)
    manifest = load_manifest(args.bundle)
    builds = dict((manifest["sources"].get("reference") or {}).get("builds") or {})
    builds[args.build] = args.release
    set_source(
        args.bundle,
        "reference",
        release="; ".join(f"{b}: {builds[b]}" for b in sorted(builds)),
        release_date=_iso_date(args.release_date),
        files={f"{args.build}.fa": fasta, f"{args.build}.fa.fai": fai},
        merge_files=True,
        extra={"builds": builds},
    )


# ============================================================================ ClinVar


def _clinvar_date(value: str) -> Optional[str]:
    """variant_summary's 'Jun 11, 2024' as esummary's 'YYYY/MM/DD 00:00'; '-' or blank as None."""
    value = (value or "").strip()
    if not value or value == "-":
        return None
    for fmt in ("%b %d, %Y", "%Y-%m-%d"):
        try:
            return _dt.datetime.strptime(value, fmt).strftime("%Y/%m/%d 00:00")
        except ValueError:
            continue
    return None


def _int_or_none(value: str) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def clinvar_records(
    variant_summary: str,
) -> Iterator[Tuple[int, Dict[str, Any], List[Tuple[str, str, int]], Optional[str]]]:
    """
    Groups variant_summary rows by VariationID and yields (variation_id, esummary-shaped entry, positions, rsid).

    The entry carries exactly the fields `ClinVarClient._esummary_batch` reads from a live esummary: title, obj_type,
    accession, germline_classification {description, review_status, last_evaluated, trait_set} and a one-component
    variation_set {canonical_spdi, variation_loc}. canonical_spdi is written from the GRCh38 VCF columns (GRCh37 when
    there is no GRCh38 row); the client trims shared bases before comparing, as it does for a live SPDI.
    """
    with _open_text(variant_summary) as handle:
        header = handle.readline().lstrip("#").rstrip("\n").split("\t")
        col = {name: i for i, name in enumerate(header)}
        needed = [
            "VariationID",
            "Type",
            "Name",
            "Assembly",
            "ChromosomeAccession",
            "Chromosome",
            "Start",
            "ReviewStatus",
        ]
        missing = [n for n in needed if n not in col]
        if missing:
            raise SystemExit(f"error: variant_summary has no column(s) {missing}")
        sig_col = col.get("GermlineClassification", col.get("ClinicalSignificance"))
        if sig_col is None:
            raise SystemExit("error: variant_summary has no ClinicalSignificance/GermlineClassification column")

        grouped: Dict[int, List[List[str]]] = {}
        for line in handle:
            row = line.rstrip("\n").split("\t")
            if len(row) < len(header):
                continue
            if row[col["Assembly"]] not in BUILDS:
                continue
            vid = _int_or_none(row[col["VariationID"]])
            if vid is None:
                continue
            grouped.setdefault(vid, []).append(row)

    def get(row: List[str], name: str) -> str:
        index = col.get(name)
        return row[index] if index is not None and index < len(row) else ""

    for vid, rows in grouped.items():
        by_build = {get(r, "Assembly"): r for r in rows}
        primary = by_build.get("GRCh38") or by_build["GRCh37"]
        spdi_row = primary
        spdi = None
        pos_vcf = _int_or_none(get(spdi_row, "PositionVCF"))
        ref_vcf, alt_vcf = get(spdi_row, "ReferenceAlleleVCF"), get(spdi_row, "AlternateAlleleVCF")
        accession = get(spdi_row, "ChromosomeAccession")
        if pos_vcf and ref_vcf not in ("", "na", "-") and alt_vcf not in ("", "na", "-") and accession:
            spdi = f"{accession}:{pos_vcf - 1}:{ref_vcf.upper()}:{alt_vcf.upper()}"
        locs = []
        positions: List[Tuple[str, str, int]] = []
        for build, row in sorted(by_build.items()):
            start = _int_or_none(get(row, "Start"))
            chrom = _bare_chrom(get(row, "Chromosome"))
            if start:
                locs.append({"assembly_name": build, "start": str(start), "chr": chrom})
                positions.append((build, chrom, start))
            pv = _int_or_none(get(row, "PositionVCF"))
            if pv and pv != start:
                positions.append((build, chrom, pv))
        traits = [t for t in get(primary, "PhenotypeList").split("|") if t and t != "-"]
        entry = {
            "uid": str(vid),
            "title": get(primary, "Name"),
            "obj_type": get(primary, "Type"),
            "accession": f"VCV{vid:09d}",
            "germline_classification": {
                "description": primary[sig_col],
                "review_status": get(primary, "ReviewStatus"),
                "last_evaluated": _clinvar_date(get(primary, "LastEvaluated")),
                "trait_set": [{"trait_name": t} for t in traits],
            },
            "variation_set": [{"canonical_spdi": spdi, "variation_loc": locs}],
        }
        rs = get(primary, "RS# (dbSNP)").strip()
        rsid = f"rs{rs}" if rs.isdigit() and rs != "-1" else None
        yield vid, entry, positions, rsid


def build_clinvar_sqlite(variant_summary: str, out_path: str) -> int:
    conn = _fresh_sqlite(out_path)
    conn.executescript(
        """
        CREATE TABLE record (uid TEXT PRIMARY KEY, entry TEXT NOT NULL);
        CREATE TABLE position (build TEXT, chrom TEXT, pos INTEGER, uid TEXT);
        CREATE TABLE rsid (rsid TEXT, uid TEXT);
        """
    )
    count = 0
    for vid, entry, positions, rsid in clinvar_records(variant_summary):
        uid = str(vid)
        conn.execute("INSERT INTO record VALUES (?, ?)", (uid, json.dumps(entry, separators=(",", ":"))))
        conn.executemany("INSERT INTO position VALUES (?, ?, ?, ?)", [(b, c, p, uid) for b, c, p in set(positions)])
        if rsid:
            conn.execute("INSERT INTO rsid VALUES (?, ?)", (rsid.lower(), uid))
        count += 1
    conn.executescript(
        """
        CREATE INDEX position_idx ON position (build, chrom, pos);
        CREATE INDEX rsid_idx ON rsid (rsid);
        """
    )
    conn.commit()
    conn.close()
    return count


def cmd_clinvar(args: argparse.Namespace) -> None:
    out = os.path.join(_source_dir(args.bundle, "clinvar"), "clinvar.sqlite")
    print(f"reading {args.variant_summary} ...", flush=True)
    count = build_clinvar_sqlite(args.variant_summary, out)
    release_date = _iso_date(args.release_date)
    set_source(
        args.bundle,
        "clinvar",
        release=args.release or f"ClinVar variant_summary {release_date}",
        release_date=release_date,
        files={"clinvar.sqlite": out},
        extra={"records": count, "built_from": os.path.basename(args.variant_summary)},
    )


# ============================================================================ dbSNP


def cmd_dbsnp(args: argparse.Namespace) -> None:
    if args.build != "GRCh38":
        raise SystemExit("error: only the GRCh38 dbSNP VCF is supported offline (see OFFLINE_MODE.md)")
    target_dir = _source_dir(args.bundle, "dbsnp")
    vcf = os.path.join(target_dir, f"{args.build}.vcf.gz")
    tbi = vcf + ".tbi"
    for src, dst in ((args.vcf, vcf), (args.tbi, tbi)):
        print(f"copying {src} ...", flush=True)
        shutil.copyfile(src, dst)
    set_source(
        args.bundle,
        "dbsnp",
        release=args.release,
        release_date=_iso_date(args.release_date),
        files={f"{args.build}.vcf.gz": vcf, f"{args.build}.vcf.gz.tbi": tbi},
    )


# ============================================================================ 1000 Genomes SAS


def read_panel(panel_path: str) -> Dict[str, Tuple[str, str]]:
    """sample -> (sub-population, super-population) from the 1000 Genomes `.panel` file."""
    out: Dict[str, Tuple[str, str]] = {}
    with _open_text(panel_path) as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3 or parts[0] == "sample":
                continue
            out[parts[0]] = (parts[1], parts[2])
    return out


def sas_rows(
    vcf_paths: Iterable[str], panel: Dict[str, Tuple[str, str]]
) -> Iterator[Tuple[str, int, str, str, str, Dict[str, Tuple[int, int]]]]:
    """Per VCF site and ALT: (chrom, pos, rsid, ref, alt, {code: (alt count, called alleles)}) over SAS samples."""
    for path in vcf_paths:
        with _open_text(path) as handle:
            groups: List[Optional[Tuple[str, ...]]] = []
            for line in handle:
                if line.startswith("##"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if line.startswith("#CHROM"):
                    groups = []
                    for sample in parts[9:]:
                        sub, sup = panel.get(sample, ("", ""))
                        groups.append(("SAS", sub) if sup == "SAS" and sub in SAS_CODES else None)
                    continue
                if not groups or len(parts) < 10:
                    continue
                rsids = [r for r in parts[2].split(";") if r.startswith("rs")]
                if not rsids:
                    continue
                alts = parts[4].split(",")
                alt_counts = {code: [0] * len(alts) for code in SAS_CODES}
                called = dict.fromkeys(SAS_CODES, 0)
                for genotype, codes in zip(parts[9:], groups):
                    if codes is None:
                        continue
                    gt = genotype.split(":", 1)[0].replace("|", "/")
                    for allele in gt.split("/"):
                        if allele in (".", ""):
                            continue
                        for code in codes:
                            called[code] += 1
                            if allele != "0":
                                index = int(allele) - 1
                                if 0 <= index < len(alts):
                                    alt_counts[code][index] += 1
                for i, alt in enumerate(alts):
                    counts = {code: (alt_counts[code][i], called[code]) for code in SAS_CODES if called[code]}
                    for rsid in rsids:
                        yield _bare_chrom(parts[0]), int(parts[1]), rsid, parts[3].upper(), alt.upper(), counts


def build_sas_sqlite(vcf_paths: List[str], panel_path: str, build: str, out_path: str) -> int:
    panel = read_panel(panel_path)
    fresh = not os.path.exists(out_path)
    conn = sqlite3.connect(out_path)
    if fresh:
        conn.executescript(
            """
            CREATE TABLE frequency (rsid TEXT, alt TEXT, code TEXT, ac INTEGER, an INTEGER,
                                    PRIMARY KEY (rsid, alt, code));
            CREATE TABLE site (build TEXT, chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, rsid TEXT);
            CREATE INDEX site_idx ON site (build, chrom, pos);
            """
        )
    conn.execute("DELETE FROM site WHERE build=?", (build,))
    count = 0
    for chrom, pos, rsid, ref, alt, counts in sas_rows(vcf_paths, panel):
        conn.execute("INSERT INTO site VALUES (?, ?, ?, ?, ?, ?)", (build, chrom, pos, ref, alt, rsid.lower()))
        conn.executemany(
            "INSERT OR REPLACE INTO frequency VALUES (?, ?, ?, ?, ?)",
            [(rsid.lower(), alt, code, ac, an) for code, (ac, an) in counts.items()],
        )
        count += 1
    conn.commit()
    conn.close()
    return count


def cmd_sas(args: argparse.Namespace) -> None:
    out = os.path.join(_source_dir(args.bundle, "thousand_genomes_sas"), "sas.sqlite")
    print(f"counting SAS genotypes in {len(args.vcf)} VCF file(s) ...", flush=True)
    count = build_sas_sqlite(args.vcf, args.panel, args.build, out)
    manifest = load_manifest(args.bundle)
    builds = sorted(set((manifest["sources"].get("thousand_genomes_sas") or {}).get("builds") or []) | {args.build})
    set_source(
        args.bundle,
        "thousand_genomes_sas",
        release=args.release,
        release_date=_iso_date(args.release_date),
        files={"sas.sqlite": out},
        extra={"builds": builds, "sites_added": count},
    )


# ============================================================================ functional evidence


def _read_genes(path: str) -> List[str]:
    with open(path, encoding="utf-8") as handle:
        genes = [line.split("#", 1)[0].strip().upper() for line in handle]
    return sorted({g for g in genes if g})


def cmd_functional_evidence(args: argparse.Namespace) -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from pipeline.functional_evidence import offline_provider

    genes = _read_genes(args.genes)
    if not genes:
        raise SystemExit("error: the genes file lists no genes")
    if args.source == "clingen_erepo":
        from pipeline.functional_evidence.erepo_provider import ErepoFunctionalEvidenceProvider

        provider: Any = ErepoFunctionalEvidenceProvider()
        to_payload = offline_provider.erepo_index_to_payload
    else:
        from pipeline.functional_evidence.mavedb_provider import MaveDBFunctionalEvidenceProvider

        provider = MaveDBFunctionalEvidenceProvider()
        to_payload = offline_provider.mavedb_index_to_payload
    if not provider.is_available():
        raise SystemExit(f"error: the {args.source} provider is switched off in GEPER's settings")

    out = os.path.join(_source_dir(args.bundle, args.source), f"{args.source}.sqlite")
    conn = _fresh_sqlite(out)
    conn.execute("CREATE TABLE gene_index (gene TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    score_sets: Dict[str, Optional[str]] = {}
    failed: List[str] = []
    for gene in genes:
        print(f"  {gene} ...", flush=True)
        try:
            index = provider.fetch_gene_index(gene)
        except Exception as exc:  # noqa: BLE001 - report every gene that could not be captured, then stop
            failed.append(f"{gene}: {exc}")
            continue
        payload = to_payload(index)
        conn.execute("INSERT INTO gene_index VALUES (?, ?)", (gene, json.dumps(payload, separators=(",", ":"))))
        records = [r for value in payload.values() for r in (value if isinstance(value, list) else [value])]
        for record in records:
            if record.get("score_set_urn"):
                score_sets[record["score_set_urn"]] = record.get("publication")
    conn.commit()
    conn.close()
    if failed:
        os.remove(out)
        raise SystemExit("error: these genes could not be captured, nothing was written:\n  " + "\n  ".join(failed))
    today = _dt.date.today().isoformat()
    set_source(
        args.bundle,
        args.source,
        release=f"{args.source} API snapshot {today}",
        release_date=today,
        files={f"{args.source}.sqlite": out},
        extra={
            "genes": genes,
            "score_sets": [{"urn": urn, "publication": pub} for urn, pub in sorted(score_sets.items())],
        },
    )


# ============================================================================ verify


def cmd_verify(args: argparse.Namespace) -> None:
    manifest = load_manifest(args.bundle)
    today = _dt.date.today()
    problems = 0
    for name, entry in sorted(manifest["sources"].items()):
        age = (today - _dt.date.fromisoformat(entry["release_date"])).days
        print(f"{name}: {entry['release']} (released {entry['release_date']}, {age} days old)")
        for key, spec in sorted(entry.get("files", {}).items()):
            path = os.path.join(args.bundle, spec["path"])
            if not os.path.isfile(path):
                print(f"  MISSING {key}: {spec['path']}")
                problems += 1
            elif sha256_file(path) != spec.get("sha256"):
                print(f"  CHANGED {key}: hash does not match the manifest")
                problems += 1
            else:
                print(f"  ok {key}")
    if problems:
        raise SystemExit(f"{problems} problem(s) found")
    print("bundle verified")


# ============================================================================ CLI


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("--bundle", required=True, help="bundle directory (created if missing)")
        p.set_defaults(func=func)
        return p

    p = add("reference", cmd_reference)
    p.add_argument("--build", choices=BUILDS, required=True)
    p.add_argument("--fasta", required=True, help="uncompressed FASTA for the build")
    p.add_argument("--release", required=True)
    p.add_argument("--release-date", required=True)

    p = add("clinvar", cmd_clinvar)
    p.add_argument("--variant-summary", required=True, help="NCBI variant_summary.txt.gz")
    p.add_argument("--release", default=None)
    p.add_argument("--release-date", required=True, help="the date NCBI published that file")

    p = add("dbsnp", cmd_dbsnp)
    p.add_argument("--build", choices=BUILDS, default="GRCh38")
    p.add_argument("--vcf", required=True)
    p.add_argument("--tbi", required=True)
    p.add_argument("--release", required=True)
    p.add_argument("--release-date", required=True)

    p = add("sas", cmd_sas)
    p.add_argument("--build", choices=BUILDS, required=True)
    p.add_argument("--panel", required=True, help="integrated_call_samples_v3.20130502.ALL.panel")
    p.add_argument("--vcf", action="append", required=True, help="a phase 3 per-chromosome VCF (repeat)")
    p.add_argument("--release", default="1000 Genomes phase 3 (20130502)")
    p.add_argument("--release-date", default="2015-02-20")

    p = add("functional-evidence", cmd_functional_evidence)
    p.add_argument("--source", choices=("clingen_erepo", "mavedb"), required=True)
    p.add_argument("--genes", required=True, help="text file, one gene symbol per line")

    add("verify", cmd_verify)

    args = parser.parse_args(argv)
    os.makedirs(args.bundle, exist_ok=True)
    args.func(args)


if __name__ == "__main__":
    main()
