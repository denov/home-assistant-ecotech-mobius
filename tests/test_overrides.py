"""Pump and light overrides: the Mobius app's Live Demo, sent as one broadcast (docs/02, docs/03)."""

from datetime import timedelta
import json
from pathlib import Path
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
import voluptuous as vol

from custom_components.mobius import async_unload_entry, protocol as p
from custom_components.mobius.const import DOMAIN
from custom_components.mobius.coordinator import (
    DeviceState,
    MobiusCoordinator,
    Override,
    TankData,
    overrides_store_key,
)
from custom_components.mobius.number import OverrideLevel
from custom_components.mobius.select import PumpOverrideMode
from custom_components.mobius.services import async_setup_services

from .fake_tank import MOD, PAN

# the test tank's Radions (docs/02): SupportedColorChannels in the light's own order
RADION_CHANNELS = (19, 22, 16, 20, 23, 21, 18, 17, 32, 31, 1, 100, 101)
LIGHT_GROUP = 62
SETS = (p.Op.SET_ATTR_V1, p.Op.SET_ATTR_V2)


def light(serial: str, intensity: dict[int, int], state: int = p.OperationState.SCHEDULE) -> DeviceState:
    return DeviceState(
        serial, "", p.Advert(195, serial, PAN, False), primitive=p.PrimitiveType.VISUAL, group=2,
        light_group=LIGHT_GROUP, channels=RADION_CHANNELS, intensity=intensity, operation_state=state,
    )


def pump(serial: str) -> DeviceState:
    return DeviceState(serial, "", p.Advert(42, serial, PAN, False), primitive=p.PrimitiveType.VORTECH, group=2)


# the schedule at 12:50 on 2026-11-30: blues at 100 %, whites, green and red at 23.9 %; moonlight off
DAYTIME = {19: 239, 22: 239, 16: 239, 20: 239, 23: 1000, 21: 1000, 18: 1000, 17: 1000, 32: 0, 31: 0, 1: 0}


def sets(tank) -> list[tuple[int, list[tuple[int, list[bytes]]]]]:
    """Every Set the tank received: (group in rsv0, [(attr, elements)])."""
    out = []
    for dev in tank.connections:
        for f in dev.received:
            if f.op not in SETS:
                continue
            attrs, payload = [], f.payload
            while payload:
                attr, _idx, count, size = struct.unpack_from("<HHHH", payload)
                payload = payload[8:]
                attrs.append((attr, [payload[i * size:(i + 1) * size] for i in range(count)]))
                payload = payload[count * size:]
            out.append((f.rsv0 >> 2, attrs))
    return out


def feed(coordinator):
    return coordinator.async_tank_command("feed", lambda c, g: c.start_scene(p.SceneId.FEED_MODE, g))


def program_levels(scene: bytes) -> list[tuple[int, int]]:
    program = scene[24:]
    return [struct.unpack_from("<Bh", program, i) for i in range(0, len(program), 3)]


@pytest.fixture(autouse=True)
def quiet(request):
    """No refresh after commands, and no end-of-override timer left behind."""
    if "coordinator" not in request.fixturenames:
        yield
        return
    coordinator = request.getfixturevalue("coordinator")
    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        yield
    coordinator._end_overrides("pumps", "lights")


@pytest.fixture
def tank_with_lights(coordinator):
    coordinator.data = TankData({
        "PUMP_1": pump("PUMP_1"),
        "LIGHT_1": light("LIGHT_1", DAYTIME),
        "LIGHT_2": light("LIGHT_2", DAYTIME | {18: 800}),
    })
    return coordinator


# --- pumps ----------------------------------------------------------------------------


async def test_pump_override_is_one_tank_broadcast(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 50, timedelta(minutes=1))
    [(group, [(attr, [scene])])] = sets(tank)
    assert (group, attr) == (2, p.Attr.LIVE_DEMO_SCENE)
    # exactly what the 60 s test on 2026-11-30 sent
    assert scene.hex() == "0400000001003c000000000000000000000000000000000001f40100000000000000000000"
    o = coordinator.override("pumps")
    assert (o.level, o.mode) == (50, "constant_speed")
    assert timedelta(seconds=58) < o.ends - dt_util.utcnow() <= timedelta(seconds=60)


async def test_pump_override_uses_the_tanks_duration_by_default(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    coordinator.override_duration = timedelta(hours=3)
    await coordinator.async_override_pumps("reefcrest", 70)
    [(_g, [(_a, [scene])])] = sets(tank)
    assert struct.unpack_from("<H", scene, 6)[0] == 10800
    assert scene[24:27] == bytes([p.PumpMode.REEFCREST]) + struct.pack("<h", 700)


async def test_an_override_has_a_time_limit(coordinator, tank):
    with pytest.raises(HomeAssistantError, match="9 hours"):
        await coordinator.async_override_pumps("constant_speed", 50, timedelta(hours=10))
    assert sets(tank) == []


async def test_ending_the_pump_override_resends_it_for_one_second(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("lagoon", 40, timedelta(minutes=30))
    await coordinator.async_resume("pumps")
    (_g, [(_a, [first])]), (group, [(attr, [last])]) = sets(tank)
    assert (group, attr) == (2, p.Attr.LIVE_DEMO_SCENE)
    assert struct.unpack_from("<H", last, 6)[0] == 1, "1 s: pumps have no group to resume on their own"
    assert last[24:] == first[24:], "the same program, so nothing changes for that second"
    assert coordinator.override("pumps") is None


async def test_an_override_ends_on_time(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 50, timedelta(minutes=1))
    later = dt_util.utcnow() + timedelta(minutes=1, seconds=1)
    with patch("homeassistant.util.dt.utcnow", return_value=later):
        assert coordinator.override("pumps") is None


# --- lights ---------------------------------------------------------------------------


async def test_light_override_keeps_the_colours_and_dims_them(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(15, timedelta(hours=3))
    [(group, [(attr, [scene])])] = sets(tank)
    assert (group, attr) == (LIGHT_GROUP, p.Attr.LIVE_DEMO_SCENE), "the lights' own group: pumps carry on"
    assert scene[0] == p.PrimitiveType.VISUAL
    levels = program_levels(scene)
    assert [ch for ch, _ in levels] == list(RADION_CHANNELS), "every channel, in the light's order"
    levels = dict(levels)
    assert levels[1] == 150, "the master dimmer"
    assert levels[18] == 900, "royal blue: the two lights' average"
    assert (levels[17], levels[16], levels[100], levels[101]) == (1000, 239, 0, 0), "no storms or clouds"


async def test_a_new_brightness_keeps_the_override_colours(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(15)
    # the lights now report the dimmed mix; a new brightness must not dim it again
    for d in tank_with_lights.data.devices.values():
        if d.is_light:
            d.intensity = {ch: v * 15 // 100 for ch, v in d.intensity.items()} | {1: 150}
            d.operation_state = p.OperationState.LIVE_DEMO
    await tank_with_lights.async_override_lights(40)
    levels = dict(program_levels(sets(tank)[-1][1][0][1][0]))
    assert (levels[1], levels[17], levels[18]) == (400, 1000, 900)


async def test_light_override_with_given_colours(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(100, colours={18: 30, 23: 10.5})
    levels = dict(program_levels(sets(tank)[0][1][0][1][0]))
    assert (levels[18], levels[23], levels[1]) == (300, 105, 1000)
    assert levels[17] == levels[16] == 0, "colours left out are off"


def test_colours_during_an_override_are_undimmed():
    d = light("L", {17: 199, 16: 46, 1: 200, 100: 0}, state=p.OperationState.LIVE_DEMO)
    assert d.colours() == {17: 995, 16: 230}
    d = light("L", {17: 1000, 16: 239, 1: 200})  # under the schedule channel 1 is left over
    assert d.colours() == {17: 1000, 16: 239}


async def test_lights_must_have_been_read(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    with pytest.raises(HomeAssistantError, match="none has been read"):
        await coordinator.async_override_lights(15)


async def test_resuming_the_lights_leaves_the_pumps_alone(tank_with_lights, tank):
    await tank_with_lights.async_override_pumps("constant_speed", 50)
    await tank_with_lights.async_override_lights(15)
    await tank_with_lights.async_resume("lights")
    group, [(attr, [value])] = sets(tank)[-1]
    assert (group, attr, value) == (LIGHT_GROUP, p.Attr.OPERATION_STATE, bytes([p.OperationState.SCHEDULE]))
    assert tank_with_lights.override("lights") is None
    assert tank_with_lights.override("pumps") is not None


async def test_a_tank_wide_command_ends_both_overrides(tank_with_lights, tank):
    await tank_with_lights.async_override_pumps("constant_speed", 50)
    await tank_with_lights.async_override_lights(15)
    await feed(tank_with_lights)
    assert tank_with_lights.override("pumps") is None
    assert tank_with_lights.override("lights") is None


# --- polling --------------------------------------------------------------------------


async def test_light_channels_are_read_once(coordinator, tank):
    connect = tank.connect

    async def lights(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        dev.attrs[p.Attr.PRIMITIVE_TYPE] = b"\x01"
        dev.attrs[p.Attr.GROUP_BITMAP] = struct.pack("<Q", 0x2000000000000003)
        dev.attrs[p.Attr.SUPPORTED_COLOR_CHANNELS] = [bytes([ch]) for ch in RADION_CHANNELS]
        dev.attrs[p.Attr.INTENSITY] = [struct.pack("<H", 500)]
        return dev

    with patch(f"{MOD}.establish_connection", lights):
        data = await coordinator._async_update_data()
        await coordinator._async_update_data()
    assert data.devices["SERIAL_A"].channels == RADION_CHANNELS
    assert data.devices["SERIAL_A"].light_group == LIGHT_GROUP
    asked = [
        struct.unpack_from("<H", f.payload)[0]
        for d in tank.connections for f in d.received if f.op == p.Op.GET_ATTR_V2
    ]
    assert asked.count(p.Attr.SUPPORTED_COLOR_CHANNELS) == 2, "once per light (A and B), not per poll"


async def test_a_pump_read_directly_during_an_override_shows_the_override(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 50)
    data = await coordinator._async_update_data()
    # the fake pumps say Schedule, like a real one after a direct connection
    assert {data.devices[s].operation_state for s in ("SERIAL_A", "SERIAL_B")} == {p.OperationState.LIVE_DEMO}


# --- actions --------------------------------------------------------------------------


@pytest.fixture
def actions(hass):
    async_setup_services(hass)
    coordinator = SimpleNamespace(
        async_override_pumps=AsyncMock(), async_override_lights=AsyncMock(), async_resume=AsyncMock()
    )
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    return coordinator


async def test_override_actions_reach_the_tank(hass, actions):
    await hass.services.async_call(DOMAIN, "override_pumps", {"speed": 40, "duration": "02:00:00"}, blocking=True)
    actions.async_override_pumps.assert_awaited_once_with("constant_speed", 40, timedelta(hours=2))
    await hass.services.async_call(
        DOMAIN, "override_lights", {"brightness": 15, "colours": {"royal_blue": 40}}, blocking=True
    )
    actions.async_override_lights.assert_awaited_once_with(15, None, {18: 40})
    await hass.services.async_call(DOMAIN, "resume_schedule", {"what": "lights"}, blocking=True)
    actions.async_resume.assert_awaited_once_with("lights")


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("override_pumps", {"speed": 101}),
        ("override_pumps", {"speed": 40, "mode": "gyre"}),
        ("override_pumps", {"speed": 40, "duration": "10:00:00"}),
        ("override_lights", {"colours": {"purple": 10}}),
        ("resume_schedule", {"what": "everything"}),
    ],
)
async def test_override_actions_check_their_input(hass, actions, service, data):
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, service, data, blocking=True)


async def test_an_action_needs_a_tank(hass):
    async_setup_services(hass)
    with pytest.raises(ServiceValidationError, match="No Mobius tank"):
        await hass.services.async_call(DOMAIN, "resume_schedule", {}, blocking=True)


# --- dashboard entities -----------------------------------------------------------------


def entity(cls, *args, override: Override | None = None):
    coordinator = SimpleNamespace(
        override=lambda kind: override if kind == "pumps" else None,
        pump_override_mode="constant_speed",
        async_override_pumps=AsyncMock(),
        async_override_lights=AsyncMock(),
    )
    data = SimpleNamespace(coordinator=coordinator, tank_id="tank_405f", pan_id=PAN)
    e = cls.__new__(cls)
    cls.__init__(e, data, *args)
    e.async_write_ha_state = lambda: None
    return e, coordinator


async def test_sliders_show_and_start_overrides():
    running = Override(40, dt_util.utcnow() + timedelta(minutes=5), mode="lagoon")
    pumps, coordinator = entity(OverrideLevel, "pumps", override=running)
    assert pumps.native_value == 40
    assert pumps.extra_state_attributes["ends"] == running.ends.isoformat()
    await pumps.async_set_native_value(60)
    coordinator.async_override_pumps.assert_awaited_once_with("lagoon", 60), "the running program, not the select's"
    lights, coordinator = entity(OverrideLevel, "lights")
    assert lights.native_value is None, "unknown while no override runs"
    await lights.async_set_native_value(15)
    coordinator.async_override_lights.assert_awaited_once_with(15)


async def test_changing_the_program_changes_the_running_override():
    running = Override(40, dt_util.utcnow() + timedelta(minutes=5), mode="lagoon")
    select, coordinator = entity(PumpOverrideMode, override=running)
    assert select.current_option == "lagoon"
    await select.async_select_option("reefcrest")
    mode, speed, left = coordinator.async_override_pumps.await_args.args
    assert (mode, speed) == ("reefcrest", 40)
    assert timedelta(minutes=4) < left <= timedelta(minutes=5), "for the time it had left"
    assert coordinator.pump_override_mode == "reefcrest"


async def test_changing_the_program_as_the_override_ends_still_works():
    running = Override(40, dt_util.utcnow(), mode="lagoon")  # ends this instant
    select, coordinator = entity(PumpOverrideMode, override=running)
    await select.async_select_option("reefcrest")
    _mode, _speed, left = coordinator.async_override_pumps.await_args.args
    assert left == timedelta(seconds=1)


async def test_entities_show_the_end_without_waiting_for_a_poll(hass, coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    updates = []
    coordinator.async_add_listener(lambda: updates.append(coordinator.override("pumps")))
    await coordinator.async_override_pumps("constant_speed", 50, timedelta(minutes=1))
    assert updates[-1] is not None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1, seconds=1))
    await hass.async_block_till_done()
    assert updates[-1] is None, "listeners told when it ended"


async def test_actions_are_described(hass, actions):
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert set(descriptions) == {"override_pumps", "override_lights", "resume_schedule"}
    assert set(descriptions["override_lights"]["fields"]) == {"config_entry_id", "brightness", "colours", "duration"}
    strings = json.loads((Path(__file__).parents[1] / "custom_components/mobius/strings.json").read_text())
    for service, description in descriptions.items():
        assert set(strings["services"][service]["fields"]) == set(description["fields"]), service


async def test_a_light_without_a_sub_group_is_reached_through_the_tank_group(coordinator, tank):
    lone = light("LIGHT_1", DAYTIME)
    lone.light_group = 0
    coordinator.data = TankData({"LIGHT_1": lone})
    await coordinator.async_override_lights(15)
    [(group, _)] = sets(tank)
    assert group == 2


# --- not forgetting overrides -------------------------------------------------------------


async def test_overrides_survive_a_restart(hass, hass_storage, tank_with_lights, tank):
    await tank_with_lights.async_override_pumps("lagoon", 40, timedelta(hours=1))
    await tank_with_lights.async_override_lights(15, timedelta(hours=2))
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)  # writes the delayed save, as at shutdown
    await hass.async_block_till_done()
    key = overrides_store_key(tank_with_lights.config_entry.entry_id)
    assert set(hass_storage[key]["data"]) == {"pumps", "lights"}

    after_restart = MobiusCoordinator(hass, tank_with_lights.config_entry, PAN)
    await after_restart.async_load_overrides()
    pumps, lights = after_restart.override("pumps"), after_restart.override("lights")
    assert (pumps.level, pumps.mode) == (40, "lagoon")
    assert pumps.ends == tank_with_lights.override("pumps").ends
    assert lights.level == 15
    assert lights.mix == tank_with_lights.override("lights").mix, "a new brightness keeps the colours"
    after_restart._end_overrides("pumps", "lights")


async def test_ended_or_unreadable_saved_overrides_are_not_restored(hass, hass_storage, coordinator):
    ended = Override(40, dt_util.utcnow() - timedelta(minutes=1), mode="lagoon")
    hass_storage[overrides_store_key(coordinator.config_entry.entry_id)] = {
        "version": 1, "minor_version": 1, "key": "x",
        "data": {"pumps": ended.as_dict(), "lights": {"level": 15}},
    }
    await coordinator.async_load_overrides()
    assert coordinator.override("pumps") is None
    assert coordinator.override("lights") is None


async def test_lights_back_on_schedule_end_the_override(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(15)
    o = tank_with_lights.override("lights")
    devices = tank_with_lights.data.devices
    tank_with_lights._check_light_override(devices)  # readings from before the command
    assert tank_with_lights.override("lights") is o, "readings from before the command don't count"
    for d in devices.values():
        d.read_at = o.sent_at + 1  # read just after the command: may not have taken it yet
    tank_with_lights._check_light_override(devices)
    assert tank_with_lights.override("lights") is o, "a light needs a moment to take the broadcast"
    for d in devices.values():
        d.read_at = o.sent_at + 6  # read later, on the schedule: ended in the Mobius app
    tank_with_lights._check_light_override(devices)
    assert tank_with_lights.override("lights") is None


async def test_a_light_override_started_in_the_app_is_taken_on(tank_with_lights):
    for d in tank_with_lights.data.devices.values():
        if d.is_light:
            d.operation_state = p.OperationState.LIVE_DEMO
            d.intensity = {17: 300, 18: 300, 1: 300}
            d.demo_timer = 1800
    tank_with_lights._check_light_override(tank_with_lights.data.devices)
    o = tank_with_lights.override("lights")
    assert o.level == 30
    assert timedelta(minutes=29) < o.ends - dt_util.utcnow() <= timedelta(minutes=30)
    assert o.mix[RADION_CHANNELS] == {17: 1000, 18: 1000}, "the colours before the dimmer"


async def test_a_light_in_an_override_reports_its_time_left(coordinator, tank):
    connect = tank.connect

    async def light_in_override(cls, ble_device, name, **kw):
        dev = await connect(cls, ble_device, name, **kw)
        dev.attrs[p.Attr.PRIMITIVE_TYPE] = b"\x01"
        dev.attrs[p.Attr.OPERATION_STATE] = bytes([p.OperationState.LIVE_DEMO])
        dev.attrs[p.Attr.LIVE_DEMO_TIMER] = struct.pack("<H", 107)
        return dev

    with patch(f"{MOD}.establish_connection", light_in_override):
        data = await coordinator._async_update_data()
    assert data.devices["SERIAL_A"].demo_timer == 107


# --- from the code review -----------------------------------------------------------------


async def test_unloading_while_an_override_runs(hass, coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 50)
    await coordinator.config_entry._async_process_on_unload(hass)  # raised TypeError with a timer pending
    assert not coordinator._override_timers
    assert coordinator.override("pumps") is not None, "still saved for after a restart"


async def test_a_poll_from_before_a_resume_doesnt_bring_the_override_back(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(15)
    devices = tank_with_lights.data.devices
    before = time.monotonic()
    for d in devices.values():
        if d.is_light:  # read during the poll the resume was queued on, still in the override
            d.operation_state, d.demo_timer, d.read_at = p.OperationState.LIVE_DEMO, 7000, before
    await tank_with_lights.async_resume("lights")
    tank_with_lights._check_light_override(devices)
    assert tank_with_lights.override("lights") is None


async def test_resuming_lights_without_a_sub_group_ends_the_pump_override_too(coordinator, tank):
    lone = light("LIGHT_1", DAYTIME)
    lone.light_group = 0
    coordinator.data = TankData({"LIGHT_1": lone, "PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 50)
    await coordinator.async_resume("lights")
    group, [(attr, _)] = sets(tank)[-1]
    assert (group, attr) == (2, p.Attr.OPERATION_STATE), "the tank group: the pumps resume too"
    assert coordinator.override("pumps") is None


async def test_resuming_lights_doesnt_need_their_channels(coordinator, tank):
    unknown = light("LIGHT_1", DAYTIME)
    unknown.channels = ()
    coordinator.data = TankData({"LIGHT_1": unknown})
    await coordinator.async_resume("lights")
    group, _ = sets(tank)[-1]
    assert group == LIGHT_GROUP


@pytest.mark.parametrize(
    ("answer", "cached"),
    [
        ({}, None),  # no channels in the answer: ask again next poll
        (TimeoutError(), None),
        (p.StatusError("get failed", p.Status.UNSUPPORTED_ATTRIBUTE), ()),  # don't ask again
        ({p.Attr.SUPPORTED_COLOR_CHANNELS: p.AttrValue(901, {0: b"\x13", 1: b"\x01"})}, (19, 1)),
    ],
)
async def test_light_channels_are_kept_once_known(coordinator, answer, cached):
    get = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
    client = SimpleNamespace(get_attrs=get)
    channels = await coordinator._light_channels(client, "LIGHT_1", None)
    assert channels == (cached or ())
    assert coordinator._channels.get("LIGHT_1") == cached


async def test_lights_of_two_models_get_one_set_each(coordinator, tank):
    small = light("LIGHT_2", {19: 500, 1: 1000})
    small.channels = (19, 1)
    coordinator.data = TankData({"LIGHT_1": light("LIGHT_1", DAYTIME), "LIGHT_2": small})
    await coordinator.async_override_lights(15)
    assert [(group, len(attrs), len(attrs[0][1])) for group, attrs in sets(tank)] == [(LIGHT_GROUP, 1, 1)] * 2


async def test_a_light_whose_levels_werent_read_doesnt_darken_the_mix(tank_with_lights, tank):
    tank_with_lights.data.devices["LIGHT_2"].intensity = {}
    await tank_with_lights.async_override_lights(15)
    assert tank_with_lights.override("lights").mix[RADION_CHANNELS][17] == 1000, "LIGHT_1's level, not half"
    tank_with_lights.data.devices["LIGHT_1"].intensity = {}
    tank_with_lights._end_overrides("lights")
    with pytest.raises(HomeAssistantError, match="haven't been read"):
        await tank_with_lights.async_override_lights(15)


async def test_a_light_that_cant_be_overridden_doesnt_end_the_override(tank_with_lights, tank):
    await tank_with_lights.async_override_lights(15)
    o = tank_with_lights.override("lights")
    devices = tank_with_lights.data.devices
    devices["LIGHT_1"].kept = devices["LIGHT_2"].kept = True  # not read this poll
    devices["LIGHT_3"] = light("LIGHT_3", DAYTIME)
    devices["LIGHT_3"].channels = ()  # its channels unknown: the override didn't reach it
    devices["LIGHT_3"].read_at = o.sent_at + 10
    tank_with_lights._check_light_override(devices)
    assert tank_with_lights.override("lights") is o


async def test_colours_no_light_has_are_refused(tank_with_lights, tank):
    with pytest.raises(ServiceValidationError, match="None of the lights"):
        await tank_with_lights.async_override_lights(40, colours={24: 40})
    assert not sets(tank), "the lights weren't sent an all-off program"


async def test_a_zero_duration_is_refused_not_replaced(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    with pytest.raises(HomeAssistantError, match="1 second to 9 hours"):
        await coordinator.async_override_pumps("lagoon", 40, timedelta(0))


async def test_a_fractional_speed_is_resent_as_it_runs(coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("constant_speed", 40.6)
    await coordinator.async_resume("pumps")
    _group, [(_attr, [scene])] = sets(tank)[-1]
    assert struct.unpack_from("<h", scene, 25)[0] == 406


# --- from the second code review ------------------------------------------------------------


async def test_no_colours_at_all_are_refused(tank_with_lights, tank):
    with pytest.raises(ServiceValidationError, match="None of the lights"):
        await tank_with_lights.async_override_lights(40, colours={})
    assert not sets(tank), "the lights weren't sent an all-off program"


async def test_an_app_override_is_taken_on_once_its_levels_are_read(tank_with_lights):
    devices = tank_with_lights.data.devices
    for d in devices.values():
        if d.is_light:
            d.operation_state, d.demo_timer, d.intensity = p.OperationState.LIVE_DEMO, 1800, {}
    tank_with_lights._check_light_override(devices)
    assert tank_with_lights.override("lights") is None, "it would show 100 %, with no colours to keep"
    devices["LIGHT_1"].intensity = {17: 300, 18: 300, 1: 300}
    tank_with_lights._check_light_override(devices)
    o = tank_with_lights.override("lights")
    assert (o.level, o.mix[RADION_CHANNELS]) == (30, {17: 1000, 18: 1000}), "LIGHT_2 unread: not counted as off"


async def test_colours_dimmed_to_nothing_arent_kept(tank_with_lights, tank):
    devices = tank_with_lights.data.devices
    for d in devices.values():
        if d.is_light:
            d.operation_state, d.demo_timer, d.intensity = p.OperationState.LIVE_DEMO, 1800, {17: 0, 18: 0, 1: 0}
    tank_with_lights._check_light_override(devices)
    o = tank_with_lights.override("lights")
    assert (o.level, o.mix) == (0, {}), "an app override at 0 %: its colours can't be told"
    with pytest.raises(HomeAssistantError, match="Give the colours"):
        await tank_with_lights.async_override_lights(50)
    assert not sets(tank), "not left dark at any brightness"


async def test_a_program_change_that_fails_leaves_the_setting():
    running = Override(40, dt_util.utcnow() + timedelta(minutes=5), mode="lagoon")
    select, coordinator = entity(PumpOverrideMode, override=running)
    coordinator.async_override_pumps.side_effect = HomeAssistantError("no device in range")
    with pytest.raises(HomeAssistantError):
        await select.async_select_option("reefcrest")
    assert coordinator.pump_override_mode == "constant_speed"


async def test_the_program_setting_is_restored_not_the_running_program():
    running = Override(40, dt_util.utcnow() + timedelta(minutes=5), mode="lagoon")  # an action chose it
    select, coordinator = entity(PumpOverrideMode, override=running)
    assert select.current_option == "lagoon"
    saved = select.extra_restore_state_data
    assert saved.as_dict() == {"mode": "constant_speed"}, "the slider's program, not the running one"
    coordinator.pump_override_mode = "reefcrest"
    with (
        patch("homeassistant.helpers.update_coordinator.CoordinatorEntity.async_added_to_hass", AsyncMock()),
        patch.object(select, "async_get_last_extra_data", AsyncMock(return_value=saved)),
    ):
        await select.async_added_to_hass()
    assert coordinator.pump_override_mode == "constant_speed"


async def test_unloading_saves_the_overrides_straight_away(hass, hass_storage, coordinator, tank):
    coordinator.data = TankData({"PUMP_1": pump("PUMP_1")})
    await coordinator.async_override_pumps("lagoon", 40)
    entry = coordinator.config_entry
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        assert await async_unload_entry(hass, entry)
    saved = hass_storage[overrides_store_key(entry.entry_id)]["data"]
    assert saved["pumps"]["mode"] == "lagoon", "a reload reads them at once: no waiting for the delayed save"
