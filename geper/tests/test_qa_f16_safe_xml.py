"""QA-F16: XML GEPER fetches over the network is parsed with entity declarations refused (utils/safe_xml.py)."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from utils import safe_xml

BOMB = (
    '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><r>&b;</r>'
)
NCBI_LIKE = (
    '<?xml version="1.0" encoding="UTF-8" ?>\n'
    '<!DOCTYPE eSearchResult PUBLIC "-//NLM//DTD esearch 20060628//EN" '
    '"https://eutils.ncbi.nlm.nih.gov/eutils/dtd/20060628/esearch.dtd">\n'
    "<eSearchResult><Count>1</Count></eSearchResult>"
)


def test_an_entity_declaration_is_refused_as_a_parse_error():
    with pytest.raises(safe_xml.UnsafeXMLError):
        safe_xml.fromstring(BOMB)
    with pytest.raises(ET.ParseError):  # callers' existing handling catches it
        safe_xml.fromstring(BOMB.encode())


def test_ordinary_documents_and_an_external_doctype_still_parse():
    assert safe_xml.fromstring(NCBI_LIKE).find("Count").text == "1"
    assert safe_xml.fromstring(b"<a><b>x</b></a>").find("b").text == "x"
    with pytest.raises(ET.ParseError):
        safe_xml.fromstring("<a><b></a>")


def test_iterparse_checks_the_file_prolog(tmp_path):
    good = tmp_path / "good.xml"
    good.write_text(
        '<?xml version="1.0" encoding="ISO-8859-1"?><JDBOR date="2026"><Disorder/></JDBOR>', encoding="latin-1"
    )
    assert [e.tag for _, e in safe_xml.iterparse(str(good), events=("end",))] == ["Disorder", "JDBOR"]
    bad = tmp_path / "bad.xml"
    bad.write_text(BOMB)
    with pytest.raises(safe_xml.UnsafeXMLError):
        safe_xml.iterparse(str(bad))


def test_the_network_xml_sites_use_it():
    import inspect

    from pipeline.orphanet import utils as orphanet_utils
    from pipeline.uniprot import bootstrap
    from utils import ncbi_eutils

    for module in (ncbi_eutils, bootstrap, orphanet_utils):
        source = inspect.getsource(module)
        assert "safe_xml." in source, module.__name__
        assert "ET.fromstring(" not in source and "ET.iterparse(" not in source, module.__name__
