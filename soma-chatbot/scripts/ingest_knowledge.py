"""Upload a hospital document to GEPER's knowledge base.

    python scripts/ingest_knowledge.py procedure.md --title "Sample labelling SOP" \\
        --source-label "Lab SOP binder" --version-label "v3 (2026-11)" --language en

The markdown files are joined in the order given, cut into chunks of about 800
tokens, embedded with the local Ollama (SOMA_EMBED_MODEL, default bge-m3) and
uploaded to SOMA_GEPER_URL as one draft document. The upload needs an
Administrator's GEPER session token in the environment variable
SOMA_GEPER_TOKEN (never on the command line, where other users and shell
history can see it). A draft is not searched until an Approver approves it in
GEPER.

--dry-run only chunks and prints counts. It makes no network call.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from soma import knowledge  # noqa: E402

EMBED_BATCH = 16


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Chunk, embed and upload markdown to GEPER's knowledge base.")
    parser.add_argument("files", nargs="+", type=Path, help="Markdown files, joined into one document")
    parser.add_argument("--title", required=True)
    parser.add_argument("--source-label", required=True, help="Where the document comes from, e.g. 'Lab SOP binder'")
    parser.add_argument("--version-label", required=True, help="The document's own version, e.g. 'v3 (2026-11)'")
    parser.add_argument("--language", choices=knowledge.LANGUAGES, default="en")
    parser.add_argument("--dry-run", action="store_true", help="Chunk and print counts only; no network")
    return parser.parse_args(argv)


def read_chunks(files):
    chunks = []
    for path in files:
        chunks.extend(knowledge.chunk_markdown(path.read_text(encoding="utf-8")))
    return chunks


def main(argv=None, embedder=None, client_factory=knowledge.KnowledgeClient, out=sys.stdout):
    args = parse_args(argv)
    for name, value in (("title", args.title), ("source label", args.source_label),
                        ("version label", args.version_label)):
        if not value.strip():
            raise SystemExit(f"The {name} must not be empty.")
    missing = [str(p) for p in args.files if not p.is_file()]
    if missing:
        raise SystemExit("File not found: " + ", ".join(missing))

    chunks = read_chunks(args.files)
    words = sum(len(c["text"].split()) for c in chunks)
    longest = max((len(c["text"]) for c in chunks), default=0)
    print(f"{len(args.files)} file(s), {len(chunks)} chunk(s), {words} words, longest chunk {longest} characters",
          file=out)
    if not chunks:
        raise SystemExit("The files have no text to upload.")
    if len(chunks) > knowledge.MAX_CHUNKS:
        raise SystemExit(f"GEPER takes at most {knowledge.MAX_CHUNKS} chunks per document. Split the document.")
    if args.dry_run:
        for number, chunk in enumerate(chunks, 1):
            print(f"  {number:>4}. {chunk['heading'] or '(no heading)'}: {len(chunk['text'].split())} words", file=out)
        print("Dry run: nothing was embedded or uploaded.", file=out)
        return 0

    url = os.environ.get("SOMA_GEPER_URL", "").strip()
    token = os.environ.get("SOMA_GEPER_TOKEN", "").strip()
    if not url:
        raise SystemExit("Set SOMA_GEPER_URL to the GEPER server.")
    if not token:
        raise SystemExit("Set SOMA_GEPER_TOKEN to an Administrator's GEPER session token.")

    embedder = embedder or knowledge.OllamaEmbedder()
    try:
        for start in range(0, len(chunks), EMBED_BATCH):
            batch = chunks[start:start + EMBED_BATCH]
            for chunk, vector in zip(batch, embedder.embed_many([knowledge.embedding_text(c) for c in batch])):
                chunk["embedding"] = vector
            print(f"Embedded {min(start + EMBED_BATCH, len(chunks))}/{len(chunks)}", file=out)
        result = client_factory(url, token).upload(
            args.title.strip(), args.source_label.strip(), args.version_label.strip(), args.language, chunks)
    except knowledge.KnowledgeError as error:
        raise SystemExit(f"Upload failed: {error}")
    print(f"Uploaded document {result.get('document_id')} with {result.get('chunk_count')} chunks, "
          f"status {result.get('status')}. An Approver must approve it in GEPER before it is searched.", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
