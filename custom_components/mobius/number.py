# SPDX-License-Identifier: AGPL-3.0-or-later
"""The tank's override sliders and how long an override lasts (the app's Live Demo, docs/02)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MAX_OVERRIDE_MINUTES
from .entity import MobiusConfigEntry, MobiusRuntimeData, MobiusTankEntity

# override kind -> (entity key, icon)
OVERRIDES = {
    "pumps": ("pump_override", "mdi:fan"),
    "lights": ("light_override", "mdi:brightness-6"),
}


async def async_setup_entry(hass: HomeAssistant, entry: MobiusConfigEntry, async_add_entities: AddEntitiesCallback):
    data = entry.runtime_data
    async_add_entities([*(OverrideLevel(data, kind) for kind in OVERRIDES), OverrideDuration(data)])


class OverrideLevel(MobiusTankEntity, NumberEntity):
    """Pump speed or light brightness of the running override; unknown when none runs.

    Setting it starts an override for the tank's override duration, or changes the running one.
    """

    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, data: MobiusRuntimeData, kind: str) -> None:
        key, self._attr_icon = OVERRIDES[kind]
        super().__init__(data, key)
        self._kind = kind

    @property
    def available(self) -> bool:
        # commands go through whichever device is in range, not the last poll
        return True

    @property
    def native_value(self) -> float | None:
        o = self.coordinator.override(self._kind)
        return o.level if o else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        o = self.coordinator.override(self._kind)
        return {"ends": o.ends.isoformat() if o else None}

    async def async_set_native_value(self, value: float) -> None:
        if self._kind == "pumps":
            # a running override keeps its program, which an action may have chosen
            o = self.coordinator.override("pumps")
            mode = o.mode if o and o.mode else self.coordinator.pump_override_mode
            await self.coordinator.async_override_pumps(mode, value)
        else:
            await self.coordinator.async_override_lights(value)


class OverrideDuration(MobiusTankEntity, RestoreNumber):
    """How long an override started from the sliders lasts; the actions take their own."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-outline"
    _attr_native_min_value = 1
    _attr_native_max_value = MAX_OVERRIDE_MINUTES
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, data: MobiusRuntimeData) -> None:
        super().__init__(data, "override_duration")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            minutes = min(max(last.native_value, self.native_min_value), self.native_max_value)
            self.coordinator.override_duration = timedelta(minutes=minutes)

    @property
    def native_value(self) -> float:
        return self.coordinator.override_duration.total_seconds() / 60

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.override_duration = timedelta(minutes=value)
        self.async_write_ha_state()
