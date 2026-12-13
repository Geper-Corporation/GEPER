"""One end-to-end check of Soma on this machine: the model, the embeddings, GEPER's knowledge base,
a cited answer, and (when the voice services run) speech in and speech out.

    python scripts/check_everything.py              every check whose settings are present
    python scripts/check_everything.py --quick      skip the slow model checks (tool calling, the cited answer)

Each step prints PASS, FAIL or SKIP with what to do next. The exit code is 0 only when nothing FAILs.

Settings (environment variables; tokens never on the command line):
  SOMA_OLLAMA_URL            Ollama, default http://127.0.0.1:11434
  SOMA_EMBED_MODEL           embedding model, default bge-m3
  SOMA_GEPER_URL             GEPER's API, e.g. http://127.0.0.1:8000 (skips the knowledge-base steps when unset)
  SOMA_GEPER_TOKEN           an Administrator's GEPER session token (uploads and, at the end, removes the test document)
  SOMA_GEPER_APPROVER_TOKEN  an Approver's GEPER session token (approves it); defaults to SOMA_GEPER_TOKEN
  SOMA_STT_URL               the speech-to-text service, e.g. http://127.0.0.1:9001
  SOMA_TTS_URL               the voice service, e.g. http://127.0.0.1:9002

The knowledge-base steps upload ONE synthetic document (knowledge/synthetic/sample-labelling-and-transport-sop.md),
approve it, search it, ask Soma a question that needs it, and then retire it, so nothing is left in search. GEPER keeps
the retired record for its audit trail. Use a test GEPER, never a hospital's live one.
"""
import argparse
import io
import os
import struct
import sys
import time
import wave
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "scripts"))

os.environ.setdefault("SOMA_LOCAL_ONLY", "1")  # hospital mode: no tool that reaches the internet

from soma import knowledge  # noqa: E402

TEST_DOCUMENT = HERE / "knowledge" / "synthetic" / "sample-labelling-and-transport-sop.md"
TEST_QUESTION = "How should a blood tube be labelled at the bedside, and how many identifiers does the label need?"
SPOKEN = "Label every tube with two identifiers."


class Report:
    def __init__(self, out=print):
        self.out = out
        self.rows = []

    def add(self, verdict, name, detail=""):
        self.rows.append((verdict, name))
        self.out(f"{verdict:<4}  {name}" + (f"\n      {detail}" if detail else ""))

    @property
    def failed(self):
        return any(v == "FAIL" for v, _ in self.rows)


def _env(name):
    return os.environ.get(name, "").strip()


def check_model(report, quick):
    import check_model as cm
    url = knowledge.ollama_base_url()
    model = cm.CHOICE["alias"]
    try:
        caps = cm.capabilities(url, model, 30)
    except Exception as error:  # noqa: BLE001  any failure is reported, not raised
        report.add("FAIL", f"Ollama has {model}", f"{type(error).__name__}. Start Ollama and run setup.ps1 -Auto "
                   "(or deploy/prepare-model.sh --auto).")
        return False
    if "tools" not in caps:
        report.add("FAIL", f"{model} supports tool calling", "Ollama does not list 'tools'. Update Ollama and rebuild soma-1.")
        return False
    report.add("PASS", f"Ollama has {model} with tool calling")
    if quick:
        report.add("SKIP", "the model picks the right tools", "--quick")
        return True
    lines = []
    ok = cm.run(url, model, out=lines.append) == 0
    report.add("PASS" if ok else "FAIL", "the model picks the right tools (English, Hindi, none)",
               "" if ok else " / ".join(str(x) for x in lines[-3:]))
    return True


def check_embeddings(report):
    try:
        vector = knowledge.OllamaEmbedder().embed("sample labelling")
    except knowledge.KnowledgeError as error:
        report.add("FAIL", "embeddings", f"{error} (ollama pull bge-m3)")
        return None
    report.add("PASS", f"embeddings ({len(vector)} numbers per passage)")
    return knowledge.OllamaEmbedder()


def check_knowledge_base(report, embedder, quick):
    url, admin = _env("SOMA_GEPER_URL"), _env("SOMA_GEPER_TOKEN")
    approver = _env("SOMA_GEPER_APPROVER_TOKEN") or admin
    if not url or not admin:
        report.add("SKIP", "GEPER knowledge base", "set SOMA_GEPER_URL and SOMA_GEPER_TOKEN (an Administrator's session)")
        return
    if embedder is None:
        report.add("SKIP", "GEPER knowledge base", "needs the embedding model first")
        return
    try:
        uploader = knowledge.KnowledgeClient(url, admin)
    except knowledge.KnowledgeError as error:
        report.add("FAIL", "GEPER address", str(error))
        return
    chunks = knowledge.chunk_markdown(TEST_DOCUMENT.read_text(encoding="utf-8"))
    document_id = None
    try:
        for chunk, vector in zip(chunks, embedder.embed_many([knowledge.embedding_text(c) for c in chunks])):
            chunk["embedding"] = vector
        made = uploader.upload("Soma end-to-end check (synthetic)", "check_everything.py", time.strftime("check-%Y%m%d-%H%M%S"),
                               "en", chunks)
        document_id = made.get("document_id")
        report.add("PASS", f"upload a synthetic document as a draft ({made.get('chunk_count')} passages)")
        knowledge.KnowledgeClient(url, approver).approve(document_id)
        report.add("PASS", "approve it")
        query = embedder.embed(TEST_QUESTION)
        results = uploader.search(TEST_QUESTION, query, 3)
        hit = bool(results) and results[0].get("document_id") == document_id
        report.add("PASS" if hit else "FAIL", "search finds it first",
                   "" if hit else "another document ranked higher; retire old test documents with scripts/knowledge_admin.py")
        if quick:
            report.add("SKIP", "Soma answers with a citation", "--quick")
        else:
            check_cited_answer(report, admin)
    except knowledge.NotAllowed as error:
        report.add("FAIL", "GEPER role", f"{error} Upload needs an Administrator, approval an Approver "
                   "(set SOMA_GEPER_APPROVER_TOKEN).")
    except knowledge.KnowledgeError as error:
        report.add("FAIL", "GEPER knowledge base", str(error))
    finally:
        if document_id:
            try:
                uploader.retire(document_id)
                report.add("PASS", "remove the test document from search")
            except knowledge.KnowledgeError as error:
                report.add("FAIL", "remove the test document", f"{error} Retire {document_id} with scripts/knowledge_admin.py.")


def check_cited_answer(report, token):
    import soma_agent
    started = time.monotonic()
    with knowledge.staff_token(token):
        answer, _ = soma_agent.ask_soma(TEST_QUESTION)
    seconds = time.monotonic() - started
    cited = "[K1]" in answer
    names_two = "two" in answer.lower() or "2" in answer
    report.add("PASS" if cited and names_two else "FAIL", f"Soma answers from the document with a citation ({seconds:.0f} s)",
               "" if cited and names_two else "answer: " + " ".join(answer.split())[:300])


def silent_wav(seconds=1.0, rate=16000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(rate * seconds))
    return buffer.getvalue()


def check_voice(report):
    stt, tts = _env("SOMA_STT_URL").rstrip("/"), _env("SOMA_TTS_URL").rstrip("/")
    spoken = None
    if not tts:
        report.add("SKIP", "Soma's voice", "set SOMA_TTS_URL once the voice service runs (optional on a laptop: slow on a processor)")
    else:
        try:
            started = time.monotonic()
            response = requests.post(tts + "/speak", json={"text": SPOKEN, "language": "en"}, timeout=(5, 900))
            response.raise_for_status()
            spoken = response.content
            report.add("PASS", f"Soma speaks a sentence in the cloned voice ({time.monotonic() - started:.0f} s)")
        except requests.RequestException as error:
            report.add("FAIL", "Soma's voice", f"{type(error).__name__}: is the voice service running at {tts}?")
    if not stt:
        report.add("SKIP", "speech-to-text", "set SOMA_STT_URL once the speech service runs")
        return
    try:
        started = time.monotonic()
        response = requests.post(stt + "/transcribe?language=en", data=spoken or silent_wav(),
                                 headers={"Content-Type": "audio/wav"}, timeout=(5, 300))
        response.raise_for_status()
        text = response.json().get("text", "")
    except (requests.RequestException, ValueError) as error:
        report.add("FAIL", "speech-to-text", f"{type(error).__name__}: is the speech service running at {stt}?")
        return
    seconds = time.monotonic() - started
    if spoken is None:
        report.add("PASS", f"speech-to-text answers ({seconds:.0f} s; checked with silence, set SOMA_TTS_URL for a real round trip)")
        return
    heard = {w.strip(".,").lower() for w in text.split()}
    ok = {"label", "tube", "identifiers"} <= heard or len({"label", "tube", "two", "identifiers"} & heard) >= 3
    report.add("PASS" if ok else "FAIL", f"speech-to-text hears Soma's sentence back ({seconds:.0f} s)",
               "" if ok else f"heard: {text[:200]!r}")


def main(argv=None, out=print):
    parser = argparse.ArgumentParser(description="One end-to-end check of Soma on this machine.")
    parser.add_argument("--quick", action="store_true", help="skip the slow model checks")
    args = parser.parse_args(argv)
    report = Report(out)
    out("Soma end-to-end check\n")
    model_ok = check_model(report, args.quick)
    embedder = check_embeddings(report)
    check_knowledge_base(report, embedder, args.quick or not model_ok)
    check_voice(report)
    passed = sum(v == "PASS" for v, _ in report.rows)
    failed = sum(v == "FAIL" for v, _ in report.rows)
    skipped = sum(v == "SKIP" for v, _ in report.rows)
    out(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
