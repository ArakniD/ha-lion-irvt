"""The cycle history inside Home Assistant: sampler, services, HTTP API.

Needs the real Home Assistant; see tests/conftest.py.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from tests.conftest import requires_ha

pytestmark = [requires_ha, pytest.mark.usefixtures("ha_env")]

try:
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.setup import async_setup_component
except ImportError:  # pragma: no cover
    pass

from custom_components.lion_lvrt.const import DOMAIN
from tests.simulator.unit import SimulatedUnit


@pytest.fixture
def mock_entry():
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    return MockConfigEntry(
        domain=DOMAIN,
        title="Bench tester",
        data={"transport": "ble", "address": "AA:BB:CC:DD:EE:FF", "slot_count": 8},
    )


@pytest.fixture
async def history(hass, ha_env):
    """The history as it runs with no tester set up."""
    from custom_components.lion_lvrt.history import DATA_HISTORY

    assert await async_setup_component(hass, DOMAIN, {})
    return hass.data[DATA_HISTORY]


async def _tester(hass, mock_entry, unit):
    from custom_components.lion_lvrt.services import async_register_services
    from tests.test_homeassistant import _setup

    coordinator, _ = await _setup(hass, mock_entry, unit)
    async_register_services(hass)
    return coordinator


async def _run(hass, coordinator, history, unit, slot: int, *, ticks: int = 30) -> None:
    """Discharge ``slot`` (0-based) long enough to be a cycle, then stop it."""
    await coordinator.device.async_discharge(slot)
    unit.slots[slot].discharge_mah = 2450.0
    unit.slots[slot].discharge_mwh = 8700.0
    unit.slots[slot].discharge_seconds = 3600.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    with patch("custom_components.lion_lvrt.history.time") as clock:
        for k in range(ticks):
            clock.time.return_value = 1_800_000_000.0 + 3 * k
            await history.async_tick()
        await coordinator.device.async_stop(slot)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        clock.time.return_value += 3
        await history.async_tick()


async def test_a_scanned_cell_is_logged_under_its_code(
    hass, history, mock_entry
) -> None:
    unit = SimulatedUnit()
    coordinator = await _tester(hass, mock_entry, unit)

    response = await hass.services.async_call(
        DOMAIN, "scan", {"slot_number": 3, "code": "vtc5-000417"},
        blocking=True, return_response=True,
    )
    assert response["code"] == "VTC5-000417"
    assert not unit.slots[2].running  # Auto start is off until turned on
    assert coordinator.assignments.data.code_for(2) == "VTC5-000417"

    await _run(hass, coordinator, history, unit, 2)
    (run,) = history.store.runs_for_serial("VTC5-000417")
    assert (run["slot"], run["cell_type"], run["direction"]) == (3, "VTC5", "discharge")
    assert run["ended"] is not None


async def test_ticks_that_overlap_open_one_run(hass, history, mock_entry) -> None:
    """The sampler timer does not wait for a slow disk."""
    unit = SimulatedUnit()
    coordinator = await _tester(hass, mock_entry, unit)
    await coordinator.device.async_discharge(0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    await asyncio.gather(*(history.async_tick() for _ in range(5)))
    assert len(history.store.open_runs()) == 1


async def test_runs_left_open_are_cleaned_up_at_start(hass, history) -> None:
    from custom_components.lion_lvrt.history import CycleHistory

    for started in (1000.0, 1005.0):
        history.store.open_run(started=started, slot=5, direction="charge")
    again = CycleHistory(hass, history.store)
    await again.async_start()
    assert history.store.open_runs() == []


async def test_a_code_assigned_elsewhere_is_followed(hass, history, mock_entry) -> None:
    await _tester(hass, mock_entry, SimulatedUnit())
    await hass.services.async_call(
        DOMAIN, "assign_code", {"slot": 1, "code": "VTC6-000001"}, blocking=True
    )
    await hass.async_block_till_done()
    assert history.codes[2]["cell_type"] == "VTC6"

    await hass.services.async_call(DOMAIN, "clear_code", {"slot": 1}, blocking=True)
    await hass.async_block_till_done()
    assert 2 not in history.codes


async def test_auto_start_runs_the_test_on_the_scanned_slot(
    hass, history, mock_entry
) -> None:
    unit = SimulatedUnit()
    await _tester(hass, mock_entry, unit)
    switch = history.eid(4, "auto")
    assert hass.states.get(switch).state == "off"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True
    )

    response = await hass.services.async_call(
        DOMAIN, "scan", {"slot_number": 4, "code": "VTC5-000001"},
        blocking=True, return_response=True,
    )
    assert response["action"] == "slot configured and test started", response
    assert [s.index for s in unit.slots if s.state.is_active] == [3]


async def test_next_gives_every_slot_its_own_number(hass, history, mock_entry) -> None:
    coordinator = await _tester(hass, mock_entry, SimulatedUnit())

    async def call(service: str, **data) -> dict:
        return await hass.services.async_call(
            DOMAIN, service, data, blocking=True, return_response=True
        )

    with pytest.raises(HomeAssistantError, match="no number to go on"):
        await call("scan_next", slot_number=1)

    await call("scan", slot_number=1, code="VTC5-020025")
    given = await asyncio.gather(*(call("scan_next", slot_number=n) for n in (2, 3, 4)))
    assert sorted(r["code"] for r in given) == [
        "VTC5-020026", "VTC5-020027", "VTC5-020028",
    ]
    assert {r["code"] for r in given} == {
        coordinator.assignments.data.code_for(n) for n in (1, 2, 3)
    }


async def test_a_scrapped_cell_is_not_started_by_a_scan(
    hass, history, mock_entry, hass_client
) -> None:
    from tests.test_history_store import add_run

    unit = SimulatedUnit()
    await _tester(hass, mock_entry, unit)
    add_run(history.store, "VTC5-000001", "discharge", 1000)
    client = await hass_client()
    api = "/api/lion_lvrt/cells/"
    cell = {"serials": ["VTC5-000001"]}
    assert (await client.post(api + "scrap", json=cell)).status == 200
    assert (await client.post(api + "burn", json=cell)).status == 404
    assert (
        await client.post(api + "scrap", json={"serials": ["VTC5-000404"]})
    ).status == 400

    history.auto[1] = True

    async def scan() -> dict:
        return await hass.services.async_call(
            DOMAIN, "scan", {"slot_number": 1, "code": "VTC5-000001"},
            blocking=True, return_response=True,
        )

    response = await scan()
    assert "was scrapped on" in response["warnings"][0]
    assert not any(s.state.is_active for s in unit.slots)

    assert (await client.post(api + "restore", json=cell)).status == 200
    assert (await scan())["warnings"] == []
    assert unit.slots[0].state.is_active


async def test_a_command_without_a_tester_is_refused(hass, history) -> None:
    with pytest.raises(HomeAssistantError, match="not found"):
        await hass.services.async_call(
            DOMAIN, "command", {"slot_number": 1, "action": "start"}, blocking=True
        )


async def test_the_old_integration_keeps_this_one_off(hass) -> None:
    """Both would write every run into the same database."""
    from custom_components.lion_lvrt import history

    async def found(_hass):
        return {"bts_log": object()}

    with patch.object(history, "async_get_custom_components", found):
        # The tester itself still sets up.
        assert await async_setup_component(hass, DOMAIN, {"bts_log": None})
    assert history.DATA_HISTORY not in hass.data
    assert ir.async_get(hass).async_get_issue(DOMAIN, "bts_log_present")


# --- HTTP -------------------------------------------------------------------


async def test_a_label_sheet_opens_through_a_signed_path(
    hass, history, hass_client, hass_client_no_auth, hass_ws_client
) -> None:
    pytest.importorskip("reportlab")
    from tests.test_history_store import add_run

    add_run(history.store, "VTC5-000001", "charge", 1000)
    add_run(history.store, "VTC5-000001", "discharge", 2000)
    client = await hass_client()

    response = await client.get("/api/lion_lvrt/summaries")
    (cell,) = (await response.json())["cells"]
    assert (cell["serial"], cell["temp_rise_c"]) == ("VTC5-000001", 7.0)

    response = await client.post(
        "/api/lion_lvrt/labels", json={"serials": ["VTC5-000001"], "skip": 4}
    )
    assert response.status == 200
    path = f"/api/lion_lvrt/sheets/{(await response.json())['id']}"

    socket = await hass_ws_client(hass)
    await socket.send_json({"id": 1, "type": "auth/sign_path", "path": path})
    signed = (await socket.receive_json())["result"]["path"]

    browser_tab = await hass_client_no_auth()
    assert (await browser_tab.get(path)).status == 401
    response = await browser_tab.get(signed)
    assert response.status == 200
    assert response.content_type == "application/pdf"
    assert (await response.read()).startswith(b"%PDF")


async def test_labels_are_refused_for_a_cell_never_logged(
    hass, history, hass_client
) -> None:
    client = await hass_client()
    response = await client.post(
        "/api/lion_lvrt/labels", json={"serials": ["VTC5-999999"]}
    )
    assert response.status == 400
    assert "VTC5-999999" in (await response.json())["message"]


async def test_packs_are_planned_used_and_taken_apart(
    hass, history, hass_client
) -> None:
    pytest.importorskip("reportlab")
    from tests.test_history_store import add_run

    serials = [f"VTC5-{n:06d}" for n in range(1, 10)]
    for n, serial in enumerate(serials):
        add_run(history.store, serial, "discharge", 1000 * (n + 1), mah=2200 + 7 * n)
    client = await hass_client()
    api = "/api/lion_lvrt/"
    shape = {"parallel": 2, "series": 2}

    response = await client.post(
        api + "packs/plan", json={**shape, "count": 2, "serials": serials}
    )
    plan = await response.json()
    assert response.status == 200, plan
    assert len(plan["packs"]) == 2 and len(plan["unused"]) == 1
    assert (await (await client.get(api + "packs")).json())["packs"] == []

    packs = [
        {"name": f"Drill {n}", "blocks": [[c["serial"] for c in b["cells"]] for b in p["blocks"]]}
        for n, p in enumerate(plan["packs"], 1)
    ]
    response = await client.post(api + "packs", json={**shape, "packs": packs})
    made = (await response.json())["packs"]
    assert [p["serial"] for p in made] == ["PACK-0001", "PACK-0002"]
    assert [p["usable_mah"] for p in made] == [p["usable_mah"] for p in plan["packs"]]

    # The same cells again: a second click, or another browser.
    response = await client.post(api + "packs", json={**shape, "packs": packs})
    assert response.status == 400
    assert "already in PACK-0001" in (await response.json())["message"]

    response = await client.post(
        api + "pick_lists", json={"packs": ["PACK-0001", "PACK-0002"]}
    )
    sheet = await client.get(api + "sheets/" + (await response.json())["id"])
    assert (await sheet.read()).startswith(b"%PDF")

    response = await client.post(
        api + "pack_labels", json={"packs": ["PACK-0001", "PACK-0002"], "skip": 3}
    )
    drawn = await response.json()
    assert drawn["labels"] == 10  # 4 cells and the pack itself, twice
    sheet = await client.get(api + "sheets/" + drawn["id"])
    assert (await sheet.read()).startswith(b"%PDF")

    assert (
        await client.post(api + "packs/PACK-0001/rename", json={"name": "Saw"})
    ).status == 200
    assert (await client.post(api + "packs/PACK-0002/disband")).status == 200
    response = await client.post(api + "pack_labels", json={"packs": ["PACK-0002"]})
    assert response.status == 400
    cells = (await (await client.get(api + "summaries")).json())["cells"]
    assert {c["pack"]["name"] for c in cells if c["pack"]} == {"Saw"}
    assert sum(1 for c in cells if c["pack"]) == 4


async def test_the_api_answers_with_the_tester_off(hass, history, hass_client) -> None:
    from tests.test_history_store import add_run

    run = add_run(history.store, "VTC5-000001", "discharge", 1000)
    add_run(history.store, "VTC5-000002", "discharge", 2000)
    add_run(history.store, "VTC6-000001", "discharge", 3000)
    client = await hass_client()

    slot = await (await client.get("/api/lion_lvrt/slot/1")).json()
    assert slot["status"]["available"] is False
    assert slot["run"]["cell_type"] == "VTC6"
    assert slot["population"]["n"] == 0

    one = await (await client.get("/api/lion_lvrt/run?serial=VTC5-000001")).json()
    assert one["run"]["id"] == run["id"]
    assert [f["serial"] for f in one["population"]["finals"]] == ["VTC5-000002"]

    assert (await client.get("/api/lion_lvrt/slot/9")).status == 404
    assert (await client.get("/lion_lvrt_static/bts-cards.js")).status == 200
