"""Audit STEP 6 (VEP), fallback when VEP's --database mode cannot keep up: annotate a VCF of PUBLIC benchmark calls (GIAB HG002)
with Ensembl's REST VEP (GRCh38, https://rest.ensembl.org/vep/homo_sapiens/region, 200 variants per request) and write the
answer back as a VEP-style VCF with a CSQ INFO field, so GEPER's own parser (VEPAnnotationStage._parse_vep_vcf) and
vep_check.py compare can read it exactly as they read the CLI's output.

Only send public benchmark data to this service: it is a third-party API.

    python -I audit/2026-12-17/giab/vep_rest_to_vcf.py <calls.vcf[.gz]> <out.vep.vcf>
"""

from __future__ import annotations

import gzip
import json
import sys
import time
import urllib.request

URL = (
    "https://rest.ensembl.org/vep/homo_sapiens/region?hgvs=1&canonical=1&mane=1&numbers=1&variant_class=1&shift_hgvs=1"
)
FIELDS = [
    "Allele",
    "Consequence",
    "IMPACT",
    "SYMBOL",
    "Gene",
    "Feature_type",
    "Feature",
    "BIOTYPE",
    "EXON",
    "INTRON",
    "HGVSc",
    "HGVSp",
    "CANONICAL",
    "MANE_SELECT",
    "MANE_PLUS_CLINICAL",
    "SIFT",
    "PolyPhen",
    "VARIANT_CLASS",
]


def _post(lines: list[str]) -> list[dict]:
    body = json.dumps({"variants": lines}).encode()
    req = urllib.request.Request(
        URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "qa-audit-vep-check/1.0",
        },
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503, 504) and attempt < 4:
                time.sleep(float(exc.headers.get("Retry-After") or 5 * (attempt + 1)))
                continue
            raise
    raise RuntimeError("unreachable")


def _clean(v: object) -> str:
    return "" if v is None else str(v).replace("|", "/").replace(",", "&").replace(";", "&").replace(" ", "_")


def main(inp: str, out: str) -> None:
    opener = gzip.open if inp.endswith(".gz") else open
    header, records = [], []
    with opener(inp, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("##"):
                header.append(line.rstrip("\n"))
            elif line.startswith("#"):
                cols_line = line.rstrip("\n")
            elif line.strip():
                records.append(line.rstrip("\n").split("\t"))
    by_key: dict[str, dict] = {}
    for i in range(0, len(records), 200):
        batch = records[i : i + 200]
        lines = [
            f"{r[0].removeprefix('chr')} {r[1]} {r[2] if r[2] != '.' else f'v{i + j}'} {r[3]} {r[4]} . . ."
            for j, r in enumerate(batch)
        ]
        for res in _post(lines):
            by_key[res.get("id") or res["input"].split()[2]] = res
        print(f"annotated {min(i + 200, len(records))}/{len(records)}", file=sys.stderr)
        time.sleep(0.5)
    with open(out, "w", encoding="utf-8", newline="\n") as fo:
        for h in header:
            fo.write(h + "\n")
        fo.write('##VEP="v115-REST" source=rest.ensembl.org assembly=GRCh38\n')
        fo.write(
            '##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: '
            + "|".join(FIELDS)
            + '">\n'
        )
        fo.write(cols_line + "\n")
        for j, r in enumerate(records):
            key = r[2] if r[2] != "." else f"v{(j // 200) * 200 + j % 200}"
            res = by_key.get(key)
            entries = []
            for tc in (res or {}).get("transcript_consequences", []):
                row = {
                    "Allele": tc.get("variant_allele"),
                    "Consequence": "&".join(tc.get("consequence_terms", [])),
                    "IMPACT": tc.get("impact"),
                    "SYMBOL": tc.get("gene_symbol"),
                    "Gene": tc.get("gene_id"),
                    "Feature_type": "Transcript",
                    "Feature": tc.get("transcript_id"),
                    "BIOTYPE": tc.get("biotype"),
                    "EXON": tc.get("exon"),
                    "INTRON": tc.get("intron"),
                    "HGVSc": tc.get("hgvsc"),
                    "HGVSp": tc.get("hgvsp"),
                    "CANONICAL": "YES" if tc.get("canonical") else "",
                    "MANE_SELECT": tc.get("mane_select"),
                    "MANE_PLUS_CLINICAL": tc.get("mane_plus_clinical"),
                    "SIFT": tc.get("sift_prediction"),
                    "PolyPhen": tc.get("polyphen_prediction"),
                    "VARIANT_CLASS": (res or {}).get("variant_class"),
                }
                entries.append("|".join(_clean(row[f]) for f in FIELDS))
            if not entries and res:
                term = res.get("most_severe_consequence", "intergenic_variant")
                entries.append(
                    "|".join(_clean(v) for v in [r[4].split(",")[0], term, "MODIFIER"] + [""] * (len(FIELDS) - 3))
                )
            info = r[7] if r[7] not in (".", "") else ""
            if entries:
                info = (info + ";" if info else "") + "CSQ=" + ",".join(entries)
            fo.write("\t".join(r[:7] + [info or "."] + r[8:]) + "\n")


if __name__ == "__main__":
    main(*sys.argv[1:3])
