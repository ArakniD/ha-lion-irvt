"""SQLite store for every BTS charge/discharge cycle and its curve.

No Home Assistant imports, so ``tools/import_history.py`` and the tests can use
it directly. The importer loads this file on its own, outside the package, which
is why the one import from the package is made where it is used. One connection, guarded by a lock: callers in HA run it in the
executor, and writes are a handful of small rows every few seconds.

A cycle ("run") is one direction - charge or discharge - on one slot. It is
filed under the cell's serial when one was scanned, otherwise under its run
number (R<yyyymmdd-HHMMSS>-S<slot>), so nothing is ever lost.
"""

from __future__ import annotations

import bisect
import json
import re
import sqlite3
import statistics
import threading
import time
from datetime import datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_no        TEXT NOT NULL UNIQUE,
    session       TEXT NOT NULL DEFAULT '',
    serial        TEXT NOT NULL DEFAULT '',
    cell_type     TEXT NOT NULL DEFAULT '',
    slot          INTEGER NOT NULL,           -- 1-based, as on the front panel
    direction     TEXT NOT NULL,              -- charge | discharge
    mode          TEXT NOT NULL DEFAULT '',   -- test | direct | imported
    phase         TEXT NOT NULL DEFAULT '',   -- charge | discharge | recharge (ship) | direct
    started       REAL NOT NULL,              -- unix seconds
    ended         REAL,                       -- NULL while open
    outcome       TEXT NOT NULL DEFAULT '',
    mah           REAL NOT NULL DEFAULT 0,
    mwh           REAL NOT NULL DEFAULT 0,
    active_s      REAL NOT NULL DEFAULT 0,
    current_a     REAL NOT NULL DEFAULT 0,    -- nominal |I| (typical CC current)
    capacity_mah  REAL NOT NULL DEFAULT 0,
    c_rate        REAL NOT NULL DEFAULT 0,
    chemistry     TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL DEFAULT '',
    v_start       REAL,
    v_end         REAL,
    t_max         REAL,
    source        TEXT NOT NULL DEFAULT 'live'
);
CREATE INDEX IF NOT EXISTS runs_serial ON runs(serial);
CREATE INDEX IF NOT EXISTS runs_slot ON runs(slot, started);
CREATE INDEX IF NOT EXISTS runs_pop ON runs(direction, current_a);

CREATE TABLE IF NOT EXISTS samples (
    run_id  INTEGER NOT NULL,
    ts      REAL NOT NULL,     -- unix seconds
    t       REAL NOT NULL,     -- active seconds since the run started
    v       REAL,
    i       REAL,
    mah     REAL,
    mwh     REAL,
    temp    REAL
);
CREATE INDEX IF NOT EXISTS samples_run ON samples(run_id, t);

CREATE TABLE IF NOT EXISTS slot_codes (
    slot        INTEGER PRIMARY KEY,
    code        TEXT NOT NULL,
    serial      TEXT NOT NULL,
    cell_type   TEXT NOT NULL,
    scanned_at  REAL NOT NULL
);

-- Every re-assignment, so a relabel can be traced and undone.
CREATE TABLE IF NOT EXISTS reassignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          REAL NOT NULL,
    old_serial  TEXT NOT NULL,
    new_serial  TEXT NOT NULL,
    old_type    TEXT NOT NULL DEFAULT '',
    new_type    TEXT NOT NULL DEFAULT '',
    run_ids     TEXT NOT NULL,     -- JSON list of run ids moved
    merged      INTEGER NOT NULL DEFAULT 0
);

-- Battery packs built from tested cells. A pack taken apart keeps its row, so
-- its serial number, which is written on the pack, is never given out again.
CREATE TABLE IF NOT EXISTS packs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    serial      TEXT NOT NULL UNIQUE,      -- PACK-0001
    name        TEXT NOT NULL DEFAULT '',
    cell_type   TEXT NOT NULL,
    parallel    INTEGER NOT NULL,
    series      INTEGER NOT NULL,
    created     REAL NOT NULL,             -- unix seconds
    disbanded   REAL                       -- NULL while the pack exists
);

-- Where each cell sits, with the capacity it was matched on.
CREATE TABLE IF NOT EXISTS pack_cells (
    pack_id     INTEGER NOT NULL,
    block       INTEGER NOT NULL,          -- 1..series, 1 is the most negative
    position    INTEGER NOT NULL,          -- 1..parallel, inside the block
    serial      TEXT NOT NULL,
    mah         REAL NOT NULL,
    mwh         REAL NOT NULL,
    released    INTEGER NOT NULL DEFAULT 0, -- 1 once the pack is taken apart
    PRIMARY KEY (pack_id, block, position)
);
CREATE UNIQUE INDEX IF NOT EXISTS pack_cells_in_use
    ON pack_cells(serial) WHERE released=0;

-- Cells sent for recycling. Their runs stay, so a scrapped cell still counts in
-- the comparison of its type and its number is not taken for a free one.
CREATE TABLE IF NOT EXISTS scrapped_cells (
    serial      TEXT PRIMARY KEY,
    at          REAL NOT NULL              -- unix seconds
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""

#: What a pack's serial number starts with. Read as a label it looks like a
#: cell's, so the parsers below refuse it.
PACK_PREFIX = "PACK"

#: Outcomes that mean the cell ran to its natural end, so its curve is a fair
#: member of the comparison population. "phase" is the charge (or discharge)
#: of a full test handing over to the next phase.
FULL_OUTCOMES = ("complete", "ended", "phase")

#: Runs shorter than this are button presses and calibration, not cycles.
MIN_ACTIVE_S = 20.0

#: A charge that moved less than this share of the cell's capacity started
#: part-full, so its temperature rise is not that of a whole charge.
FULL_CHARGE_SHARE = 0.7
#: A cell this much warmer at the start of its charge than after the rest
#: that follows it had not cooled down from earlier use, in degC.
WARM_START_C = 2.0

#: ``TYPE-NUMBER``: a type of letters/digits that does not start with a dash,
#: then a run of digits. Matches VTC6-002384, 20Q-00000293, 25R-000647.
_LABEL = re.compile(r"([A-Z0-9]{2,12})-(\d{4,10})(?![0-9])")
#: The unit's current ceiling with margin: a reading above it is a glitch.
MAX_ABS_CURRENT_A = 10.0


def plausible(mah, mwh, seconds) -> tuple[float | None, float | None]:
    """Drop a counter the unit could not have moved in ``seconds``."""
    bound = MAX_ABS_CURRENT_A * ((seconds or 0) + 6.0) / 3.6
    ok_mah = mah if mah is not None and 0.0 <= mah <= bound else None
    ok_mwh = mwh if mwh is not None and 0.0 <= mwh <= bound * 5.0 else None
    return ok_mah, ok_mwh


def sanitize(row: tuple) -> tuple:
    """Blank physically impossible readings in a (run_id, ts, t, v, i, mah, mwh, temp) row.

    The BTS sends the odd corrupt float (1262 A, 6e25 A), and a run's first
    samples can still carry the previous run's counter before the unit zeroes
    it. A counter above what the unit's maximum current could have moved in
    ``t`` seconds is that stale value.
    """
    run_id, ts, t, v, i, mah, mwh, temp = row
    if v is not None and not -1.0 <= v <= 6.0:
        v = None
    if i is not None and abs(i) > MAX_ABS_CURRENT_A:
        i = None
    if temp is not None and not -40.0 <= temp <= 150.0:
        temp = None
    bound = MAX_ABS_CURRENT_A * (t + 6.0) / 3.6
    if mah is not None and not 0.0 <= mah <= bound:
        mah = mwh = None
    elif mwh is not None and not 0.0 <= mwh <= bound * 5.0:
        mwh = None
    return (run_id, ts, t, v, i, mah, mwh, temp)


def parse_code(text: str) -> tuple[str, str]:
    """Split a scanned label into (code, cell_type).

    Labels are ``<TYPE>-<NUMBER>``: the current QR labels carry a 6-digit
    number (``VTC6-002384``), older Code 39 labels 8 digits wrapped in start
    and stop asterisks (``*20Q-00000293*``). Both decode the same way; the
    number is kept exactly as printed so an existing serial never changes.
    Some QR generators add a scheme or whitespace; only the last
    ``TYPE-NUMBER`` token in the text is used. The whole ``TYPE-NUMBER`` is
    the code, so serials from two cell types can never collide.
    """
    code = (text or "").strip().strip("*").strip().upper()
    if not code:
        raise ValueError("the scanned code is empty")
    found = _LABEL.findall(code)
    if found:
        cell_type, number = found[-1]
        if cell_type == PACK_PREFIX:
            raise ValueError(f"{cell_type}-{number} is a pack, not a cell")
        return f"{cell_type}-{number}", cell_type
    cell_type = code.split("-", 1)[0] if "-" in code else ""
    return code, cell_type


def parse_label(text: str) -> tuple[str, str]:
    """Strict form of :func:`parse_code` for typed or scanned *new* IDs.

    A re-assignment writes the ID into history, so it must be a real label:
    ``TYPE-NUMBER`` with a 6-digit number (or the 8-digit legacy form).
    """
    code = (text or "").strip().strip("*").strip().upper()
    found = _LABEL.findall(code)
    if not found:
        raise ValueError(
            f"'{text}' is not a cell label. Expected TYPE-NUMBER, e.g. VTC6-002384"
        )
    cell_type, number = found[-1]
    if cell_type == PACK_PREFIX:
        raise ValueError(f"{cell_type}-{number} is a pack, not a cell")
    if len(number) not in (6, 8):
        raise ValueError(
            f"'{text}': the number should be 6 digits (e.g. {cell_type}-{number.zfill(6)[-6:]})"
        )
    return f"{cell_type}-{number}", cell_type


def run_number(started: float, slot: int) -> str:
    return datetime.fromtimestamp(started).strftime("R%Y%m%d-%H%M%S") + f"-S{slot}"


class BtsStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- runs ---------------------------------------------------------------

    def open_run(self, **fields: Any) -> dict:
        fields.setdefault("run_no", run_number(fields["started"], fields["slot"]))
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with self._lock:
            # Two runs on one slot in the same second (a direction flip) would
            # share a run number; suffix the second one.
            base, n = fields["run_no"], 1
            while self._db.execute(
                "SELECT 1 FROM runs WHERE run_no=?", (fields["run_no"],)
            ).fetchone():
                n += 1
                fields["run_no"] = f"{base}-{n}"
            cur = self._db.execute(
                f"INSERT INTO runs ({cols}) VALUES ({marks})", tuple(fields.values())
            )
            self._db.commit()
            run_id = cur.lastrowid
        return self.get_run(run_id)

    def update_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._db.execute(
                f"UPDATE runs SET {sets} WHERE id=?", (*fields.values(), run_id)
            )
            self._db.commit()

    def delete_run(self, run_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM samples WHERE run_id=?", (run_id,))
            self._db.execute("DELETE FROM runs WHERE id=?", (run_id,))
            self._db.commit()

    def get_run(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def open_runs(self) -> list[dict]:
        """Runs with no end yet, newest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM runs WHERE ended IS NULL ORDER BY started DESC, id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def last_run_for_slot(self, slot: int) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM runs WHERE slot=? ORDER BY started DESC LIMIT 1", (slot,)
            ).fetchone()
        return dict(row) if row else None

    def last_graph_run(self, slot: int) -> dict | None:
        """Newest charge or discharge of a slot, skipping the ship recharge.

        The ship recharge is the top-up to storage charge at the end of a
        test. It says nothing about the cell, so the slot graph shows the
        cycle before it instead - normally the discharge just measured.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM runs WHERE slot=? AND phase<>'recharge' "
                "ORDER BY started DESC LIMIT 1",
                (slot,),
            ).fetchone()
        return dict(row) if row else None

    def recent_run(self, slot: int, direction: str, since: float) -> dict | None:
        """Newest run of this slot and direction that was open at ``since`` or later."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM runs WHERE slot=? AND direction=? "
                "AND (ended IS NULL OR ended>=?) ORDER BY started DESC LIMIT 1",
                (slot, direction, since),
            ).fetchone()
        return dict(row) if row else None

    def label_session(self, slot: int, session: str, serial: str, cell_type: str) -> int:
        """File every run of this slot's ``session`` under ``serial``.

        A scan during a run says "this is the cell in the holder", so it
        overrides whatever the session was filed under before (a stale code
        left from the previous cell, or none).
        """
        with self._lock:
            cur = self._db.execute(
                "UPDATE runs SET serial=?, cell_type=CASE WHEN ?<>'' THEN ? "
                "ELSE cell_type END WHERE slot=? AND session=?",
                (serial, cell_type, cell_type, slot, session),
            )
            self._db.commit()
            return cur.rowcount

    # --- samples ------------------------------------------------------------

    def add_samples(self, rows: list[tuple]) -> None:
        """rows: (run_id, ts, t, v, i, mah, mwh, temp)"""
        if not rows:
            return
        with self._lock:
            self._db.executemany(
                "INSERT INTO samples (run_id, ts, t, v, i, mah, mwh, temp) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [sanitize(r) for r in rows],
            )
            self._db.commit()

    def samples(self, run_id: int, after_t: float = -1.0) -> list[list]:
        with self._lock:
            rows = self._db.execute(
                "SELECT t, v, i, mah, mwh, temp, ts FROM samples "
                "WHERE run_id=? AND t>? ORDER BY t",
                (run_id, after_t),
            ).fetchall()
        return [list(r) for r in rows]

    def last_sample(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM samples WHERE run_id=? ORDER BY t DESC LIMIT 1", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def final_counters(self, run_id: int) -> tuple[float | None, float | None, float | None]:
        """Last valid mAh, mWh and the highest temperature of a run."""
        with self._lock:
            mah = self._db.execute(
                "SELECT mah, mwh FROM samples WHERE run_id=? AND mah IS NOT NULL "
                "ORDER BY t DESC LIMIT 1", (run_id,)
            ).fetchone()
            tmax = self._db.execute(
                "SELECT MAX(temp) FROM samples WHERE run_id=?", (run_id,)
            ).fetchone()
        return (mah[0] if mah else None, mah[1] if mah else None, tmax[0] if tmax else None)

    def nominal_current(self, run_id: int) -> float:
        """The current the run was set to: the 80th percentile of |I|.

        Robust to the soft-start ramp at the beginning and to a CV taper at
        the end of a charge, either of which would drag a mean down.
        """
        with self._lock:
            vals = sorted(
                abs(r[0])
                for r in self._db.execute(
                    "SELECT i FROM samples WHERE run_id=? AND i IS NOT NULL", (run_id,)
                )
                if abs(r[0]) <= MAX_ABS_CURRENT_A
            )
        if not vals:
            return 0.0
        return round(vals[min(len(vals) - 1, int(len(vals) * 0.8))], 2)

    # --- slot codes ---------------------------------------------------------

    def serial_counts(self, serial: str) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM runs WHERE serial=?", (serial,)
            ).fetchone()[0]

    def reassign(
        self,
        new_serial: str,
        new_type: str,
        *,
        old_serial: str = "",
        run_no: str = "",
    ) -> dict:
        """Move a cell's cycles to a new ID, and its type with them.

        ``old_serial`` moves every run filed under it. A run that was never
        scanned has no serial, so ``run_no`` moves that run and the rest of
        its test session instead. Runs already under ``new_serial`` stay where
        they are, so the moved runs merge with them. Each call is recorded in
        ``reassignments`` with the run ids it moved.
        """
        with self._lock:
            if old_serial:
                rows = self._db.execute(
                    "SELECT id, cell_type FROM runs WHERE serial=?", (old_serial,)
                ).fetchall()
            elif run_no:
                run = self._db.execute(
                    "SELECT slot, session FROM runs WHERE run_no=?", (run_no,)
                ).fetchone()
                if run is None:
                    raise ValueError(f"no run {run_no}")
                if run["session"]:
                    # The whole unscanned test: its charge, discharge and ship.
                    rows = self._db.execute(
                        "SELECT id, cell_type FROM runs WHERE slot=? AND session=? "
                        "AND serial=''",
                        (run["slot"], run["session"]),
                    ).fetchall()
                else:
                    rows = self._db.execute(
                        "SELECT id, cell_type FROM runs WHERE run_no=?", (run_no,)
                    ).fetchall()
            else:
                raise ValueError("say which cell to re-assign")
            if not rows:
                raise ValueError(f"nothing is filed under {old_serial or run_no}")
            ids = [r["id"] for r in rows]
            old_type = rows[0]["cell_type"]
            if old_serial:
                pair = {old_serial, new_serial}
                packed = pair & set(self._packs_by_cell())
                if len(packed) == 2:
                    raise ValueError(
                        f"{old_serial} and {new_serial} are both in a pack, so they "
                        "cannot be the same cell"
                    )
                if packed and pair & set(self._scrapped()):
                    raise ValueError(
                        f"one of {old_serial} and {new_serial} is in a pack and the "
                        "other is scrapped, so they cannot be the same cell"
                    )
            already = self._db.execute(
                "SELECT COUNT(*) FROM runs WHERE serial=? AND id NOT IN (%s)"
                % ",".join("?" * len(ids)),
                (new_serial, *ids),
            ).fetchone()[0]
            marks = ",".join("?" * len(ids))
            # The model is the slot's configured profile at the time and stays
            # as recorded; cell_type is what the label says the cell is.
            self._db.execute(
                f"UPDATE runs SET serial=?, cell_type=? WHERE id IN ({marks})",
                (new_serial, new_type, *ids),
            )
            if already:
                # A merge: the cell now has one type across all its runs.
                self._db.execute(
                    "UPDATE runs SET cell_type=? WHERE serial=?", (new_type, new_serial)
                )
            if old_serial:
                # A cell still sitting in a slot keeps its new ID there too.
                self._db.execute(
                    "UPDATE slot_codes SET code=?, serial=?, cell_type=? WHERE code=?",
                    (new_serial, new_serial, new_type, old_serial),
                )
                self._db.execute(
                    "UPDATE pack_cells SET serial=? WHERE serial=?",
                    (new_serial, old_serial),
                )
                self._db.execute(
                    "UPDATE OR REPLACE scrapped_cells SET serial=? WHERE serial=?",
                    (new_serial, old_serial),
                )
            self._db.execute(
                "INSERT INTO reassignments (at, old_serial, new_serial, old_type, "
                "new_type, run_ids, merged) VALUES (?,?,?,?,?,?,?)",
                (time.time(), old_serial or run_no, new_serial, old_type, new_type,
                 json.dumps(ids), 1 if already else 0),
            )
            self._db.commit()
        return {
            "moved": len(ids),
            "merged_with": already,
            "old": old_serial or run_no,
            "new": new_serial,
            "old_type": old_type,
            "new_type": new_type,
        }

    def next_code(self) -> str:
        """The number after the last one entered, or "" with nothing to go on.

        Numbers that already belong to a cell are passed over, so entering an
        old cell again does not lead into the run of numbers after it.
        """
        with self._lock:
            return self._next_code()

    def take_next_code(self) -> str:
        """:meth:`next_code`, and count it as entered, in one step: two slots
        asking at once get two different numbers."""
        with self._lock:
            code = self._next_code()
            if code:
                self._remember_code(code)
                self._db.commit()
            return code

    def _next_code(self) -> str:
        """Caller holds the lock."""
        row = self._db.execute(
            "SELECT value FROM settings WHERE key='last_code'"
        ).fetchone() or self._db.execute(
            "SELECT serial FROM runs WHERE serial<>'' ORDER BY started DESC LIMIT 1"
        ).fetchone()
        try:
            code, cell_type = parse_code(row[0]) if row else ("", "")
        except ValueError:
            return ""
        number = code[len(cell_type) + 1 :]
        if not cell_type or not number.isdecimal():
            return ""
        for n in range(int(number) + 1, 10 ** len(number)):
            code = f"{cell_type}-{n:0{len(number)}d}"
            if not self._db.execute(
                "SELECT 1 FROM runs WHERE serial=:c UNION ALL "
                "SELECT 1 FROM slot_codes WHERE code=:c UNION ALL "
                "SELECT 1 FROM scrapped_cells WHERE serial=:c LIMIT 1",
                {"c": code},
            ).fetchone():
                return code
        return ""

    def _remember_code(self, code: str) -> None:
        """Caller holds the lock and commits."""
        self._db.execute("INSERT OR REPLACE INTO settings VALUES ('last_code', ?)", (code,))

    def set_slot_code(self, slot: int, code: str, serial: str, cell_type: str) -> None:
        with self._lock:
            self._remember_code(code)
            self._db.execute(
                "INSERT OR REPLACE INTO slot_codes VALUES (?,?,?,?,?)",
                (slot, code, serial, cell_type, time.time()),
            )
            self._db.commit()

    def clear_slot_code(self, slot: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM slot_codes WHERE slot=?", (slot,))
            self._db.commit()

    def slot_codes(self) -> dict[int, dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM slot_codes").fetchall()
        return {r["slot"]: dict(r) for r in rows}

    # --- scrapped cells -----------------------------------------------------

    def _scrapped(self) -> dict[str, float]:
        """When each scrapped cell was scrapped. Caller holds the lock."""
        return dict(self._db.execute("SELECT serial, at FROM scrapped_cells").fetchall())

    def scrapped_at(self, serial: str) -> float | None:
        with self._lock:
            return self._scrapped().get(serial)

    def scrap_cells(self, serials: list[str]) -> None:
        """Mark cells as thrown out. All or none."""
        with self._lock:
            in_use = self._packs_by_cell()
            for serial in serials:
                if serial in in_use:
                    raise ValueError(
                        f"{serial} is in {in_use[serial]['serial']}. Take the pack apart first"
                    )
                if not self._db.execute(
                    "SELECT 1 FROM runs WHERE serial=? LIMIT 1", (serial,)
                ).fetchone():
                    raise ValueError(f"no logged cell {serial}")
            now = time.time()
            self._db.executemany(
                "INSERT OR IGNORE INTO scrapped_cells VALUES (?,?)", [(s, now) for s in serials]
            )
            self._db.commit()

    def restore_cells(self, serials: list[str]) -> None:
        """Undo :meth:`scrap_cells`."""
        with self._lock:
            self._db.executemany(
                "DELETE FROM scrapped_cells WHERE serial=?", [(s,) for s in serials]
            )
            self._db.commit()

    # --- packs --------------------------------------------------------------

    def _packs_by_cell(self) -> dict[str, dict]:
        """The pack each cell in use is in. Caller holds the lock."""
        return {
            r["cell"]: {"serial": r["serial"], "name": r["name"]}
            for r in self._db.execute(
                "SELECT c.serial AS cell, p.serial, p.name FROM pack_cells c "
                "JOIN packs p ON p.id=c.pack_id WHERE c.released=0"
            )
        }

    def create_packs(self, parallel: int, series: int, packs: list[dict]) -> list[dict]:
        """Save packs, number them, and mark their cells as used. All or none.

        Each is ``{"name": str, "blocks": [[serial, ...], ...]}``. The
        capacities are read from the log here, whatever the caller was shown.
        """
        now = time.time()
        with self._lock:
            cells = {row["serial"]: row for row in self._summaries()}
            seen: set[str] = set()
            for pack in packs:
                blocks = pack["blocks"]
                if len(blocks) != series or any(len(b) != parallel for b in blocks):
                    raise ValueError(f"the cells given do not make a {parallel}P{series}S pack")
                serials = [serial for block in blocks for serial in block]
                for serial in serials:
                    cell = cells.get(serial)
                    if cell is None:
                        raise ValueError(f"no logged cell {serial}")
                    if serial in seen:
                        raise ValueError(f"{serial} is used twice")
                    if cell["pack"]:
                        raise ValueError(f"{serial} is already in {cell['pack']['serial']}")
                    if cell["scrapped"]:
                        raise ValueError(f"{serial} has been scrapped")
                    if not cell["mah"] or not cell["mwh"]:
                        raise ValueError(f"{serial} has no measured capacity")
                    seen.add(serial)
                if len({cells[s]["cell_type"] for s in serials}) != 1:
                    raise ValueError("a pack takes one type of cell")
            ids = []
            try:
                for pack in packs:
                    pack_id = self._db.execute(
                        "INSERT INTO packs (serial, name, cell_type, parallel, series, "
                        "created) VALUES ('', ?, ?, ?, ?, ?)",
                        (
                            pack["name"].strip(),
                            cells[pack["blocks"][0][0]]["cell_type"],
                            parallel,
                            series,
                            now,
                        ),
                    ).lastrowid
                    self._db.execute(
                        "UPDATE packs SET serial=? WHERE id=?",
                        (f"{PACK_PREFIX}-{pack_id:04d}", pack_id),
                    )
                    self._db.executemany(
                        "INSERT INTO pack_cells (pack_id, block, position, serial, mah, "
                        "mwh) VALUES (?,?,?,?,?,?)",
                        [
                            (pack_id, b, p, serial, cells[serial]["mah"], cells[serial]["mwh"])
                            for b, block in enumerate(pack["blocks"], start=1)
                            for p, serial in enumerate(block, start=1)
                        ],
                    )
                    ids.append(pack_id)
                self._db.commit()
            except sqlite3.Error:
                self._db.rollback()
                raise
        return [pack for pack in self.packs() if pack["id"] in ids][::-1]

    def packs(self) -> list[dict]:
        """Every pack ever built, newest first, with its figures and its cells."""
        from .packs import Cell, describe  # noqa: PLC0415

        with self._lock:
            rows = [dict(r) for r in self._db.execute("SELECT * FROM packs ORDER BY id DESC")]
            placed: dict[int, dict[int, list[Cell]]] = {}
            for c in self._db.execute(
                "SELECT * FROM pack_cells ORDER BY pack_id, block, position"
            ):
                placed.setdefault(c["pack_id"], {}).setdefault(c["block"], []).append(
                    Cell(c["serial"], c["mah"], c["mwh"])
                )
        return [{**row, **describe(list(placed[row["id"]].values()))} for row in rows]

    def rename_pack(self, serial: str, name: str) -> None:
        with self._lock:
            changed = self._db.execute(
                "UPDATE packs SET name=? WHERE serial=?", (name.strip(), serial)
            ).rowcount
            self._db.commit()
        if not changed:
            raise ValueError(f"no pack {serial}")

    def disband_pack(self, serial: str) -> None:
        """Take a pack apart: its cells are free again, its number stays used."""
        with self._lock:
            row = self._db.execute(
                "SELECT id, disbanded FROM packs WHERE serial=?", (serial,)
            ).fetchone()
            if row is None:
                raise ValueError(f"no pack {serial}")
            if row["disbanded"]:
                raise ValueError(f"{serial} has already been taken apart")
            self._db.execute("UPDATE packs SET disbanded=? WHERE id=?", (time.time(), row["id"]))
            self._db.execute("UPDATE pack_cells SET released=1 WHERE pack_id=?", (row["id"],))
            self._db.commit()

    # --- queries for the dashboard -----------------------------------------

    def cells(self, direction: str = "discharge") -> list[dict]:
        """Latest run of ``direction`` per serial, plus unscanned runs by number."""
        with self._lock:
            rows = self._db.execute(
                """
                SELECT r.* FROM runs r
                JOIN (SELECT serial, MAX(started) m FROM runs
                      WHERE direction=? AND serial<>'' AND ended IS NOT NULL
                      AND active_s>=60
                      GROUP BY serial) x
                  ON r.serial=x.serial AND r.started=x.m AND r.direction=?
                UNION ALL
                SELECT * FROM runs WHERE direction=? AND serial='' AND ended IS NOT NULL
                AND active_s>=60
                ORDER BY started DESC
                """,
                (direction, direction, direction),
            ).fetchall()
            counts = dict(
                self._db.execute(
                    "SELECT serial, COUNT(*) FROM runs WHERE direction=? AND serial<>'' "
                    "GROUP BY serial",
                    (direction,),
                ).fetchall()
            )
            scrapped = self._scrapped()
        out = []
        for r in rows:
            d = dict(r)
            d["count"] = counts.get(d["serial"], 1)
            d["scrapped"] = scrapped.get(d["serial"])
            out.append(d)
        return out

    def last_run_for_serial(self, serial: str, direction: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM runs WHERE serial=? AND direction=? AND ended IS NOT NULL "
                "ORDER BY started DESC LIMIT 1",
                (serial, direction),
            ).fetchone()
        return dict(row) if row else None

    def run_by_no(self, run_no: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE run_no=?", (run_no,)).fetchone()
        return dict(row) if row else None

    def runs_for_serial(self, serial: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM runs WHERE serial=? ORDER BY started DESC", (serial,)
            ).fetchall()
        return [dict(r) for r in rows]

    def cell_summaries(self) -> list[dict]:
        """One row per scanned cell with the figures its label carries.

        mAh and mWh are from the newest discharge that ran to its end. The
        temperature rise is start to peak of a charge before that discharge,
        never the ship recharge: that starts on a cell still hot from the
        discharge and shows no rise at all.

        A charge that started part-full, or on a warm cell, rises less than a
        whole one. An older clean charge is used in preference, and with none
        the figure is given with ``temp_note`` saying why it reads low.
        """
        with self._lock:
            return self._summaries()

    def _summaries(self) -> list[dict]:
        """Caller holds the lock."""
        by_serial: dict[str, list[dict]] = {}
        for row in self._db.execute(
            "SELECT * FROM runs WHERE serial<>'' AND ended IS NOT NULL "
            "AND active_s>=60 ORDER BY started"
        ).fetchall():
            by_serial.setdefault(row["serial"], []).append(dict(row))
        in_use, scrapped = self._packs_by_cell(), self._scrapped()
        return [
            {**self._summary(s, runs), "pack": in_use.get(s), "scrapped": scrapped.get(s)}
            for s, runs in by_serial.items()
        ]

    def _summary(self, serial: str, runs: list[dict]) -> dict:
        """Caller holds the lock. ``runs`` is oldest first and not empty."""
        discharges = [
            r for r in runs
            if r["direction"] == "discharge" and r["outcome"] in FULL_OUTCOMES
        ]
        discharge = discharges[-1] if discharges else None
        rested = self._start_temp(discharge["id"]) if discharge else None
        capacity = discharge["mah"] if discharge else runs[-1]["capacity_mah"]

        best: tuple | None = None
        for run in runs:
            if run["direction"] != "charge" or run["phase"] == "recharge":
                continue
            if discharge and run["started"] > discharge["started"]:
                continue
            start = self._start_temp(run["id"])
            if start is None or run["t_max"] is None:
                continue
            if not capacity or run["mah"] < FULL_CHARGE_SHARE * capacity:
                rank, note = 0, "part_charge"
            elif rested is not None and start > rested + WARM_START_C:
                rank, note = 1, "warm_start"
            else:
                rank, note = 2, ""
            # Oldest first, so ">=" keeps the newest of equal rank.
            if best is None or rank >= best[0]:
                best = (rank, note, run, start)

        latest = discharge or runs[-1]
        out = {
            "serial": serial,
            "cell_type": runs[-1]["cell_type"],
            "recorded": latest["ended"],
            "slot": latest["slot"],
            "runs": len(runs),
            "mah": discharge["mah"] if discharge else None,
            "mwh": discharge["mwh"] if discharge else None,
            "discharge_a": discharge["current_a"] if discharge else None,
            "temp_start_c": None,
            "temp_peak_c": None,
            "temp_rise_c": None,
            "temp_note": "",
            "charge_mah": None,
            "charge_at": None,
        }
        if best is not None:
            _, note, run, start = best
            out.update(
                temp_start_c=round(start, 1),
                temp_peak_c=round(run["t_max"], 1),
                temp_rise_c=round(max(0.0, run["t_max"] - start), 1),
                temp_note=note,
                charge_mah=run["mah"],
                charge_at=run["started"],
            )
        return out

    def _start_temp(self, run_id: int) -> float | None:
        """Temperature as a run began: the median of its first few readings,
        because a single first sample is now and then a 0.0. Caller holds the
        lock."""
        temps = [
            r[0]
            for r in self._db.execute(
                "SELECT temp FROM samples WHERE run_id=? AND temp IS NOT NULL "
                "ORDER BY t LIMIT 5",
                (run_id,),
            )
        ]
        return statistics.median(temps) if temps else None

    def population(
        self,
        cell_type: str,
        direction: str,
        current_a: float,
        *,
        exclude_id: int | None = None,
        recharge: bool = False,
        tolerance: float = 0.06,
        points: int = 240,
    ) -> dict:
        """Min / median / max envelope of every comparable finished run.

        Comparable = same cell type, same direction, nominal current within
        ``tolerance`` (relative, at least 0.1 A), and ran to its natural end.
        The type is matched whole, so VTC5 never picks up VTC5A, and a run of
        unknown type is comparable with nothing. Each run's
        curves are resampled onto one grid of active seconds; at each grid
        point only the runs still going contribute, so the band narrows
        towards the end as cells drop out - which is itself the capacity
        spread.
        """
        if current_a <= 0 or not cell_type:
            return {"n": 0, "cell_type": cell_type}
        # Outcomes that close a full charge or discharge. A ship recharge
        # ends "complete" (the test is done), so it is included there.
        tol = max(0.1, current_a * tolerance)
        marks = ",".join("?" for _ in FULL_OUTCOMES)
        phase_rule = "phase='recharge'" if recharge else "phase<>'recharge'"
        with self._lock:
            ids = [
                r[0]
                for r in self._db.execute(
                    f"SELECT id FROM runs WHERE cell_type=? COLLATE NOCASE "
                    f"AND direction=? AND ended IS NOT NULL "
                    f"AND current_a BETWEEN ? AND ? AND outcome IN ({marks}) "
                    f"AND {phase_rule} AND active_s>=60 AND id IS NOT ?",
                    (
                        cell_type, direction, current_a - tol, current_a + tol,
                        *FULL_OUTCOMES, exclude_id,
                    ),
                )
            ]
            curves = []
            finals = []
            for rid in ids:
                rows = self._db.execute(
                    "SELECT t, v, mah, temp FROM samples WHERE run_id=? ORDER BY t", (rid,)
                ).fetchall()
                if len(rows) >= 5:
                    curves.append(rows)
                    run = self._db.execute(
                        "SELECT run_no, serial, mah, mwh, active_s FROM runs WHERE id=?",
                        (rid,),
                    ).fetchone()
                    finals.append(dict(run))
        if not curves:
            return {"n": 0, "cell_type": cell_type, "current_a": current_a}

        times = [[r[0] for r in c] for c in curves]
        t_end = [c[-1][0] for c in curves]
        horizon = max(t_end)
        grid = [horizon * k / (points - 1) for k in range(points)]
        out: dict[str, Any] = {
            "n": len(curves),
            "cell_type": cell_type,
            "current_a": current_a,
            "t": grid,
            "duration_min": min(t_end),
            "duration_med": statistics.median(t_end),
            "duration_max": horizon,
            "finals": finals,
        }
        for col, key in ((1, "v"), (2, "mah"), (3, "temp")):
            lo, med, hi = [], [], []
            for g in grid:
                vals = []
                for c, ts in zip(curves, times):
                    if g > c[-1][0]:
                        continue
                    k = bisect.bisect_left(ts, g)
                    if k == 0:
                        val = c[0][col]
                    else:
                        a, b = c[k - 1], c[min(k, len(c) - 1)]
                        if a[col] is None or b[col] is None:
                            val = a[col] if a[col] is not None else b[col]
                        elif b[0] == a[0]:
                            val = b[col]
                        else:
                            f = (g - a[0]) / (b[0] - a[0])
                            val = a[col] + (b[col] - a[col]) * f
                    if val is not None:
                        vals.append(val)
                if vals:
                    lo.append(round(min(vals), 4))
                    hi.append(round(max(vals), 4))
                    med.append(round(statistics.median(vals), 4))
                else:
                    lo.append(None)
                    hi.append(None)
                    med.append(None)
            out[key] = {"lo": lo, "med": med, "hi": hi}
        return out
