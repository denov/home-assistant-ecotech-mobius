# SPDX-License-Identifier: AGPL-3.0-or-later
"""Actions: override the pumps or lights for a while, and resume the schedule (docs/03)."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
import homeassistant.helpers.config_validation as cv
import voluptuous as vol

from .const import CHANNELS, DOMAIN, MAX_OVERRIDE_MINUTES, PUMP_OVERRIDE_MODES
from .coordinator import MobiusCoordinator

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DURATION = "duration"

PERCENT = vol.All(vol.Coerce(float), vol.Range(min=0, max=100))
DURATION = vol.All(
    cv.positive_time_period,
    vol.Range(min=timedelta(seconds=1), max=timedelta(minutes=MAX_OVERRIDE_MINUTES)),
)
BASE = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}
CHANNEL_IDS = {name: ch for ch, name in CHANNELS.items()}

OVERRIDE_PUMPS = vol.Schema(
    {
        **BASE,
        vol.Required("speed"): PERCENT,
        vol.Optional("mode", default="constant_speed"): vol.In(list(PUMP_OVERRIDE_MODES)),
        vol.Optional(ATTR_DURATION): DURATION,
    }
)
OVERRIDE_LIGHTS = vol.Schema(
    {
        **BASE,
        vol.Optional("brightness", default=100): PERCENT,
        vol.Optional("colours"): vol.Schema({vol.In(list(CHANNEL_IDS)): PERCENT}),
        vol.Optional(ATTR_DURATION): DURATION,
    }
)
RESUME = vol.Schema({**BASE, vol.Optional("what", default="all"): vol.In(["all", "pumps", "lights"])})


def async_setup_services(hass: HomeAssistant) -> None:
    async def override_pumps(call: ServiceCall) -> None:
        d = call.data
        await _coordinator(hass, call).async_override_pumps(d["mode"], d["speed"], d.get(ATTR_DURATION))

    async def override_lights(call: ServiceCall) -> None:
        d = call.data
        colours = {CHANNEL_IDS[name]: pct for name, pct in d["colours"].items()} if "colours" in d else None
        await _coordinator(hass, call).async_override_lights(d["brightness"], d.get(ATTR_DURATION), colours)

    async def resume(call: ServiceCall) -> None:
        await _coordinator(hass, call).async_resume(call.data["what"])

    hass.services.async_register(DOMAIN, "override_pumps", override_pumps, OVERRIDE_PUMPS)
    hass.services.async_register(DOMAIN, "override_lights", override_lights, OVERRIDE_LIGHTS)
    hass.services.async_register(DOMAIN, "resume_schedule", resume, RESUME)


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> MobiusCoordinator:
    """The tank the call names, or the only one set up."""
    loaded = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        loaded = [e for e in loaded if e.entry_id == entry_id]
        if not loaded:
            raise ServiceValidationError(f"No loaded Mobius tank with config entry {entry_id}")
    elif len(loaded) != 1:
        raise ServiceValidationError(
            "Choose the tank: more than one is set up" if loaded else "No Mobius tank is set up"
        )
    return loaded[0].runtime_data.coordinator
