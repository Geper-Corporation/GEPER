"""The hospital knowledge base: approved hospital documents, searched in GEPER.

Staff ask Soma about hospital procedures (sample labelling, which tube for which
test, who to call). The documents live in GEPER, which decides the hospital from
the staff member's own GEPER session and only ever searches approved documents.
Soma's part is here:

- `OllamaEmbedder` turns text into a 1024-number vector with the local Ollama
  (model SOMA_EMBED_MODEL, default bge-m3).
- `chunk_markdown` cuts a markdown document into pieces of about 800 tokens.
- `KnowledgeClient` makes GEPER's three knowledge calls (search, upload, approve).
- `search_knowledge_base` is the tool the model calls. It uses the staff
  member's token for this one request (`STAFF_TOKEN`), numbers the results
  [K1], [K2] ... and remembers them for the turn so that `validate_citations`
  can remove any citation that the search did not return.

The staff token is never logged, stored or put in a prompt.
"""
import contextlib
import contextvars
import logging
import math
import os
import re
from urllib.parse import urlsplit

import requests

from .backend import is_loopback

log = logging.getLogger("soma.knowledge")

EMBED_DIMENSIONS = 1024
DEFAULT_EMBED_MODEL = "bge-m3"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/chat"
CONNECT_TIMEOUT = 5
SEARCH_TIMEOUT = 20
EMBED_TIMEOUT = 60
UPLOAD_TIMEOUT = 300

SEARCH_MIN_CHARS, SEARCH_MAX_CHARS = 2, 500
SEARCH_MAX_LIMIT = 10
MAX_CHUNKS = 200   # GEPER's limit per document (the table's CHECK; 200 chunks with embeddings fit its 4 MiB request limit)
DOCUMENT_STATUSES = ("draft", "approved", "retired")
MAX_CHUNK_CHARS = 4000
LANGUAGES = ("en", "hi")

# Chunk size. Tokens are approximated as words * 4/3, so 600 words is about 800 tokens.
CHUNK_WORDS = 600
CHUNK_CHARS = 3500          # stays under GEPER's 4000-character limit
OVERLAP_WORDS = 40

NOT_CONNECTED = ("The hospital knowledge base is not connected on this server, so I cannot look up "
                 "hospital procedures. Please check the hospital's approved documents or ask a supervisor.")
NO_SESSION = ("The hospital knowledge base needs your GEPER sign-in, and this request did not carry one. "
              "Sign in to GEPER and ask again.")
NOTHING_FOUND = "The hospital knowledge base has no approved document that matches this question."

# The staff member's GEPER session token, for the chat request being answered.
STAFF_TOKEN = contextvars.ContextVar("soma_staff_token", default=None)
# Knowledge results returned in the current turn: {"K1": result, ...}.
_TURN_RESULTS = contextvars.ContextVar("soma_knowledge_turn", default=None)

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_CITATION = re.compile(r"\[\s*K(\d{1,3})\s*\]", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class KnowledgeError(Exception):
    """A knowledge-base call failed. The message is safe to show and contains no token."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NotSignedIn(KnowledgeError):
    pass


class NotAllowed(KnowledgeError):
    pass


# ----- staff token -----------------------------------------------------------

def bearer_token(header):
    """The token from an `Authorization: Bearer <token>` header, or None."""
    if not header:
        return None
    scheme, _, token = str(header).strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or len(token) > 4096 or re.search(r"[\s\x00-\x1f\x7f]", token):
        return None
    return token


@contextlib.contextmanager
def staff_token(token):
    """Make `token` available to the knowledge tool inside this block only."""
    reset = STAFF_TOKEN.set(token or None)
    try:
        yield
    finally:
        STAFF_TOKEN.reset(reset)


# ----- embeddings -------------------------------------------------------------

def ollama_base_url(url=None):
    parts = urlsplit(url or os.environ.get("SOMA_OLLAMA_URL", "").strip() or DEFAULT_OLLAMA_URL)
    return f"{parts.scheme}://{parts.netloc}"


class OllamaEmbedder:
    """Embeddings from the local Ollama (POST /api/embed)."""

    def __init__(self, base_url=None, model=None, timeout=EMBED_TIMEOUT):
        self.base_url = ollama_base_url(base_url)
        self.model = model or os.environ.get("SOMA_EMBED_MODEL", "").strip() or DEFAULT_EMBED_MODEL
        self.timeout = timeout
        self._http = requests.Session()
        self._http.trust_env = not is_loopback(self.base_url)

    def embed_many(self, texts):
        texts = list(texts)
        if not texts:
            return []
        try:
            response = self._http.post(self.base_url + "/api/embed", json={"model": self.model, "input": texts},
                                       timeout=(CONNECT_TIMEOUT, self.timeout))
        except requests.RequestException:
            raise KnowledgeError("Cannot reach Ollama for embeddings.")
        if response.status_code == 404:
            raise KnowledgeError(f"Ollama does not have the embedding model '{self.model}'. "
                                 f"Run: ollama pull {self.model}", status=404)
        if not response.ok:
            raise KnowledgeError(f"Ollama embedding error {response.status_code}.", status=response.status_code)
        try:
            vectors = response.json()["embeddings"]
        except (ValueError, KeyError, TypeError):
            raise KnowledgeError("Ollama sent an embedding response SOMA cannot read.")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise KnowledgeError("Ollama returned the wrong number of embeddings.")
        return [_check_vector(v) for v in vectors]

    def embed(self, text):
        return self.embed_many([text])[0]


def _check_vector(vector):
    if not isinstance(vector, list) or len(vector) != EMBED_DIMENSIONS:
        size = len(vector) if isinstance(vector, list) else "no"
        raise KnowledgeError(f"The embedding has {size} numbers; GEPER needs {EMBED_DIMENSIONS}. "
                             f"Use the bge-m3 model (SOMA_EMBED_MODEL).")
    try:
        values = [float(x) for x in vector]
    except (TypeError, ValueError):
        raise KnowledgeError("The embedding contains a value that is not a number.")
    if not all(math.isfinite(x) for x in values):
        raise KnowledgeError("The embedding contains a value that is not a finite number.")
    return values


# ----- chunking ---------------------------------------------------------------

def _sections(markdown):
    """(heading path, [paragraph, ...]) for each heading section, in order."""
    path, paragraphs, current, sections = [], [], [], []
    in_code = False

    def close_paragraph():
        if current:
            paragraphs.append("\n".join(current).strip())
            current.clear()

    def close_section():
        close_paragraph()
        if paragraphs:
            sections.append((" > ".join(h for _, h in path) or None, list(paragraphs)))
            paragraphs.clear()

    for line in markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        match = None if in_code else _HEADING.match(line)
        if match:
            close_section()
            level = len(match.group(1))
            path = [(lvl, h) for lvl, h in path if lvl < level] + [(level, match.group(2).strip())]
        elif not line.strip() and not in_code:
            close_paragraph()
        else:
            current.append(line.rstrip())
    close_section()
    return sections


def _fits(words, extra, max_words, max_chars):
    return len(words) + len(extra) <= max_words and len(" ".join(words + extra)) <= max_chars


def _split_long(words, max_words, max_chars):
    """Cut a list of words into pieces within the limits, always between words."""
    piece = []
    for word in words:
        if len(word) > max_chars:   # one unbroken string longer than a chunk: no word boundary exists
            if piece:
                yield piece
                piece = []
            for start in range(0, len(word), max_chars):
                yield [word[start:start + max_chars]]
            continue
        if piece and not _fits(piece, [word], max_words, max_chars):
            yield piece
            piece = []
        piece.append(word)
    if piece:
        yield piece


def chunk_markdown(markdown, max_words=CHUNK_WORDS, max_chars=CHUNK_CHARS, overlap_words=OVERLAP_WORDS):
    """Split markdown into [{"heading", "text"}], deterministic.

    Sections start at each heading; the heading path ("Title > Section") goes on
    every chunk of the section. Paragraphs are packed until the next one would
    pass about `max_words` words or `max_chars` characters. A new chunk in the
    same section starts with the last `overlap_words` words of the previous one.
    Text is only ever cut between words. Paragraph breaks are kept.
    """
    chunks = []
    for heading, paragraphs in _sections(markdown or ""):
        blocks = []          # each block is a list of words, one per paragraph piece
        for paragraph in paragraphs:
            words = paragraph.split()
            if not words:
                continue
            blocks.extend(_split_long(words, max_words, max_chars))
        packed, tail = [], []
        for block in blocks:
            if packed and not _fits(sum(packed, []), block, max_words + overlap_words, max_chars):
                chunks.append({"heading": heading, "text": "\n\n".join(" ".join(b) for b in packed)})
                last = packed[-1]
                tail = last[-overlap_words:] if overlap_words and len(last) > overlap_words else []
                packed = [tail] if tail and _fits(tail, block, max_words + overlap_words, max_chars) else []
            packed.append(block)
        if packed:
            chunks.append({"heading": heading, "text": "\n\n".join(" ".join(b) for b in packed)})
    return chunks


def embedding_text(chunk):
    """What is embedded for a chunk: its heading, then its text."""
    return f"{chunk['heading']}\n\n{chunk['text']}" if chunk.get("heading") else chunk["text"]


# ----- GEPER ------------------------------------------------------------------

class KnowledgeClient:
    """GEPER's knowledge routes, called with one staff member's session token."""

    def __init__(self, base_url, token):
        self.base_url = str(base_url or "").strip().rstrip("/")
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise KnowledgeError("The GEPER address must look like https://host or http://127.0.0.1:8000.")
        if parts.scheme != "https" and not is_loopback(self.base_url):
            raise KnowledgeError("A GEPER server on another machine must use https.")
        if not token:
            raise NotSignedIn(NO_SESSION, status=401)
        self._token = token
        self._http = requests.Session()
        self._http.trust_env = not is_loopback(self.base_url)

    def __repr__(self):
        return f"KnowledgeClient({self.base_url!r})"   # never shows the token

    def _post(self, path, body, timeout):
        return self._send("post", path, timeout, json=body)

    def _get(self, path, timeout, params=None):
        return self._send("get", path, timeout, params=params)

    def _send(self, method, path, timeout, **kwargs):
        try:
            response = getattr(self._http, method)(
                self.base_url + path, timeout=(CONNECT_TIMEOUT, timeout), allow_redirects=False,
                headers={"Authorization": f"Bearer {self._token}"}, **kwargs,
            )
        except requests.Timeout:
            raise KnowledgeError("GEPER did not answer the knowledge-base request in time.")
        except requests.RequestException:
            raise KnowledgeError("Cannot reach GEPER for the knowledge base.")
        if response.status_code == 401:
            raise NotSignedIn("Your GEPER session has ended or is missing. Sign in to GEPER again.", status=401)
        if response.status_code == 403:
            raise NotAllowed("Your GEPER role is not allowed to do this in the hospital knowledge base.", status=403)
        if response.status_code == 422:
            raise KnowledgeError("GEPER did not accept the knowledge-base request (invalid input).", status=422)
        if not response.ok:
            raise KnowledgeError(f"GEPER knowledge-base error {response.status_code}.", status=response.status_code)
        try:
            return response.json()
        except ValueError:
            raise KnowledgeError("GEPER sent a knowledge-base response SOMA cannot read.")

    def search(self, search_text, embedding=None, limit=5):
        text = " ".join(str(search_text or "").split())[:SEARCH_MAX_CHARS]
        if len(text) < SEARCH_MIN_CHARS:
            raise KnowledgeError("The search text is too short.", status=422)
        body = {"search_text": text, "embedding": embedding,
                "limit": max(1, min(SEARCH_MAX_LIMIT, int(limit or 5)))}
        results = self._post("/knowledge/search", body, SEARCH_TIMEOUT).get("results")
        if not isinstance(results, list):
            raise KnowledgeError("GEPER sent knowledge-base results SOMA cannot read.")
        return [r for r in results if isinstance(r, dict) and r.get("chunk_id") and isinstance(r.get("text"), str)]

    def upload(self, title, source_label, version_label, language, chunks):
        if language not in LANGUAGES:
            raise KnowledgeError(f"Language must be one of {', '.join(LANGUAGES)}.")
        if not 1 <= len(chunks) <= MAX_CHUNKS:
            raise KnowledgeError(f"A document needs 1 to {MAX_CHUNKS} chunks; this one has {len(chunks)}.")
        for chunk in chunks:
            if not 1 <= len(chunk["text"]) <= MAX_CHUNK_CHARS:
                raise KnowledgeError(f"A chunk must have 1 to {MAX_CHUNK_CHARS} characters.")
            _check_vector(chunk["embedding"])
        body = {"title": title, "source_label": source_label, "version_label": version_label,
                "language": language,
                "chunks": [{"heading": c.get("heading"), "text": c["text"], "embedding": c["embedding"]}
                           for c in chunks]}
        return self._post("/knowledge/documents", body, UPLOAD_TIMEOUT)

    @staticmethod
    def _document_id(document_id):
        if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", str(document_id or "")):
            raise KnowledgeError("The document id must be a UUID.")
        return str(document_id)

    def approve(self, document_id):
        """Approve a draft so staff can find it (an Approver's session)."""
        return self._post(f"/knowledge/documents/{self._document_id(document_id)}/approve", {}, SEARCH_TIMEOUT)

    def retire(self, document_id):
        """Remove a document from search (an Administrator's session). GEPER keeps the row for the audit trail."""
        return self._post(f"/knowledge/documents/{self._document_id(document_id)}/retire", {}, SEARCH_TIMEOUT)

    def list_documents(self, status=None):
        """The hospital's documents, newest first (Administrator, Approver or Auditor)."""
        if status is not None and status not in DOCUMENT_STATUSES:
            raise KnowledgeError(f"Status must be one of {', '.join(DOCUMENT_STATUSES)}.")
        documents = self._get("/knowledge/documents", SEARCH_TIMEOUT, params={"status": status} if status else None).get("documents")
        if not isinstance(documents, list):
            raise KnowledgeError("GEPER sent a document list SOMA cannot read.")
        return [d for d in documents if isinstance(d, dict) and d.get("document_id")]


# ----- the model's tool -------------------------------------------------------

@contextlib.contextmanager
def turn():
    """Collect the knowledge results returned while one answer is produced.

    Yields the dict {"K1": result, ...} that `search_knowledge_base` fills.
    """
    results = {}
    reset = _TURN_RESULTS.set(results)
    try:
        yield results
    finally:
        _TURN_RESULTS.reset(reset)


def _plain(value, limit=None):
    """Document text as plain data: no control characters, no look-alike [Kn] citations."""
    text = _CONTROL.sub("", str(value or ""))
    text = _CITATION.sub(lambda m: f"(K{m.group(1)})", text)
    return text[:limit] if limit else text


def _number(results, turn_results):
    """Give each result a citation key, continuing the numbering within a turn."""
    numbered = []
    by_chunk = {r.get("chunk_id"): key for key, r in turn_results.items()}
    for result in results:
        key = by_chunk.get(result["chunk_id"])
        if key is None:
            key = f"K{len(turn_results) + 1}"
            turn_results[key] = result
            by_chunk[result["chunk_id"]] = key
        numbered.append((key, result))
    return numbered


def format_results(numbered):
    lines = [f"Hospital knowledge base: {len(numbered)} passage(s) from approved documents.", ""]
    for key, result in numbered:
        heading = _plain(result.get("heading"), 200)
        lines.append(f"[{key}] {_plain(result.get('title'), 200)} (version {_plain(result.get('version_label'), 60)})"
                     + (f", section: {heading}" if heading else ""))
        lines.append(_plain(result.get("text"), MAX_CHUNK_CHARS))
        lines.append("")
    return "\n".join(lines).strip()


def search_knowledge_base(query, limit=5, embedder=None, client_factory=None):
    """The model's tool. Returns plain text; never raises for an expected failure."""
    url = os.environ.get("SOMA_GEPER_URL", "").strip()
    token = STAFF_TOKEN.get()
    if not url:
        return NOT_CONNECTED
    if not token:
        return NO_SESSION
    query = " ".join(str(query or "").split())[:SEARCH_MAX_CHARS]
    if len(query) < SEARCH_MIN_CHARS:
        return "The question is too short to search the hospital knowledge base."
    embedding = None
    try:
        embedding = (embedder or OllamaEmbedder()).embed(query)
    except KnowledgeError as error:
        log.warning("Knowledge search without embedding (full-text only): %s", error)
    try:
        results = (client_factory or KnowledgeClient)(url, token).search(query, embedding, limit)
    except (NotSignedIn, NotAllowed) as error:
        return str(error)
    except KnowledgeError as error:
        log.warning("Knowledge search failed: %s", error)
        return f"The hospital knowledge base could not be searched just now ({error})."
    if not results:
        return NOTHING_FOUND
    turn_results = _TURN_RESULTS.get()
    if turn_results is None:
        turn_results = {}
    return format_results(_number(results, turn_results))


# ----- citations --------------------------------------------------------------

def validate_citations(answer, turn_results):
    """Remove [Kn] citations that this turn's searches did not return; append Sources.

    Like the GitHub citation check: only citations that match retrieved evidence
    are kept. Unknown ones are removed and the answer says so.
    """
    if not answer:
        return answer
    cited, removed = [], 0

    def replace(match):
        nonlocal removed
        key = f"K{int(match.group(1))}"
        if key in turn_results:
            if key not in cited:
                cited.append(key)
            return f"[{key}]"
        removed += 1
        return ""

    text = _CITATION.sub(replace, answer)
    if not cited and not removed:
        return answer
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", re.sub(r"[ \t]{2,}", " ", text)).rstrip()
    if removed:
        text += ("\n\n_Note: a knowledge-base citation that did not match any retrieved document "
                 "was removed. Check the hospital's approved documents before relying on that part._")
    if cited:
        sources = []
        for key in sorted(cited, key=lambda k: int(k[1:])):
            result = turn_results[key]
            heading = _plain(result.get("heading"), 200)
            sources.append(f"- [{key}] {_plain(result.get('title'), 200)}, version "
                           f"{_plain(result.get('version_label'), 60)}" + (f" ({heading})" if heading else ""))
        text += "\n\nSources:\n" + "\n".join(sources)
    return text
