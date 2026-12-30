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

A cell that is going into a pack gets the same sheet with more on it: the pack,
and the block it sits in, counted from the most negative one. The QR code is
still the cell's own serial, so the label scans like any other.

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


@dataclass(frozen=True)
class PackCellLabel:
    """One cell of a pack: its own figures, and where it goes."""

    cell: CellLabel
    pack_serial: str
    pack_name: str
    #: 1 is the most negative block of the pack.
    block: int
    series: int
    #: Which of the cells in parallel, and how many there are.
    position: int
    parallel: int


@dataclass(frozen=True)
class PackLabel:
    """The label for the outside of a pack."""

    serial: str
    name: str
    parallel: int
    series: int
    cells: int
    cell_type: str
    usable_mah: float
    usable_mwh: float
    balance_pct: float


def render_labels(
    cells: Sequence[CellLabel | PackCellLabel | PackLabel],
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
        c.saveState()
        # Rotate so the label reads upright: the reader's frame is LABEL_H wide
        # by LABEL_W tall, with its bottom at the right-hand end of the label.
        c.translate(x + LABEL_W, y)
        c.rotate(90)
        if outline:
            c.setLineWidth(0.25)
            c.setStrokeGray(0.75)
            c.roundRect(0, 0, LABEL_H, LABEL_W, 2 * MM)
        c.setFillGray(0)
        if isinstance(cell, CellLabel):
            _draw_cell(c, cell)
        elif isinstance(cell, PackCellLabel):
            _draw_pack_cell(c, cell)
        else:
            _draw_pack(c, cell)
        c.restoreState()
    c.save()
    return buffer.getvalue()


def _draw_cell(c, cell: CellLabel) -> None:
    w, h = LABEL_H, LABEL_W
    inner = w - 2 * PAD

    # Bottom: the QR code, centred in a square as wide as the label.
    qr_y = PAD + QR_END_INSET
    qr = inner * QR_SCALE
    offset = (inner - qr) / 2
    _draw_qr(c, cell.code, PAD + offset, qr_y + offset, qr)

    # Above it: the serial, type on one line and number on the next. A code
    # in some other form goes on the number line whole.
    type_line, number_line = _serial_lines(cell.code)
    size = min(
        _fit(c, number_line, "Helvetica-Bold", SERIAL_FONT_SIZE, inner),
        _fit(c, type_line, "Helvetica-Bold", SERIAL_FONT_SIZE, inner),
    )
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
        (_rise(cell), FIGURE_FONT_SIZE),
    )
    for i, (parts, size) in enumerate(lines):
        _draw_right(c, parts, size, w - PAD, h - PAD - i * pitch - pitch * 0.75, inner)


def _serial_lines(code: str) -> tuple[str, str]:
    """The type on one line and the number on the next. A code in some other
    form has no type and goes on the second line whole."""
    try:
        code, cell_type = parse_label(code)
    except ValueError:
        return "", code
    return f"{cell_type}-", code[len(cell_type) + 1 :]


# --- labels for packs ---------------------------------------------------------

#: One line of text: its runs, each with a font, and the size it is wanted at.
_Line = tuple[list[tuple[str, str]], float]


def _line(text: str, size: float, bold: bool = False) -> _Line:
    return [(text, "Helvetica-Bold" if bold else "Helvetica")], size


def _draw_pack_cell(c, label: PackCellLabel) -> None:
    cell = label.cell
    place = f"S{label.block}"
    if label.parallel > 1:
        place += f" P{label.position}"
    type_line, number_line = _serial_lines(cell.code)
    _draw_stack(
        c,
        cell.code,
        [
            [
                _line(place, 16, bold=True),
                _line(f"block {label.block} of {label.series} from \N{MINUS SIGN}", 7),
            ],
            [_line(label.pack_serial, 11, bold=True), *_name_lines(c, label.pack_name)],
            [
                _line(_figure(cell.mah, 0, "mAh"), 11, bold=True),
                _line(_figure(cell.mwh, 0, "mWh"), 9),
                (_rise(cell), 9),
            ],
            [
                line
                for line in (_line(type_line, 12, bold=True), _line(number_line, 12, bold=True))
                if line[0][0][0]
            ],
        ],
    )


def _draw_pack(c, pack: PackLabel) -> None:
    _draw_stack(
        c,
        pack.serial,
        [
            [_line(pack.serial, 13, bold=True), *_name_lines(c, pack.name)],
            [
                _line(f"{pack.parallel}P{pack.series}S", 13, bold=True),
                _line(f"{pack.cells} x {pack.cell_type}", 9),
            ],
            [
                _line(f"{pack.usable_mah / 1000:.2f} Ah", 12, bold=True),
                _line(f"{pack.usable_mwh / 1000:.1f} Wh", 11),
                _line(f"{pack.balance_pct:.1f} % balanced", 7.5),
            ],
        ],
    )


def _draw_stack(c, code: str, sections: list[list[_Line]]) -> None:
    """A QR code at the bottom, and above it blocks of centred text with a rule
    between them. The text shrinks together if there is too much of it."""
    inner = LABEL_H - 2 * PAD
    qr = inner * QR_SCALE
    qr_y = PAD + QR_END_INSET
    _draw_qr(c, code, (LABEL_H - qr) / 2, qr_y, qr)

    leading, gap = 1.12, 5.0
    bottom = qr_y + qr + 2 * MM
    space = LABEL_W - PAD - bottom
    rules = gap * (len(sections) - 1)
    wanted = sum(size for lines in sections for _, size in lines) * leading
    scale = min(1.0, (space - rules) / wanted)
    # What is left over opens up the rules, rather than leaving a hole.
    if len(sections) > 1:
        gap += (space - rules - wanted * scale) / (len(sections) - 1)

    y = LABEL_W - PAD
    for number, lines in enumerate(sections):
        if number:
            c.setLineWidth(0.4)
            c.setStrokeGray(0.5)
            c.line(PAD, y - gap / 2, LABEL_H - PAD, y - gap / 2)
            y -= gap
        for parts, size in lines:
            size *= scale
            y -= size * leading
            fitted = _fit_parts(c, parts, size, inner)
            x = (LABEL_H - _width(c, parts, fitted)) / 2
            _draw_parts(c, parts, fitted, x, y + size * 0.27)


def _name_lines(c, name: str) -> list[_Line]:
    """A pack's name on one or two lines, cut short if it needs more."""
    font, size, width = "Helvetica", 9.0, LABEL_H - 2 * PAD

    def fits(text: str) -> bool:
        return c.stringWidth(text, font, size) <= width

    lines: list[str] = []
    rest = name.strip()
    while rest and len(lines) < 2:
        end = len(rest)
        while not fits(rest[:end]):
            end -= 1
        if end < len(rest):
            # Break at a space if there is one to break at.
            end = rest.rfind(" ", 0, end + 1) if " " in rest[: end + 1] else end
        lines.append(rest[:end].rstrip())
        rest = rest[end:].lstrip()
    if rest:
        last = lines[-1]
        while last and not fits(last + "..."):
            last = last[:-1]
        lines[-1] = last.rstrip(" ,;:-") + "..."
    return [_line(text, size) for text in lines]


def _rise(cell: CellLabel) -> list[tuple[str, str]]:
    # The standard Helvetica has no delta; the Symbol font does.
    return [
        ("\N{GREEK CAPITAL LETTER DELTA}", "Symbol"),
        (f"T {_figure(cell.temp_rise_c, 1, '°C', cell.temp_rise_low)}", "Helvetica"),
    ]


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
    size = _fit_parts(c, parts, size, width)
    _draw_parts(c, parts, size, right - _width(c, parts, size), y)


def _width(c, parts: list[tuple[str, str]], size: float) -> float:
    return sum(c.stringWidth(text, font, size) for text, font in parts)


def _fit_parts(c, parts: list[tuple[str, str]], size: float, width: float) -> float:
    while _width(c, parts, size) > width and size > 5:
        size -= 0.25
    return size


def _draw_parts(c, parts: list[tuple[str, str]], size: float, x: float, y: float) -> None:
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
