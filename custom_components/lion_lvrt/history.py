"""Every charge and discharge the tester runs, with its curve, kept for good.

The coordinator keeps the last 200 cycle summaries and no curves, and the
recorder purges. This samples each slot while current flows and files the run
in ``<config>/bts_log.db`` - under the cell's serial when one was scanned,
under its run number when not.

It also owns the bench workflow the dashboard cards drive:

* ``lion_lvrt.scan``    - bind a scanned cell to a slot, and set the slot up
                          or label the run already in progress
* ``lion_lvrt.scan_next`` - the same with the next free number, for new cells
* ``lion_lvrt.command`` - start / stop / charge / discharge one slot
* the per-slot Auto start switch - scanning into an idle slot starts the test
* ``/api/lion_lvrt/*``  - curves, comparison bands, the cell list and labels

SET UP WITH THE DOMAIN, NOT WITH A TESTER
-----------------------------------------
The history belongs to the cells, not to a link. It starts from
``async_setup``, so the cards, the cell list and label printing all work while
the tester is switched off and its config entry is still retrying.

This was the separate ``bts_log`` integration. It writes the same database
file, so the two must never run together: see :func:`async_setup_history`.

SLOT NUMBERING
--------------
Slots are 1-based throughout this module, as on the front panel, unlike the
rest of the integration. Its services say so by naming the field
``slot_number``: they can start a converter, and an off-by-one would start it
on the wrong cell.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_custom_components
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    EVENT_CODE_ASSIGNED,
    EVENT_CYCLE_COMPLETED,
    SLOT_COUNT,
    UNIT_MAX_CURRENT_A,
)
from .history_api import async_register_api
from .history_store import MIN_ACTIVE_S, BtsStore, parse_code, parse_label, plausible

_LOGGER = logging.getLogger(__name__)

#: Where the running :class:`CycleHistory` is kept. Not under ``DOMAIN``: that
#: dict holds one coordinator per config entry and is emptied with the last.
DATA_HISTORY = f"{DOMAIN}_history"
DB_FILENAME = "bts_log.db"
#: The integration this replaced.
OLD_DOMAIN = "bts_log"
ISSUE_OLD_DOMAIN = "bts_log_present"

SIGNAL_SLOT = f"{DOMAIN}_history_slot_{{}}"

SAMPLE_INTERVAL_S = 3
#: State of charge a scanned cell is recharged to for shipping and storage.
SHIPPING_PCT = 30

#: The tester's own slot entities, by short name: platform, unique-id suffix.
ENTITY_KEYS = {
    "voltage": ("sensor", "voltage"),
    "current": ("sensor", "current"),
    "temperature": ("sensor", "temperature"),
    "state": ("sensor", "state"),
    "charge_mah": ("sensor", "bts_charge_mah"),
    "charge_mwh": ("sensor", "bts_charge_mwh"),
    "discharge_mah": ("sensor", "bts_discharge_mah"),
    "discharge_mwh": ("sensor", "bts_discharge_mwh"),
    "mode": ("select", "mode"),
    "chemistry": ("select", "chemistry"),
    "model": ("select", "model"),
    "start": ("button", "start"),
    "pause": ("button", "pause"),
    "resume": ("button", "resume"),
    "capacity": ("number", "capacity"),
    "charge_c": ("number", "charge_c"),
    "discharge_c": ("number", "discharge_c"),
    "auto": ("switch", "auto_start"),
}

#: sensor.slot_N_state values while the test engine is sequencing.
ACTIVE_STATES = (
    "check_rest", "charge", "rest", "discharge", "discharge_rest", "recharge",
    "direct", "paused", "paused_watchdog", "paused_restored", "bts_paused",
)

#: Outcome of a run closed without a cycle event, from the slot state.
STATE_OUTCOME = {
    "fault": "fault",
    "aborted": "aborted",
    "complete": "complete",
    "idle": "stopped",
}

#: Chemistry defaults when the C-rate number is 0 (NMC 1C / 3C).
DEFAULT_C = {
    "nmc": (1.0, 3.0),
    "nca": (1.0, 3.0),
}

#: Test-engine states that are one phase of a characterisation sequence.
TEST_STATES = ("check_rest", "charge", "rest", "discharge", "discharge_rest", "recharge")
#: A slot idle this long ends its session: the next run starts a new one.
SESSION_IDLE_S = 120
#: Voltage below this while idle for this long means the holder is empty.
EMPTY_V, EMPTY_S = 0.5, 10
#: An open run whose slot has been unreadable this long is closed as "lost".
LOST_S = 2 * 3600


def _f(state) -> float | None:
    if state is None:
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _phase(state: str) -> str:
    """Which part of a test a run is: recharge is the ship top-up, not a charge."""
    if state in ("charge", "discharge", "recharge", "direct"):
        return state
    return ""


class SlotTrack:
    """In-memory state of one slot between ticks."""

    def __init__(self, slot: int) -> None:
        self.slot = slot  # 1-based
        self.run: dict | None = None  # open run row
        self.t = 0.0  # active seconds of the open run
        self.last_tick: float | None = None
        self.session: str | None = None
        self.idle_since: float | None = None
        self.empty_since: float | None = None
        #: A cell has been seen in the holder since the code was scanned. The
        #: code is only auto-cleared after that, so scanning a cell before
        #: putting it in does not lose the scan.
        self.cell_seen = False
        self.unavailable_since: float | None = None


class CycleHistory:
    """Samples the slots into the store, and runs the scan workflow."""

    def __init__(self, hass: HomeAssistant, store: BtsStore) -> None:
        self.hass = hass
        self.store = store
        self.slots = {s: SlotTrack(s) for s in range(1, SLOT_COUNT + 1)}
        self.auto: dict[int, bool] = {s: False for s in range(1, SLOT_COUNT + 1)}
        self.codes: dict[int, dict] = {}
        self._ids: dict[tuple[int, str], str] = {}
        self._entry_id: str | None = None
        self._ticking = False
        #: Comparison bands already worked out, for the HTTP API.
        self.population_cache: dict[tuple, tuple[float, dict]] = {}

    # --- entity lookup ------------------------------------------------------

    def _tester_entry(self) -> str | None:
        entries = [
            e for e in self.hass.config_entries.async_entries(DOMAIN) if not e.disabled_by
        ]
        if not entries:
            return None
        # Prefer the tester that is up, then one HA is still retrying.
        for wanted in ("loaded", "setup_retry"):
            for e in entries:
                if e.state.value == wanted:
                    return e.entry_id
        return entries[0].entry_id

    def eid(self, slot: int, key: str) -> str | None:
        """Entity id of the tester's ``key`` entity for 1-based ``slot``."""
        entry = self._tester_entry()
        if entry != self._entry_id:
            self._ids.clear()
            self._entry_id = entry
        if entry is None:
            return None
        cached = self._ids.get((slot, key))
        if cached:
            return cached
        platform, suffix = ENTITY_KEYS[key]
        found = er.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{entry}_slot{slot - 1}_{suffix}"
        )
        if found:
            self._ids[(slot, key)] = found
        return found

    def st(self, slot: int, key: str):
        eid = self.eid(slot, key)
        return self.hass.states.get(eid) if eid else None

    def entity_map(self, slot: int) -> dict[str, str | None]:
        return {k: self.eid(slot, k) for k in ENTITY_KEYS}

    # --- slot status ----------------------------------------------------------

    def slot_status(self, slot: int) -> dict[str, Any]:
        state = self.st(slot, "state")
        mode = self.st(slot, "mode")
        s = state.state if state else "unavailable"
        m = mode.state if mode else "unavailable"
        return {
            "state": s,
            "mode": m,
            "available": s not in ("unavailable", "unknown"),
            "flowing": m in ("charge", "discharge"),
            "paused": m == "paused" or s.startswith("paused") or s == "bts_paused",
            "test": s in TEST_STATES,
            "direct": s == "direct",
            "busy": s in ACTIVE_STATES or m in ("charge", "discharge", "paused", "test"),
        }

    def cell_profile(self, slot: int) -> dict[str, Any]:
        """Configured capacity, C-rates and the current they imply."""
        model_state = self.st(slot, "model")
        chem_state = self.st(slot, "chemistry")
        model = model_state.state if model_state else ""
        model = "" if model in ("none", "unavailable", "unknown") else model
        chem = chem_state.state if chem_state else ""
        cap = _f(self.st(slot, "capacity")) or 0.0
        if cap <= 0 and model_state is not None:
            cap = float(model_state.attributes.get("rated_capacity_mah") or 0)
        if cap <= 0 and model:
            m = self._model(model)
            cap = float(getattr(m, "capacity_mah", 0) or 0) if m else 0.0
        cc = _f(self.st(slot, "charge_c")) or 0.0
        dc = _f(self.st(slot, "discharge_c")) or 0.0
        dcc, ddc = DEFAULT_C.get(chem, (0.0, 0.0))
        cc, dc = cc or dcc, dc or ddc

        def amps(c: float) -> float:
            return round(min(UNIT_MAX_CURRENT_A, cap * c / 1000.0), 2) if cap and c else 0.0

        return {
            "model": model,
            "chemistry": chem,
            "capacity_mah": cap,
            "charge_c": cc,
            "discharge_c": dc,
            "charge_a": amps(cc),
            "discharge_a": amps(dc),
        }

    def _model(self, name: str):
        coord = self.hass.data.get(DOMAIN, {}).get(self._tester_entry() or "")
        try:
            models = coord.device.models if coord else []
        except AttributeError:  # no catalogue read from the tester yet
            models = []
        for m in models:
            if m.name.upper() == name.upper():
                return m
        return None

    def _model_names(self, slot: int) -> list[str]:
        st = self.st(slot, "model")
        return [o for o in (st.attributes.get("options", []) if st else []) if o != "none"]

    # --- startup --------------------------------------------------------------

    async def async_start(self) -> None:
        self.codes = await self.hass.async_add_executor_job(self.store.slot_codes)
        now = time.time()
        for run in await self.hass.async_add_executor_job(self.store.open_runs):
            track = self.slots.get(run["slot"])
            if track is None:
                continue
            last = await self.hass.async_add_executor_job(self.store.last_sample, run["id"])
            seen = last["ts"] if last else run["started"]
            if track.run is not None or now - seen > LOST_S:
                # Newest first, so this is either an older one that was never
                # closed or one left too long ago to be the cell in there now.
                await self._abandon(run, last)
                continue
            track.run = run
            track.t = last["t"] if last else 0.0
            track.last_tick = None
            track.session = run["session"]
            track.unavailable_since = now
        for slot, track in self.slots.items():
            if track.session is None:
                last = await self.hass.async_add_executor_job(
                    self.store.last_run_for_slot, slot
                )
                if last and last["ended"] and now - last["ended"] < SESSION_IDLE_S:
                    track.session = last["session"]

    async def _abandon(self, run: dict, last: dict | None) -> None:
        """Close a run nothing will ever finish, or drop it if it is empty."""
        track = SlotTrack(run["slot"])
        track.run = run
        track.t = last["t"] if last else 0.0
        await self._close(
            run["slot"], track, last["ts"] if last else run["started"], outcome="lost"
        )

    # --- the sampler ----------------------------------------------------------

    async def async_tick(self, _now=None) -> None:
        # The timer does not wait for the previous tick. On a busy disk two
        # would overlap, both find a slot with no run open, and each open one.
        # So a tick that comes early is dropped; the next one accounts for the
        # time that passed.
        if self._ticking:
            return
        self._ticking = True
        try:
            await self._tick()
        finally:
            self._ticking = False

    async def _tick(self) -> None:
        now = time.time()
        rows: list[tuple] = []
        for slot, track in self.slots.items():
            try:
                rows.extend(await self._tick_slot(slot, track, now))
            except Exception:  # noqa: BLE001 - one slot must not stop the others
                _LOGGER.exception("Slot %d sample failed", slot)
        if rows:
            await self.hass.async_add_executor_job(self.store.add_samples, rows)

    async def _tick_slot(self, slot: int, track: SlotTrack, now: float) -> list[tuple]:
        status = self.slot_status(slot)
        if not status["available"]:
            track.last_tick = None
            if track.run and track.unavailable_since is None:
                track.unavailable_since = now
            if track.run and now - (track.unavailable_since or now) > LOST_S:
                await self._close(slot, track, now, outcome="lost")
            return []
        track.unavailable_since = None

        # Session and empty-holder bookkeeping.
        volts = _f(self.st(slot, "voltage"))
        if volts is not None and volts > 1.0:
            track.cell_seen = True
        if status["busy"]:
            track.idle_since = None
            track.empty_since = None
        else:
            track.idle_since = track.idle_since or now
            if now - track.idle_since > SESSION_IDLE_S:
                track.session = None
            if volts is not None and volts < EMPTY_V:
                track.empty_since = track.empty_since or now
                if (
                    now - track.empty_since > EMPTY_S
                    and track.cell_seen
                    and slot in self.codes
                ):
                    track.cell_seen = False
                    await self.async_clear_code(slot, reason="cell removed")
            else:
                track.empty_since = None

        mode = status["mode"]
        direction = mode if status["flowing"] else None

        if track.run and direction != track.run["direction"]:
            if status["paused"] and direction is None:
                track.last_tick = None
                return []  # frozen, not finished
            await self._close(slot, track, now, status=status)
        if direction is None:
            return []

        if track.run is None:
            await self._open(slot, track, direction, now, status)
        elif not track.run.get("phase"):
            # The state can lag the mode by a poll; fill the phase in late.
            phase = _phase(status["state"])
            if phase:
                track.run["phase"] = phase
                rid = track.run["id"]
                if status["test"]:
                    track.run["mode"] = "test"
                await self.hass.async_add_executor_job(
                    lambda: self.store.update_run(rid, phase=phase, mode=track.run["mode"])
                )

        dt = 0.0 if track.last_tick is None else min(now - track.last_tick, 10.0)
        track.last_tick = now
        track.t += dt
        pre = "charge" if direction == "charge" else "discharge"
        sample = (
            track.run["id"],
            round(now, 2),
            round(track.t, 1),
            _f(self.st(slot, "voltage")),
            _f(self.st(slot, "current")),
            _f(self.st(slot, f"{pre}_mah")),
            _f(self.st(slot, f"{pre}_mwh")),
            _f(self.st(slot, "temperature")),
        )
        return [sample]

    async def _open(
        self, slot: int, track: SlotTrack, direction: str, now: float, status: dict
    ) -> None:
        prof = self.cell_profile(slot)
        code = self.codes.get(slot, {})
        session = track.session
        fields = {
            "started": now,
            "slot": slot,
            "direction": direction,
            "mode": "test" if status["test"] else "direct",
            "phase": _phase(status["state"]),
            "serial": code.get("code", ""),
            "cell_type": code.get("cell_type", "") or prof["model"],
            "capacity_mah": prof["capacity_mah"],
            "c_rate": prof[f"{direction}_c"],
            "current_a": prof[f"{direction}_a"],
            "chemistry": prof["chemistry"],
            "model": prof["model"],
            "v_start": _f(self.st(slot, "voltage")),
            "session": session or "",
        }
        run = await self.hass.async_add_executor_job(lambda: self.store.open_run(**fields))
        if not session:
            track.session = run["run_no"]
            await self.hass.async_add_executor_job(
                lambda: self.store.update_run(run["id"], session=run["run_no"])
            )
            run["session"] = run["run_no"]
        track.run = run
        track.t = 0.0
        track.last_tick = None
        _LOGGER.info(
            "Slot %d: %s run %s opened (%s)",
            slot, direction, run["run_no"], run["serial"] or "no serial",
        )
        async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))

    async def _close(
        self,
        slot: int,
        track: SlotTrack,
        now: float,
        *,
        status: dict | None = None,
        outcome: str | None = None,
    ) -> None:
        run = track.run
        if run is None:
            return
        track.run = None
        track.last_tick = None
        if track.t < MIN_ACTIVE_S:
            # A button press or calibration poke, not a cycle.
            await self.hass.async_add_executor_job(self.store.delete_run, run["id"])
            async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))
            return
        current = await self.hass.async_add_executor_job(self.store.get_run, run["id"])
        mah, mwh, tmax = await self.hass.async_add_executor_job(
            self.store.final_counters, run["id"]
        )
        last = await self.hass.async_add_executor_job(self.store.last_sample, run["id"])
        nominal = await self.hass.async_add_executor_job(
            self.store.nominal_current, run["id"]
        )
        if outcome is None:
            state = (status or {}).get("state", "")
            if state in TEST_STATES:
                outcome = "phase"
            else:
                outcome = STATE_OUTCOME.get(state, "stopped")
        upd: dict[str, Any] = {"ended": now, "active_s": round(track.t, 1)}
        if current and not current["outcome"]:
            upd["outcome"] = outcome
        if nominal:
            upd["current_a"] = nominal
        if current and not current["mah"] and mah is not None:
            upd["mah"] = mah
            upd["mwh"] = mwh or 0
        if last:
            upd["v_end"] = last["v"]
        if tmax is not None:
            upd["t_max"] = tmax
        await self.hass.async_add_executor_job(
            lambda: self.store.update_run(run["id"], **upd)
        )
        _LOGGER.info(
            "Slot %d: run %s closed (%s)", slot, run["run_no"], upd.get("outcome")
        )
        async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))

    @callback
    def handle_code_event(self, event: Event) -> None:
        """Follow a code assigned or cleared by ``assign_code``/``clear_code``.

        Those are this integration's own services too, and the slot must not
        be filed under one cell there and another here.
        """
        slot = int(event.data.get("slot_number", 0))
        if slot not in self.slots:
            return
        if event.data.get("action") == "cleared":
            if self.codes.pop(slot, None) is None:
                return
            self.hass.async_add_executor_job(self.store.clear_slot_code, slot)
        else:
            try:
                code, cell_type = parse_code(event.data.get("code", ""))
            except ValueError:
                return
            if self.codes.get(slot, {}).get("code") == code:
                return
            self.codes[slot] = {"code": code, "serial": code, "cell_type": cell_type}
            self.slots[slot].cell_seen = False
            self.hass.async_add_executor_job(
                self.store.set_slot_code, slot, code, code, cell_type
            )
        async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))

    @callback
    def handle_cycle_event(self, event: Event) -> None:
        """The coordinator's own record of a finished cycle: its counters win."""
        self.hass.async_create_task(self._apply_cycle_event(dict(event.data)))

    async def _apply_cycle_event(self, data: dict) -> None:
        slot = int(data.get("slot", -1)) + 1
        direction = data.get("direction")
        if slot not in self.slots or direction not in ("charge", "discharge"):
            return
        if (_num(data.get("seconds")) or 0) < MIN_ACTIVE_S:
            return  # we dropped this one as a button press too
        now = time.time()
        run = await self.hass.async_add_executor_job(
            self.store.recent_run, slot, direction, now - 90
        )
        if run is None:
            return
        if run["ended"] is not None and abs(run["ended"] - now) > 60:
            return  # not the run this event is about
        mah, mwh = plausible(
            _num(data.get("mah")), _num(data.get("mwh")), _num(data.get("seconds")) or 86400
        )
        upd: dict[str, Any] = {"outcome": data.get("outcome") or ""}
        if mah:
            upd["mah"] = mah
        if mwh:
            upd["mwh"] = mwh
        if not run["serial"] and data.get("code"):
            try:
                code, cell_type = parse_code(data["code"])
            except ValueError:
                code = ""  # a pack's label, or nothing but separators
            if code:
                upd["serial"] = code
                upd["cell_type"] = cell_type or run["cell_type"]
        await self.hass.async_add_executor_job(
            lambda: self.store.update_run(run["id"], **upd)
        )
        if self.slots[slot].run and self.slots[slot].run["id"] == run["id"]:
            self.slots[slot].run.update(upd)

    # --- scan ---------------------------------------------------------------

    async def async_scan(self, slot: int, text: str) -> dict:
        code, cell_type = parse_code(text)
        status = self.slot_status(slot)
        track = self.slots[slot]
        result: dict[str, Any] = {
            "slot": slot,
            "code": code,
            "cell_type": cell_type,
            "running": status["busy"],
            "warnings": [],
        }
        scrapped = await self.hass.async_add_executor_job(self.store.scrapped_at, code)
        if scrapped:
            when = dt_util.as_local(dt_util.utc_from_timestamp(scrapped))
            result["warnings"].append(f"{code} was scrapped on {when:%d %b %Y}")

        await self.hass.async_add_executor_job(
            self.store.set_slot_code, slot, code, code, cell_type
        )
        self.codes[slot] = {"code": code, "serial": code, "cell_type": cell_type}
        volts = _f(self.st(slot, "voltage"))
        track.cell_seen = volts is not None and volts > 1.0
        track.empty_since = None

        if status["busy"]:
            # Label what is running now - every run of this session so far, so
            # a charge already finished in this test is filed under the cell too.
            labelled = 0
            if track.session:
                labelled = await self.hass.async_add_executor_job(
                    self.store.label_session, slot, track.session, code, cell_type
                )
            if track.run:
                rid = track.run["id"]
                upd = {"serial": code}
                if cell_type:
                    upd["cell_type"] = cell_type
                await self.hass.async_add_executor_job(
                    lambda: self.store.update_run(rid, **upd)
                )
                track.run.update(upd)
            result["action"] = "assigned to running cycle"
            result["runs_labelled"] = labelled
            await self._call(
                "assign_code", {"slot": slot - 1, "code": code, "set_serial": True}, result
            )
        else:
            await self._call(
                "assign_code", {"slot": slot - 1, "code": code, "set_serial": False}, result
            )
            cfg = self._slot_config(slot, cell_type, code)
            result["config"] = cfg
            ok = await self._call("configure_slot", {"slot": slot - 1, **cfg}, result)
            result["action"] = "slot configured" if ok else "serial stored"
            if scrapped and self.auto.get(slot):
                # Somebody threw this one out for a reason. Starting it takes a
                # decision, not just a scan.
                result["warnings"].append("not started by itself, press Start to test it")
            elif ok and self.auto.get(slot):
                started = await self.async_command(slot, "start", result)
                if started:
                    result["action"] = "slot configured and test started"

        async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))
        return result

    async def async_scan_next(self, slot: int) -> dict:
        """Enter the number after the last one entered, for a new cell."""
        code = await self.hass.async_add_executor_job(self.store.take_next_code)
        if not code:
            raise ValueError(
                "there is no number to go on from yet. Enter a cell as TYPE-NUMBER first"
            )
        return await self.async_scan(slot, code)

    def _slot_config(self, slot: int, cell_type: str, code: str) -> dict:
        """Default profile for the scanned cell type, always shipping at 30%."""
        prof = self.cell_profile(slot)
        model_name = ""
        for name in self._model_names(slot):
            if cell_type and name.upper() == cell_type.upper():
                model_name = name
                break
        chemistry = prof["chemistry"] if prof["chemistry"] in (
            "lco", "lto", "lfp", "nmc", "nca", "none"
        ) else "nmc"
        if model_name:
            m = self._model(model_name)
            if m is not None:
                chemistry = m.chemistry.name.lower()
        elif prof["model"]:
            # Unknown cell type: keep whatever model the slot already has.
            model_name = prof["model"]
        return {
            "chemistry": chemistry,
            "model_name": model_name,
            "serial": code[:31],
            "capacity_mah": 0,
            "charge_c": 0,
            "discharge_c": 0,
            "auto_recharge": True,
            "shipping_pct": SHIPPING_PCT,
        }

    async def _call(self, service: str, data: dict, result: dict) -> bool:
        if not self.hass.services.has_service(DOMAIN, service):
            result["warnings"].append(
                f"tester offline: {service} not sent (serial is still recorded here)"
            )
            return False
        try:
            await self.hass.services.async_call(DOMAIN, service, data, blocking=True)
            return True
        except Exception as err:  # noqa: BLE001
            result["warnings"].append(f"{service}: {err}")
            return False

    # --- re-assign ----------------------------------------------------------

    async def async_reassign(
        self, new_id: str, *, old_serial: str = "", run_no: str = "", dry_run: bool = False
    ) -> dict:
        """Move a cell's logged cycles to a new label (relabel or mislabel fix)."""
        new_serial, new_type = parse_label(new_id)
        old = ""
        if old_serial:
            old, _ = parse_code(old_serial)
        store = self.store
        existing = await self.hass.async_add_executor_job(store.serial_counts, new_serial)
        moving = (
            await self.hass.async_add_executor_job(store.serial_counts, old) if old else None
        )
        if old and old == new_serial:
            raise ValueError(f"{old} is already filed under that ID")
        if dry_run:
            return {
                "dry_run": True,
                "new": new_serial,
                "new_type": new_type,
                "existing_runs": existing,
                "moving_runs": moving,
            }
        result = await self.hass.async_add_executor_job(
            lambda: store.reassign(new_serial, new_type, old_serial=old, run_no=run_no)
        )
        # A cell still in a slot: its scan, the running cycle and the tester's
        # own serial follow the new label.
        for slot, code in list(self.codes.items()):
            if old and code.get("code") == old:
                self.codes[slot] = {"code": new_serial, "serial": new_serial, "cell_type": new_type}
                run = self.slots[slot].run
                if run:
                    run["serial"], run["cell_type"] = new_serial, new_type
                result.setdefault("slots", []).append(slot)
                if self.hass.services.has_service(DOMAIN, "assign_code"):
                    try:
                        await self.hass.services.async_call(
                            DOMAIN, "assign_code",
                            {"slot": slot - 1, "code": new_serial, "set_serial": True},
                            blocking=True,
                        )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("assign_code after a re-assign: %s", err)
                async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))
        self.population_cache.clear()
        _LOGGER.info(
            "Re-assigned %d cycles from %s (%s) to %s (%s)%s",
            result["moved"], result["old"], result["old_type"] or "?",
            new_serial, new_type,
            f", merged with {result['merged_with']} existing" if result["merged_with"] else "",
        )
        return result

    async def async_clear_code(self, slot: int, reason: str = "") -> None:
        await self.hass.async_add_executor_job(self.store.clear_slot_code, slot)
        self.codes.pop(slot, None)
        if self.hass.services.has_service(DOMAIN, "clear_code"):
            try:
                await self.hass.services.async_call(
                    DOMAIN, "clear_code", {"slot": slot - 1}, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("clear_code failed: %s", err)
        _LOGGER.info("Slot %d: code cleared (%s)", slot, reason or "requested")
        async_dispatcher_send(self.hass, SIGNAL_SLOT.format(slot))

    # --- commands -----------------------------------------------------------

    async def async_command(self, slot: int, action: str, result: dict | None = None) -> bool:
        if action == "start":
            target, svc, data = self.eid(slot, "start"), ("button", "press"), {}
        elif action in ("stop", "charge", "discharge"):
            option = "idle" if action == "stop" else action
            target, svc, data = self.eid(slot, "mode"), ("select", "select_option"), {
                "option": option
            }
        elif action in ("pause", "resume"):
            target, svc, data = self.eid(slot, action), ("button", "press"), {}
        else:
            raise HomeAssistantError(f"unknown action {action}")
        if not target:
            raise HomeAssistantError(f"slot {slot}: the tester's {action} control was not found")
        try:
            await self.hass.services.async_call(
                svc[0], svc[1], {"entity_id": target, **data}, blocking=True
            )
        except Exception as err:
            if result is None:
                raise HomeAssistantError(f"slot {slot} {action}: {err}") from err
            result["warnings"].append(f"{action}: {err}")
            return False
        return True


_SLOT_NUMBER = vol.All(vol.Coerce(int), vol.Range(min=1, max=SLOT_COUNT))

SCAN_SCHEMA = vol.Schema(
    {vol.Required("slot_number"): _SLOT_NUMBER, vol.Required("code"): cv.string}
)
SCAN_NEXT_SCHEMA = vol.Schema({vol.Required("slot_number"): _SLOT_NUMBER})
COMMAND_SCHEMA = vol.Schema(
    {
        vol.Required("slot_number"): _SLOT_NUMBER,
        vol.Required("action"): vol.In(
            ["start", "stop", "charge", "discharge", "pause", "resume"]
        ),
    }
)
REASSIGN_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("new_id"): cv.string,
            vol.Optional("old_serial"): cv.string,
            vol.Optional("run_no"): cv.string,
            vol.Optional("dry_run", default=False): cv.boolean,
        }
    ),
    cv.has_at_least_one_key("old_serial", "run_no"),
)


async def async_setup_history(hass: HomeAssistant, config: ConfigType) -> bool:
    """Start the log, its services, its HTTP API and the dashboard cards.

    Refuses while the old ``bts_log`` integration is still set up: both would
    write every run into the same database. The old cards keep working until
    it is removed, and a repair issue says what to do.
    """
    if OLD_DOMAIN in config and OLD_DOMAIN in await async_get_custom_components(hass):
        _LOGGER.warning(
            "The separate %s integration is still set up, so cycle history here "
            "stays off. Remove it and restart to switch over",
            OLD_DOMAIN,
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_OLD_DOMAIN,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_OLD_DOMAIN,
        )
        return False
    ir.async_delete_issue(hass, DOMAIN, ISSUE_OLD_DOMAIN)

    try:
        store = await hass.async_add_executor_job(
            BtsStore, hass.config.path(DB_FILENAME)
        )
    except sqlite3.Error as err:
        # The tester itself must stay usable.
        _LOGGER.error("Cycle history is off, %s cannot be opened: %s", DB_FILENAME, err)
        return False

    history = CycleHistory(hass, store)
    await history.async_start()
    hass.data[DATA_HISTORY] = history

    unsubscribe = [
        async_track_time_interval(
            hass, history.async_tick, timedelta(seconds=SAMPLE_INTERVAL_S)
        ),
        hass.bus.async_listen(EVENT_CYCLE_COMPLETED, history.handle_cycle_event),
        hass.bus.async_listen(EVENT_CODE_ASSIGNED, history.handle_code_event),
    ]

    async def _stop(_event: Event) -> None:
        for unsub in unsubscribe:
            unsub()
        await hass.async_add_executor_job(store.close)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)

    _register_services(hass, history)

    await async_register_api(hass, history)
    return True


def _register_services(hass: HomeAssistant, history: CycleHistory) -> None:
    async def scan(call: ServiceCall) -> ServiceResponse:
        try:
            return await history.async_scan(call.data["slot_number"], call.data["code"])
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def scan_next(call: ServiceCall) -> ServiceResponse:
        try:
            return await history.async_scan_next(call.data["slot_number"])
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def command(call: ServiceCall) -> None:
        await history.async_command(call.data["slot_number"], call.data["action"])

    async def reassign(call: ServiceCall) -> ServiceResponse:
        try:
            return await history.async_reassign(
                call.data["new_id"],
                old_serial=call.data.get("old_serial", ""),
                run_no=call.data.get("run_no", ""),
                dry_run=call.data["dry_run"],
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN, "scan", scan, schema=SCAN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "scan_next", scan_next, schema=SCAN_NEXT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "command", command, schema=COMMAND_SCHEMA)
    hass.services.async_register(
        DOMAIN, "reassign", reassign, schema=REASSIGN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
