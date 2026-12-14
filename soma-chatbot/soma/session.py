"""One user's workspace: a GEPER connection and any number of conversations.

Each conversation is one case. It holds at most one patient, one uploaded file
and the last comparison, so records of different patients never mix. The
terminal and the web interface both drive this class. File reading and
comparison are program code; only free text goes to the language model.

Messages shown to the user are lists of typed parts, for example
{"type": "text", "text": "..."} or {"type": "comparison", "data": {...}}.
An interface draws each part type with its own renderer, so new integrations
add part types without changing this file.
"""
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field

from . import Busy, Cancelled, NotFound, SomaError, support
from .backend import is_patient_uuid
from .compare import (
    DISCLAIMER, build_report, compare, comparison_to_dict, file_to_dict,
    save_report, summarise, withheld_to_dict,
)
from .variants import read_vcf

MAX_HISTORY = 20
MAX_CONVERSATIONS = 50
MAX_MESSAGE_CHARS = 8000
MAX_TITLE_CHARS = 80

HELP = """Commands:
  /login                      sign in to GEPER (email, password, authenticator code)
  /logout                     sign out and clear patient data from memory
  /patient <MRN or UUID>      choose the patient for this conversation
  /upload <file.vcf> [GRCh38] load a VCF from this computer
  /compare [report-uuid]      compare it with GEPER's reviewed results
  /report                     save the last comparison as a report file
  /status                     show what is loaded
  /new                        start a new conversation
  /help                       show this list
  exit                        close SOMA
Anything else is normal conversation."""


@dataclass
class Reply:
    text: str
    ok: bool = True


def _now():
    return time.time()


def _new_id():
    return uuid.uuid4().hex[:16]


def text_part(text):
    return {"type": "text", "text": text}


def notice_part(text, level="info"):
    return {"type": "notice", "level": level, "text": text}


def _title_from(text):
    title = " ".join(text.split())
    if len(title) <= 60:
        return title
    return title[:60].rsplit(" ", 1)[0] + "…"


@dataclass
class Conversation:
    id: str = field(default_factory=_new_id)
    title: str = ""
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    messages: list = field(default_factory=list)
    history: list = field(default_factory=list)
    patient_id: str = None
    patient: dict = None      # identity from GEPER: mrn, name, dob, sex (when readable)
    analyses: list = field(default_factory=list)
    # Consents and orders as GEPER shows them; None means this account may not read them.
    consents: list = None
    orders: list = None
    upload: object = None
    result: object = None
    repository_turn: bool = False
    busy: bool = False
    # Support-ticket drafts shown in this conversation (soma/support.py), by draft id. A draft
    # is the same dict as its message part's data, so a change of status shows in the thread.
    support_drafts: dict = field(default_factory=dict)

    def summary(self):
        return {
            "id": self.id, "title": self.title or "New conversation",
            "created": self.created, "updated": self.updated,
            "patient_id": self.patient_id, "patient_mrn": (self.patient or {}).get("mrn"),
            "message_count": len(self.messages),
            "busy": self.busy,
        }

    def context(self):
        return {
            "patient": {**(self.patient or {}), "id": self.patient_id, "analyses": self.analyses,
                        "consents": self.consents, "orders": self.orders}
            if self.patient_id else None,
            "file": file_to_dict(self.upload) if self.upload else None,
            "comparison": bool(self.result),
        }

    def to_dict(self):
        return {**self.summary(), "messages": self.messages, "context": self.context()}


class ChatSession:
    def __init__(self, client, ask, report_dir=None):
        """`ask(question, history, follow_up, on_event=None, cancel=None)` returns
        (answer, was_repository_answer)."""
        self.client = client
        self._ask = ask
        self.report_dir = report_dir
        self.account = None
        self.identity = None   # the clinician's own name, registration number and hospital
        self._lock = threading.RLock()
        self.conversations = {}
        self.current = self.new_conversation()

    # ----- conversations -------------------------------------------------

    def new_conversation(self, title=""):
        with self._lock:
            conversation = Conversation(title=str(title or "")[:MAX_TITLE_CHARS])
            self.conversations[conversation.id] = conversation
            idle = sorted(
                (c for c in self.conversations.values() if not c.busy and c is not conversation),
                key=lambda c: c.updated,
            )
            while len(self.conversations) > MAX_CONVERSATIONS and idle:
                del self.conversations[idle.pop(0).id]
            self.current = conversation
            return conversation

    def conversation(self, conversation_id):
        conversation = self.conversations.get(str(conversation_id))
        if conversation is None:
            raise NotFound("That conversation no longer exists.", code="conversation_not_found")
        return conversation

    def list_conversations(self):
        with self._lock:
            return [c.summary() for c in sorted(self.conversations.values(), key=lambda c: -c.updated)]

    def rename(self, conversation, title):
        title = " ".join(str(title or "").split())[:MAX_TITLE_CHARS]
        if not title:
            raise SomaError("A conversation needs a name.")
        conversation.title = title
        return conversation

    def delete(self, conversation):
        with self._lock:
            if conversation.busy:
                raise Busy("SOMA is still working in that conversation. Stop it first.", code="busy")
            self.conversations.pop(conversation.id, None)
            if self.current is conversation:
                self.current = None
            if not self.conversations:
                self.new_conversation()
            elif self.current is None:
                self.current = max(self.conversations.values(), key=lambda c: c.updated)

    def _clear_all(self):
        with self._lock:
            self.conversations = {}
            self.new_conversation()

    @contextmanager
    def operation(self, conversation):
        """One action at a time per conversation."""
        with self._lock:
            if conversation.busy:
                raise Busy("SOMA is still working on this conversation. Wait for it, or press Stop.", code="busy")
            conversation.busy = True
        try:
            yield
        finally:
            conversation.busy = False

    def _add(self, conversation, role, parts, status="complete"):
        message = {"id": _new_id(), "role": role, "time": _now(), "parts": parts, "status": status}
        conversation.messages.append(message)
        conversation.updated = message["time"]
        return message

    def _remember(self, conversation, question, answer):
        conversation.history += [
            {"role": "user", "content": question}, {"role": "assistant", "content": answer},
        ]
        del conversation.history[:-MAX_HISTORY]

    # ----- account ---------------------------------------------------------

    def login(self, email, password, totp_code, org_id=None):
        email = (email or "").strip()
        if not email or not password or not (totp_code or "").strip():
            raise SomaError("Enter your email, password and authenticator code.", code="geper_login_incomplete")
        self.client.login(email, password, totp_code.strip(), org_id)
        with self._lock:
            # Another person's patient data must not stay on screen.
            if self.account and self.account.casefold() != email.casefold():
                self._clear_all()
            self.account = email
        try:
            self.identity = self.client.signing_identity()
        except SomaError:
            self.identity = None
        return Reply("Signed in to GEPER. Next: /patient <patient-uuid>")

    def adopt_staff_session(self, token, identity):
        """Staff sign-in mode: this workspace uses the staff app's GEPER session."""
        self.client.adopt(token)
        with self._lock:
            self.account = (identity or {}).get("user_id")
        try:
            self.identity = self.client.signing_identity()
        except SomaError:
            self.identity = None

    def logout(self):
        self.client.logout()
        with self._lock:
            self.account = None
            self.identity = None
            self._clear_all()
        return Reply("Signed out. Patient data was cleared from memory.")

    def status(self):
        return {
            "geper": {
                "url": self.client.base_url, "signed_in": self.client.logged_in,
                "account": self.account if self.client.logged_in else None,
                "identity": self.identity if self.client.logged_in else None,
            },
        }

    # ----- case actions ----------------------------------------------------

    def resolve_patient(self, identifier):
        """An MRN or a GEPER patient UUID -> (patient UUID, identity or None)."""
        identifier = (identifier or "").strip()
        if not identifier:
            raise SomaError("Enter the patient's MRN or GEPER UUID.", code="patient_required")
        if is_patient_uuid(identifier):
            profile = self.client.patient_profile(identifier)
            return identifier.lower(), profile
        profile = self.client.find_patient_by_mrn(identifier)
        return profile["patient_id"], profile

    def search_patients(self, query):
        """Name search in GEPER, for choosing a patient. Results are shown, never chosen automatically."""
        return self.client.search_patients(query)

    def _optional(self, read):
        """A read this account may not be allowed to make: None instead of an error."""
        try:
            return read()
        except SomaError as error:
            if error.code == "geper_forbidden":
                return None
            raise

    def select_patient(self, conversation, identifier):
        """Choose the patient by MRN or UUID. A conversation holds one patient only."""
        with self.operation(conversation):
            patient_id, profile = self.resolve_patient(identifier)
            if conversation.patient_id and conversation.patient_id != patient_id:
                raise SomaError(
                    "This conversation is about another patient. Start a new conversation for this one.",
                    code="other_patient",
                )
            analyses = self.client.patient_overview(patient_id)
            consents = self._optional(lambda: self.client.patient_consents(patient_id))
            orders = self._optional(lambda: self.client.patient_orders(patient_id))
            identity = {k: v for k, v in (profile or {}).items() if k != "patient_id"}
            conversation.patient_id = patient_id
            conversation.patient = identity
            conversation.analyses = analyses
            conversation.consents = consents
            conversation.orders = orders
            conversation.result = None
            mrn = identity.get("mrn")
            if not conversation.title:
                conversation.title = f"MRN {mrn}" if mrn else f"Patient {patient_id[:8]}"
            self._add(conversation, "event", [{"type": "patient", "data": {
                "patient_id": patient_id, **identity, "analyses": analyses,
                "consents": consents, "orders": orders}}])
            reviewed = sum(1 for a in analyses if a["reviewed"])
            # Only the identifiers go to the model, not the name or date of birth.
            label = f"MRN {mrn} (GEPER id {patient_id})" if mrn else patient_id
            facts = [f"GEPER lists {len(analyses)} analysis(es); {reviewed} have reviewed reports."]
            if consents is not None:
                active = [c["scope"] for c in consents if c.get("status") == "active"]
                facts.append(f"Consent records: {len(consents)}; active scopes: {', '.join(active) or 'none'} "
                             "(GEPER displays these; whether processing is allowed is GEPER's decision).")
            if orders is not None:
                facts.append("Orders: " + (", ".join(f"{o['test_id']} ({o['state']})" for o in orders) or "none") + ".")
            self._remember(conversation, f"I selected patient {label}.", "Patient selected. " + " ".join(facts))
        return analyses

    def load_file(self, conversation, path, assembly=None, display_name=None, admit=None):
        """`admit(conversation, upload)`, when given, is a context manager that may refuse the file before it is kept."""
        with self.operation(conversation):
            upload = read_vcf(path, assembly)
            if display_name:
                upload.name = display_name
            with admit(conversation, upload) if admit else nullcontext():
                conversation.upload = upload
                conversation.result = None
            if not conversation.title:
                conversation.title = upload.name[:MAX_TITLE_CHARS]
            self._add(conversation, "event", [{"type": "file", "data": file_to_dict(upload)}])
            self._remember(
                conversation, f"I loaded the file {upload.name}.",
                f"Loaded {upload.name}: {len(upload.variants)} variants on {upload.assembly}. It stays on this computer.",
            )
        return upload

    def clear_file(self, conversation):
        with self.operation(conversation):
            conversation.upload = None
            conversation.result = None

    def compare(self, conversation, report_id=None):
        if not conversation.patient_id:
            raise SomaError("Choose a patient first.", code="patient_required")
        if not conversation.upload:
            raise SomaError("Load a VCF file first.", code="file_required")
        with self.operation(conversation):
            conversation.result = None
            if report_id:
                analyses = [self.client.final_report(conversation.patient_id, report_id)]
                withheld = []
            else:
                analyses, withheld = self.client.reviewed_variants(conversation.patient_id)
            comparisons = [compare(conversation.upload, a) for a in analyses]
            summary = summarise(comparisons, withheld)
            if comparisons:
                conversation.result = (comparisons, withheld)
            self._add(conversation, "event", [{"type": "comparison", "data": {
                "patient_id": conversation.patient_id,
                "report_id": report_id or None,
                "file": file_to_dict(conversation.upload),
                "analyses": [comparison_to_dict(c) for c in comparisons],
                "withheld": [withheld_to_dict(w) for w in withheld],
                "summary": summary,
                "disclaimer": DISCLAIMER,
            }}])
            self._remember(
                conversation, "Compare my uploaded file with GEPER's reviewed results.",
                "Comparison done by SOMA's program code, not by me:\n" + summary,
            )
        return comparisons, withheld, summary

    def report_text(self, conversation):
        if not conversation.result:
            raise SomaError("There is no comparison yet. Run a comparison first.", code="comparison_required")
        return build_report(conversation.patient_id, conversation.upload, *conversation.result)

    # ----- conversation with the model ---------------------------------------

    def chat(self, conversation, text, on_event=None, cancel=None, retry_of=None):
        text = (text or "").strip()
        if not text:
            raise SomaError("Type a message first.")
        if len(text) > MAX_MESSAGE_CHARS:
            raise SomaError(f"Messages are limited to {MAX_MESSAGE_CHARS:,} characters.")
        with self.operation(conversation):
            self._drop_failed_turn(conversation, retry_of)
            user = self._add(conversation, "user", [text_part(text)])
            if not conversation.title:
                conversation.title = _title_from(text)
            if on_event:
                on_event("user", {"message": user})
            try:
                answer, was_repository = self._ask(
                    text, list(conversation.history), conversation.repository_turn,
                    on_event=on_event, cancel=cancel,
                )
            except Cancelled as stop:
                partial = stop.partial.strip()
                if partial:
                    self._remember(conversation, text, partial)
                return self._add(
                    conversation, "assistant",
                    [text_part(partial)] if partial else [notice_part("Stopped before answering.")],
                    status="stopped",
                )
            except SomaError as error:
                return self._add(conversation, "assistant", [notice_part(str(error), "error")], status="error")
            conversation.repository_turn = was_repository
            self._remember(conversation, text, answer)
            return self._add(conversation, "assistant", [text_part(answer)] + self._draft_parts(conversation))

    # ----- support tickets ---------------------------------------------------

    def _draft_parts(self, conversation):
        """This answer's support-ticket draft, if the model made one. An older waiting draft is replaced."""
        parts = []
        for draft in support.turn_drafts():
            for older in conversation.support_drafts.values():
                if older["status"] == support.WAITING:
                    older["status"] = support.REPLACED
            conversation.support_drafts[draft["draft_id"]] = draft
            kind = "admin_request_draft" if draft.get("kind") == support.ADMIN_REQUEST else "support_ticket_draft"
            parts.append({"type": kind, "data": draft})
        return parts

    def _draft(self, conversation, draft_id):
        draft = conversation.support_drafts.get(str(draft_id))
        if draft is None:
            raise NotFound("That draft ticket is no longer here.", code="support_draft_not_found")
        if draft["status"] != support.WAITING:
            raise Busy({
                support.RAISED: f"This draft was already raised as {draft.get('reference') or 'a ticket'}.",
                support.SENT: f"This draft was already sent as {draft.get('reference') or 'a request'}.",
                support.DISCARDED: "This draft was discarded.",
                support.REPLACED: "A newer draft replaced this one. Use the newest draft.",
            }.get(draft["status"], "This draft can no longer be raised."), code="support_draft_closed")
        return draft

    def raise_support_draft(self, conversation, draft_id, token, changes=None, client_factory=None):
        """The Administrator pressed Raise ticket: send the draft (with their own edits) to GEPER, once."""
        with self.operation(conversation):
            draft = self._draft(conversation, draft_id)
            if draft.get("kind") == support.ADMIN_REQUEST:
                raise NotFound("That draft is a request to the Administrators, not a ticket.", code="support_draft_not_found")
            ticket = support.edited(draft, changes)
            raised = (client_factory or support.SupportClient)(self.client.base_url, token).raise_ticket(ticket)
            draft.update({k: ticket[k] for k in ("subject", "category", "priority", "description")})
            draft.update(status=support.RAISED, reference=raised["reference"], ticket_id=raised["ticket_id"],
                         ticket_status=raised["status"], raised=time.time())
            self._add(conversation, "event", [notice_part(
                f"Support ticket {raised['reference']} raised with GEPER support from your account. "
                "GEPER support is emailed; follow it in your hospital's support ticket list.")])
            self._remember(conversation, "I pressed Raise ticket.",
                           f"Ticket {raised['reference']} was raised with GEPER support by the Administrator.")
        return draft

    def send_admin_request_draft(self, conversation, draft_id, token, changes=None, client_factory=None):
        """The person pressed Send to Administrators: send the draft (with their own edits) to GEPER, once."""
        with self.operation(conversation):
            draft = self._draft(conversation, draft_id)
            if draft.get("kind") != support.ADMIN_REQUEST:
                raise NotFound("That draft is not a request to the Administrators.", code="support_draft_not_found")
            request = support.edited_request(draft, changes)
            sent = (client_factory or support.SupportClient)(self.client.base_url, token).send_staff_request(request)
            draft.update({k: request[k] for k in ("subject", "category", "body")})
            draft.update(status=support.SENT, reference=sent["reference"], request_id=sent["request_id"], sent=time.time())
            self._add(conversation, "event", [notice_part(
                f"Request {sent['reference']} sent to your hospital's Administrators from your account. "
                "They are emailed, and their reply shows under Ask an Administrator in the staff app.")])
            self._remember(conversation, "I pressed Send to Administrators.",
                           f"Request {sent['reference']} was sent to the hospital's Administrators.")
        return draft

    def discard_support_draft(self, conversation, draft_id):
        with self.operation(conversation):
            draft = self._draft(conversation, draft_id)
            draft["status"] = support.DISCARDED
            self._remember(conversation, "I discarded the draft ticket.", "The draft ticket was discarded; nothing was sent.")
        return draft

    def _drop_failed_turn(self, conversation, retry_of):
        """A retry replaces the failed answer and the question before it."""
        messages = conversation.messages
        if (retry_of and len(messages) >= 2 and messages[-1]["id"] == retry_of
                and messages[-1]["status"] == "error" and messages[-2]["role"] == "user"):
            del messages[-2:]

    # ----- terminal ----------------------------------------------------------

    def handle(self, line):
        line = line.strip()
        try:
            if line.startswith("/"):
                command, _, argument = line.partition(" ")
                return self._command(command.lower(), argument.strip())
            if not line:
                return Reply("")
            message = self.chat(self.current, line)
            text = "\n".join(p.get("text", "") for p in message["parts"])
            return Reply(text, ok=message["status"] == "complete")
        except SomaError as error:
            return Reply(str(error), ok=False)
        except Exception as error:  # keep the conversation alive
            return Reply(f"Unexpected error ({type(error).__name__}): {error}", ok=False)

    def _command(self, command, argument):
        conversation = self.current
        if command == "/help":
            return Reply(HELP)
        if command == "/new":
            self.new_conversation()
            return Reply("Started a new conversation.")
        if command == "/status":
            return Reply("\n".join((
                f"GEPER: {self.client.base_url} ({'signed in' if self.client.logged_in else 'not signed in'})",
                f"Patient: {conversation.patient_id or 'none'}",
                f"File: {conversation.upload.name if conversation.upload else 'none'}",
                f"Comparison: {'ready for /report' if conversation.result else 'none'}",
            )))
        if command == "/logout":
            return self.logout()
        if command == "/patient":
            if not argument:
                raise SomaError("Usage: /patient <MRN or patient UUID>")
            prefix = ""
            try:
                analyses = self.select_patient(conversation, argument)
            except SomaError as error:
                if error.code != "other_patient":
                    raise
                conversation = self.new_conversation()
                prefix = "Started a new conversation for this patient.\n"
                analyses = self.select_patient(conversation, argument)
            who = conversation.patient or {}
            identity = ", ".join(str(x) for x in (
                f"MRN {who['mrn']}" if who.get("mrn") else None, who.get("name"),
                f"born {who['dob']}" if who.get("dob") else None) if x)
            lines = [f"{prefix}Patient selected{': ' + identity if identity else ''}. "
                     f"GEPER id {conversation.patient_id}. GEPER lists {len(analyses)} analysis(es)."]
            for item in analyses:
                states = ", ".join(item["report_states"]) or "no report"
                lines.append(f"  {item['interpretation_id']}: report state {states}")
            return Reply("\n".join(lines))
        if command == "/upload":
            if not argument:
                raise SomaError("Usage: /upload <file.vcf> [GRCh37|GRCh38]")
            path, assembly = argument, None
            head, _, tail = argument.rpartition(" ")
            if head and tail.lower() in ("grch37", "grch38", "hg19", "hg38"):
                path, assembly = head, tail
            upload = self.load_file(conversation, path, assembly)
            return Reply(
                f"Loaded {upload.name}: {len(upload.variants)} variants, {upload.assembly}. "
                f"Not read: {upload.skipped_symbolic} unsupported, {upload.skipped_other_contig} other contigs, "
                f"{upload.skipped_no_call} not called.\n"
                "The file stays on this computer; it is not sent to GEPER."
            )
        if command == "/compare":
            comparisons, _, summary = self.compare(conversation, argument or None)
            return Reply(summary + ("\nType /report to save the details." if comparisons else ""))
        if command == "/report":
            text = self.report_text(conversation)
            try:
                path = save_report(text, self.report_dir or "reports")
            except OSError as error:
                raise SomaError(f"Could not save the report: {error}")
            return Reply(f"Report saved: {path}\nIt contains patient data. Store and share it accordingly.")
        raise SomaError(f"Unknown command {command}. Type /help.")
