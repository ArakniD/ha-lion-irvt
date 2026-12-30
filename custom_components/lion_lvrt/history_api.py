"""HTTP API behind the dashboard cards, and the cards' own files.

Everything under /api/lion_lvrt/ needs a logged-in user, like any other Home
Assistant API call; the cards use hass.callApi, which carries the token.

  GET  slot/<n>?run=<id>&after=<t>  live slot: status, profile, run, new samples
  GET  cells?direction=discharge    latest run per serial (+ unscanned runs)
  GET  run?serial=..|run_no=..&direction=discharge   one run with its curve
  GET  runs?serial=..               every run filed under a serial
  GET  population?type=&direction=&current=&exclude=   min/median/max envelope
  GET  summaries                    one row per scanned cell, with label figures
  POST labels                       draw a label sheet, returns its id
  GET  sheets/<id>                  that sheet, as a PDF
  POST cells/scrap                  mark cells as thrown out
  POST cells/restore                undo that
  POST packs/plan                   propose packs from cells, saving nothing
  GET  packs                        every pack built, with its cells
  POST packs                        save packs and mark their cells as used
  POST packs/<serial>/rename        change a pack's name
  POST packs/<serial>/disband       take a pack apart, which frees its cells
  POST pick_lists                   draw pick lists, returns a sheet id
  POST pack_labels                  draw the labels of packs' cells, and of the
                                    packs themselves, returns a sheet id

A browser tab cannot send the token, so the card opens a sheet through a
signed path. That is why one request draws the sheet and another fetches it: a
signed path carries its whole query, and a long list of cells would not fit.
"""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING

import voluptuous as vol
from aiohttp import web
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.data_validator import RequestDataValidator
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import async_get_integration

from .const import DOMAIN
from .history_store import BtsStore, parse_code
from .labels import (
    LABELS_PER_SHEET,
    CellLabel,
    PackCellLabel,
    PackLabel,
    render_labels,
)
from .pack_sheet import render_pick_lists
from .packs import MAX_PACKS, MAX_PARALLEL, MAX_SERIES, plan_packs

if TYPE_CHECKING:
    from .history import CycleHistory

_POP_TTL = 300.0
#: Sheets kept in memory for the browser to fetch.
_SHEETS_MAX = 8

STATIC_URL = f"/{DOMAIN}_static"
CARDS_FILE = "bts-cards.js"


def _num(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class _Base(HomeAssistantView):
    requires_auth = True

    def __init__(self, history: CycleHistory) -> None:
        self.history = history
        self.hass: HomeAssistant = history.hass

    async def _job(self, fn, *args):
        return await self.hass.async_add_executor_job(fn, *args)

    async def population(
        self,
        cell_type: str,
        direction: str,
        current: float,
        exclude: int | None,
        recharge: bool = False,
    ) -> dict:
        cache = self.history.population_cache
        key = (cell_type, direction, round(current, 2), exclude, recharge)
        hit = cache.get(key)
        if hit and time.monotonic() - hit[0] < _POP_TTL:
            return hit[1]
        store = self.history.store
        data = await self._job(
            lambda: store.population(
                cell_type, direction, current, exclude_id=exclude, recharge=recharge
            )
        )
        cache[key] = (time.monotonic(), data)
        if len(cache) > 64:
            for k in sorted(cache, key=lambda k: cache[k][0])[:32]:
                cache.pop(k, None)
        return data

    async def population_of(self, run: dict, current: float) -> dict:
        """The finished runs a run is drawn against: its own type, its current."""
        return await self.population(
            run["cell_type"],
            run["direction"],
            current,
            run["id"],
            run["phase"] == "recharge",
        )


class SlotView(_Base):
    url = "/api/lion_lvrt/slot/{slot}"
    name = "api:lion_lvrt:slot"

    async def get(self, request: web.Request, slot: str) -> web.Response:
        history = self.history
        n = int(slot) if slot.isdecimal() else 0
        if n not in history.slots:
            return self.json_message("no such slot", 404)
        track = history.slots[n]
        store = history.store
        status = history.slot_status(n)
        out: dict = {
            "slot": n,
            "status": status,
            "profile": history.cell_profile(n),
            "code": history.codes.get(n, {}).get("code", ""),
            "next_code": await self._job(store.next_code),
            "auto": history.auto.get(n, False),
            "now": time.time(),
            "entities": history.entity_map(n),
        }

        # The graph shows charge and discharge cycles only. A ship recharge
        # (the top-up to storage charge that ends a test) is skipped, live or
        # finished, so the slot keeps showing the cycle that assesses the cell.
        # Its phase tag can lag the slot state by a poll, so check both.
        run = track.run
        if run is not None:
            run = await self._job(store.get_run, run["id"])
        if run is not None and (
            run.get("phase") == "recharge" or status["state"] == "recharge"
        ):
            out["recharging"] = True
            run = await self._job(store.last_graph_run, n)
            if run:
                run["live"] = False
        elif run is not None:
            run["live"] = True
            run["active_s"] = round(track.t, 1)
        else:
            run = await self._job(store.last_graph_run, n)
            if run:
                run["live"] = False
        out["run"] = run
        if run is None:
            return self.json(out)

        known = request.query.get("run")
        after = _num(request.query.get("after"), -1.0)
        if known != str(run["id"]):
            after = -1.0
        out["samples"] = await self._job(store.samples, run["id"], after)
        out["full"] = after < 0

        # The population is matched on the current this run is actually
        # drawing once it has settled, else on what the profile asks for.
        current = run["current_a"]
        if run["live"] and run["active_s"] >= 60:
            measured = await self._job(store.nominal_current, run["id"])
            if measured:
                current = measured
        out["match_current_a"] = current
        if out["full"] or request.query.get("pop") == "1":
            out["population"] = await self.population_of(run, current)
        return self.json(out)


class CellsView(_Base):
    url = "/api/lion_lvrt/cells"
    name = "api:lion_lvrt:cells"

    async def get(self, request: web.Request) -> web.Response:
        direction = request.query.get("direction", "discharge")
        rows = await self._job(self.history.store.cells, direction)
        return self.json({"cells": rows})


class RunView(_Base):
    url = "/api/lion_lvrt/run"
    name = "api:lion_lvrt:run"

    async def get(self, request: web.Request) -> web.Response:
        store = self.history.store
        q = request.query
        if q.get("run_no"):
            run = await self._job(store.run_by_no, q["run_no"])
        elif q.get("serial"):
            try:
                serial, _ = parse_code(q["serial"])
            except ValueError as err:
                return self.json_message(str(err), 400)
            run = await self._job(
                store.last_run_for_serial, serial, q.get("direction", "discharge")
            )
        else:
            return self.json_message("pass serial or run_no", 400)
        if run is None:
            return self.json({"run": None})
        return self.json(
            {
                "run": run,
                "samples": await self._job(store.samples, run["id"]),
                "population": await self.population_of(run, run["current_a"]),
            }
        )


class RunsView(_Base):
    url = "/api/lion_lvrt/runs"
    name = "api:lion_lvrt:runs"

    async def get(self, request: web.Request) -> web.Response:
        serial = (request.query.get("serial") or "").strip().strip("*").upper()
        rows = await self._job(self.history.store.runs_for_serial, serial)
        return self.json({"runs": rows})


class PopulationView(_Base):
    url = "/api/lion_lvrt/population"
    name = "api:lion_lvrt:population"

    async def get(self, request: web.Request) -> web.Response:
        q = request.query
        exclude = int(q["exclude"]) if q.get("exclude", "").isdecimal() else None
        return self.json(
            await self.population(
                q.get("type", ""),
                q.get("direction", "discharge"),
                _num(q.get("current"), 0.0),
                exclude,
                q.get("recharge") == "1",
            )
        )


class SummariesView(_Base):
    url = "/api/lion_lvrt/summaries"
    name = "api:lion_lvrt:summaries"

    async def get(self, request: web.Request) -> web.Response:
        rows = await self._job(self.history.store.cell_summaries)
        return self.json({"cells": rows, "labels_per_sheet": LABELS_PER_SHEET})


class Sheets:
    """PDFs waiting for a browser tab to fetch them: name and contents by id."""

    def __init__(self) -> None:
        self._sheets: dict[str, tuple[str, bytes]] = {}

    def add(self, filename: str, pdf: bytes) -> str:
        sheet = secrets.token_hex(8)
        self._sheets[sheet] = (filename, pdf)
        while len(self._sheets) > _SHEETS_MAX:
            self._sheets.pop(next(iter(self._sheets)))
        return sheet

    def get(self, sheet: str) -> tuple[str, bytes] | None:
        return self._sheets.get(sheet)


class _SheetBase(_Base):
    def __init__(self, history: CycleHistory, sheets: Sheets) -> None:
        super().__init__(history)
        self.sheets = sheets


_SERIALS = vol.All([cv.string], vol.Length(min=1, max=5000))


class CellsScrapView(_Base):
    """Both ways: the address says which."""

    url = "/api/lion_lvrt/cells/{action:scrap|restore}"
    name = "api:lion_lvrt:cells_scrap"

    @RequestDataValidator(vol.Schema({vol.Required("serials"): _SERIALS}))
    async def post(self, request: web.Request, data: dict, action: str) -> web.Response:
        store = self.history.store
        change = store.scrap_cells if action == "scrap" else store.restore_cells
        try:
            await self._job(change, data["serials"])
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({})


_SHIFT = vol.All(vol.Coerce(float), vol.Range(min=-20, max=20))
#: How a label sheet is laid out, the same for every kind of label.
_LAYOUT = {
    vol.Optional("skip", default=0): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=LABELS_PER_SHEET - 1)
    ),
    vol.Optional("dx_mm", default=0.0): _SHIFT,
    vol.Optional("dy_mm", default=0.0): _SHIFT,
    vol.Optional("outline", default=False): cv.boolean,
}


class LabelsView(_SheetBase):
    url = "/api/lion_lvrt/labels"
    name = "api:lion_lvrt:labels"

    @RequestDataValidator(
        vol.Schema(
            {
                vol.Required("serials"): vol.All(
                    [cv.string], vol.Length(min=1, max=20 * LABELS_PER_SHEET)
                ),
                **_LAYOUT,
            }
        )
    )
    async def post(self, request: web.Request, data: dict) -> web.Response:
        rows = {
            row["serial"]: row
            for row in await self._job(self.history.store.cell_summaries)
        }
        serials = data.pop("serials")
        missing = [s for s in serials if s not in rows]
        if missing:
            return self.json_message(f"no logged cell {', '.join(missing[:5])}", 400)
        # The figures come from the log, never from the browser.
        labels = [
            CellLabel(
                code=serial,
                mah=rows[serial]["mah"],
                mwh=rows[serial]["mwh"],
                temp_rise_c=rows[serial]["temp_rise_c"],
                temp_rise_low=bool(rows[serial]["temp_note"]),
            )
            for serial in serials
        ]
        pdf = await self._job(lambda: render_labels(labels, **data))
        return self.json(
            {"id": self.sheets.add("cell-labels.pdf", pdf), "labels": len(labels)}
        )


class SheetView(_SheetBase):
    url = "/api/lion_lvrt/sheets/{sheet}"
    name = "api:lion_lvrt:sheet"

    async def get(self, request: web.Request, sheet: str) -> web.Response:
        found = self.sheets.get(sheet)
        if found is None:
            return self.json_message("that sheet is gone, print it again", 404)
        filename, pdf = found
        return web.Response(
            body=pdf,
            content_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )


def _whole(top: int):
    return vol.All(vol.Coerce(int), vol.Range(min=1, max=top))


_SHAPE = {
    vol.Required("parallel"): _whole(MAX_PARALLEL),
    vol.Required("series"): _whole(MAX_SERIES),
}
_PACK_NAME = vol.All(cv.string, vol.Length(max=60))


class PackPlanView(_Base):
    url = "/api/lion_lvrt/packs/plan"
    name = "api:lion_lvrt:pack_plan"

    @RequestDataValidator(
        vol.Schema(
            {
                **_SHAPE,
                vol.Required("count"): _whole(MAX_PACKS),
                vol.Required("serials"): _SERIALS,
            }
        )
    )
    async def post(self, request: web.Request, data: dict) -> web.Response:
        wanted = set(data["serials"])

        def plan() -> dict:
            rows = [r for r in self.history.store.cell_summaries() if r["serial"] in wanted]
            return plan_packs(rows, data["parallel"], data["series"], data["count"])

        try:
            return self.json(await self._job(plan))
        except ValueError as err:
            return self.json_message(str(err), 400)


class PacksView(_Base):
    url = "/api/lion_lvrt/packs"
    name = "api:lion_lvrt:packs"

    async def get(self, request: web.Request) -> web.Response:
        return self.json({"packs": await self._job(self.history.store.packs)})

    @RequestDataValidator(
        vol.Schema(
            {
                **_SHAPE,
                vol.Required("packs"): vol.All(
                    [
                        {
                            vol.Optional("name", default=""): _PACK_NAME,
                            vol.Required("blocks"): [[cv.string]],
                        }
                    ],
                    vol.Length(min=1, max=MAX_PACKS),
                ),
            }
        )
    )
    async def post(self, request: web.Request, data: dict) -> web.Response:
        try:
            packs = await self._job(
                self.history.store.create_packs,
                data["parallel"],
                data["series"],
                data["packs"],
            )
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({"packs": packs})


class PackRenameView(_Base):
    url = "/api/lion_lvrt/packs/{serial}/rename"
    name = "api:lion_lvrt:pack_rename"

    @RequestDataValidator(vol.Schema({vol.Required("name"): _PACK_NAME}))
    async def post(self, request: web.Request, data: dict, serial: str) -> web.Response:
        try:
            await self._job(self.history.store.rename_pack, serial, data["name"])
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({})


class PackDisbandView(_Base):
    url = "/api/lion_lvrt/packs/{serial}/disband"
    name = "api:lion_lvrt:pack_disband"

    async def post(self, request: web.Request, serial: str) -> web.Response:
        try:
            await self._job(self.history.store.disband_pack, serial)
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({})


class PickListsView(_SheetBase):
    url = "/api/lion_lvrt/pick_lists"
    name = "api:lion_lvrt:pick_lists"

    @RequestDataValidator(
        vol.Schema(
            {vol.Required("packs"): vol.All([cv.string], vol.Length(min=1, max=MAX_PACKS))}
        )
    )
    async def post(self, request: web.Request, data: dict) -> web.Response:
        def draw() -> bytes:
            found = {p["serial"]: p for p in self.history.store.packs()}
            missing = [s for s in data["packs"] if s not in found]
            if missing:
                raise ValueError(f"no pack {', '.join(missing[:5])}")
            return render_pick_lists([found[s] for s in data["packs"]])

        try:
            pdf = await self._job(draw)
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({"id": self.sheets.add("pack-pick-list.pdf", pdf)})


class PackLabelsView(_SheetBase):
    url = "/api/lion_lvrt/pack_labels"
    name = "api:lion_lvrt:pack_labels"

    @RequestDataValidator(
        vol.Schema(
            {
                vol.Required("packs"): vol.All(
                    [cv.string], vol.Length(min=1, max=MAX_PACKS)
                ),
                #: Start each pack with a label for its outside.
                vol.Optional("pack_label", default=True): cv.boolean,
                **_LAYOUT,
            }
        )
    )
    async def post(self, request: web.Request, data: dict) -> web.Response:
        wanted, outside = data.pop("packs"), data.pop("pack_label")

        def draw() -> tuple[bytes, int]:
            labels = pack_labels(self.history.store, wanted, outside=outside)
            return render_labels(labels, **data), len(labels)

        try:
            pdf, count = await self._job(draw)
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json({"id": self.sheets.add("pack-labels.pdf", pdf), "labels": count})


def pack_labels(
    store: BtsStore, serials: list[str], *, outside: bool
) -> list[PackCellLabel | PackLabel]:
    """The labels of some packs, in the order the cells are assembled: pack by
    pack, from the most negative block up.

    The capacities are those the pack was matched on, as on its pick list. The
    temperature rise is the cell's latest, which the pack does not keep.
    """
    packs = {p["serial"]: p for p in store.packs()}
    cells = {row["serial"]: row for row in store.cell_summaries()}
    labels: list[PackCellLabel | PackLabel] = []
    for serial in serials:
        pack = packs.get(serial)
        if pack is None:
            raise ValueError(f"no pack {serial}")
        if pack["disbanded"]:
            raise ValueError(f"{serial} has been taken apart, so its cells have no place in it")
        if outside:
            labels.append(
                PackLabel(
                    serial=serial,
                    name=pack["name"],
                    parallel=pack["parallel"],
                    series=pack["series"],
                    cells=pack["cells"],
                    cell_type=pack["cell_type"],
                    usable_mah=pack["usable_mah"],
                    usable_mwh=pack["usable_mwh"],
                    balance_pct=pack["balance_pct"],
                )
            )
        for block in pack["blocks"]:
            for cell in block["cells"]:
                row = cells.get(cell["serial"], {})
                labels.append(
                    PackCellLabel(
                        cell=CellLabel(
                            code=cell["serial"],
                            mah=cell["mah"],
                            mwh=cell["mwh"],
                            temp_rise_c=row.get("temp_rise_c"),
                            temp_rise_low=bool(row.get("temp_note")),
                        ),
                        pack_serial=serial,
                        pack_name=pack["name"],
                        block=block["block"],
                        series=pack["series"],
                        position=cell["position"],
                        parallel=pack["parallel"],
                    )
                )
    return labels


async def async_register_api(hass: HomeAssistant, history: CycleHistory) -> None:
    for view in (
        SlotView,
        CellsView,
        RunView,
        RunsView,
        PopulationView,
        SummariesView,
        CellsScrapView,
        PackPlanView,
        PacksView,
        PackRenameView,
        PackDisbandView,
    ):
        hass.http.register_view(view(history))
    sheets = Sheets()
    for view in (LabelsView, PickListsView, PackLabelsView, SheetView):
        hass.http.register_view(view(history, sheets))

    # The cards load with the frontend, so no dashboard resource has to be
    # added by hand. The version in the address gets a new release past the
    # browser's cache.
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), True)]
    )
    integration = await async_get_integration(hass, DOMAIN)
    add_extra_js_url(hass, f"{STATIC_URL}/{CARDS_FILE}?v={integration.version}")
