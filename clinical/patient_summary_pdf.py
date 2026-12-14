"""
clinical/patient_summary_pdf.py -- the patient's downloadable report: the SEALED plain-language summary (option B1), as a PDF.

WHY THIS AND NOT THE SIGNED CLINICAL PDF. The patient portal's contract (patient-geper docs/PATIENT_PORTAL_API_CONTRACT.md) says the
download is the approved PATIENT report and that the clinical PDF is never offered instead. On 2026-12-12 the template-based patient
report of the old portal branch was dropped in favour of master's sealed summary (patient-geper docs/BACKEND_PORT_PLAN.md). So the
patient's PDF is that summary, and nothing else: the signed clinical artefacts stay on the staff routes.

PURE apart from reportlab: it is handed the body `DataAccess.get_my_report_summary` already checked (switch on, the caller's own
released and current report, seal still matching, body exactly what the template builds) and lays out ONLY its fixed sentences, plus
the release date. No name, identifier, gene, variant or hash is printed, because none is in what it is given.
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Any, Mapping

TITLE = "Your genetic test result: a summary in plain words"
SUBTITLE = "Approved by a clinician at your hospital"


class SummaryPdfUnavailable(RuntimeError):
    """reportlab is not installed in this image, so no PDF can be made here."""


def _date(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d %B %Y")
    return str(value)[:10]


def file_name(released_at: Any) -> str:
    day = released_at.strftime("%Y-%m-%d") if isinstance(released_at, datetime) else str(released_at)[:10]
    return f"genetic-report-summary-{day}.pdf"


def render(summary: Mapping[str, Any], released_at: Any) -> bytes:
    """The summary body (template_version, items, next_steps, limits) as PDF bytes. Raises SummaryPdfUnavailable without reportlab."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError as exc:  # pragma: no cover - the clinical image installs reportlab
        raise SummaryPdfUnavailable("reportlab is not installed") from exc
    from xml.sax.saxutils import escape

    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        title=TITLE,
        author="Your hospital",
        subject="Plain-language summary of a released genetic test report",
        creator="My GE File",
        # a fixed creation date keeps the file the same for the same summary, and says nothing about when it was downloaded
        invariant=1,
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=11, leading=15)
    small = ParagraphStyle("small", parent=body, fontSize=9.5, leading=13, textColor=colors.HexColor("#444444"))
    heading = ParagraphStyle("h", parent=styles["Heading3"], spaceBefore=10, spaceAfter=2)
    p = lambda text, style=body: Paragraph(escape(str(text)), style)  # noqa: E731 - every string is escaped, never markup

    story = [
        p(TITLE, styles["Title"]),
        p(SUBTITLE, small),
        p(f"Report released on {_date(released_at)}", small),
        Spacer(1, 6 * mm),
    ]
    for item in summary["items"]:
        story += [p(item["title"], heading), p(item["text"])]
    story += [Spacer(1, 5 * mm), p("What happens next", heading), p(summary["next_steps"]), Spacer(1, 4 * mm), p(summary["limits"], small)]
    story += [Spacer(1, 4 * mm), p(f"Summary wording version: {summary['template_version']}", small)]
    doc.build(story)
    return out.getvalue()
