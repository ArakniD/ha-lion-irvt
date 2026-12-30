"""Printable QR label sheets for tested cells.

The sheet is A4, 3 columns x 10 rows, 63.5 x 26.5 mm labels. The geometry was
measured from the printed sheet and is the same as ``Docs/make_labels.py`` in
the hardware repository, which prints runs of blank serials before a test.
This prints chosen cells after one, with the measured figures on the label.

Each label is laid out sideways, to be read with it stood upright::

    +----------+
    | 2251 mAh |
    | 7781 mWh |
    | dT 14.7C |
    |----------|
    |  VTC5-   |
    |  002043  |
    | +------+ |
    | |  QR  | |
    | +------+ |
    +----------+

NO HOME ASSISTANT HERE
----------------------
Like the cycle detection, this imports nothing from Home Assistant. reportlab
is imported when a sheet is drawn, not when the integration loads. Drawing is
CPU work, so call :func:`render_labels` in an executor.
"""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from dataclasses import dataclass

from .history_store import parse_label

#: Points per millimetre.
MM = 72.0 / 25.4

# Label sheet geometry (A4, measured), in points.
PAGE_W = 210.0 * MM
PAGE_H = 297.0 * MM
COLS = 3
ROWS = 10
LABELS_PER_SHEET = COLS * ROWS
LABEL_W = 63.5 * MM
LABEL_H = 26.68 * MM  # 26.5 nominal, +0.18 to match the printed 10-row stack
PITCH_X = LABEL_W + 2.42 * MM  # 2.42 mm gap between columns
PITCH_Y = LABEL_H  # rows butt together
LEFT_MARGIN = 7.0 * MM
TOP_MARGIN = (PAGE_H - ROWS * PITCH_Y) / 2  # rows centred vertically

PAD = 2.5 * MM
#: Extra gap between the QR code and the label's short edge.
QR_END_INSET = 2.0 * MM
#: QR size as a fraction of the label width. At full width the code wrapped
#: too far round the cell to scan.
QR_SCALE = 2.0 / 3.0

SERIAL_FONT_SIZE = 13
CAPACITY_FONT_SIZE = 13
FIGURE_FONT_SIZE = 11


@dataclass(frozen=True)
class CellLabel:
    """One cell to print. A figure left as None prints as its unit alone,
    which leaves room to write it in by hand."""

    code: str
    mah: float | None = None
    mwh: float | None = None
    #: Peak less start temperature over the charge.
    temp_rise_c: float | None = None
    #: The rise reads low - the charge was partial or began on a warm cell -
    #: so it is printed with an asterisk rather than as a comparable figure.
    temp_rise_low: bool = False


def render_labels(
    cells: Sequence[CellLabel],
    *,
    skip: int = 0,
    dx_mm: float = 0.0,
    dy_mm: float = 0.0,
    outline: bool = False,
) -> bytes:
    """Draw ``cells`` in order, across then down, and return the PDF.

    ``skip`` leaves that many label positions empty at the start, so a sheet
    that already had labels taken from it can go through the printer again.
    ``dx_mm`` and ``dy_mm`` shift everything right and down to correct a
    printer's own offset, and ``outline`` draws the label edges to check it.
    """
    from reportlab.pdfgen import canvas  # noqa: PLC0415

    if not cells:
        raise ValueError("no cells were chosen to print")
    if not 0 <= skip < LABELS_PER_SHEET:
        raise ValueError(f"skip must be 0-{LABELS_PER_SHEET - 1}, not {skip}")

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=(PAGE_W, PAGE_H))
    c.setTitle(f"{len(cells)} cell labels")
    for index, cell in enumerate(cells, start=skip):
        position = index % LABELS_PER_SHEET
        if position == 0 and index > 0:
            c.showPage()
        row, col = divmod(position, COLS)
        x = LEFT_MARGIN + col * PITCH_X + dx_mm * MM
        y = PAGE_H - TOP_MARGIN - row * PITCH_Y - LABEL_H - dy_mm * MM
        _draw_label(c, cell, x, y, outline)
    c.save()
    return buffer.getvalue()


def _draw_label(c, cell: CellLabel, x: float, y: float, outline: bool) -> None:
    c.saveState()
    # Rotate so the label reads upright: the reader's frame is LABEL_H wide by
    # LABEL_W tall, with its bottom at the right-hand end of the label.
    c.translate(x + LABEL_W, y)
    c.rotate(90)
    w, h = LABEL_H, LABEL_W
    inner = w - 2 * PAD

    if outline:
        c.setLineWidth(0.25)
        c.setStrokeGray(0.75)
        c.roundRect(0, 0, w, h, 2 * MM)

    # Bottom: the QR code, centred in a square as wide as the label.
    qr_y = PAD + QR_END_INSET
    qr = inner * QR_SCALE
    offset = (inner - qr) / 2
    _draw_qr(c, cell.code, PAD + offset, qr_y + offset, qr)

    # Above it: the serial, type on one line and number on the next. A code
    # in some other form goes on the number line whole.
    try:
        code, cell_type = parse_label(cell.code)
        type_line, number_line = f"{cell_type}-", code[len(cell_type) + 1 :]
    except ValueError:
        type_line, number_line = "", cell.code
    size = min(
        _fit(c, number_line, "Helvetica-Bold", SERIAL_FONT_SIZE, inner),
        _fit(c, type_line, "Helvetica-Bold", SERIAL_FONT_SIZE, inner),
    )
    c.setFillGray(0)
    c.setFont("Helvetica-Bold", size)
    y_number = qr_y + inner + 2 * MM
    y_type = y_number + size * 1.1
    c.drawCentredString(w / 2, y_number, number_line)
    c.drawCentredString(w / 2, y_type, type_line)

    y_divider = y_type + size + 1.5 * MM
    c.setLineWidth(0.4)
    c.setStrokeGray(0.5)
    c.line(PAD, y_divider, w - PAD, y_divider)

    # The figures share what is left above the divider, capacity at the top.
    pitch = (h - PAD - y_divider) / 3
    lines = (
        ([(_figure(cell.mah, 0, "mAh"), "Helvetica-Bold")], CAPACITY_FONT_SIZE),
        ([(_figure(cell.mwh, 0, "mWh"), "Helvetica")], FIGURE_FONT_SIZE),
        (
            # The standard Helvetica has no delta; the Symbol font does.
            [
                ("\N{GREEK CAPITAL LETTER DELTA}", "Symbol"),
                (
                    f"T {_figure(cell.temp_rise_c, 1, '°C', cell.temp_rise_low)}",
                    "Helvetica",
                ),
            ],
            FIGURE_FONT_SIZE,
        ),
    )
    for i, (parts, size) in enumerate(lines):
        _draw_right(c, parts, size, w - PAD, h - PAD - i * pitch - pitch * 0.75, inner)

    c.restoreState()


def _figure(value: float | None, digits: int, unit: str, low: bool = False) -> str:
    if value is None:
        return unit
    # Halves round up, as the cell list in the browser shows them.
    scale = 10**digits
    value = math.floor(value * scale + 0.5) / scale
    return f"{value:.{digits}f}{'*' if low else ''} {unit}"


def _draw_right(
    c, parts: list[tuple[str, str]], size: float, right: float, y: float, width: float
) -> None:
    """Draw runs of text in several fonts as one right-aligned line."""

    def line_width(at: float) -> float:
        return sum(c.stringWidth(text, font, at) for text, font in parts)

    while line_width(size) > width and size > 5:
        size -= 0.25
    x = right - line_width(size)
    for text, font in parts:
        c.setFont(font, size)
        c.drawString(x, y, text)
        x += c.stringWidth(text, font, size)


def _fit(c, text: str, font: str, size: float, width: float) -> float:
    while c.stringWidth(text, font, size) > width and size > 5:
        size -= 0.25
    return size


def _draw_qr(c, data: str, x: float, y: float, size: float) -> None:
    from reportlab.graphics import renderPDF  # noqa: PLC0415
    from reportlab.graphics.barcode.qr import QrCodeWidget  # noqa: PLC0415
    from reportlab.graphics.shapes import Drawing  # noqa: PLC0415

    widget = QrCodeWidget(data, barLevel="M", barBorder=0)
    x0, y0, x1, y1 = widget.getBounds()
    drawing = Drawing(
        size, size, transform=[size / (x1 - x0), 0, 0, size / (y1 - y0), 0, 0]
    )
    drawing.add(widget)
    renderPDF.draw(drawing, c, x, y)
