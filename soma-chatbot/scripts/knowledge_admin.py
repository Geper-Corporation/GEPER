"""List, approve or remove documents in GEPER's knowledge base for Soma.

    python scripts/knowledge_admin.py list [--status draft|approved|retired]
    python scripts/knowledge_admin.py approve DOCUMENT_ID     (an Approver's session)
    python scripts/knowledge_admin.py retire DOCUMENT_ID      (an Administrator's session)

Uses SOMA_GEPER_URL and the GEPER session token in SOMA_GEPER_TOKEN (never on
the command line). GEPER decides who may do what; this script only asks.
Removing ("retire") takes a document out of Soma's search at once. GEPER
keeps the record of it for the audit trail; nothing is deleted.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from soma import knowledge  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Manage GEPER's knowledge-base documents for Soma.")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="The hospital's documents, newest first")
    listing.add_argument("--status", choices=knowledge.DOCUMENT_STATUSES)
    for name, text in (("approve", "Approve a draft so staff can find it"), ("retire", "Remove a document from search")):
        one = sub.add_parser(name, help=text)
        one.add_argument("document_id")
    return parser.parse_args(argv)


def main(argv=None, client_factory=knowledge.KnowledgeClient, out=sys.stdout):
    args = parse_args(argv)
    url = os.environ.get("SOMA_GEPER_URL", "").strip()
    token = os.environ.get("SOMA_GEPER_TOKEN", "").strip()
    if not url:
        raise SystemExit("Set SOMA_GEPER_URL to the GEPER server.")
    if not token:
        raise SystemExit("Set SOMA_GEPER_TOKEN to your GEPER session token.")
    try:
        client = client_factory(url, token)
        if args.command == "list":
            documents = client.list_documents(args.status)
            if not documents:
                print("No documents.", file=out)
            for d in documents:
                print(f"{d.get('document_id')}  {d.get('status'):<8}  {d.get('language')}  {d.get('chunk_count')} chunks  "
                      f"{d.get('title')} ({d.get('version_label')})", file=out)
        elif args.command == "approve":
            result = client.approve(args.document_id)
            print(f"Document {result.get('document_id')} is {result.get('status')}. Staff can now find it.", file=out)
        else:
            result = client.retire(args.document_id)
            print(f"Document {result.get('document_id')} is {result.get('status')}. Soma no longer finds it.", file=out)
    except knowledge.KnowledgeError as error:
        raise SystemExit(f"{args.command} failed: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
