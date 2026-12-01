# SPDX-License-Identifier: AGPL-3.0-or-later
"""The program the pump override slider runs (the app's Live Demo, docs/02)."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import PUMP_OVERRIDE_MODES
from .entity import MobiusConfigEntry, MobiusRuntimeData, MobiusTankEntity


async def async_setup_entry(hass: HomeAssistant, entry: MobiusConfigEntry, async_add_entities: AddEntitiesCallback):
    async_add_entities([PumpOverrideMode(entry.runtime_data)])


class PumpOverrideMode(MobiusTankEntity, SelectEntity, RestoreEntity):
    """The running pump override's program; changing it changes the running override too.

    With none running, the program the slider starts. That setting is what's restored after a
    restart, not the state: the state may be the program an action chose.
    """

    _attr_icon = "mdi:waves"
    _attr_options = list(PUMP_OVERRIDE_MODES)

    def __init__(self, data: MobiusRuntimeData) -> None:
        super().__init__(data, "pump_override_mode")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        if last is not None and (mode := last.as_dict().get("mode")) in PUMP_OVERRIDE_MODES:
            self.coordinator.pump_override_mode = mode

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return RestoredExtraData({"mode": self.coordinator.pump_override_mode})

    @property
    def current_option(self) -> str:
        o = self.coordinator.override("pumps")
        return o.mode if o and o.mode else self.coordinator.pump_override_mode

    async def async_select_option(self, option: str) -> None:
        if (o := self.coordinator.override("pumps")) is not None:
            # same speed, for the time it had left; if it fails, the setting stays as it was
            left = max(o.ends - dt_util.utcnow(), timedelta(seconds=1))
            await self.coordinator.async_override_pumps(option, o.level, left)
        self.coordinator.pump_override_mode = option
        self.async_write_ha_state()
