"""The printed pick list of a pack: which cells, and where each one goes.

One A4 page per pack, more for a large one. The page is used twice at the
bench: to pull the cells out of the box, in order of their serial numbers, and
to lay them out in their blocks. So it lists the cells both ways.

No Home Assistant here. reportlab is imported when a page is drawn. Drawing is
CPU work, so call :func:`render_pick_lists` in an executor.
"""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from datetime import datetime
from xml.sax.saxutils import escape

#: Cells side by side in the block table before a block wraps onto a new line.
_CELLS_ACROSS = 4
#: Columns of the pick list.
_PICK_COLUMNS = 3


def render_pick_lists(packs: Sequence[dict]) -> bytes:
    """Draw the packs, as :meth:`BtsStore.packs` returns them, as one PDF."""
    from reportlab.lib import colors  # noqa: PLC0415
    from reportlab.lib.pagesizes import A4  # noqa: PLC0415
    from reportlab.lib.styles import ParagraphStyle  # noqa: PLC0415
    from reportlab.lib.units import mm  # noqa: PLC0415
    from reportlab.platypus import (  # noqa: PLC0415
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    if not packs:
        raise ValueError("no packs were chosen to print")

    text = ParagraphStyle("text", fontName="Helvetica", fontSize=10, leading=13)
    big = ParagraphStyle("big", parent=text, fontName="Helvetica-Bold", fontSize=26, leading=31)
    title = ParagraphStyle("title", parent=text, fontName="Helvetica-Bold", fontSize=13, leading=17)
    head = ParagraphStyle("head", parent=title, fontSize=12, spaceBefore=12, spaceAfter=4)
    small = ParagraphStyle("small", parent=text, fontSize=8.5, leading=11, textColor=colors.HexColor("#555555"))

    width = A4[0] - 30 * mm - 12  # the frame pads 6 pt on either side
    line = colors.HexColor("#bbbbbb")
    grid = [
        ("GRID", (0, 0), (-1, -1), 0.4, line),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9.5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]

    story: list = []
    for pack in packs:
        if story:
            story.append(PageBreak())
        shape = f"{pack['parallel']}P{pack['series']}S"
        built = datetime.fromtimestamp(pack["created"]).strftime("%d %b %Y")
        heading = [Paragraph(pack["serial"], big)]
        if pack["name"]:
            heading.append(Paragraph(escape(pack["name"]), title))
        heading.append(
            Paragraph(f"{shape} · {pack['cells']} x {escape(pack['cell_type'])} · {built}", text)
        )
        if pack["disbanded"]:
            heading.append(Paragraph("Taken apart. Its cells may be in other packs.", title))
        story.append(
            Table(
                [[heading, _qr(pack["serial"], 24 * mm)]],
                colWidths=[width - 26 * mm, 26 * mm],
                style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, 0), 0)],
            )
        )
        story.append(Spacer(1, 4 * mm))
        story.append(
            Table(
                [
                    ["Usable capacity", "Usable energy", "All cells hold", "Balance"],
                    [
                        f"{pack['usable_mah'] / 1000:.2f} Ah",
                        f"{pack['usable_mwh'] / 1000:.1f} Wh",
                        f"{pack['total_mah'] / 1000:.2f} Ah, {pack['total_mwh'] / 1000:.1f} Wh",
                        f"{pack['balance_pct']:.1f} %",
                    ],
                ],
                colWidths=[width / 4] * 4,
                style=TableStyle([*grid, ("FONT", (0, 1), (-1, 1), "Helvetica-Bold", 12), ("BOTTOMPADDING", (0, 1), (-1, 1), 6)]),
            )
        )
        story.append(Spacer(1, 1.5 * mm))
        story.append(
            Paragraph(
                "Usable is what the weakest block allows. Balance is the weakest "
                "block as a share of the strongest.",
                small,
            )
        )

        story.append(Paragraph("Blocks", head))
        story.append(
            Paragraph(
                f"Join the {pack['parallel']} cell{'s' if pack['parallel'] > 1 else ''} of a block in "
                f"parallel, then the blocks in series, in this order. S1 is the most negative "
                f"block and S{pack['series']} the most positive."
                if pack["series"] > 1
                else "Join all the cells in parallel.",
                text,
            )
        )
        if pack["parallel"] > 1:
            story.append(
                Paragraph(
                    "Before joining cells in parallel, check that their voltages are the "
                    "same to within 0.05 V. Cells further apart drive a large current into each other.",
                    text,
                )
            )
        story.append(Spacer(1, 2 * mm))
        across = min(_CELLS_ACROSS, pack["parallel"])
        rows = [["Block", *(["Cell (mAh)"] * across), "Block mAh", "Over weakest"]]
        spans = []
        for block in pack["blocks"]:
            cells = [f"{c['serial']}  ({_whole(c['mah'])})" for c in block["cells"]]
            first = len(rows)
            for i in range(0, len(cells), across):
                part = cells[i : i + across]
                part += [""] * (across - len(part))
                rows.append(
                    [f"S{block['block']}", *part, _whole(block["mah"]), f"+{_whole(block['over_mah'])}"]
                    if i == 0
                    else ["", *part, "", ""]
                )
            if len(rows) - first > 1:
                spans += [("SPAN", (c, first), (c, len(rows) - 1)) for c in (0, -2, -1)]
        edge = 15 * mm
        story.append(
            Table(
                rows,
                colWidths=[edge, *([(width - edge - 48 * mm) / across] * across), 23 * mm, 25 * mm],
                repeatRows=1,
                style=TableStyle(
                    [*grid, *spans, ("FONT", (0, 1), (0, -1), "Helvetica-Bold", 11), ("ALIGN", (-2, 0), (-1, -1), "RIGHT")]
                ),
            )
        )

        story.append(Paragraph("Pick list, by serial number", head))
        picks = sorted(
            (c["serial"], f"S{b['block']} P{c['position']}")
            for b in pack["blocks"]
            for c in b["cells"]
        )
        columns = min(_PICK_COLUMNS, len(picks))
        height = math.ceil(len(picks) / columns)
        rows = [["", "Cell", "Goes in"] * columns]
        for r in range(height):
            row: list = []
            for c in range(columns):
                k = c * height + r
                row += [_box(3.2 * mm), *picks[k]] if k < len(picks) else ["", "", ""]
            rows.append(row)
        each = width / _PICK_COLUMNS
        story.append(
            Table(
                rows,
                colWidths=[7 * mm, each - 27 * mm, 20 * mm] * columns,
                repeatRows=1,
                hAlign="LEFT",
                style=TableStyle(grid),
            )
        )

    def footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillGray(0.4)
        canvas.drawRightString(A4[0] - 15 * mm, 9 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    buffer = io.BytesIO()
    SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=14 * mm,
        bottomMargin=15 * mm,
        title=", ".join(p["serial"] for p in packs[:5]),
    ).build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def _whole(value: float) -> str:
    """Halves round up, as the cards in the browser show them."""
    return str(math.floor(value + 0.5))


def _box(size: float):
    from reportlab.graphics.shapes import Drawing, Rect  # noqa: PLC0415
    from reportlab.lib import colors  # noqa: PLC0415

    drawing = Drawing(size, size)
    drawing.add(Rect(0, 0, size, size, fillColor=None, strokeColor=colors.black, strokeWidth=0.6))
    return drawing


def _qr(data: str, size: float):
    from reportlab.graphics.barcode.qr import QrCodeWidget  # noqa: PLC0415
    from reportlab.graphics.shapes import Drawing  # noqa: PLC0415

    widget = QrCodeWidget(data, barLevel="M", barBorder=0)
    x0, y0, x1, y1 = widget.getBounds()
    drawing = Drawing(size, size, transform=[size / (x1 - x0), 0, 0, size / (y1 - y0), 0, 0])
    drawing.add(widget)
    return drawing
