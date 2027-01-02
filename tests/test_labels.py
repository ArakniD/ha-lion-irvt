"""The printed label sheet.

No Home Assistant here. The sheet tests need reportlab and are skipped
without it.
"""

from __future__ import annotations

import re

import pytest

from custom_components.lion_lvrt.labels import (
    LABEL_H,
    LABEL_W,
    LABELS_PER_SHEET,
    LEFT_MARGIN,
    PITCH_X,
    TOP_MARGIN,
    CellLabel,
    PackCellLabel,
    PackLabel,
    render_labels,
)


def pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


def test_sheet_page_count_follows_the_skipped_positions() -> None:
    pytest.importorskip("reportlab")
    cells = [CellLabel(f"VTC5-{n:06d}", 2251.2, 7781.2, 14.7) for n in range(30)]
    assert pages(render_labels(cells)) == 1
    assert pages(render_labels(cells, skip=1)) == 2
    assert pages(render_labels(cells[:1], skip=LABELS_PER_SHEET - 1)) == 1


def test_a_used_sheet_is_printed_from_the_first_label_left_on_it() -> None:
    """7 used: the first goes to row 3, middle, and the next page starts at 1."""
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("reportlab")
    cells = [CellLabel(f"VTC5-{n:06d}") for n in range(24)]
    first, second = pymupdf.open(stream=render_labels(cells, skip=7))

    def place(page, number: str) -> tuple[int, int]:
        x, y, *_ = next(w for w in page.get_text("words") if w[4] == number)
        return int((y - TOP_MARGIN) // LABEL_H), int((x - LEFT_MARGIN) // PITCH_X)

    assert place(first, "000000") == (2, 1)
    assert place(first, "000022") == (9, 2)
    assert place(second, "000023") == (0, 0)


def test_a_cell_with_no_figures_still_prints() -> None:
    pytest.importorskip("reportlab")
    assert render_labels([CellLabel("VTC5-000001")]).startswith(b"%PDF")
    assert render_labels([CellLabel("SOME OTHER LABEL")]).startswith(b"%PDF")
    assert render_labels(
        [CellLabel("VTC5-000001", 2054.0, 7190.0, 1.7, temp_rise_low=True)]
    ).startswith(b"%PDF")


def text(pdf: bytes) -> str:
    pymupdf = pytest.importorskip("pymupdf")
    return "\n".join(page.get_text() for page in pymupdf.open(stream=pdf))


def in_pack(**changes) -> PackCellLabel:
    spot = {
        "cell": CellLabel("VTC5-002011", 2395.6, 8298.0, 6.3),
        "pack_serial": "PACK-0001",
        "pack_name": "Bike 1",
        "block": 3,
        "series": 5,
        "position": 2,
        "parallel": 2,
    }
    return PackCellLabel(**{**spot, **changes})


def test_a_pack_label_carries_the_cell_the_pack_and_the_place() -> None:
    pytest.importorskip("reportlab")
    drawn = text(render_labels([in_pack()]))
    for part in ("S3 P2", "block 3 of 5 from", "PACK-0001", "Bike 1", "2396 mAh",
                 "8298 mWh", "6.3 °C", "VTC5-", "002011"):
        assert part in drawn, drawn


def test_a_block_of_one_cell_has_no_position_in_it() -> None:
    pytest.importorskip("reportlab")
    drawn = text(render_labels([in_pack(parallel=1, position=1)]))
    assert "S3" in drawn and "P1" not in drawn


@pytest.mark.parametrize(
    "name", ["", "W" * 60, "Front light for the long wheelbase cargo bike, spare", "a " * 30]
)
def test_any_pack_name_stays_on_its_label(name) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("reportlab")
    pack = PackLabel("PACK-0001", name, 2, 5, 10, "VTC5", 4713.0, 81400.0, 99.9)
    page = pymupdf.open(stream=render_labels([in_pack(pack_name=name), pack]))[0]
    for word in page.get_text("words"):
        # Two labels at the top left: 63.5 mm wide, 26.68 mm high.
        left = LEFT_MARGIN if word[0] < LEFT_MARGIN + LABEL_W else LEFT_MARGIN + PITCH_X
        assert left <= word[0] and word[2] <= left + LABEL_W, word
        assert TOP_MARGIN <= word[1] and word[3] <= TOP_MARGIN + LABEL_H, word


def test_bad_requests_are_refused() -> None:
    pytest.importorskip("reportlab")
    with pytest.raises(ValueError, match="no cells"):
        render_labels([])
    with pytest.raises(ValueError, match="skip"):
        render_labels([CellLabel("VTC5-000001")], skip=LABELS_PER_SHEET)
