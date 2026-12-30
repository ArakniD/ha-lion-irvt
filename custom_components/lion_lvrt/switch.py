"""Per-slot Auto start: scanning a cell into an idle slot starts its test."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import LionCoordinator
from .entity import LionSlotEntity
from .history import DATA_HISTORY, CycleHistory


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    history: CycleHistory | None = hass.data.get(DATA_HISTORY)
    if history is None:
        return  # nothing to scan into: see async_setup_history
    coordinator: LionCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        LionAutoStartSwitch(coordinator, slot, history)
        for slot in range(coordinator.device.slot_count)
    )


class LionAutoStartSwitch(LionSlotEntity, SwitchEntity, RestoreEntity):
    """Off until someone turns it on, then kept across a restart."""

    _attr_translation_key = "auto_start"

    def __init__(
        self, coordinator: LionCoordinator, slot: int, history: CycleHistory
    ) -> None:
        super().__init__(coordinator, slot, "auto_start")
        self._history = history

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self._history.auto[self.slot + 1] = last.state == "on"

    @property
    def available(self) -> bool:
        # A setting kept here, not a reading: it holds while the link is down.
        return True

    @property
    def is_on(self) -> bool:
        return self._history.auto.get(self.slot + 1, False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, on: bool) -> None:
        self._history.auto[self.slot + 1] = on
        self.async_write_ha_state()
