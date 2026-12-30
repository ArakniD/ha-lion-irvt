"""The pack builder: matching, and the packs kept in the database.

No Home Assistant here. The matching is checked against brute force on packs
small enough to try every arrangement of.
"""

from __future__ import annotations

import itertools
import random

import pytest

from custom_components.lion_lvrt.history_store import BtsStore, parse_code
from custom_components.lion_lvrt.packs import (
    BALANCE_TOLERANCE,
    Cell,
    describe,
    match_packs,
    plan_packs,
)
from tests.test_history_store import add_run


def make(*capacities: float) -> list[Cell]:
    return [Cell(f"VTC5-{n:06d}", c, c * 3.5) for n, c in enumerate(capacities, 1)]


def spread(n: int, seed: int) -> list[Cell]:
    rng = random.Random(seed)
    return make(*(round(rng.gauss(2250, 130), 1) for _ in range(n)))


def balance(pack) -> float:
    totals = [sum(c.mah for c in block) for block in pack]
    return min(totals) / max(totals)


def every_partition(cells: tuple, size: int):
    """Every way to split ``cells`` into unordered blocks of ``size``."""
    if not cells:
        yield []
        return
    first, rest = cells[0], cells[1:]
    for others in itertools.combinations(rest, size - 1):
        left = tuple(c for c in rest if c not in others)
        for tail in every_partition(left, size):
            yield [[first, *others], *tail]


# --- matching ---------------------------------------------------------------


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize(("parallel", "series"), [(2, 4), (2, 5), (3, 3)])
def test_one_pack_is_the_best_there_is(parallel, series, seed) -> None:
    cells = spread(parallel * series, seed)
    (pack,) = match_packs(cells, parallel, series, 1)
    best = max(balance(p) for p in every_partition(tuple(cells), parallel))
    assert balance(pack) >= best - BALANCE_TOLERANCE


@pytest.mark.parametrize("seed", range(8))
def test_two_packs_are_the_best_there_is(seed) -> None:
    """2 x 2P2S out of 8 cells: the worse of the two, against every split."""
    cells = spread(8, seed)
    packs = match_packs(cells, 2, 2, 2)
    best = max(
        min(balance([blocks[0], other]), balance([b for b in blocks[1:] if b is not other]))
        for blocks in every_partition(tuple(cells), 2)
        for other in blocks[1:]
    )
    assert min(balance(p) for p in packs) >= best - BALANCE_TOLERANCE


@pytest.mark.parametrize("seed", range(8))
def test_single_cell_blocks_are_the_best_there_is(seed) -> None:
    """1P: two packs of 3S out of 8 cells, against every choice of cells."""
    cells = spread(8, seed)
    packs = match_packs(cells, 1, 3, 2)
    best = 0.0
    for first in itertools.combinations(cells, 3):
        rest = [c for c in cells if c not in first]
        for second in itertools.combinations(rest, 3):
            worst = min(balance([[c] for c in first]), balance([[c] for c in second]))
            best = max(best, worst)
    assert min(balance(p) for p in packs) >= best - BALANCE_TOLERANCE - 1e-9


@pytest.mark.parametrize(
    ("offered", "parallel", "series", "count"),
    [(20, 2, 5, 2), (47, 2, 5, 4), (60, 3, 10, 2), (13, 1, 4, 3), (5, 5, 1, 1)],
)
def test_packs_have_the_shape_asked_for_and_share_no_cell(
    offered, parallel, series, count
) -> None:
    packs = match_packs(spread(offered, 3), parallel, series, count)
    assert [len(p) for p in packs] == [series] * count
    assert all(len(block) == parallel for p in packs for block in p)
    used = [c.serial for p in packs for block in p for c in block]
    assert len(used) == len(set(used)) == parallel * series * count


def test_packs_built_together_come_out_alike() -> None:
    """The more cells there are in a block to mix, the closer they get."""
    for parallel, alike in ((2, 0.95), (4, 0.99)):
        cells = spread(parallel * 20, 5)
        packs = [describe(p) for p in match_packs(cells, parallel, 5, 4)]
        usable = [p["usable_mah"] for p in packs]
        assert min(p["balance_pct"] for p in packs) > 99.0
        assert min(usable) / max(usable) > alike


def test_spare_strong_cells_are_used_before_weak_ones() -> None:
    cells = make(*[2400.0] * 10, *[2000.0] * 10)
    (pack,) = match_packs(cells, 2, 5, 1)
    assert describe(pack)["usable_mah"] == 4800.0


def test_the_same_cells_give_the_same_packs() -> None:
    cells = spread(30, 9)
    assert match_packs(cells, 3, 5, 2) == match_packs(cells[::-1], 3, 5, 2)


def test_figures_of_an_unbalanced_pack() -> None:
    """The weakest block sets what the pack delivers."""
    a, b, c, d = make(2000.0, 2000.0, 2500.0, 2500.0)
    pack = describe([[a, b], [c, d]])
    assert pack["usable_mah"] == 4000.0
    assert pack["total_mah"] == 4500.0
    assert pack["balance_pct"] == 80.0
    assert pack["total_mwh"] == 31500.0
    assert pack["usable_mwh"] == 28000.0  # 4 Ah through both blocks at 3.5 V
    assert [block["over_mah"] for block in pack["blocks"]] == [0.0, 1000.0]


# --- the packs in the database ----------------------------------------------


@pytest.fixture
def store(tmp_path):
    db = BtsStore(str(tmp_path / "bts_log.db"))
    for n in range(1, 9):
        add_run(db, f"VTC5-{n:06d}", "discharge", 1000.0 * n, mah=2200.0 + 10 * n)
    yield db
    db.close()


def use(store: BtsStore, *names: str, parallel: int = 2, series: int = 2) -> list[dict]:
    plan = plan_packs(store.cell_summaries(), parallel, series, len(names))
    return store.create_packs(
        parallel,
        series,
        [
            {
                "name": name,
                "blocks": [[c["serial"] for c in b["cells"]] for b in pack["blocks"]],
            }
            for name, pack in zip(names, plan["packs"])
        ],
    )


def test_using_cells_marks_them_and_numbers_the_packs(store) -> None:
    first, second = use(store, "Drill", "")
    assert (first["serial"], first["name"]) == ("PACK-0001", "Drill")
    assert (second["serial"], second["name"]) == ("PACK-0002", "")
    assert first["cell_type"] == "VTC5"

    packs = {c["serial"]: c["pack"] for c in store.cell_summaries()}
    assert all(packs.values())
    cell = first["blocks"][0]["cells"][0]["serial"]
    assert packs[cell] == {"serial": "PACK-0001", "name": "Drill"}


def test_a_cell_is_in_one_pack_at_a_time(store) -> None:
    pack = use(store, "Drill")[0]
    taken = [c["serial"] for b in pack["blocks"] for c in b["cells"]]
    with pytest.raises(ValueError, match="already in PACK-0001"):
        store.create_packs(2, 1, [{"name": "", "blocks": [taken[:2]]}])
    with pytest.raises(ValueError, match="4 of the 8 selected can be used"):
        plan_packs(store.cell_summaries(), 2, 4, 1)


def test_nothing_is_saved_if_one_pack_is_refused(store) -> None:
    good = [["VTC5-000001", "VTC5-000002"]]
    with pytest.raises(ValueError, match="twice"):
        store.create_packs(
            2, 1, [{"name": "a", "blocks": good}, {"name": "b", "blocks": good}]
        )
    with pytest.raises(ValueError, match="2P1S"):
        store.create_packs(2, 1, [{"name": "a", "blocks": [["VTC5-000001"]]}])
    with pytest.raises(ValueError, match="no logged cell"):
        store.create_packs(1, 1, [{"name": "a", "blocks": [["VTC5-999999"]]}])
    assert store.packs() == []


def test_taking_a_pack_apart_frees_its_cells_but_not_its_number(store) -> None:
    use(store, "Drill")
    store.disband_pack("PACK-0001")
    assert not any(c["pack"] for c in store.cell_summaries())
    (old,) = store.packs()
    assert old["disbanded"] and old["cells"] == 4
    assert use(store, "Saw")[0]["serial"] == "PACK-0002"
    with pytest.raises(ValueError, match="already"):
        store.disband_pack("PACK-0001")
    with pytest.raises(ValueError, match="no pack"):
        store.disband_pack("PACK-0099")


def test_a_pack_keeps_the_figures_it_was_built_on(store) -> None:
    before = use(store, "Drill")[0]
    serial = before["blocks"][0]["cells"][0]["serial"]
    add_run(store, serial, "discharge", 90_000, mah=1500.0)
    assert store.packs()[0]["blocks"] == before["blocks"]


def test_a_relabelled_cell_stays_in_its_pack(store) -> None:
    pack = use(store, "Drill")[0]
    serial = pack["blocks"][0]["cells"][0]["serial"]
    store.reassign("VTC5-000900", "VTC5", old_serial=serial)
    assert store.packs()[0]["blocks"][0]["cells"][0]["serial"] == "VTC5-000900"

    other = pack["blocks"][0]["cells"][1]["serial"]
    with pytest.raises(ValueError, match="both"):
        store.reassign("VTC5-000900", "VTC5", old_serial=other)


# --- scrapped cells ---------------------------------------------------------


def test_a_scrapped_cell_keeps_its_record_but_not_its_place(store) -> None:
    store.scrap_cells(["VTC5-000001", "VTC5-000002"])
    cells = {c["serial"]: c for c in store.cell_summaries()}
    assert cells["VTC5-000001"]["scrapped"] and cells["VTC5-000001"]["mah"]
    assert store.population("VTC5", "discharge", 7.8)["n"] == 8

    plan = plan_packs(list(cells.values()), 2, 3, 1)
    assert plan["scrapped"] == ["VTC5-000001", "VTC5-000002"]
    with pytest.raises(ValueError, match="2 scrapped"):
        plan_packs(list(cells.values()), 2, 4, 1)
    with pytest.raises(ValueError, match="scrapped"):
        store.create_packs(1, 1, [{"name": "", "blocks": [["VTC5-000001"]]}])

    store.restore_cells(["VTC5-000001"])
    assert store.scrapped_at("VTC5-000001") is None
    assert store.scrapped_at("VTC5-000002")


def test_a_cell_in_a_pack_is_not_scrapped(store) -> None:
    pack = use(store, "Drill")[0]
    taken = pack["blocks"][0]["cells"][0]["serial"]
    free = next(c["serial"] for c in store.cell_summaries() if not c["pack"])
    with pytest.raises(ValueError, match="PACK-0001"):
        store.scrap_cells([free, taken])
    assert store.scrapped_at(free) is None  # all or none
    with pytest.raises(ValueError, match="no logged cell"):
        store.scrap_cells(["VTC5-999999"])

    store.scrap_cells([free])
    with pytest.raises(ValueError, match="scrapped"):
        store.reassign(taken, "VTC5", old_serial=free)


def test_scrapping_follows_a_relabelled_cell(store) -> None:
    store.scrap_cells(["VTC5-000001"])
    store.reassign("VTC5-000900", "VTC5", old_serial="VTC5-000001")
    assert store.scrapped_at("VTC5-000900") and not store.scrapped_at("VTC5-000001")


# --- the next number --------------------------------------------------------


def test_the_next_number_follows_the_last_one_entered(store) -> None:
    store.set_slot_code(1, "VTC5-020025", "VTC5-020025", "VTC5")
    assert store.next_code() == store.next_code() == "VTC5-020026"
    assert [store.take_next_code() for _ in range(3)] == [
        "VTC5-020026", "VTC5-020027", "VTC5-020028",
    ]
    store.clear_slot_code(1)
    store.set_slot_code(1, "20Q-000099", "20Q-000099", "20Q")
    assert store.next_code() == "20Q-000100"


def test_the_next_number_is_never_one_in_use(store) -> None:
    """VTC5-000001 to 8 are logged."""
    store.set_slot_code(1, "VTC5-000003", "VTC5-000003", "VTC5")
    assert store.next_code() == "VTC5-000009"
    store.set_slot_code(2, "VTC5-000009", "VTC5-000009", "VTC5")
    assert store.next_code() == "VTC5-000010"


def test_the_next_number_before_anything_was_entered(store, tmp_path) -> None:
    assert store.next_code() == "VTC5-000009"  # after the last cell tested
    empty = BtsStore(str(tmp_path / "empty.db"))
    assert empty.next_code() == empty.take_next_code() == ""
    empty.set_slot_code(1, "SPARE", "SPARE", "")
    assert empty.next_code() == ""
    empty.set_slot_code(1, "VTC5-999999", "VTC5-999999", "VTC5")
    assert empty.next_code() == ""
    empty.close()


def test_types_are_not_mixed(store) -> None:
    add_run(store, "VTC6-000001", "discharge", 50_000)
    with pytest.raises(ValueError, match="VTC5, VTC6"):
        plan_packs(store.cell_summaries(), 2, 2, 1)
    with pytest.raises(ValueError, match="one type"):
        store.create_packs(
            2, 1, [{"name": "", "blocks": [["VTC5-000001", "VTC6-000001"]]}]
        )


def test_a_cell_without_a_capacity_is_left_out_and_named(store) -> None:
    add_run(store, "VTC5-000050", "charge", 50_000)
    plan = plan_packs(store.cell_summaries(), 2, 4, 1)
    assert plan["unmeasured"] == ["VTC5-000050"]


def test_capacities_measured_at_different_currents_are_flagged(store) -> None:
    assert plan_packs(store.cell_summaries(), 2, 2, 1)["warnings"] == []
    for n in range(20, 24):
        add_run(store, f"VTC5-{n:06d}", "discharge", 60_000 + n, amps=2.0)
    assert "2.0 A to 7.8 A" in plan_packs(store.cell_summaries(), 2, 6, 1)["warnings"][0]


def test_pack_labels_follow_the_order_of_assembly(store) -> None:
    pytest.importorskip("homeassistant.components.http")
    from custom_components.lion_lvrt.history_api import pack_labels

    pack = use(store, "Drill")[0]
    outside, *cells = pack_labels(store, ["PACK-0001"], outside=True)
    assert (outside.serial, outside.cells) == ("PACK-0001", 4)
    assert [(c.block, c.position) for c in cells] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert [c.cell.code for c in cells] == [
        c["serial"] for b in pack["blocks"] for c in b["cells"]
    ]
    assert len(pack_labels(store, ["PACK-0001"], outside=False)) == 4


def test_a_pack_label_is_not_taken_for_a_cell() -> None:
    with pytest.raises(ValueError, match="pack, not a cell"):
        parse_code("PACK-0001")


def test_the_pick_list_is_a_pdf_page_per_pack(store) -> None:
    pytest.importorskip("reportlab")
    from custom_components.lion_lvrt.pack_sheet import render_pick_lists
    from tests.test_labels import pages

    pdf = render_pick_lists(use(store, "Drill & saw <2>", ""))
    assert pages(pdf) == 2
