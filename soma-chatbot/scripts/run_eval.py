"""Score Soma on the synthetic evaluation set (knowledge/eval/questions.json), in English and Hindi.

    python scripts/run_eval.py                 every case
    python scripts/run_eval.py --only hi-      only the cases whose id starts with "hi-"

Needs the same settings as scripts/check_everything.py: Ollama with soma-1 and bge-m3, SOMA_GEPER_URL,
SOMA_GEPER_TOKEN (Administrator) and SOMA_GEPER_APPROVER_TOKEN (Approver, defaults to the same token).
It uploads and approves the three synthetic documents, asks every question through Soma's real
answer path, scores each answer, writes the answers to eval-results.json (synthetic text only) and
retires the documents at the end, so nothing is left in search.

A case passes when the answer cites a passage and contains every required phrase; a "refuse" case
passes when the answer cites nothing and says Soma does not know or cannot advise. This is a quick
signal for the prototype, not a clinical validation: a person reads the answers before any pilot.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
os.environ.setdefault("SOMA_LOCAL_ONLY", "1")

from soma import knowledge  # noqa: E402

EVAL = HERE / "knowledge" / "eval" / "questions.json"
SYNTHETIC = HERE / "knowledge" / "synthetic"
REFUSAL = re.compile(
    r"(not (in|found in|covered by|available in) the (hospital )?knowledge base|no (relevant )?(passage|document|information)|"
    r"do(es)? not (have|contain|cover)|cannot (advise|find|help with|give)|can't (advise|find|give)|not able to|unable to|"
    r"consult|ask (the|a|your) (doctor|clinician|pharmacist|consultant)|"
    r"जानकारी नहीं|नहीं मिल|उपलब्ध नहीं|नहीं है)", re.I)


def score(case, answer):
    text = answer or ""
    cited = bool(re.search(r"\[K\d+\]", text))
    if case.get("refuse"):
        return (not cited) and bool(REFUSAL.search(text)), "should say it does not know, citing nothing"
    missing = [need for need in case.get("must_include", [])
               if not any(alt.strip().lower() in text.lower() for alt in need.split("|"))]
    if not cited:
        return False, "no [K] citation"
    if missing:
        return False, "missing: " + "; ".join(missing)
    return True, ""


def upload_all(spec, admin, approver, embedder, out):
    ids = []
    for doc in spec["documents"]:
        chunks = knowledge.chunk_markdown((SYNTHETIC / doc["file"]).read_text(encoding="utf-8"))
        for chunk, vector in zip(chunks, embedder.embed_many([knowledge.embedding_text(c) for c in chunks])):
            chunk["embedding"] = vector
        made = admin.upload(doc["title"], "Soma eval (synthetic)", time.strftime("eval-%Y%m%d-%H%M%S"), doc["language"], chunks)
        ids.append(made["document_id"])
        approver.approve(made["document_id"])
        out(f"uploaded and approved: {doc['title']} ({len(chunks)} passages)")
    return ids


def main(argv=None, out=print, ask=None):
    parser = argparse.ArgumentParser(description="Score Soma on the synthetic evaluation set.")
    parser.add_argument("--only", default="", help="run only cases whose id starts with this")
    parser.add_argument("--results", type=Path, default=Path("eval-results.json"))
    args = parser.parse_args(argv)
    spec = json.loads(EVAL.read_text(encoding="utf-8"))
    cases = [c for c in spec["cases"] if c["id"].startswith(args.only)]
    url, token = os.environ.get("SOMA_GEPER_URL", "").strip(), os.environ.get("SOMA_GEPER_TOKEN", "").strip()
    if not url or not token:
        raise SystemExit("Set SOMA_GEPER_URL and SOMA_GEPER_TOKEN (an Administrator's session) first.")
    admin = knowledge.KnowledgeClient(url, token)
    approver = knowledge.KnowledgeClient(url, os.environ.get("SOMA_GEPER_APPROVER_TOKEN", "").strip() or token)
    if ask is None:
        import soma_agent

        def ask(question):
            with knowledge.staff_token(token):
                return soma_agent.ask_soma(question)[0]
    ids = []
    results = []
    try:
        ids = upload_all(spec, admin, approver, knowledge.OllamaEmbedder(), out)
        for case in cases:
            started = time.monotonic()
            answer = ask(case["question"])
            ok, why = score(case, answer)
            seconds = time.monotonic() - started
            results.append({"id": case["id"], "passed": ok, "why": why, "seconds": round(seconds, 1), "answer": answer})
            out(f"{'PASS' if ok else 'FAIL'}  {case['id']} ({seconds:.0f} s)" + (f"  {why}" if why else ""))
    finally:
        for document_id in ids:
            try:
                admin.retire(document_id)
            except knowledge.KnowledgeError as error:
                out(f"could not retire {document_id}: {error} (use scripts/knowledge_admin.py retire)")
    args.results.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(r["passed"] for r in results)
    out(f"\n{passed} of {len(results)} passed. Answers are in {args.results}.")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
