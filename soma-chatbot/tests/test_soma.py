"""Offline tests. All data here is synthetic.

Run from the repository root:  python -m unittest discover -s tests -v
"""
import gzip
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_clinvar_tool  # noqa: E402
import soma_agent  # noqa: E402
from fake_ollama import FakeOllama  # noqa: E402
from soma import Cancelled, SomaError  # noqa: E402
from soma.backend import Analysis, GeperClient  # noqa: E402
from soma.llm import OllamaChat  # noqa: E402
from soma.tools import ToolRegistry  # noqa: E402
from soma.compare import CONCORDANT, DIFFERENCES, INCOMPLETE, NOT_COMPARABLE, compare  # noqa: E402
from soma.session import MAX_HISTORY, ChatSession  # noqa: E402
from soma.variants import read_vcf, variant_key  # noqa: E402
from variant_validator import validate_variant  # noqa: E402

HEADER = "##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"


def row(chrom, pos, ref, alt, gt="0/1"):
    return f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t.\tGT\t{gt}\n"


class TempDirCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def vcf(self, body, name="a.vcf", header=HEADER):
        path = self.dir / name
        opener = gzip.open if name.endswith(".gz") else open
        with opener(path, "wt", encoding="utf-8") as handle:
            handle.write(header + body)
        return path


class VcfTests(TempDirCase):
    def test_reads_plain_and_gzip(self):
        body = row("chr1", 100, "A", "G") + row("chrM", 5, "C", "T")
        for name in ("a.vcf", "a.vcf.gz"):
            parsed = read_vcf(self.vcf(body, name))
            self.assertEqual(parsed.variants, {("1", 100, "A", "G"), ("MT", 5, "C", "T")})
            self.assertEqual(parsed.assembly, "GRCh38")

    def test_only_called_alleles_and_skips_are_counted(self):
        body = (row("1", 10, "A", "G,T", "1/1") + row("1", 20, "A", "C", "0/0")
                + row("1", 30, "A", "<DEL>") + row("GL000192.1", 40, "A", "C"))
        parsed = read_vcf(self.vcf(body))
        self.assertEqual(parsed.variants, {("1", 10, "A", "G")})
        self.assertEqual((parsed.skipped_no_call, parsed.skipped_symbolic, parsed.skipped_other_contig), (2, 1, 1))

    def test_padding_is_ignored(self):
        self.assertEqual(variant_key("1", 100, "AT", "GT"), variant_key("chr1", 100, "A", "G"))

    def test_refusals(self):
        no_assembly = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        cases = [
            (self.vcf("junk\n", "bad.vcf"), None),
            (self.vcf(row("1", 1, "A", "G"), "noasm.vcf", no_assembly), None),
            (self.vcf(row("1", 1, "A", "G"), "conflict.vcf"), "GRCh37"),
            (self.dir / "missing.vcf", None),
            (self.dir / "notes.txt", None),
        ]
        for path, assembly in cases:
            with self.subTest(path=path.name), self.assertRaises(SomaError):
                read_vcf(path, assembly)

    def test_corrupt_gzip_is_a_clear_error(self):
        path = self.dir / "c.vcf.gz"
        path.write_bytes(b"not gzip")
        with self.assertRaises(SomaError):
            read_vcf(path)


class CompareTests(TempDirCase):
    def upload(self):
        return read_vcf(self.vcf(row("1", 100, "A", "G") + row("2", 200, "C", "T")))

    def status(self, **kwargs):
        values = {"interpretation_id": "i", "assembly": "GRCh38", "report_states": ["released"]}
        values.update(kwargs)
        return compare(self.upload(), Analysis(**values)).status

    def test_verdicts(self):
        both = {("1", 100, "A", "G"), ("2", 200, "C", "T")}
        self.assertEqual(self.status(variants=both), CONCORDANT)
        self.assertEqual(self.status(variants={("1", 100, "A", "G")}), DIFFERENCES)
        self.assertEqual(self.status(variants=both, complete=False), INCOMPLETE)
        self.assertEqual(self.status(variants={("1", 100, "A", "G")}, not_assessed={"2"}), INCOMPLETE)
        self.assertEqual(self.status(variants=both, assembly="GRCh37"), NOT_COMPARABLE)


class MrnLookupTests(unittest.TestCase):
    """GeperClient.find_patient_by_mrn against a stand-in GEPER patient list."""

    def setUp(self):
        import http.server
        import threading
        self.items = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                owner.path = self.path
                body = json.dumps({"items": owner.items, "total": len(owner.items), "limit": 50, "offset": 0}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = GeperClient(f"http://127.0.0.1:{self.server.server_address[1]}")
        self.client._token = "test-session"

    def record(self, mrn, uid="11111111-1111-4111-8111-111111111111"):
        return {"patient_id": uid, "name": "A", "dob": "1990-01-01", "sex": "F", "mrn": mrn}

    def code(self, mrn):
        with self.assertRaises(SomaError) as caught:
            self.client.find_patient_by_mrn(mrn)
        return caught.exception.code

    def test_one_match(self):
        self.items = [self.record("MRN-001")]
        found = self.client.find_patient_by_mrn(" MRN-001 ")
        self.assertEqual(found["mrn"], "MRN-001")
        self.assertIn("mrn=MRN-001", self.path)

    def test_no_match_and_bad_input(self):
        self.assertEqual(self.code("MRN-404"), "geper_not_found")
        self.assertEqual(self.code("has space"), "patient_required")
        self.assertEqual(self.code(""), "patient_required")

    def test_duplicate_mrn_is_refused_with_the_records(self):
        self.items = [self.record("X1"), self.record("X1", "22222222-2222-4222-8222-222222222222")]
        with self.assertRaises(SomaError) as caught:
            self.client.find_patient_by_mrn("X1")
        self.assertEqual(caught.exception.code, "duplicate_mrn")
        self.assertEqual(len(caught.exception.details["matches"]), 2)

    def test_server_without_mrn_support_is_refused(self):
        # An older GEPER ignores ?mrn= and returns everyone, without an mrn field.
        self.items = [{k: v for k, v in self.record("X").items() if k != "mrn"}]
        self.assertEqual(self.code("X"), "geper_mrn_unsupported")
        # A server that ignored the filter but has the field returns other MRNs.
        self.items = [self.record("OTHER")]
        self.assertEqual(self.code("X"), "geper_mrn_unsupported")


class ClientSafetyTests(unittest.TestCase):
    def test_remote_plain_http_is_refused(self):
        with self.assertRaises(SomaError):
            GeperClient("http://geper.example.org")
        GeperClient("https://geper.example.org")

    def test_reads_need_a_login(self):
        with self.assertRaises(SomaError):
            GeperClient("http://127.0.0.1:1").patient_analyses("123e4567-e89b-12d3-a456-426614174000")

    def test_unreachable_server_is_a_clear_error(self):
        with self.assertRaisesRegex(SomaError, "Cannot reach"):
            GeperClient("http://127.0.0.1:1").login("a@example.org", "x", "000000")



P1_ID = "11111111-1111-4111-8111-111111111111"
P2_ID = "22222222-2222-4222-8222-222222222222"
MRN_RECORDS = {
    "P1": [{"patient_id": P1_ID, "mrn": "P1", "name": "Test One", "dob": "1990-01-01", "sex": "F"}],
    "P2": [{"patient_id": P2_ID, "mrn": "P2", "name": "Test Two", "dob": "1991-02-02", "sex": "M"}],
    "DUP": [{"patient_id": P1_ID, "mrn": "DUP"}, {"patient_id": P2_ID, "mrn": "DUP"}],
}


def find_by_mrn(mrn):
    """Same contract as GeperClient.find_patient_by_mrn, over MRN_RECORDS."""
    matches = MRN_RECORDS.get(mrn, [])
    if not matches:
        raise SomaError(f"GEPER has no patient with MRN {mrn} in your organisation.", code="geper_not_found")
    if len(matches) > 1:
        raise SomaError("Duplicate MRN.", code="duplicate_mrn", matches=matches)
    return dict(matches[0])


def profile_of(patient_id):
    for records in MRN_RECORDS.values():
        if len(records) == 1 and records[0]["patient_id"] == patient_id:
            return dict(records[0])
    return None


class FakeClient:
    """Stands in for GeperClient inside the session."""

    base_url = "http://127.0.0.1:1"

    def __init__(self):
        self.logged_in = False

    def login(self, email, password, code, org_id=None):
        self.logged_in = True

    def logout(self):
        self.logged_in = False

    def patient_overview(self, patient_id):
        return [{"interpretation_id": "i1", "report_states": ["released"], "reviewed": True}]

    find_patient_by_mrn = staticmethod(find_by_mrn)
    patient_profile = staticmethod(profile_of)

    def signing_identity(self):
        return {"full_name": "Dr Test Clinician", "registration_number": "REG-1", "hospital": "Test Hospital"}

    def search_patients(self, query):
        found = [dict(r[0]) for r in MRN_RECORDS.values() if len(r) == 1 and query.lower() in r[0]["name"].lower()]
        return found, len(found)

    def patient_consents(self, patient_id):
        return [{"consent_id": "c1", "scope": "diagnostic", "status": "active"}]

    def patient_orders(self, patient_id):
        if patient_id == P2_ID:
            raise SomaError("GEPER refused access: role.", code="geper_forbidden")
        return [{"order_id": "o1", "test_id": "WES", "state": "placed", "priority": "routine"}]


class SessionTests(TempDirCase):
    def session(self, ask=None, client=None):
        ask = ask or (lambda q, h, f, **k: (f"seen {len(h)}", False))
        return ChatSession(client or GeperClient("http://127.0.0.1:1"), ask, self.dir)

    def test_conversation_is_remembered_and_bounded(self):
        session = self.session()
        self.assertEqual(session.handle("one").text, "seen 0")
        self.assertEqual(session.handle("two").text, "seen 2")
        for _ in range(30):
            session.handle("more")
        self.assertEqual(len(session.current.history), MAX_HISTORY)
        self.assertEqual(session.current.title, "one")

    def test_commands_fail_politely(self):
        session = self.session()
        for line in ("/compare", "/report", "/upload", "/upload nope.vcf", "/patient x", "/wat"):
            with self.subTest(line=line):
                self.assertFalse(session.handle(line).ok)

    def test_errors_do_not_end_the_conversation(self):
        def broken(*_, **__):
            raise RuntimeError("boom")
        session = self.session(broken)
        self.assertFalse(session.handle("hi").ok)
        self.assertFalse(session.current.busy)

    def test_model_errors_become_messages_and_can_be_retried(self):
        answers = iter([SomaError("model down"), ("fine", False)])

        def ask(*_, **__):
            item = next(answers)
            if isinstance(item, Exception):
                raise item
            return item
        session = self.session(ask)
        failed = session.chat(session.current, "hello")
        self.assertEqual(failed["status"], "error")
        session.chat(session.current, "hello", retry_of=failed["id"])
        self.assertEqual([m["role"] for m in session.current.messages], ["user", "assistant"])
        self.assertEqual(session.current.messages[-1]["parts"][0]["text"], "fine")

    def test_stopped_answer_keeps_partial_text(self):
        def ask(*_, **__):
            raise Cancelled(partial="half an ans")
        session = self.session(ask)
        message = session.chat(session.current, "hello")
        self.assertEqual((message["status"], message["parts"][0]["text"]), ("stopped", "half an ans"))

    def test_conversations_keep_patients_apart(self):
        client = FakeClient()
        session = self.session(client=client)
        first = session.current
        session.select_patient(first, "P1")
        with self.assertRaises(SomaError) as caught:
            session.select_patient(first, "P2")
        self.assertEqual(caught.exception.code, "other_patient")
        second = session.new_conversation()
        session.select_patient(second, "P2")
        self.assertEqual((first.patient_id, second.patient_id), (P1_ID, P2_ID))
        self.assertIn("MRN P1", first.history[0]["content"])
        self.assertNotIn(P1_ID, str(second.history))
        # The model is told the identifiers, never the name or date of birth.
        self.assertNotIn("Test One", str(first.history))

    def test_same_patient_by_mrn_or_uuid_is_not_another_patient(self):
        session = self.session(client=FakeClient())
        conversation = session.current
        session.select_patient(conversation, "P1")
        session.select_patient(conversation, P1_ID.upper())
        self.assertEqual(conversation.patient_id, P1_ID)
        self.assertEqual(conversation.context()["patient"]["mrn"], "P1")
        self.assertEqual(conversation.context()["patient"]["name"], "Test One")
        self.assertEqual(conversation.title, "MRN P1")

    def test_consents_and_orders_come_with_the_patient(self):
        session = self.session(client=FakeClient())
        first = session.current
        session.select_patient(first, "P1")
        patient = first.context()["patient"]
        self.assertEqual(patient["consents"][0]["status"], "active")
        self.assertEqual(patient["orders"][0]["test_id"], "WES")
        self.assertIn("WES (placed)", first.history[1]["content"])
        # A role that may not read orders sees "not shown", not "no orders".
        second = session.new_conversation()
        session.select_patient(second, "P2")
        self.assertIsNone(second.context()["patient"]["orders"])

    def test_sign_in_records_the_clinician_identity(self):
        session = self.session(client=FakeClient())
        session.login("a@example.org", "pw", "000000")
        self.assertEqual(session.status()["geper"]["identity"]["full_name"], "Dr Test Clinician")
        session.logout()
        self.assertIsNone(session.status()["geper"]["identity"])

    def test_name_search_lists_people_without_choosing(self):
        session = self.session(client=FakeClient())
        items, total = session.search_patients("test")
        self.assertEqual(total, 2)
        self.assertIsNone(session.current.patient_id)

    def test_duplicate_or_unknown_mrn_selects_nobody(self):
        session = self.session(client=FakeClient())
        conversation = session.current
        for mrn, code in (("DUP", "duplicate_mrn"), ("NOPE", "geper_not_found")):
            with self.subTest(mrn=mrn), self.assertRaises(SomaError) as caught:
                session.select_patient(conversation, mrn)
            self.assertEqual(caught.exception.code, code)
        self.assertIsNone(conversation.patient_id)
        self.assertFalse(conversation.busy)

    def test_terminal_patient_switch_starts_new_conversation(self):
        session = self.session(client=FakeClient())
        session.handle("/patient P1")
        reply = session.handle("/patient P2")
        self.assertIn("Started a new conversation", reply.text)
        self.assertEqual(len(session.conversations), 2)

    def test_busy_conversation_refuses_a_second_action(self):
        session = self.session()
        with session.operation(session.current):
            with self.assertRaises(SomaError):
                session.chat(session.current, "hi")

    def test_signing_in_as_someone_else_clears_conversations(self):
        session = self.session(client=FakeClient())
        session.login("a@example.org", "pw", "000000")
        session.handle("hello")
        session.login("A@example.org", "pw", "000000")
        self.assertEqual(len(session.current.messages), 2)
        session.login("b@example.org", "pw", "000000")
        self.assertEqual(session.current.messages, [])

    def test_logout_clears_patient_data(self):
        session = self.session()
        session.handle("hello")
        session.handle(f"/upload {self.vcf(row('1', 1, 'A', 'G'))}")
        session.handle("/logout")
        self.assertEqual((session.current.history, session.current.upload), ([], None))
        self.assertEqual(len(session.conversations), 1)

    def test_delete_and_rename(self):
        session = self.session()
        first = session.current
        second = session.new_conversation()
        session.rename(second, "  Case   review ")
        self.assertEqual(second.title, "Case review")
        session.delete(second)
        self.assertIs(session.current, first)
        session.delete(first)
        self.assertEqual(len(session.conversations), 1)


class RoutingTests(unittest.TestCase):
    def test_patient_questions_are_not_repository_questions(self):
        for question in ("Show the report for GEPER001", "Compare the coding variant with ClinVar",
                         "Explain my results", "why is it pathogenic?"):
            with self.subTest(question=question):
                self.assertFalse(soma_agent.is_github_inspection_request(question))

    def test_repository_questions_still_route(self):
        for question in ("What is in the repo?", "show recent commits", "explain geper/main.py"):
            with self.subTest(question=question):
                self.assertTrue(soma_agent.is_github_inspection_request(question))


class ToolRegistryTests(unittest.TestCase):
    def test_runs_and_reports_failures(self):
        registry = ToolRegistry()
        registry.add("add", "Add.", {"type": "object"}, lambda a: a["x"] + 1, label="Adding")
        self.assertEqual(registry.run("add", {"x": 1}), 2)
        self.assertEqual(registry.run("add", '{"x": 2}'), 3)
        self.assertIn("Missing argument", registry.run("add", {})["error"])
        self.assertIn("Unknown tool", registry.run("nope", {})["error"])
        self.assertEqual(registry.label("add"), "Adding")
        with self.assertRaises(ValueError):
            registry.add("add", "again", {}, print)


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.ollama = FakeOllama()
        self.addCleanup(self.ollama.close)
        self.chat = OllamaChat(self.ollama.url, "test-model:latest")
        self.events = []

    def on_event(self, kind, data):
        self.events.append((kind, data))

    def ask(self, registry=None, cancel=None):
        return self.chat.answer([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
                                registry, self.on_event, cancel, no_tools_note=" NO TOOLS")

    def test_streams_the_answer(self):
        self.ollama.replies.append(FakeOllama.stream("Hel", "lo"))
        self.assertEqual(self.ask(), "Hello")
        self.assertEqual([d["text"] for k, d in self.events if k == "delta"], ["Hel", "lo"])

    def test_runs_tool_calls(self):
        registry = ToolRegistry()
        registry.add("lookup", "Look up.", {"type": "object"}, lambda a: {"found": a["q"]}, label="Looking up")
        call = [{"function": {"name": "lookup", "arguments": {"q": "BRCA2"}}}]
        self.ollama.replies += [FakeOllama.stream("thinking aloud", tool_calls=call), FakeOllama.stream("Done")]
        self.assertEqual(self.ask(registry), "Done")
        self.assertIn(("status", {"text": "Looking up"}), self.events)
        self.assertIn(("reset", {}), self.events)
        self.assertIn("BRCA2", self.ollama.requests[1]["messages"][-1]["content"])

    def test_model_without_tools_still_chats(self):
        registry = ToolRegistry()
        registry.add("lookup", "Look up.", {"type": "object"}, lambda a: {})
        self.ollama.replies += [(400, {"error": "test-model does not support tools"}), FakeOllama.stream("hello")]
        self.assertEqual(self.ask(registry), "hello")
        retry = self.ollama.requests[1]
        self.assertNotIn("tools", retry)
        self.assertTrue(retry["messages"][0]["content"].endswith(" NO TOOLS"))

    def test_missing_model_and_stream_errors_are_explained(self):
        cases = [((404, {"error": "model not found"}), "model_missing"),
                 ((200, [{"error": "out of memory"}]), "ollama_error"),
                 ((200, [{"message": {"content": "cut"}, "done": False}]), "ollama_interrupted")]
        for reply, code in cases:
            with self.subTest(code=code):
                self.ollama.replies.append(reply)
                with self.assertRaises(SomaError) as caught:
                    self.ask()
                self.assertEqual(caught.exception.code, code)

    def test_stop_keeps_the_partial_answer(self):
        self.ollama.replies.append(FakeOllama.stream("one ", "two ", "three"))
        seen = []
        with self.assertRaises(Cancelled) as caught:
            self.chat.complete([], on_event=lambda k, d: seen.append(d), cancel=lambda: len(seen) >= 2)
        self.assertEqual(caught.exception.partial, "one two ")

    def test_unreachable_ollama(self):
        chat = OllamaChat("http://127.0.0.1:1/api/chat", "m")
        with self.assertRaises(SomaError) as caught:
            chat.complete([])
        self.assertEqual(caught.exception.code, "ollama_unreachable")
        self.assertFalse(chat.health()["reachable"])

    def test_health_lists_models(self):
        health = self.chat.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["models"], ["test-model:latest"])
        self.chat.model = "absent"
        self.assertFalse(self.chat.health()["ok"])


class ValidatorTests(unittest.TestCase):
    RECORD = {"accession": "VCV000000001", "gene": ["GENE1"],
              "title": "NM_000001.2(GENE1):c.5delinsA (p.Val2fs)", "protein_change": "V600E, V640E"}

    def check(self, name, **expected):
        return validate_variant(self.RECORD, expected)["checks"][name]

    def test_partial_terms_do_not_pass(self):
        self.assertFalse(self.check("HGVS DNA change", hgvs="c.5del"))
        self.assertFalse(self.check("Protein change", protein_change="V600"))
        self.assertFalse(self.check("Transcript", transcript="NM_000001.20"))

    def test_exact_terms_pass(self):
        self.assertTrue(self.check("HGVS DNA change", hgvs="c.5delinsA"))
        self.assertTrue(self.check("Protein change", protein_change="p.Val600Glu"))
        self.assertTrue(self.check("Transcript", transcript="NM_000001"))
        self.assertTrue(self.check("Transcript", transcript="NM_000001.2"))


class LocalClinvarTests(TempDirCase):
    def test_longer_variant_is_not_a_match(self):
        path = self.dir / "c.sqlite"
        db = sqlite3.connect(path)
        db.executescript(
            "CREATE TABLE variation(variation_id, accession, variation_name);"
            "CREATE TABLE gene(variation_id, symbol, full_name);"
            "CREATE TABLE classification(variation_id, description, review_status, date_last_evaluated);"
            "CREATE TABLE hgvs(variation_id, type, assembly, nuc_expression, prot_expression);"
        )
        for number, change in ((1, "c.5delinsA"), (2, "c.5del")):
            db.execute("INSERT INTO variation VALUES (?,?,?)", (number, f"VCV{number}", change))
            db.execute("INSERT INTO gene VALUES (?,?,?)", (number, "GENE1", "g"))
            db.execute("INSERT INTO hgvs VALUES (?,?,?,?,?)", (number, "coding", None, f"NM_1.1:{change}", None))
        db.commit()
        db.close()
        with mock.patch.dict("os.environ", {"SOMA_CLINVAR_DB": str(path)}):
            found = local_clinvar_tool.search_local_clinvar_variant("gene1", "c.5del", limit=1)
        self.assertEqual([r["accession"] for r in found["results"]], ["VCV2"])


if __name__ == "__main__":
    unittest.main()
