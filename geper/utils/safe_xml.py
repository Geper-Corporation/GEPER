"""
XML parsing for documents GEPER fetches over the network (QA_REPORT.md QA-F16).

`xml.etree` on modern expat does not resolve external entities, but it still expands entities a document declares in its own DTD,
so a hostile or tampered response (NCBI E-utilities, UniProt, an Orphanet download) can make a small file expand into gigabytes
("billion laughs"). These wrappers refuse any document that declares an entity, which is what defusedxml's default `forbid_entities`
does, without adding a dependency. A DOCTYPE with no entity declarations (NCBI's own) is still accepted.

The refusal is an `UnsafeXMLError`, a subclass of `xml.etree.ElementTree.ParseError`, so every caller's existing "malformed XML"
handling covers it unchanged.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Iterator, Sequence, Tuple, Union
from xml.parsers import expat

_CHUNK = 64 * 1024


class UnsafeXMLError(ET.ParseError):
    """The document declares an entity (or an unparsed entity / external DTD subset GEPER never needs)."""


class _RootReached(Exception):
    pass


def _prolog_scanner():
    parser = expat.ParserCreate()

    def refuse(*_args):
        raise UnsafeXMLError("XML entity declarations are not accepted (entity-expansion protection, QA-F16)")

    def root(*_args):
        raise _RootReached

    parser.EntityDeclHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.StartElementHandler = root
    return parser


def check_no_entity_declarations(chunks: Iterator[bytes]) -> None:
    """Parse only the prolog (everything before the root element starts): entity declarations can only appear there."""
    parser = _prolog_scanner()
    try:
        for chunk in chunks:
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except _RootReached:
        return
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc


def fromstring(text: Union[str, bytes]) -> ET.Element:
    """`ET.fromstring`, refusing documents that declare entities."""
    data = text.encode("utf-8") if isinstance(text, str) else text
    if isinstance(text, str) and data.startswith(b"<?xml"):
        # a str has already been decoded: drop any encoding declaration so expat reads the UTF-8 bytes as UTF-8
        end = data.find(b"?>")
        data = b'<?xml version="1.0"?>' + data[end + 2 :] if end != -1 else data
    check_no_entity_declarations(iter([data]))
    return ET.fromstring(text)


def iterparse(path: str, events: Sequence[str] = ("end",)) -> Iterator[Tuple[str, ET.Element]]:
    """`ET.iterparse` over a file, refusing documents that declare entities. Only the prolog is read twice."""

    def chunks() -> Iterator[bytes]:
        with open(path, "rb") as fh:
            while chunk := fh.read(_CHUNK):
                yield chunk

    check_no_entity_declarations(chunks())
    return ET.iterparse(path, events=events)
