"""The cycle database: which runs are compared, and what goes on a label.

No Home Assistant here. The rules under test are the ones an operator acts
on - a cell is kept or thrown away against others of its own type, and the
figures on its label are the last ones anybody sees.
"""

from __future__ import annotations

import pytest

from custom_components.lion_lvrt.history_store import BtsStore, parse_code


@pytest.fixture
def store(tmp_path):
    db = BtsStore(str(tmp_path / "bts_log.db"))
    yield db
    db.close()


def add_run(
    store: BtsStore,
    serial: str,
    direction: str,
    started: float,
    *,
    mah: float = 2300.0,
    amps: float = 7.8,
    phase: str | None = None,
    outcome: str = "phase",
    temps: tuple[float, ...] = (26.0, 26.0, 26.0, 30.0, 33.0, 31.0),
    cell_type: str | None = None,
) -> dict:
    run = store.open_run(
        started=started,
        slot=1,
        direction=direction,
        serial=serial,
        cell_type=parse_code(serial)[1] if cell_type is None else cell_type,
        phase=direction if phase is None else phase,
    )
    store.add_samples(
        [
            (run["id"], started + 100 * k, 100.0 * k, 3.7, amps, mah / 10, None, temp)
            for k, temp in enumerate(temps)
        ]
    )
    store.update_run(
        run["id"], ended=started + 600, outcome=outcome, mah=mah, mwh=mah * 3.5,
        active_s=600.0, current_a=amps, t_max=max(temps),
    )
    return store.get_run(run["id"])


# --- the comparison band ----------------------------------------------------


def test_only_cells_of_the_same_type_are_compared(store) -> None:
    """At 7.8 A and 8.0 A these are all inside the current tolerance."""
    mine = add_run(store, "VTC5-000001", "discharge", 1000)
    add_run(store, "VTC5-000002", "discharge", 2000)
    add_run(store, "VTC5A-000001", "discharge", 3000)
    add_run(store, "VTC6-000001", "discharge", 4000, amps=8.0)
    add_run(store, "25R-000001", "discharge", 5000, amps=8.0)

    band = store.population("VTC5", "discharge", 7.8, exclude_id=mine["id"])
    assert band["cell_type"] == "VTC5"
    assert [f["serial"] for f in band["finals"]] == ["VTC5-000002"]


def test_an_unknown_type_is_compared_with_nothing(store) -> None:
    add_run(store, "", "discharge", 1000, cell_type="")
    add_run(store, "", "discharge", 2000, cell_type="")
    assert store.population("", "discharge", 7.8)["n"] == 0


# --- label figures ----------------------------------------------------------


def test_label_figures_come_from_the_newest_full_discharge(store) -> None:
    add_run(store, "VTC5-000001", "charge", 1000, amps=2.6)
    add_run(store, "VTC5-000001", "discharge", 2000, mah=2251.0)
    add_run(store, "VTC5-000001", "discharge", 3000, mah=310.0, outcome="aborted")

    (cell,) = store.cell_summaries()
    assert cell["mah"] == 2251.0
    assert cell["recorded"] == 2600


def test_the_ship_recharge_is_not_the_charge_that_is_reported(store) -> None:
    """It starts on a cell still hot from the discharge and only cools."""
    add_run(store, "VTC5-000001", "charge", 1000, amps=2.6)
    add_run(store, "VTC5-000001", "discharge", 2000)
    add_run(
        store, "VTC5-000001", "charge", 3000, phase="recharge", outcome="complete",
        temps=(46.0, 45.0, 43.0, 41.0, 40.0),
    )

    (cell,) = store.cell_summaries()
    assert (cell["temp_start_c"], cell["temp_peak_c"]) == (26.0, 33.0)
    assert cell["temp_rise_c"] == 7.0
    assert cell["temp_note"] == ""


def test_a_charge_that_reads_low_says_so(store) -> None:
    add_run(store, "VTC5-000001", "charge", 1000, mah=298.0)
    add_run(store, "VTC5-000001", "discharge", 2000)
    add_run(store, "VTC5-000002", "charge", 1000, temps=(35.0, 35.0, 35.0, 34.0))
    add_run(store, "VTC5-000002", "discharge", 2000)

    notes = {c["serial"]: c["temp_note"] for c in store.cell_summaries()}
    assert notes == {"VTC5-000001": "part_charge", "VTC5-000002": "warm_start"}


def test_a_clean_charge_is_preferred_to_a_newer_partial_one(store) -> None:
    add_run(store, "VTC5-000001", "charge", 1000)
    add_run(store, "VTC5-000001", "charge", 2000, mah=200.0, temps=(26.0, 26.0, 27.0))
    add_run(store, "VTC5-000001", "discharge", 3000)

    (cell,) = store.cell_summaries()
    assert cell["temp_rise_c"] == 7.0
    assert cell["temp_note"] == ""


def test_one_bad_first_reading_does_not_set_the_start_temperature(store) -> None:
    add_run(store, "VTC5-000001", "charge", 1000, temps=(0.0, 26.0, 26.0, 26.0, 33.0))
    add_run(store, "VTC5-000001", "discharge", 2000)
    (cell,) = store.cell_summaries()
    assert cell["temp_start_c"] == 26.0


def test_a_cell_never_fully_discharged_has_no_capacity(store) -> None:
    add_run(store, "VTC5-000001", "charge", 1000, outcome="aborted")
    (cell,) = store.cell_summaries()
    assert cell["mah"] is None
    assert cell["recorded"] == 1600
