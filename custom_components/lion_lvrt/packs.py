"""Choosing which cells make up a battery pack.

A pack of ``2P5S`` is five blocks in series, each of two cells in parallel.
Cells in parallel add up, but every block in series passes the same charge, so
the pack is empty when its weakest block is and full when its weakest block
is. What the stronger blocks hold beyond that can never be used. Matching a
pack therefore means making the block totals equal.

WHAT IS CHOSEN, IN THIS ORDER
-----------------------------
1. The best balance in the worst of the packs asked for.
2. Among choices as good as that to within :data:`BALANCE_TOLERANCE`, the most
   usable capacity in the smallest pack - so packs built together are as alike
   as their own balance allows, and strong cells are used before weak ones. The
   tolerance is a few mAh per cell, not worth leaving a stronger cell in the box
   for.

With one cell per block there is nothing to mix: a balanced pack is then one of
similar cells, and packs built together can differ from each other.

NO HOME ASSISTANT HERE
----------------------
Plain data in and out. Matching is CPU work, so call it in an executor.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass

#: Differences in balance below this (0.2 %) count as equal.
BALANCE_TOLERANCE = 0.002
#: Blocks this close to equal (0.05 %) are not evened out any further.
_EVEN = 0.0005
#: How many runs of neighbouring cells are tried when more are offered than
#: are needed.
_MAX_WINDOWS = 40
#: Cells measured at currents further apart than this ratio do not compare: a
#: cell gives less at a higher current.
_CURRENT_RATIO = 1.1

MAX_PARALLEL = 50
MAX_SERIES = 100
MAX_PACKS = 50


@dataclass(frozen=True)
class Cell:
    serial: str
    mah: float
    mwh: float


#: The cells of one parallel block, and the series blocks of one pack, from the
#: most negative block to the most positive.
Block = list[Cell]
Pack = list[Block]


# --- matching ---------------------------------------------------------------


def match_packs(
    cells: Sequence[Cell], parallel: int, series: int, count: int
) -> list[Pack]:
    """Pick and place cells for ``count`` packs. Needs enough of them."""
    need = parallel * series * count
    if need > len(cells):
        raise ValueError(f"{need} cells are needed and there are {len(cells)}")
    ordered = sorted(cells, key=lambda c: (-c.mah, c.serial))
    if parallel == 1:
        return _match_single(ordered, series, count)

    # Neighbours in capacity mix into equal blocks more easily than extremes,
    # so with cells to spare each run of neighbours is a candidate.
    starts = range(len(ordered) - need + 1)
    if len(starts) > _MAX_WINDOWS:
        last = len(starts) - 1
        starts = sorted({round(i * last / (_MAX_WINDOWS - 1)) for i in range(_MAX_WINDOWS)})
    tries = max(2, min(80, 3000 // need))
    candidates: list[list[Pack]] = []
    for start in starts:
        found = list(_match_window(ordered[start : start + need], parallel, series, tries))
        # Even blocks overall are not quite the same as an even worst pack.
        found += [_polish(packs) for packs in found]
        found.append(_shake(max(found, key=_worst), tries))
        candidates += found
        # Strongest cells first: once these balance to within the tolerance,
        # weaker ones can only cost capacity.
        if max(_worst(packs) for packs in found) >= 1.0 - BALANCE_TOLERANCE:
            break
        tries = max(2, tries // 2)
    return _choose(candidates)


def _shake(packs: list[Pack], tries: int) -> list[Pack]:
    """Get past the point where no single swap helps: make a few at random,
    finish off again, and keep the result whenever it is better."""
    rng = random.Random(tries)
    best = _worst(packs)
    for _ in range(4 * tries):
        if best >= 1.0 - _EVEN:
            break
        trial = [[list(block) for block in pack] for pack in packs]
        for _ in range(3):
            one = rng.choice(rng.choice(trial))
            two = rng.choice(rng.choice(trial))
            i, j = rng.randrange(len(one)), rng.randrange(len(two))
            one[i], two[j] = two[j], one[i]
        trial = _polish(trial)
        if _worst(trial) > best:
            packs, best = trial, _worst(trial)
    return packs


def _worst(packs: list[Pack]) -> float:
    return min(_balance(pack) for pack in packs)


def _polish(packs: list[Pack]) -> list[Pack]:
    """Swap cells into and out of the worst pack while that improves it.

    A swap must not leave the other pack it touches as badly off as the worst
    one was, so the worst balance never gets worse and the search ends.
    """
    packs = [[list(block) for block in pack] for pack in packs]
    totals = [[_total(block) for block in pack] for pack in packs]
    while True:
        level = [min(row) / max(row) for row in totals]
        worst = level.index(min(level))
        if level[worst] >= 1.0 - _EVEN:
            break
        row = totals[worst]
        best = (level[worst] + 1e-9, None)
        # Only its strongest and weakest blocks set a pack's balance.
        for a in sorted({row.index(max(row)), row.index(min(row))}):
            for q, other in enumerate(totals):
                for b in range(len(other)):
                    if (q, b) == (worst, a):
                        continue
                    kept = [v for k, v in enumerate(row) if k != a and (q != worst or k != b)]
                    theirs = [v for k, v in enumerate(other) if k != b] if q != worst else None
                    for i, x in enumerate(packs[worst][a]):
                        for j, y in enumerate(packs[q][b]):
                            moved = x.mah - y.mah
                            mine, its = row[a] - moved, other[b] + moved
                            if theirs is None:
                                after = _even([*kept, mine, its])
                            else:
                                after = min(_even([*kept, mine]), _even([*theirs, its]))
                            if after > best[0]:
                                best = (after, (a, i, q, b, j, moved))
        if best[1] is None:
            break
        a, i, q, b, j, moved = best[1]
        packs[worst][a][i], packs[q][b][j] = packs[q][b][j], packs[worst][a][i]
        totals[worst][a] -= moved
        totals[q][b] += moved
    # Strongest block first, as the packs were given.
    return [sorted(pack, key=lambda b: (-_total(b), b[0].serial)) for pack in packs]


def _even(totals: list[float]) -> float:
    return min(totals) / max(totals)


def _choose(candidates: list[list[Pack]]) -> list[Pack]:
    scored = [
        (_worst(packs), min(_weakest(p) for p in packs), packs) for packs in candidates
    ]
    best = max(balance for balance, _, _ in scored)
    level = [s for s in scored if s[0] >= best - BALANCE_TOLERANCE]
    # Whole mAh, so that a trace of capacity does not beat a better balance.
    return max(level, key=lambda s: (round(s[1]), s[0]))[2]


def _match_window(cells: list[Cell], parallel: int, series: int, restarts: int):
    """Arrangements of exactly these cells, each as good as swaps can make it."""
    blocks = len(cells) // parallel
    # Dealt out and back, the strong cells land with the weak ones. For pairs
    # this is already the best there is.
    dealt: list[Block] = [[] for _ in range(blocks)]
    for i, cell in enumerate(cells):
        row, col = divmod(i, blocks)
        dealt[col if row % 2 == 0 else blocks - 1 - col].append(cell)
    yield _into_packs(_level(dealt), series)

    # Swaps can get stuck short of the best answer; other starting points get
    # past that. Seeded, so the same cells always give the same packs.
    rng = random.Random(len(cells))
    for _ in range(restarts):
        shuffled = cells[:]
        rng.shuffle(shuffled)
        yield _into_packs(
            _level([shuffled[i::blocks] for i in range(blocks)]), series
        )


def _level(blocks: list[Block]) -> list[Block]:
    """Swap cells between blocks for as long as it evens out their totals."""
    totals = [_total(b) for b in blocks]
    while True:
        # The block furthest from the average first: it has most to gain.
        mean = sum(totals) / len(totals)
        if max(totals) - min(totals) < _EVEN * mean:
            return blocks
        order = sorted(range(len(blocks)), key=lambda k: -abs(totals[k] - mean))
        for a in order:
            best = (1e-6, 0, 0, 0, 0.0)
            for b in range(len(blocks)):
                gap = totals[a] - totals[b]
                for i, x in enumerate(blocks[a]):
                    for j, y in enumerate(blocks[b]):
                        moved = x.mah - y.mah
                        # How much the sum of the squared totals falls, halved.
                        gain = moved * (gap - moved)
                        if gain > best[0]:
                            best = (gain, b, i, j, moved)
            gain, b, i, j, moved = best
            if gain > 1e-6:
                blocks[a][i], blocks[b][j] = blocks[b][j], blocks[a][i]
                totals[a] -= moved
                totals[b] += moved
                break
        else:
            return blocks


def _into_packs(blocks: list[Block], series: int) -> list[Pack]:
    """Blocks next to each other in capacity share a pack."""
    blocks = sorted(blocks, key=lambda b: (-_total(b), b[0].serial))
    return [blocks[i : i + series] for i in range(0, len(blocks), series)]


def _match_single(ordered: list[Cell], series: int, count: int) -> list[Pack]:
    """One cell per block. Exact.

    The best pack holding any given cell is a run of neighbours in capacity, so
    the packs are ``count`` runs that do not overlap.
    """
    runs = len(ordered) - series + 1
    ratio = [ordered[i + series - 1].mah / ordered[i].mah for i in range(runs)]

    def fits(limit: float) -> bool:
        found = i = 0
        while i < runs and found < count:
            if ratio[i] >= limit:
                found += 1
                i += series
            else:
                i += 1
        return found == count

    # The highest limit that still leaves enough runs is the best balance the
    # worst pack can have. Some limit always fits: the lowest one.
    limits = sorted(set(ratio))
    low, high = 0, len(limits) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(limits[middle]):
            low = middle
        else:
            high = middle - 1
    limit = limits[low] - BALANCE_TOLERANCE

    # Then the most capacity among the runs that good: best[k][i] is the most
    # that k packs can hold using the cells from i on.
    none = float("-inf")
    best = [[0.0] * (len(ordered) + 1)] + [
        [none] * (len(ordered) + 1) for _ in range(count)
    ]
    for k in range(1, count + 1):
        for i in range(runs - 1, -1, -1):
            taken = (
                ordered[i + series - 1].mah + best[k - 1][i + series]
                if ratio[i] >= limit
                else none
            )
            best[k][i] = max(taken, best[k][i + 1])

    packs: list[Pack] = []
    i = 0
    for k in range(count, 0, -1):
        while best[k][i] == best[k][i + 1]:
            i += 1
        packs.append([[cell] for cell in ordered[i : i + series]])
        i += series
    return packs


def _total(block: Block) -> float:
    return sum(cell.mah for cell in block)


def _weakest(pack: Pack) -> float:
    return min(_total(block) for block in pack)


def _balance(pack: Pack) -> float:
    return _even([_total(block) for block in pack])


# --- figures ----------------------------------------------------------------


def describe(pack: Pack) -> dict:
    """What a pack holds, what of it can be used, and where every cell goes."""
    usable = _weakest(pack)
    blocks = []
    for number, block in enumerate(pack, start=1):
        total = _total(block)
        blocks.append(
            {
                "block": number,
                "mah": round(total, 1),
                "mwh": round(sum(cell.mwh for cell in block), 1),
                "over_mah": round(total - usable, 1),
                "cells": [
                    {
                        "position": position,
                        "serial": cell.serial,
                        "mah": round(cell.mah, 1),
                        "mwh": round(cell.mwh, 1),
                    }
                    for position, cell in enumerate(block, start=1)
                ],
            }
        )
    total_mwh = sum(cell.mwh for block in pack for cell in block)
    usable_mwh = sum(
        sum(cell.mwh for cell in block) * usable / _total(block) for block in pack
    )
    return {
        "blocks": blocks,
        "cells": sum(len(block) for block in pack),
        #: What the pack delivers: every block stops with the weakest.
        "usable_mah": round(usable, 1),
        "usable_mwh": round(usable_mwh, 1),
        #: What all of its cells hold, and the average block with it.
        "total_mah": round(sum(_total(b) for b in pack) / len(pack), 1),
        "total_mwh": round(total_mwh, 1),
        #: Weakest block as a share of the strongest.
        "balance_pct": round(_balance(pack) * 100.0, 2),
    }


def plan_packs(rows: Sequence[dict], parallel: int, series: int, count: int) -> dict:
    """Propose packs from rows of ``BtsStore.cell_summaries``. Changes nothing.

    Cells already in a pack, scrapped cells, and cells with no measured capacity
    are left out and named. Raises ``ValueError`` when what is left will not do.
    """
    if not (
        1 <= parallel <= MAX_PARALLEL
        and 1 <= series <= MAX_SERIES
        and 1 <= count <= MAX_PACKS
    ):
        raise ValueError(
            f"a pack can be 1-{MAX_PARALLEL}P and 1-{MAX_SERIES}S, "
            f"and 1-{MAX_PACKS} can be built at once"
        )
    in_pack = [r for r in rows if r["pack"]]
    scrapped = [r for r in rows if r["scrapped"]]
    free = [r for r in rows if not r["pack"] and not r["scrapped"]]
    unmeasured = [r for r in free if not r["mah"] or not r["mwh"]]
    usable = [r for r in free if r["mah"] and r["mwh"]]

    types = sorted({r["cell_type"] for r in usable})
    if len(types) > 1:
        raise ValueError(
            f"a pack takes one type of cell, and these are {', '.join(types)}"
        )
    need = parallel * series * count
    if len(usable) < need:
        left_out = [
            text
            for text, n in (
                (f"{len(in_pack)} already in a pack", len(in_pack)),
                (f"{len(scrapped)} scrapped", len(scrapped)),
                (f"{len(unmeasured)} with no measured capacity", len(unmeasured)),
            )
            if n
        ]
        raise ValueError(
            f"{count} x {parallel}P{series}S needs {need} cells, and "
            f"{len(usable)} of the {len(rows)} selected can be used"
            + (f" ({', '.join(left_out)})" if left_out else "")
        )

    packs = match_packs(
        [Cell(r["serial"], r["mah"], r["mwh"]) for r in usable], parallel, series, count
    )
    used = {cell.serial for pack in packs for block in pack for cell in block}
    warnings = []
    currents = [r["discharge_a"] for r in usable if r["serial"] in used and r["discharge_a"]]
    if currents and max(currents) > _CURRENT_RATIO * min(currents):
        warnings.append(
            f"These cells were measured at {min(currents):.1f} A to "
            f"{max(currents):.1f} A. A cell gives less at a higher current, so "
            "their capacities do not compare and the balance will be worse than shown."
        )
    return {
        "cell_type": types[0],
        "parallel": parallel,
        "series": series,
        "packs": [describe(pack) for pack in packs],
        "unused": sorted(r["serial"] for r in usable if r["serial"] not in used),
        "in_pack": sorted(r["serial"] for r in in_pack),
        "scrapped": sorted(r["serial"] for r in scrapped),
        "unmeasured": sorted(r["serial"] for r in unmeasured),
        "warnings": warnings,
    }
