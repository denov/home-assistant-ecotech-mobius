"""Integration setup helpers."""

from types import SimpleNamespace

from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mobius import async_remove_config_entry_device, protocol as p, remove_garbled_devices
from custom_components.mobius.const import DOMAIN
from custom_components.mobius.coordinator import DeviceState, TankData


def _entry(serials: list[str]):
    devices = {s: DeviceState(s, "", p.Advert(42, s, 0x405F, False)) for s in serials}
    coordinator = SimpleNamespace(data=TankData(devices))
    return SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coordinator, tank_id="tank_405f"))


async def test_only_devices_that_left_the_tank_can_be_removed(hass):
    entry = _entry(["0000000TESTSN1"])
    gone = SimpleNamespace(identifiers={(DOMAIN, "0000000TESTSN2")})
    present = SimpleNamespace(identifiers={(DOMAIN, "0000000TESTSN1")})
    tank = SimpleNamespace(identifiers={(DOMAIN, "tank_405f")})
    assert await async_remove_config_entry_device(hass, entry, gone)
    assert not await async_remove_config_entry_device(hass, entry, present)
    assert not await async_remove_config_entry_device(hass, entry, tank)


async def test_devices_with_garbled_serials_are_removed(hass):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    reg = dr.async_get(hass)
    serials = ["tank_405f", "9U450030A5RWD9", "9U45003y\x12U\ufffdWD9", "2Z9G757BFER1FF"]  # as on a tank
    for serial in serials:
        reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)})
    remove_garbled_devices(hass, entry)
    left = {i for d in dr.async_entries_for_config_entry(reg, entry.entry_id) for _d, i in d.identifiers}
    assert left == {"tank_405f", "9U450030A5RWD9", "2Z9G757BFER1FF"}
