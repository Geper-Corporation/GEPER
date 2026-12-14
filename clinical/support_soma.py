"""
clinical/support_soma.py
────────────────────────
SOMA FOR GEPER SUPPORT STAFF. Three helpers for the operator working a ticket in the support console
(`/platform/support/tickets/{id}/soma/*`, clinical/platform_endpoints.py):

  * `summary`      a few sentences on what the hospital asked, what has been tried and what the ticket waits on;
  * `similar`      solved tickets (resolved or closed) that share the most words with this one, to see how they were answered;
  * `reply_draft`  a DRAFT reply built ONLY from GEPER's APPROVED help notes (soma-chatbot/knowledge/geper-help/*.md with
                   `status: approved`), each source named. A draft note is never used: a reply goes to a hospital.

WHAT SOMA NEVER DOES HERE. It never sends anything. A draft is shown to the operator, who edits it and presses Send reply on the
ordinary reply route (`POST /platform/support/tickets/{id}/replies`), so the reply is theirs, audited and emailed as usual. Nothing
here writes to the database: the ticket is read through the operator's own bound transaction (`platform_support_get`, which writes
its own audit row), the transaction ends, and only then is the model asked.

PATIENT DATA. A hospital is told not to put patient data in a ticket, but nothing on the hospital's side stops it. So every piece of
ticket text is passed through `redact` (the same patterns as Soma's own ticket drafts, soma-chatbot/soma/support.py) before it reaches
the model or the answer, and the model's answer is redacted again. Hospital and person names are not sent to the model either: the
messages are labelled "Hospital" and "GEPER support" only.

THE MODEL. GEPER's own Soma model (Gemma, served by Ollama: soma-chatbot/soma/model.json) at `SUPPORT_SOMA_OLLAMA_URL`. That address
must be this machine (loopback) or https. With no address, or when the model does not answer, Soma still helps without it: the
summary is put together from the ticket's own fields, and the draft quotes the best approved help note. `used_model` says which.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
HELP_DIR_DEFAULT = REPO_ROOT / "soma-chatbot" / "knowledge" / "geper-help"
HELP_DIR_ENV = "SUPPORT_HELP_NOTES_DIR"
OLLAMA_ENV = "SUPPORT_SOMA_OLLAMA_URL"
MODEL_ENV = "SUPPORT_SOMA_MODEL"
MODEL_DEFAULT = "soma-1:latest"
TIMEOUT = 60
SIMILAR_MAX = 3
HELP_MAX = 3
APPROVED = ("approved", "reviewed")
TEXT_MAX = 12000  # characters of ticket text sent to the model

# ── patient data (kept in step with soma-chatbot/soma/support.py `redact`; a test compares the two) ──────────────────────────────

_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_NOT_A_NAME = (r"(?!(?:Portal|Login|Logins|Report|Reports|Record|Records|List|Search|Data|Screen|Page|Summary|App|Details|Consent|"
               r"Consents|Order|Orders)\b)")
_DATE = (r"(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}[/.-]\d{1,2}[/.-]\d{1,2}"
         r"|\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTHS + r"\s*,?\s*\d{2,4}"
         r"|" + _MONTHS + r"\s+\d{1,2}(?:st|nd|rd|th)?\s*,?\s*\d{2,4})\b")
_NAME = _NOT_A_NAME + r"[A-Z][a-zA-Z'.-]+(?:\s+[A-Z][a-zA-Z'.-]+){0,3}"
_REDACTIONS: Tuple[Tuple[re.Pattern, Optional[str]], ...] = (
    (re.compile(r"\b(?:d\.?o\.?b\.?|date\s+of\s+birth|birth\s*date|born(?:\s+on)?)[\s:#.-]*" + _DATE, re.IGNORECASE),
     "[date of birth removed]"),
    (re.compile(r"\b(?:mrn|uhid|crn|ip\s*no|op\s*no|ipd\s*no|opd\s*no|patient\s*(?:id|no|number|#))\b\.?[\s:#.-]*"
                r"[A-Za-z0-9][A-Za-z0-9./_-]*", re.IGNORECASE), "[MRN removed]"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE), "[id removed]"),
    (re.compile(r"\b" + _DATE, re.IGNORECASE), "[date removed]"),
    (re.compile(r"(?<![\w])\+?\d(?:[\s-]?\d){7,}(?![\w])"), "[number removed]"),
    (re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Master|Smt|Shri|Sri|Kumari|Baby|Mx)\.?\s+" + _NAME), "[name removed]"),
    (re.compile(r"\b(?:[Pp]atient|[Pp]t\.?|[Nn]amed|[Nn]ame)(?:'s)?(?:\s+name)?(?:\s+is)?[\s:,-]+(" + _NAME + r")"), None),
    (re.compile(r"\b(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z]{1,4}\d{4,}[A-Za-z0-9]*\b"), "[MRN removed]"),
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def redact(text: object) -> str:
    """The text with anything that looks like patient data (or an email address) replaced."""
    out = _CONTROL.sub("", str(text or ""))
    for pattern, replacement in _REDACTIONS:
        if replacement is None:
            def keep_label(match: re.Match) -> str:
                start, end = match.span(1)
                base = match.start()
                return match.group(0)[: start - base] + "[name removed]" + match.group(0)[end - base:]
            out = pattern.sub(keep_label, out)
        else:
            out = pattern.sub(replacement, out)
    return _EMAIL.sub("[address removed]", out).strip()


# ── words ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("""a an and are as at be but by can cannot could do does doing for from has have how i if in is it its me my not of
on or our please so that the their them then there this to us was we what when where which who why will with you your soma geper help
hi hello thanks thank dear regards team since today yesterday""".split())


def _stem(word: str) -> str:
    for ending in ("ing", "ed", "es", "s"):
        if len(word) > len(ending) + 3 and word.endswith(ending):
            return word[: -len(ending)]
    return word


def terms(text: object) -> set:
    return {_stem(w) for w in _WORD.findall(str(text or "").lower()) if len(w) > 2 and w not in _STOP}


# ── the ticket, as Soma may see it ─────────────────────────────────────────────────────────────────────────────────────────────

def _thread(view: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Every message, oldest first, redacted, labelled by side only (no names)."""
    out = [{"who": "Hospital", "kind": "reply", "text": redact(view.get("description"))}]
    for m in view.get("messages") or []:
        if not isinstance(m, Mapping):
            continue
        if m.get("kind") == "status_change":
            out.append({"who": "", "kind": "status", "text": f"Status changed from {m.get('from_status')} to {m.get('to_status')}."})
        elif m.get("body"):
            who = "GEPER support" if m.get("author_kind") == "geper" else "Hospital"
            out.append({"who": who, "kind": "reply", "text": redact(m.get("body"))})
    return out


def _thread_text(view: Mapping[str, Any]) -> str:
    lines = [f"Subject: {redact(view.get('subject'))}", f"Category: {view.get('category')}", f"Priority: {view.get('priority')}",
             f"Status now: {view.get('status')}", ""]
    for item in _thread(view):
        lines.append(item["text"] if item["kind"] == "status" else f"{item['who']}: {item['text']}")
    text = "\n".join(lines)
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX // 3] + "\n[...]\n" + text[-(2 * TEXT_MAX) // 3:]


def _first_sentences(text: str, count: int = 2, limit: int = 320) -> str:
    parts = re.split(r"(?<=[.!?])\s+", " ".join(text.split()))
    out = " ".join(parts[:count])
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


_STATUS_WORDS = {
    "open": "Nobody has replied yet.",
    "in_progress": "GEPER is working on it.",
    "waiting_on_hospital": "It is waiting on the hospital.",
    "resolved": "It is marked resolved.",
    "closed": "It is closed.",
}


def plain_summary(view: Mapping[str, Any]) -> str:
    """A summary made from the ticket's own words, for when the model is off."""
    thread = [t for t in _thread(view) if t["kind"] == "reply" and t["text"]]
    asked = _first_sentences(thread[0]["text"]) if thread else "No description."
    out = [f"The hospital asked: {asked}"]
    replies = [t for t in thread[1:]]
    if replies:
        last = replies[-1]
        out.append(f"{len(replies)} {'message' if len(replies) == 1 else 'messages'} since. "
                   f"Latest, from {'GEPER' if last['who'] == 'GEPER support' else 'the hospital'}: {_first_sentences(last['text'], 1)}")
    out.append(_STATUS_WORDS.get(str(view.get("status")), ""))
    return " ".join(p for p in out if p)


# ── help notes ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def help_dir(environ: Optional[Mapping[str, str]] = None) -> Path:
    """`SUPPORT_HELP_NOTES_DIR`, else the notes beside this file in a checkout (soma-chatbot/knowledge/geper-help). The service
    image does not carry the notes: docker-compose.aws.yml mounts them read-only. With neither, there are no notes and no drafts."""
    env = os.environ if environ is None else environ
    raw = str(env.get(HELP_DIR_ENV, "")).strip()
    return Path(raw) if raw else HELP_DIR_DEFAULT


def _front_matter(text: str) -> Tuple[Dict[str, str], str]:
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    fields: Dict[str, str] = {}
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return fields, "\n".join(lines[index + 1:])
        key, _, value = line.partition(":")
        if key.strip():
            fields[key.strip().lower()] = value.strip()
    return {}, text


def load_help(directory: Optional[Path] = None) -> List[Dict[str, str]]:
    """The passages (one per `##` section) of every APPROVED help note. A draft note is never read."""
    passages: List[Dict[str, str]] = []
    for path in sorted((directory or help_dir()).glob("*.md")):
        try:
            fields, body = _front_matter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if fields.get("status", "draft").lower() not in APPROVED:
            continue
        title = fields.get("title") or path.stem.replace("-", " ").capitalize()
        body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
        heading: str = title
        chunk: List[str] = []
        for line in body.split("\n") + ["## "]:
            if line.startswith("#"):
                text = "\n".join(chunk).strip()
                if text:
                    passages.append({"title": title, "heading": heading, "text": text[:1800], "file": path.name})
                heading, chunk = line.lstrip("#").strip() or title, []
            else:
                chunk.append(line)
    return passages


def list_help_notes(directory: Optional[Path] = None) -> List[Dict[str, Any]]:
    """EVERY help note, draft or approved, for GEPER's own review in the support console (migration 0057's help-note screen). Read only:
    a note is approved by a reviewed change to its file (`status: approved`), never from the console. The README is not a note."""
    notes: List[Dict[str, Any]] = []
    for path in sorted((directory or help_dir()).glob("*.md")):
        try:
            fields, body = _front_matter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        state = (fields.get("status") or "draft").lower()
        notes.append({
            "file": path.name,
            "title": fields.get("title") or path.stem.replace("-", " ").capitalize(),
            "status": state,
            "approved": state in APPROVED,
            "text": re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()[:20000],
        })
    return notes


def find_help(query: str, passages: Sequence[Mapping[str, str]], limit: int = HELP_MAX) -> List[Mapping[str, str]]:
    wanted = terms(query)
    scored = []
    for index, p in enumerate(passages):
        score = 2 * len(wanted & (terms(p.get("heading")) | terms(p.get("title")))) + len(wanted & terms(p.get("text")))
        if score >= 2:
            scored.append((-score, index, p))
    scored.sort(key=lambda s: s[:2])
    return [p for _, _, p in scored[:limit]]


def _help_query(view: Mapping[str, Any]) -> str:
    hospital = [t["text"] for t in _thread(view) if t["kind"] == "reply" and t["who"] == "Hospital"]
    return " ".join([redact(view.get("subject")), str(view.get("category") or "").replace("_", " "), *hospital[-2:]])


# ── similar solved tickets ─────────────────────────────────────────────────────────────────────────────────────────────────────

def similar(view: Mapping[str, Any], solved: Iterable[Mapping[str, Any]], limit: int = SIMILAR_MAX) -> List[Dict[str, Any]]:
    """Solved tickets (other than this one) whose subject shares the most words with this ticket's subject and description;
    the same category counts as one more word. Only the subject and status are given back, never another hospital's text."""
    wanted = terms(view.get("subject")) | terms(view.get("description"))
    own = str(view.get("ticket_id"))
    scored = []
    for index, row in enumerate(solved):
        if str(row.get("ticket_id")) == own or row.get("status") not in ("resolved", "closed"):
            continue
        shared = wanted & terms(row.get("subject"))
        score = 2 * len(shared) + (1 if row.get("category") == view.get("category") else 0)
        if len(shared) >= 1 and score >= 3:
            scored.append((-score, index, row, sorted(shared)))
    scored.sort(key=lambda s: s[:2])
    return [
        {"ticket_id": row["ticket_id"], "reference": row.get("reference"), "subject": redact(row.get("subject")),
         "category": row.get("category"), "status": row.get("status"), "updated_at": row.get("updated_at"),
         "same_hospital": str(row.get("org_id")) == str(view.get("org_id")), "shared_words": shared[:6]}
        for _, _, row, shared in scored[:limit]
    ]


# ── the model ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

class ModelUnavailable(Exception):
    """The model is not set up, or did not answer usefully. Callers fall back to the plain answer."""


def model_url(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The Ollama address, or None when Soma's model is off. Only this machine or https: ticket text goes there."""
    env = os.environ if environ is None else environ
    raw = str(env.get(OLLAMA_ENV, "")).strip().rstrip("/")
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    return raw


def configuration_problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    env = os.environ if environ is None else environ
    raw = str(env.get(OLLAMA_ENV, "")).strip()
    if raw and model_url(env) is None:
        return [f"{OLLAMA_ENV} must be https, or http on this machine (127.0.0.1); Soma's model stays off until it is."]
    return []


def ask_model(system: str, user: str, environ: Optional[Mapping[str, str]] = None, session: Any = None) -> str:
    url = model_url(environ)
    if url is None:
        raise ModelUnavailable("off")
    env = os.environ if environ is None else environ
    body = {"model": str(env.get(MODEL_ENV, "") or MODEL_DEFAULT), "stream": False, "options": {"temperature": 0.2},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    http = session or requests
    try:
        response = http.post(url + "/api/chat", json=body, timeout=TIMEOUT, allow_redirects=False)
        text = response.json()["message"]["content"] if response.status_code == 200 else ""
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise ModelUnavailable("no answer") from None
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    if not text:
        raise ModelUnavailable("empty")
    return text


_SUMMARY_SYSTEM = (
    "You help GEPER's support staff. Summarise the support ticket below for the person about to work on it, in at most four short "
    "plain sentences: what the hospital needs, what has been tried or said so far, and what the ticket is waiting on. Do not add "
    "facts that are not in the ticket. Do not name any person or patient. Do not suggest a fix."
)
_REPLY_SYSTEM = (
    "You draft replies for GEPER's support staff to send to a hospital's administrator. Write ONLY from the numbered help-note "
    "passages given. Cite each passage you use as [H1], [H2] and so on. If the passages do not answer the question, say only "
    "NO_ANSWER. Write plain, polite steps the administrator can follow, at most 150 words, with no greeting name and no sign-off. "
    "Never mention patients, never ask for patient data, and never promise a time."
)
_CITATION = re.compile(r"\[\s*H(\d{1,2})\s*\]", re.IGNORECASE)


def summary(view: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None, session: Any = None) -> Dict[str, Any]:
    try:
        text = redact(ask_model(_SUMMARY_SYSTEM, _thread_text(view), environ, session))
        return {"summary": text[:1500], "used_model": True}
    except ModelUnavailable:
        return {"summary": plain_summary(view), "used_model": False}


def reply_draft(view: Mapping[str, Any], passages: Optional[Sequence[Mapping[str, str]]] = None,
                environ: Optional[Mapping[str, str]] = None, session: Any = None) -> Dict[str, Any]:
    """A draft reply and the help notes it rests on, or `draft: None` when no approved note fits. Nothing is sent."""
    found = find_help(_help_query(view), load_help(help_dir(environ)) if passages is None else passages)
    if not found:
        return {"draft": None, "sources": [], "used_model": False, "reason": "no_approved_help_note"}
    numbered = "\n\n".join(f"[H{i}] {p['title']}: {p['heading']}\n{p['text']}" for i, p in enumerate(found, 1))
    try:
        text = ask_model(_REPLY_SYSTEM, f"Help-note passages:\n\n{numbered}\n\nThe ticket:\n\n{_thread_text(view)}", environ, session)
        if "NO_ANSWER" in text:
            return {"draft": None, "sources": [], "used_model": True, "reason": "no_approved_help_note"}
        used = sorted({int(n) for n in _CITATION.findall(text) if 1 <= int(n) <= len(found)})
        text = _CITATION.sub(lambda m: "" if 1 <= int(m.group(1)) <= len(found) else "", text)
        text = re.sub(r"[ \t]+([.,;:])", r"\1", re.sub(r"[ \t]{2,}", " ", text)).strip()
        sources = [found[n - 1] for n in used] or found[:1]
        return {"draft": redact(text)[:4000], "sources": [_source(p) for p in sources], "used_model": True, "reason": None}
    except ModelUnavailable:
        best = found[0]
        draft = "Thank you for raising this. These steps from our help notes should sort it out:\n\n" + redact(best["text"])
        return {"draft": draft[:4000], "sources": [_source(best)], "used_model": False, "reason": None}


def _source(p: Mapping[str, str]) -> Dict[str, str]:
    return {"title": p["title"], "heading": p["heading"], "file": p["file"]}


__all__ = ["redact", "summary", "similar", "reply_draft", "load_help", "list_help_notes", "find_help", "model_url", "configuration_problems",
           "ModelUnavailable", "OLLAMA_ENV", "MODEL_ENV", "HELP_DIR_ENV"]
