"""Professional SOP PDF for the free trial (reportlab, no external services)."""
from __future__ import annotations

import io
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, PageTemplate, Paragraph, Spacer, Table,
                                TableStyle)

DARK = colors.HexColor("#241F1A")
ACCENT = colors.HexColor("#C1602A")
INK_SOFT = colors.HexColor("#5C5348")
FAINT = colors.HexColor("#9B9184")
RULE = colors.HexColor("#E3D9C6")
PANEL = colors.HexColor("#FAF6EF")

PAGE_W, PAGE_H = A4
MARGIN = 20 * mm


def _t(value) -> str:
    """Escape for Paragraph markup and keep to characters the built-in fonts can draw."""
    text = "" if value is None else str(value)
    text = text.replace("—", "-").replace("–", "-")
    text = text.encode("cp1252", "replace").decode("cp1252")
    return escape(text)


def _style(name, **kw) -> ParagraphStyle:
    base = dict(fontName="Helvetica", fontSize=10, leading=14.5, textColor=DARK, alignment=TA_LEFT)
    base.update(kw)
    return ParagraphStyle(name, **base)


S_TITLE = _style("title", fontName="Helvetica-Bold", fontSize=22, leading=27, spaceAfter=3)
S_SUB = _style("sub", fontSize=10.5, textColor=INK_SOFT, leading=14)
S_H2 = _style("h2", fontName="Helvetica-Bold", fontSize=12, leading=16, textColor=ACCENT, spaceBefore=14, spaceAfter=5)
S_BODY = _style("body")
S_SMALL = _style("small", fontSize=9, leading=12.5, textColor=INK_SOFT)
S_LABEL = _style("label", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=FAINT)
S_VALUE = _style("value", fontName="Helvetica-Bold", fontSize=10, leading=13)
S_STEP_T = _style("stepT", fontName="Helvetica-Bold", fontSize=10.5, leading=14)
S_BULLET = _style("bullet", leftIndent=10, bulletIndent=0, spaceAfter=2)


def _page_chrome(canvas, doc):
    canvas.saveState()
    canvas.setFillColor(DARK)
    canvas.rect(0, PAGE_H - 14 * mm, PAGE_W, 14 * mm, stroke=0, fill=1)
    canvas.setFillColor(colors.HexColor("#FAF6EF"))
    canvas.setFont("Helvetica-Bold", 12)
    canvas.drawString(MARGIN, PAGE_H - 9 * mm, "SOPBot")
    w = canvas.stringWidth("SOPBot", "Helvetica-Bold", 12)
    canvas.setFillColor(colors.HexColor("#E2934F"))
    canvas.drawString(MARGIN + w, PAGE_H - 9 * mm, ".")
    canvas.setFillColor(colors.HexColor("#E8DDCC"))
    canvas.setFont("Helvetica", 8.5)
    canvas.drawRightString(PAGE_W - MARGIN, PAGE_H - 9 * mm, "Standard Operating Procedure")
    canvas.setStrokeColor(RULE)
    canvas.setLineWidth(0.6)
    canvas.line(MARGIN, 13 * mm, PAGE_W - MARGIN, 13 * mm)
    canvas.setFillColor(FAINT)
    canvas.setFont("Helvetica", 8)
    canvas.drawString(MARGIN, 8.5 * mm, "Created with SOPBot by DadaAI  |  thesopbot.com")
    canvas.drawRightString(PAGE_W - MARGIN, 8.5 * mm, f"Page {doc.page}")
    canvas.restoreState()


def _meta_table(items, width):
    """Two-column grid of label/value pairs on a light panel."""
    items = [(k, v) for k, v in items if v]
    if not items:
        return None
    cells = [[Paragraph(_t(k).upper(), S_LABEL), Paragraph(_t(v), S_VALUE)] for k, v in items]
    rows, i = [], 0
    while i < len(cells):
        pair = cells[i:i + 2]
        while len(pair) < 2:
            pair.append(["", ""])
        rows.append([pair[0][0], pair[0][1], pair[1][0], pair[1][1]])
        i += 2
    colw = [width * 0.17, width * 0.33, width * 0.17, width * 0.33]
    t = Table(rows, colWidths=colw)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PANEL),
        ("BOX", (0, 0), (-1, -1), 0.6, RULE),
        ("LINEBELOW", (0, 0), (-1, -2), 0.4, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    return t


def _step_block(step, width):
    num = Paragraph(f'<font color="white"><b>{_t(step.get("step_number"))}</b></font>',
                    _style("n", fontName="Helvetica-Bold", fontSize=12, alignment=1, textColor=colors.white))
    body = [Paragraph(_t(step.get("title")), S_STEP_T)]
    if step.get("description"):
        body.append(Paragraph(_t(step["description"]), S_BODY))
    details = []
    if step.get("tools_used"):
        details.append(("Tools", ", ".join(step["tools_used"])))
    if step.get("decision_points"):
        details.append(("Decisions", "; ".join(step["decision_points"])))
    if step.get("common_errors"):
        details.append(("Watch out for", "; ".join(step["common_errors"])))
    if step.get("completion_indicator"):
        details.append(("Done when", step["completion_indicator"]))
    for k, v in details:
        body.append(Paragraph(f'<font color="#9B9184"><b>{_t(k)}:</b></font> {_t(v)}', S_SMALL))
    t = Table([[num, body]], colWidths=[11 * mm, width - 11 * mm])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), ACCENT),
        ("BOX", (0, 0), (-1, -1), 0.6, RULE),
        ("VALIGN", (0, 0), (0, 0), "TOP"),
        ("VALIGN", (1, 0), (1, 0), "TOP"),
        ("TOPPADDING", (0, 0), (0, 0), 8),
        ("TOPPADDING", (1, 0), (1, 0), 7), ("BOTTOMPADDING", (1, 0), (1, 0), 8),
        ("LEFTPADDING", (1, 0), (1, 0), 10), ("RIGHTPADDING", (1, 0), (1, 0), 8),
    ]))
    return KeepTogether([t, Spacer(1, 5)])


def build_sop_pdf(sop: dict, company: str, documented_by: str) -> bytes:
    p = sop.get("process") or {}
    width = PAGE_W - 2 * MARGIN
    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN,
                          topMargin=24 * mm, bottomMargin=20 * mm,
                          title=f"SOP - {p.get('process_name') or 'Process'}",
                          author="SOPBot by DadaAI", subject=f"Standard Operating Procedure - {company}")
    doc.addPageTemplates([PageTemplate(id="p", frames=[Frame(MARGIN, 20 * mm, width, PAGE_H - 44 * mm, id="f",
                                                             leftPadding=0, rightPadding=0, topPadding=0,
                                                             bottomPadding=0)], onPage=_page_chrome)])

    story = [
        Paragraph(_t(p.get("process_name") or "Untitled process"), S_TITLE),
        Paragraph(_t(company), S_SUB),
        Spacer(1, 8),
    ]
    meta = _meta_table([
        ("Author", sop.get("employee_name") or documented_by),
        ("Role", sop.get("employee_role")),
        ("Frequency", p.get("frequency")),
        ("Trigger", p.get("process_trigger")),
        ("Date", datetime.now().strftime("%d %B %Y")),
        ("Output to", p.get("output_recipient")),
    ], width)
    if meta:
        story += [meta]

    def section(title, flowables):
        story.append(Paragraph(title, S_H2))
        story.extend(flowables)

    if p.get("role_summary"):
        section("Purpose", [Paragraph(_t(p["role_summary"]), S_BODY)])
    if p.get("tools_and_resources"):
        section("Tools and resources", [Paragraph(_t(", ".join(p["tools_and_resources"])), S_BODY)])

    steps = p.get("steps") or []
    if steps:
        story.append(Paragraph("Step-by-step procedure", S_H2))
        for s in steps:
            story.append(_step_block(s, width))

    if p.get("exception_handling"):
        section("If something goes wrong",
                [Paragraph(_t(x), S_BULLET, bulletText="•") for x in p["exception_handling"]])
    if p.get("completion_criteria"):
        section("Complete when", [Paragraph(_t(p["completion_criteria"]), S_BODY)])
    if p.get("insider_notes"):
        box = Table([[Paragraph(_t(p["insider_notes"]), S_BODY)]], colWidths=[width])
        box.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), PANEL), ("LINEBEFORE", (0, 0), (0, 0), 3, ACCENT),
            ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ]))
        section("Tips for new hires", [box])

    doc.build(story)
    return buf.getvalue()
