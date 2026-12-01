from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mobius.const import CONF_PAN_ID, DOMAIN
from custom_components.mobius.coordinator import MobiusCoordinator

from .fake_tank import MOD, PAN, Tank

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def tank(hass):
    """The fake tank, wired in where the coordinator finds and connects to devices."""
    t = Tank()
    with (
        patch(f"{MOD}.MobiusCoordinator.advertised", lambda _self: dict(t.seen)),
        patch(f"{MOD}.establish_connection", t.connect),
        patch(f"{MOD}.bluetooth.async_ble_device_from_address", lambda _h, addr, **_k: SimpleNamespace(address=addr)),
        patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: []),
    ):
        yield t


@pytest.fixture
def coordinator(hass, tank):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_PAN_ID: PAN}, unique_id="405f")
    entry.add_to_hass(hass)
    return MobiusCoordinator(hass, entry, PAN)
