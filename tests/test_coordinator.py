"""MobiusCoordinator polls and commands, with only the BLE connection faked."""

import asyncio
import struct
import time
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mobius import protocol as p
from custom_components.mobius.const import CONF_PAN_ID, CONF_UNSUPPORTED, DOMAIN
from custom_components.mobius.coordinator import (
    ABORT_AFTER_CONNECT_FAILURES,
    UNAVAILABLE_AFTER_FAILURES,
    MobiusCoordinator,
)

from .fake_tank import MOD, PAN, device_attrs


async def test_poll_reads_every_device(coordinator, tank):
    data = await coordinator._async_update_data()
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B"}
    assert data.devices["SERIAL_A"].operation_mode == 34
    assert data.devices["SERIAL_A"].physical == {0: 2330}


def _physical(*values: int) -> list[bytes]:
    """PhysicalValues elements from index 0, as the fake tank answers them."""
    return [struct.pack("<i", v) for v in values]


async def test_a_no_reading_code_keeps_the_previous_value(coordinator, tank):
    power = p.PhysicalValue.MOTOR_POWER
    tank.attrs["AA:AA"] = {p.Attr.PHYSICAL_VALUES: _physical(41, 45, 0, 0, 15, 2100)}
    coordinator.data = await coordinator._async_update_data()
    # like "MP40 - 2" during its nightly Nutrient Transport (docs/02): 65534 W, the rest of the read normal
    tank.attrs["AA:AA"] = {p.Attr.PHYSICAL_VALUES: _physical(42, 45, 0, 0, 65534, 1825)}
    coordinator.data = await coordinator._async_update_data()
    physical = coordinator.data.devices["SERIAL_A"].physical
    assert physical[power] == 15, "the previous motor power, so the energy total doesn't jump"
    assert physical[0] == 42 and physical[5] == 1825, "the other values are this read's"


async def test_a_no_reading_code_without_a_previous_value_is_left_out(coordinator, tank):
    tank.attrs["AA:AA"] = {p.Attr.PHYSICAL_VALUES: _physical(41, 65535)}
    data = await coordinator._async_update_data()
    assert data.devices["SERIAL_A"].physical == {0: 41}


async def test_an_unsupported_attribute_is_left_out_of_later_batches(coordinator, tank):
    # like the AI devices in issue #1: the batch is rejected because of one attribute
    connect = tank.connect

    async def without_mode(*args, **kw):
        dev = await connect(*args, **kw)
        del dev.attrs[p.Attr.OPERATION_MODE]
        return dev

    def asked_for_mode() -> int:
        return sum(
            p.Attr.OPERATION_MODE in {a for a, _i, _n in struct.iter_unpack("<HHH", f.payload)}
            for dev in tank.connections for f in dev.received if f.op == p.Op.GET_ATTR_V2
        )

    with patch(f"{MOD}.establish_connection", without_mode):
        data = await coordinator._async_update_data()
        # the first device's batch, then its one-by-one read; the second device (same model) is spared both
        assert asked_for_mode() == 2
        assert data.devices["SERIAL_A"].name and data.devices["SERIAL_B"].name
        assert data.devices["SERIAL_A"].operation_mode is None
        await coordinator._async_update_data()
    assert asked_for_mode() == 2, "later polls don't ask again"
    assert all(len([f for f in d.received if f.op == p.Op.GET_ATTR_V2]) <= 3 for d in tank.connections[2:]), (
        "one batch, PhysicalValues and the mesh list: no one-by-one reads"
    )

    # after a restart (a fresh coordinator on the same entry) the first poll doesn't ask either
    assert coordinator.config_entry.data[CONF_UNSUPPORTED] == {"42": [p.Attr.OPERATION_MODE]}
    restarted = MobiusCoordinator(coordinator.hass, coordinator.config_entry, PAN)
    with patch(f"{MOD}.establish_connection", without_mode):
        await restarted._async_update_data()
    assert asked_for_mode() == 2


async def test_device_keeps_last_reading_through_brief_failures(coordinator, tank):
    coordinator.data = await coordinator._async_update_data()
    tank.down.add("BB:BB")
    for _ in range(UNAVAILABLE_AFTER_FAILURES - 1):
        coordinator.data = await coordinator._async_update_data()
        assert "SERIAL_B" in coordinator.data.devices, "one bad connect must not hide the device"
    coordinator.data = await coordinator._async_update_data()
    assert "SERIAL_B" not in coordinator.data.devices
    tank.down.clear()
    coordinator.data = await coordinator._async_update_data()
    assert "SERIAL_B" in coordinator.data.devices


async def test_failed_disconnect_keeps_the_reading(coordinator, tank):
    tank.disconnect_error = True
    data = await coordinator._async_update_data()
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B"}


def _first(dev, *ops: int) -> int:
    """Index of the first frame the device received with one of `ops`."""
    return next(i for i, f in enumerate(dev.received) if f.op in ops)


SETS = (p.Op.SET_ATTR_V1, p.Op.SET_ATTR_V2)
GETS = (p.Op.GET_ATTR_V1, p.Op.GET_ATTR_V2)


async def test_command_goes_out_over_the_polls_connection(coordinator, tank):
    coordinator.data = await coordinator._async_update_data()  # the tank group is known
    tank.attempts.clear()
    tank.connections.clear()
    # the next poll is still connecting to the bridge (B) when the button is pressed
    tank.gate["BB:BB"] = asyncio.Event()
    poll = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    with patch.object(coordinator, "async_request_refresh"):
        command = asyncio.create_task(_feed(coordinator))
        await asyncio.sleep(0)
        tank.gate["BB:BB"].set()
        await asyncio.gather(poll, command)
    assert tank.attempts == ["BB:BB", "AA:AA"], "no connection of its own"
    bridge = tank.connections[0]
    assert _first(bridge, *SETS) < _first(bridge, *GETS), "before the bridge's own read"


async def test_command_waits_for_at_most_one_device_read(coordinator, tank):
    read_device = coordinator._read_device
    reading = asyncio.Event()
    release = asyncio.Event()

    async def slow_first_read(client, *args, **kw):
        state = await read_device(client, *args, **kw)
        if not reading.is_set():  # the bridge's own read
            reading.set()
            await release.wait()
        return state

    with (
        patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_A", "SERIAL_V"})),
        patch.object(coordinator, "_read_device", slow_first_read),
        patch.object(coordinator, "async_request_refresh"),
    ):
        poll = asyncio.create_task(coordinator._async_update_data())
        await reading.wait()
        command = asyncio.create_task(_feed(coordinator))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(poll, command)
    assert tank.attempts == ["BB:BB"]
    bridge = tank.connections[0]
    assert _first(bridge, *GETS) < _first(bridge, *SETS) < _first(bridge, p.Op.COAP_REQUEST), (
        "after the bridge's read, before the first relayed one"
    )


async def test_command_follows_the_poll_to_its_next_connection(coordinator, tank):
    # the poll's bridge (B) fails to connect while the command waits for it; the poll moves on to A
    tank.down.add("BB:BB")
    tank.gate["BB:BB"] = asyncio.Event()
    poll = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    with patch.object(coordinator, "async_request_refresh"):
        command = asyncio.create_task(_feed(coordinator))
        await asyncio.sleep(0)
        tank.gate["BB:BB"].set()
        await asyncio.gather(poll, command)
    # B, then A (the command and A's read in one connection), then the poll's direct retry of B
    assert tank.attempts == ["BB:BB", "AA:AA", "BB:BB"]
    assert tank.log == [("AA:AA", "command")]


async def test_command_does_not_wait_for_the_refresh(coordinator, tank):
    never = asyncio.Event()

    async def slow_refresh():
        await never.wait()

    with patch.object(coordinator, "async_request_refresh", slow_refresh):
        before = time.monotonic()
        acked_at = await asyncio.wait_for(_feed(coordinator), 1)
    assert before <= acked_at <= time.monotonic()
    never.set()


async def test_connects_once_per_attempt(coordinator, tank):
    calls = []

    async def counting(cls, dev, name, **kw):
        calls.append(kw.get("max_attempts"))
        return await tank.connect(cls, dev, name, **kw)

    with patch(f"{MOD}.establish_connection", counting):
        await coordinator._async_update_data()
    assert calls and all(n == 1 for n in calls), "a dead device must not cost two 20 s attempts"


async def test_device_missing_from_scan_keeps_last_reading(coordinator, tank):
    coordinator.data = await coordinator._async_update_data()
    gone = tank.seen.pop("SERIAL_B")
    for _ in range(UNAVAILABLE_AFTER_FAILURES - 1):
        coordinator.data = await coordinator._async_update_data()
        assert "SERIAL_B" in coordinator.data.devices, "a device that skips one scan must not vanish"
    coordinator.data = await coordinator._async_update_data()
    assert "SERIAL_B" not in coordinator.data.devices
    tank.seen["SERIAL_B"] = gone


def _info(address: str, manufacturer_data: dict[int, bytes]):
    return SimpleNamespace(
        address=address, name="MOBIUS", rssi=-70, time=time.monotonic(),
        manufacturer_data=manufacturer_data, service_uuids=[p.SERVICE_UUID],
    )


def _scan_response(model: int, serial: str, pan: int) -> dict[int, bytes]:
    raw = (
        bytes([2, 0x02]) + struct.pack("<H", model) + b"\x00" + struct.pack("<iH", 0, pan)
        + serial.encode().ljust(17, b"\x00")
    )
    return {int.from_bytes(raw[:2], "little"): raw[2:]}


async def test_device_map_survives_restart(hass):
    """Scan responses only come with active scans; after a restart passive adverts must be enough."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_PAN_ID: PAN}, unique_id="405f")
    entry.add_to_hass(hass)
    active = [_info("AA:AA", _scan_response(42, "0000000TESTSN1", PAN))]
    with patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: active):
        assert set(MobiusCoordinator(hass, entry, PAN).advertised()) == {"0000000TESTSN1"}

    passive = [_info("AA:AA", {})]
    with patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: passive):
        seen = MobiusCoordinator(hass, entry, PAN).advertised()  # a fresh coordinator = after restart
    assert set(seen) == {"0000000TESTSN1"}
    assert seen["0000000TESTSN1"][1].model_id == 42


def _add_device(tank, serial: str, addr: str, rssi: int) -> None:
    tank.seen[serial] = (SimpleNamespace(address=addr, rssi=rssi), p.Advert(42, serial, PAN, False))


def _feed(coordinator):
    return coordinator.async_tank_command("feed", lambda c, g: c.start_scene(p.SceneId.FEED_MODE, g))


async def test_poll_stops_when_the_radio_path_is_down(coordinator, tank):
    _add_device(tank, "SERIAL_C", "CC:CC", -80)
    coordinator.data = await coordinator._async_update_data()
    tank.down.update({"AA:AA", "BB:BB", "CC:CC"})  # e.g. the proxy can't connect to anything
    coordinator.data = await coordinator._async_update_data()
    assert len(tank.attempts) == 3 + ABORT_AFTER_CONNECT_FAILURES, "each dead connect costs ~40 s"
    assert set(coordinator.data.devices) == {"SERIAL_A", "SERIAL_B", "SERIAL_C"}, "skipped devices keep their reading"


async def test_poll_after_an_aborted_poll_still_tries_once(coordinator, tank):
    tank.down.update({"AA:AA", "BB:BB"})
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    tank.attempts.clear()
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert len(tank.attempts) == 1
    tank.down.clear()  # the proxy is back
    tank.attempts.clear()
    data = await coordinator._async_update_data()
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B"}


async def test_command_tries_once_when_the_radio_path_is_down(coordinator, tank):
    tank.down.update({"AA:AA", "BB:BB"})
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    tank.attempts.clear()
    with pytest.raises(HomeAssistantError):
        await _feed(coordinator)
    assert len(tank.attempts) == 1


async def test_command_tries_the_next_device_when_one_is_down(coordinator, tank):
    tank.down.add("BB:BB")  # the strongest device
    with patch.object(coordinator, "async_request_refresh"):
        await _feed(coordinator)
    assert tank.attempts == ["BB:BB", "AA:AA"]
    assert tank.log == [("AA:AA", "command")]


async def test_poll_cannot_slip_in_between_command_attempts(coordinator, tank):
    tank.down.add("BB:BB")
    tank.gate["BB:BB"] = asyncio.Event()
    with patch.object(coordinator, "async_request_refresh"):
        command = asyncio.create_task(_feed(coordinator))
        await asyncio.sleep(0)
        poll = asyncio.create_task(coordinator._async_update_data())
        await asyncio.sleep(0)
        tank.gate["BB:BB"].set()
        await asyncio.gather(command, poll)
    assert tank.attempts[:2] == ["BB:BB", "AA:AA"]
    assert tank.log[0] == ("AA:AA", "command"), "the poll must not read between the command's attempts"


async def test_opcodes_are_asked_once_per_device(coordinator, tank):
    await coordinator._async_update_data()
    tank.connections.clear()
    await coordinator._async_update_data()
    sent = [f.op for dev in tank.connections for f in dev.received]
    assert p.Op.GET_OPCODES not in sent
    assert p.Op.GET_ATTR_V2 in sent, "the cached opcodes still select the 2-byte variants"


async def test_active_scans_only_for_this_tank(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_PAN_ID: PAN}, unique_id="405f")
    entry.add_to_hass(hass)
    infos = [
        _info("AA:AA", _scan_response(42, "0000000TESTSN1", PAN)),
        _info("BB:BB", {}),  # not identified yet
        _info("CC:CC", _scan_response(42, "0000000TESTSN2", 0x1234)),  # a neighbour's tank
    ]
    registered: dict[str, list] = {}

    def register(_hass, cb, matcher, _mode):
        registered[matcher["address"]] = [cb, False]
        return lambda: registered[matcher["address"]].__setitem__(1, True)

    with (
        patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: infos),
        patch(f"{MOD}.bluetooth.async_register_callback", register),
    ):
        coordinator = MobiusCoordinator(hass, entry, PAN)
        coordinator._track_addresses()
        assert set(registered) == {"AA:AA", "BB:BB"}
        cb, _ = registered["BB:BB"]
        cb(_info("BB:BB", _scan_response(42, "0000000TESTSN3", 0x1234)), None)  # BB turns out to be a neighbour's
        assert registered["BB:BB"][1], "its active scan is dropped"
        assert not registered["AA:AA"][1]


PREFIX = bytes.fromhex("fd00000000000001")


def _iid(n: int) -> bytes:
    return bytes([n]) * 8


def _mesh_tank(tank, relays: set[str]):
    """B (the strongest) bridges to the mesh: A, B itself and a Vectra no proxy hears.

    `relays` are the serials B's relay answers for.
    """
    members = {"SERIAL_A": (1, 42), "SERIAL_B": (2, 42), "SERIAL_V": (3, 149)}
    entries = [_iid(n) + bytes(4) + struct.pack("<H", model) + serial.encode().ljust(14, b"\x00")
               for serial, (n, model) in members.items()] + [bytes(28)]
    connect = tank.connect

    async def bridge_connect(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        own_n = members["SERIAL_A" if ble_device.address == "AA:AA" else "SERIAL_B"][0]
        dev.attrs[p.Attr.MESH_LOCAL_ADDRESSES] = PREFIX + _iid(own_n)
        dev.attrs[p.Attr.NETWORKED_THREAD_DEVICES] = entries
        dev.mesh = {PREFIX + _iid(members[s][0]): device_attrs(s.encode()) for s in relays}
        return dev

    return bridge_connect


async def test_poll_reads_the_tank_through_one_connection(coordinator, tank):
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_A", "SERIAL_V"})):
        data = await coordinator._async_update_data()
    assert tank.attempts == ["BB:BB"], "one connection for the whole tank"
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B", "SERIAL_V"}, "the mesh reaches the Vectra no proxy hears"
    assert coordinator.known["SERIAL_V"].model_id == 149
    assert data.devices["SERIAL_V"].physical == {0: 2330}


async def test_bridge_is_read_directly_not_through_its_own_relay(coordinator, tank):
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_A", "SERIAL_V"})):
        await coordinator._async_update_data()
    bridge = tank.connections[0]
    relayed_to = {bytes(f.payload[:16][::-1]) for f in bridge.received if f.op == p.Op.COAP_REQUEST}
    assert relayed_to == {PREFIX + _iid(1), PREFIX + _iid(3)}, "A and the Vectra, never B itself (no answer)"


async def test_relay_failure_falls_back_to_a_direct_connection(coordinator, tank, monkeypatch):
    monkeypatch.setattr("custom_components.mobius.client.COAP_TIMEOUT", 0.01)
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_V"})):  # A's relay is silent
        data = await coordinator._async_update_data()
    assert tank.attempts == ["BB:BB", "AA:AA"]
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B", "SERIAL_V"}


async def test_next_strongest_device_bridges_when_the_first_is_down(coordinator, tank):
    tank.down.add("BB:BB")
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_B", "SERIAL_V"})):
        data = await coordinator._async_update_data()
    assert tank.attempts == ["BB:BB", "AA:AA"]
    assert set(data.devices) == {"SERIAL_A", "SERIAL_B", "SERIAL_V"}, "B is still read, through A's relay"


def test_mesh_requests_fail_fast():
    from custom_components.mobius import client
    assert client.COAP_TIMEOUT <= 5, "relayed reads answer in ~0.5 s; a dead device must not stall a poll"


async def test_lights_report_their_channel_intensities(coordinator, tank):
    connect = tank.connect

    async def with_a_light(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        if ble_device.address == "AA:AA":
            dev.attrs[p.Attr.PRIMITIVE_TYPE] = b"\x01"  # VisualV1
            dev.attrs[p.Attr.INTENSITY] = [struct.pack("<H", 770)]  # one channel at element index 0 in the fake
        return dev

    with patch(f"{MOD}.establish_connection", with_a_light):
        data = await coordinator._async_update_data()
    assert data.devices["SERIAL_A"].intensity == {0: 770}
    assert data.devices["SERIAL_B"].intensity == {}
    pump = next(d for d in tank.connections if p.Attr.INTENSITY not in d.attrs)
    asked = {struct.unpack_from("<H", f.payload)[0] for f in pump.received if f.op == p.Op.GET_ATTR_V2}
    assert p.Attr.INTENSITY not in asked, "pumps reject Intensity; asking would cost a failed request"


def _as_light(tank, serial: str) -> None:
    info, adv = tank.seen[serial]
    tank.seen[serial] = (info, p.Advert(195, adv.serial, PAN, False))


async def test_a_pump_bridges_before_a_slightly_stronger_light(coordinator, tank):
    _as_light(tank, "SERIAL_B")  # B (-60) is a light, A (-70) a pump
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_B", "SERIAL_V"})):
        await coordinator._async_update_data()
    assert tank.attempts == ["AA:AA"], "a light read directly reports mode 50, so the pump bridges"


async def test_a_light_bridges_when_no_pump_is_close(coordinator, tank):
    _as_light(tank, "SERIAL_B")
    _add_device(tank, "SERIAL_A", "AA:AA", -80)
    with patch(f"{MOD}.establish_connection", _mesh_tank(tank, {"SERIAL_A", "SERIAL_V"})):
        await coordinator._async_update_data()
    assert tank.attempts == ["BB:BB"]


async def test_a_bridging_light_keeps_its_mesh_mode(coordinator, tank):
    _as_light(tank, "SERIAL_B")
    tank.down.add("AA:AA")  # only the light can bridge
    connect = tank.connect

    async def light_reports_50(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        dev.attrs[p.Attr.OPERATION_MODE] = struct.pack("<H", 50)
        return dev

    with patch(f"{MOD}.establish_connection", light_reports_50):
        data = await coordinator._async_update_data()
        assert data.devices["SERIAL_B"].operation_mode is None, "50 is not a mode; unknown until read via the mesh"
        data.devices["SERIAL_B"].operation_mode = 2  # as a mesh read reports it
        coordinator.data = data
        data = await coordinator._async_update_data()
    assert data.devices["SERIAL_B"].operation_mode == 2


async def test_kept_reading_does_not_decide_the_tank_scene(coordinator, tank):
    tank.attrs["BB:BB"] = {p.Attr.CURRENT_SCENE: struct.pack("<HH", p.SceneId.FEED_MODE, 0),
                           p.Attr.SCENE_TIMER: struct.pack("<H", 500)}
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.data.scene.name == "feed_mode"
    # Feed mode ended, but B can't be read: its kept reading still says feed mode
    tank.down.add("BB:BB")
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.data.devices["SERIAL_B"].kept
    assert not coordinator.data.devices["SERIAL_A"].kept
    assert coordinator.data.scene.name == "none"


async def test_command_without_a_tank_group_is_not_sent(coordinator, tank):
    no_group = {p.Attr.GROUP_BITMAP: struct.pack("<Q", 0b1)}
    tank.attrs = {"AA:AA": no_group, "BB:BB": no_group}
    with pytest.raises(HomeAssistantError, match="tank group"):
        await _feed(coordinator)
    sets = [f for d in tank.connections for f in d.received if f.op in (p.Op.SET_ATTR_V1, p.Op.SET_ATTR_V2)]
    assert sets == [], "a Set without a group reaches only the connected device"


def _garbled_mesh_tank(tank, listed: str, reports: str):
    """B bridges to a Vectra the mesh list names `listed`; the Vectra itself says it's `reports`."""
    entries = [
        _iid(2) + bytes(4) + struct.pack("<H", 42) + b"SERIAL_B".ljust(14, b"\x00"),
        _iid(3) + bytes(4) + struct.pack("<H", 149) + listed.encode().ljust(14, b"\x00"),
    ]
    connect = tank.connect

    async def bridge_connect(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        dev.attrs[p.Attr.MESH_LOCAL_ADDRESSES] = PREFIX + _iid(2)
        dev.attrs[p.Attr.NETWORKED_THREAD_DEVICES] = entries
        dev.mesh = {PREFIX + _iid(3): device_attrs(b"Vectra", reports.encode())}
        return dev

    return bridge_connect


async def test_a_reading_goes_to_the_device_that_answered(coordinator, tank):
    tank.seen.pop("SERIAL_A")
    coordinator.known["SERIAL_V"] = p.Advert(149, "SERIAL_V", PAN, False)  # from an earlier poll
    # a garbled mesh entry that's still printable, so the serial check lets it through
    with patch(f"{MOD}.establish_connection", _garbled_mesh_tank(tank, "SERIAL_Vy", "SERIAL_V")):
        data = await coordinator._async_update_data()
    assert set(data.devices) == {"SERIAL_B", "SERIAL_V"}, "no new device for the garbled entry"
    assert data.devices["SERIAL_V"].serial == "SERIAL_V"
    assert data.devices["SERIAL_V"].name == "Vectra"
    assert "SERIAL_Vy" not in coordinator.known


async def test_an_unknown_reported_serial_changes_nothing(coordinator, tank):
    tank.seen.pop("SERIAL_A")
    # some devices may write their serial differently in places (AI): keep the list's
    with patch(f"{MOD}.establish_connection", _garbled_mesh_tank(tank, "SERIAL_V", "0123456789012")):
        data = await coordinator._async_update_data()
    assert set(data.devices) == {"SERIAL_B", "SERIAL_V"}
    assert coordinator.known["SERIAL_V"].model_id == 149


async def test_a_command_queued_on_a_poll_that_cant_connect_says_so(coordinator, tank):
    tank.down.update({"AA:AA", "BB:BB"})
    tank.gate["BB:BB"] = asyncio.Event()
    poll = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    command = asyncio.create_task(_feed(coordinator))  # waits for the poll's connection
    await asyncio.sleep(0)
    tank.gate["BB:BB"].set()
    with pytest.raises(UpdateFailed):
        await poll
    # not "the connection closed before the command was sent": no connection was ever open
    with pytest.raises(
        HomeAssistantError,
        match=r"^Couldn't feed: no device of the tank can be connected to right now \(couldn't connect to (AA|BB):",
    ):
        await command


async def test_a_command_that_cant_connect_says_so(coordinator, tank):
    async def timing_out(*_a, **_k):
        raise TimeoutError

    with (
        patch(f"{MOD}.establish_connection", timing_out),
        pytest.raises(HomeAssistantError, match=r"^Couldn't feed: couldn't connect to AA:AA: timed out$"),
    ):
        await _feed(coordinator)
