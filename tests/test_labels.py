"""The printed label sheet.

No Home Assistant here. The sheet tests need reportlab and are skipped
without it.
"""

from __future__ import annotations

import re

import pytest

from custom_components.lion_lvrt.labels import (
    LABELS_PER_SHEET,
    CellLabel,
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


def test_a_cell_with_no_figures_still_prints() -> None:
    pytest.importorskip("reportlab")
    assert render_labels([CellLabel("VTC5-000001")]).startswith(b"%PDF")
    assert render_labels([CellLabel("SOME OTHER LABEL")]).startswith(b"%PDF")
    assert render_labels(
        [CellLabel("VTC5-000001", 2054.0, 7190.0, 1.7, temp_rise_low=True)]
    ).startswith(b"%PDF")


def test_bad_requests_are_refused() -> None:
    pytest.importorskip("reportlab")
    with pytest.raises(ValueError, match="no cells"):
        render_labels([])
    with pytest.raises(ValueError, match="skip"):
        render_labels([CellLabel("VTC5-000001")], skip=LABELS_PER_SHEET)
