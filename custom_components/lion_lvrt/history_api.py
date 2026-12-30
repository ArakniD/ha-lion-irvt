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
  GET  labels/<id>                  that sheet, as a PDF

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
from .history_store import parse_code
from .labels import LABELS_PER_SHEET, CellLabel, render_labels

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
            except ValueError:
                return self.json_message("empty serial", 400)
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


_SHIFT = vol.All(vol.Coerce(float), vol.Range(min=-20, max=20))


class LabelsView(_Base):
    url = "/api/lion_lvrt/labels"
    name = "api:lion_lvrt:labels"

    def __init__(self, history: CycleHistory, sheets: dict[str, bytes]) -> None:
        super().__init__(history)
        self.sheets = sheets

    @RequestDataValidator(
        vol.Schema(
            {
                vol.Required("serials"): vol.All(
                    [cv.string], vol.Length(min=1, max=20 * LABELS_PER_SHEET)
                ),
                vol.Optional("skip", default=0): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=LABELS_PER_SHEET - 1)
                ),
                vol.Optional("dx_mm", default=0.0): _SHIFT,
                vol.Optional("dy_mm", default=0.0): _SHIFT,
                vol.Optional("outline", default=False): cv.boolean,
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
        sheet = secrets.token_hex(8)
        self.sheets[sheet] = pdf
        while len(self.sheets) > _SHEETS_MAX:
            self.sheets.pop(next(iter(self.sheets)))
        return self.json({"id": sheet, "labels": len(labels)})


class LabelSheetView(_Base):
    url = "/api/lion_lvrt/labels/{sheet}"
    name = "api:lion_lvrt:label_sheet"

    def __init__(self, history: CycleHistory, sheets: dict[str, bytes]) -> None:
        super().__init__(history)
        self.sheets = sheets

    async def get(self, request: web.Request, sheet: str) -> web.Response:
        pdf = self.sheets.get(sheet)
        if pdf is None:
            return self.json_message("that sheet is gone, print it again", 404)
        return web.Response(
            body=pdf,
            content_type="application/pdf",
            headers={"Content-Disposition": 'inline; filename="cell-labels.pdf"'},
        )


async def async_register_api(hass: HomeAssistant, history: CycleHistory) -> None:
    for view in (SlotView, CellsView, RunView, RunsView, PopulationView, SummariesView):
        hass.http.register_view(view(history))
    sheets: dict[str, bytes] = {}
    hass.http.register_view(LabelsView(history, sheets))
    hass.http.register_view(LabelSheetView(history, sheets))

    # The cards load with the frontend, so no dashboard resource has to be
    # added by hand. The version in the address gets a new release past the
    # browser's cache.
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), True)]
    )
    integration = await async_get_integration(hass, DOMAIN)
    add_extra_js_url(hass, f"{STATIC_URL}/{CARDS_FILE}?v={integration.version}")
