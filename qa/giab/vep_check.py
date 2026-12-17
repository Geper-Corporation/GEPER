"""Audit STEP 6 (VEP): GEPER's VEP stage against REAL Ensembl VEP output for the GIAB HG002 calls.

  cmd     <in.vcf> <out.vcf>  -> prints the command VEPAnnotationStage._build_vep_cmd builds, as JSON (run it in the VEP image,
                                 with --cache/--offline/--fork swapped for --database: no 20 GB cache is available here).
  compare <vep.vcf> <out.json> -> parses <vep.vcf> with VEPAnnotationStage._parse_vep_vcf (GEPER's own parser) and checks, per
                                 variant, the entry GEPER picks against VEP's own fields in the SAME record: is the chosen
                                 transcript the MANE Select one, does the consequence match VEP's most severe term for that
                                 allele, are all CSQ consequence terms known to GEPER's severity table.

<vep.vcf> is either the VEP CLI's --vcf output or the REST-derived file written by vep_rest_to_vcf.py (same CSQ layout).
"""

from __future__ import annotations

import json
import sys

from pipeline.vep.stage import _SEVERITY_RANK, VEPAnnotationStage


def cmd(inp: str, out: str) -> None:
    print(json.dumps(VEPAnnotationStage({"vep": {}})._build_vep_cmd("vep", inp, out)))


def compare(vep_vcf: str, out_json: str) -> None:
    stage = VEPAnnotationStage({"vep": {}})
    parsed = stage._parse_vep_vcf(vep_vcf)
    fields: list[str] = []
    records = []
    for line in open(vep_vcf, encoding="utf-8"):
        if line.startswith("##INFO=<ID=CSQ"):
            fields = line.split("Format: ")[1].rstrip('">\n').split("|")
        elif not line.startswith("#"):
            records.append(line.rstrip("\n").split("\t"))
    unknown_terms: dict[str, int] = {}
    not_mane, mismatch, examples = 0, 0, []
    consequence_differs: dict[str, int] = {}
    hgvs_p_differs = 0
    coding = 0
    for ann, rec in zip(parsed, records):
        info = dict(kv.split("=", 1) for kv in rec[7].split(";") if "=" in kv)
        entries = [dict(zip(fields, e.split("|"))) for e in info.get("CSQ", "").split(",") if e]
        for e in entries:
            for t in e.get("Consequence", "").split("&"):
                if t and t not in _SEVERITY_RANK:
                    unknown_terms[t] = unknown_terms.get(t, 0) + 1
        mane = [e for e in entries if e.get("MANE_SELECT")]
        if not mane or not any(e.get("HGVSc") for e in mane):
            continue
        coding += 1
        m = mane[0]
        if ann.transcript_id != m.get("Feature"):
            not_mane += 1
            m_terms = m["Consequence"].split("&")
            if ann.consequence not in m_terms:
                key = f"{ann.consequence} (GEPER) vs {m['Consequence']} (MANE)"
                consequence_differs[key] = consequence_differs.get(key, 0) + 1
            if (ann.hgvs_p or "") != (m.get("HGVSp") or ""):
                hgvs_p_differs += 1
            differs = ann.hgvs_c != m.get("HGVSc") or ann.consequence not in m_terms
            if differs:
                mismatch += 1
                if len(examples) < 15:
                    examples.append(
                        {
                            "variant": f"{rec[0]}:{rec[1]} {rec[3]}>{rec[4]}",
                            "geper_pick": {
                                "transcript": ann.transcript_id,
                                "gene": ann.gene_symbol,
                                "consequence": ann.consequence,
                                "hgvs_c": ann.hgvs_c,
                            },
                            "mane_select": {
                                "transcript": m.get("Feature"),
                                "id": m.get("MANE_SELECT"),
                                "gene": m.get("SYMBOL"),
                                "consequence": m.get("Consequence"),
                                "hgvs_c": m.get("HGVSc"),
                            },
                        }
                    )
    result = {
        "records": len(records),
        "parsed": len(parsed),
        "with_mane_select_hgvs": coding,
        "geper_pick_not_mane": not_mane,
        "geper_pick_differs_from_mane_in_consequence_or_hgvs": mismatch,
        "consequence_differs_from_mane": consequence_differs,
        "hgvs_p_differs_from_mane": hgvs_p_differs,
        "csq_terms_unknown_to_geper_severity_table": unknown_terms,
        "examples": examples,
    }
    json.dump(result, open(out_json, "w", encoding="utf-8"), indent=1)
    print(json.dumps({k: v for k, v in result.items() if k != "examples"}, indent=1))


if __name__ == "__main__":
    {"cmd": cmd, "compare": compare}[sys.argv[1]](*sys.argv[2:])
