# SPDX-License-Identifier: AGPL-3.0-or-later
"""Polls every device of one Mobius tank over BLE and sends tank-wide scene commands."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import protocol as p
from .client import MobiusClient, SceneState
from .const import (
    CONF_DEVICES,
    CONF_UNSUPPORTED,
    DEFAULT_OVERRIDE_MINUTES,
    DOMAIN,
    LOCAL_NAME,
    MAX_OVERRIDE_MINUTES,
    NOT_COLOURS,
    PUMP_OVERRIDE_MODES,
    SCAN_INTERVAL_SECONDS,
    STALE_ADVERT_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

# one batched read per device; PhysicalValues is read on its own (sparse, device specific)
STATE_ATTRS = [
    p.Attr.NAME,
    p.Attr.SERIAL_NUMBER,
    p.Attr.PRIMITIVE_TYPE,
    p.Attr.ERROR_STATE,
    p.Attr.GROUP_BITMAP,
    p.Attr.OPERATION_STATE,
    p.Attr.OPERATION_MODE,
    p.Attr.CURRENT_SCENE,
    p.Attr.SCENE_TIMER,
    p.Attr.SCENE_TIMEOUT,
]

# entities go unavailable after this many failed reads in a row (like ha-apex)
UNAVAILABLE_AFTER_FAILURES = 3

# how long the first poll waits for scan responses before giving up (HA retries setup)
FIRST_ADVERT_WAIT_SECONDS = 40

# connection failures in a row (poll or command) after which the radio path counts as down
ABORT_AFTER_CONNECT_FAILURES = 2

# overrides are saved to HA's storage, so a restart doesn't forget them
OVERRIDES_STORE_VERSION = 1
OVERRIDES_SAVE_DELAY = 1

# a light may not have taken an override's broadcast yet when it's read right after the command
LIGHT_CHECK_GRACE_SECONDS = 5

# a light read over a direct connection reports this instead of its mode (docs/02)
BLE_CONNECTED_MODE = 50

# lights rank this much weaker when picking the bridge, so a nearby pump bridges instead
LIGHT_BRIDGE_PENALTY_DB = 10

type Seen = bluetooth.BluetoothServiceInfoBleak

type Command = Callable[[MobiusClient, int], Awaitable[None]]

# a command waiting for the open connection: what it does, how, and its ack time once sent
type Queued = tuple[str, Command, asyncio.Future[float]]

CONNECT_ERRORS = (BleakError, TimeoutError, p.ProtocolError, EOFError)


@dataclass
class DeviceState:
    """What one poll read from one device."""

    serial: str
    address: str
    advert: p.Advert
    name: str = ""
    # the serial the device itself reports (SerialNumber), which a garbled advert or mesh list can't change
    own_serial: str = ""
    primitive: int = 0
    error_state: int = 0
    group: int = 0
    # lights: the light sub-group, which light commands go to (docs/02)
    light_group: int = 0
    # lights: SupportedColorChannels, in the light's order; a light program must list them all
    channels: tuple[int, ...] = ()
    operation_state: int | None = None
    operation_mode: int | None = None
    # lights in an override (Live Demo): its seconds left (LiveDemoTimer)
    demo_timer: int | None = None
    scene: SceneState | None = None
    physical: dict[int, int] = field(default_factory=dict)
    # lights: VisualID -> intensity in tenths of a percent (1000 = 100 %)
    intensity: dict[int, int] = field(default_factory=dict)
    # time.monotonic() of the read; a reading kept through failed polls keeps its old time
    read_at: float = 0.0
    # kept from an earlier poll because this one couldn't read the device
    kept: bool = False

    @property
    def is_light(self) -> bool:
        return self.primitive == p.PrimitiveType.VISUAL

    def colours(self) -> dict[int, int]:
        """The colour mix the light runs, before an override's master dimmer (tenths of a percent).

        During an override (Live Demo) Intensity shows the colours already dimmed and the
        dimmer in channel 1; under the schedule channel 1 is left over, so it's ignored.
        {} when they can't be told: not read, or dimmed to 0.
        """
        colours = {ch: v for ch, v in self.intensity.items() if ch not in NOT_COLOURS}
        if self.operation_state == p.OperationState.LIVE_DEMO and p.BRIGHTNESS_CHANNEL in self.intensity:
            dimmer = self.intensity[p.BRIGHTNESS_CHANNEL]
            if dimmer == 0:
                return {}
            colours = {ch: min(1000, round(v * 1000 / dimmer)) for ch, v in colours.items()}
        return colours


@dataclass
class Override:
    """A pump or light override running (the app's Live Demo, docs/02).

    Pumps can't be asked reliably whether one runs: a pump connected to directly reports
    Schedule from then on, though it keeps running the override. So overrides are tracked
    here, and saved across restarts. Lights report theirs reliably, so polls correct them.
    """

    level: float  # percent: pump speed, or light brightness
    ends: datetime
    mode: str | None = None  # pumps: a PUMP_OVERRIDE_MODES key
    # lights: channel list -> colour levels (tenths of a percent), so a new brightness keeps the colours
    mix: dict[tuple[int, ...], dict[int, int]] = field(default_factory=dict)
    # time.monotonic() the devices acknowledged it; only readings after this count. Not saved.
    sent_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "ends": self.ends.isoformat(),
            "mode": self.mode,
            "mix": [
                {"channels": list(ch), "levels": {str(k): v for k, v in lv.items()}} for ch, lv in self.mix.items()
            ],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Override:
        ends = dt_util.parse_datetime(d["ends"])
        if ends is None:
            raise ValueError(d["ends"])
        mix = {tuple(m["channels"]): {int(k): v for k, v in m["levels"].items()} for m in d.get("mix", [])}
        return cls(d["level"], ends, d.get("mode"), mix)


@dataclass
class TankData:
    devices: dict[str, DeviceState]

    @property
    def scene(self) -> SceneState | None:
        """The tank's scene: scenes are broadcast, so the longest-running one wins.

        Kept readings don't count: their scene may have ended since.
        """
        return self.scene_since(0.0)

    def scene_since(self, since: float) -> SceneState | None:
        """The tank's scene from devices read at or after `since` (time.monotonic())."""
        scenes = [
            d.scene for d in self.devices.values() if d.scene is not None and not d.kept and d.read_at >= since
        ]
        active = [s for s in scenes if s.active]
        if active:
            return max(active, key=lambda s: s.timer)
        return scenes[0] if scenes else None

    @property
    def group(self) -> int:
        return next((d.group for d in self.devices.values() if d.group), 0)


def is_mobius(info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    return info.name == LOCAL_NAME or p.SERVICE_UUID in info.service_uuids


class MobiusCoordinator(DataUpdateCoordinator[TankData]):
    """One tank (one Thread mesh, identified by panId)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, pan_id: int) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"Mobius tank {pan_id:04x}",
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.pan_id = pan_id
        # one BLE connection at a time: a poll takes it per device read, so a command waits
        # for at most one read; a command holds it for all its attempts
        self._lock = asyncio.Lock()
        # failed connects in a row, polls and commands alike; reset by any successful connect
        self._connect_failures = 0
        # commands waiting to go out over the open connection, or None while none is open
        self._queue: list[Queued] | None = None
        # address -> GetOpCodes result, so later connections skip that round trip
        self._opcodes: dict[str, bytes] = {}
        # model id -> state attributes its devices answer UNSUPPORTED_ATTRIBUTE for, left out of later
        # batches; kept in the entry, so a restart doesn't pay the one-by-one reads again
        self._unsupported: dict[int, set[int]] = {
            int(model): set(attrs) for model, attrs in entry.data.get(CONF_UNSUPPORTED, {}).items()
        }
        for model, attrs in self._unsupported.items():
            _LOGGER.debug("Model %d doesn't support %s", model, ", ".join(map(_attr_name, sorted(attrs))))
        # serial -> failed reads in a row; the last reading stands in until UNAVAILABLE_AFTER_FAILURES
        self._failures: dict[str, int] = {}
        # serial -> last advert, so devices keep their entities while briefly unreachable
        self.known: dict[str, p.Advert] = {}
        # address -> this tank's device there. Model, serial and panId are only in scan
        # responses (active scans), so the map is kept in the entry to survive restarts.
        self.adverts: dict[str, p.Advert] = {
            addr: p.Advert(model_id, serial, pan_id, False)
            for addr, (model_id, serial) in entry.data.get(CONF_DEVICES, {}).items()
        }
        self._active_scans: dict[str, Callable[[], None]] = {}
        # serial -> SupportedColorChannels of a light; read once, they don't change
        self._channels: dict[str, tuple[int, ...]] = {}
        # "pumps" / "lights" -> the override running, as far as this integration knows
        self._overrides: dict[str, Override] = {}
        self._store: Store[dict[str, Any]] = Store(
            hass, OVERRIDES_STORE_VERSION, overrides_store_key(entry.entry_id)
        )
        # kind -> cancels the timer that shows the override ended
        self._override_timers: dict[str, Callable[[], None]] = {}
        # time.monotonic() the lights' override last ended here; earlier readings can't bring it back
        self._lights_ended_at = 0.0
        entry.async_on_unload(self._cancel_override_timers)
        # set by the tank's dashboard entities (number, select)
        self.override_duration = timedelta(minutes=DEFAULT_OVERRIDE_MINUTES)
        self.pump_override_mode = "constant_speed"

    @callback
    def _track_addresses(self) -> None:
        """Ask for active scans of every Mobius address, so scan responses keep arriving.

        HA runs ESPHome proxies in AUTO mode: passive, with active windows only for
        addresses an integration registered an ACTIVE callback for.
        """
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if not is_mobius(info) or info.address in self._active_scans or self._other_tank(info):
                continue
            unsub = bluetooth.async_register_callback(
                self.hass,
                self._on_advert,
                bluetooth.BluetoothCallbackMatcher(address=info.address),
                bluetooth.BluetoothScanningMode.ACTIVE,
            )
            self._active_scans[info.address] = unsub
            # also runs when setup fails, unlike async_shutdown
            self.config_entry.async_on_unload(unsub)

    @callback
    def _on_advert(self, info: bluetooth.BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange) -> None:
        if self._other_tank(info) and (unsub := self._active_scans.pop(info.address, None)):
            unsub()  # a neighbour's tank: stop keeping the proxy busy with it
            return
        self._remember(info)

    def _other_tank(self, info: bluetooth.BluetoothServiceInfoBleak) -> bool:
        adv = p.parse_advert(info.manufacturer_data)
        return adv is not None and adv.pan_id != self.pan_id

    @callback
    def _remember(self, info: bluetooth.BluetoothServiceInfoBleak) -> None:
        """Add a scan response from this tank to the device map, saving it when it changes."""
        adv = p.parse_advert(info.manufacturer_data)
        if adv is None or adv.pan_id != self.pan_id or self.adverts.get(info.address) == adv:
            return
        self.adverts[info.address] = adv
        entry = self.config_entry
        devices = {addr: [a.model_id, a.serial] for addr, a in self.adverts.items()}
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DEVICES: devices})

    @callback
    def _save_unsupported(self) -> None:
        entry = self.config_entry
        saved = {str(model): sorted(attrs) for model, attrs in self._unsupported.items() if attrs}
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_UNSUPPORTED: saved})

    @callback
    def advertised(self) -> dict[str, tuple[bluetooth.BluetoothServiceInfoBleak, p.Advert]]:
        """This tank's connectable devices seen recently, by serial (strongest address wins)."""
        now = time.monotonic()
        found: dict[str, tuple[bluetooth.BluetoothServiceInfoBleak, p.Advert]] = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if not is_mobius(info) or now - info.time > STALE_ADVERT_SECONDS:
                continue
            self._remember(info)
            if (adv := self.adverts.get(info.address)) is None:
                continue
            prev = found.get(adv.serial)
            if prev is None or info.rssi > prev[0].rssi:
                found[adv.serial] = (info, adv)
        return found

    async def _with_client(
        self, info: bluetooth.BluetoothServiceInfoBleak, action: Callable[[MobiusClient], Awaitable[Any]]
    ) -> Any:
        """One connection to one device; the caller holds self._lock.

        Commands that arrive while it's open, or being opened, are sent over it (_send_queued).
        """
        self._queue = []
        try:
            ble = await self._connect(info)
        except CONNECT_ERRORS as err:
            self._close_queue(f"couldn't connect to {info.address}: {_reason(err)}")
            raise
        except BaseException:
            self._close_queue()
            raise
        try:
            client = MobiusClient(ble)
            await client.start(self._opcodes.get(info.address))
            self._opcodes[info.address] = client.opcodes
            result = await action(client)
            await self._send_queued(client)
            return result
        finally:
            self._close_queue()
            try:
                await ble.disconnect()
            except BleakError as err:
                _LOGGER.debug("%s: disconnect failed: %s", info.address, err)

    async def _connect(self, info: bluetooth.BluetoothServiceInfoBleak) -> Any:
        ble_device = bluetooth.async_ble_device_from_address(self.hass, info.address, connectable=True)
        if ble_device is None:
            raise BleakError(f"{info.address} is not connectable right now")
        # one attempt: a device that's down costs ~40 s per try, and the next poll retries
        try:
            ble = await establish_connection(BleakClientWithServiceCache, ble_device, info.address, max_attempts=1)
        except CONNECT_ERRORS:
            self._connect_failures += 1
            raise
        self._connect_failures = 0
        return ble

    async def _send_queued(self, client: MobiusClient) -> None:
        """Send the commands waiting for this connection; they go ahead of the next read."""
        while self._queue:
            what, action, fut = self._queue[0]
            if fut.done():  # the caller gave up
                del self._queue[0]
                continue
            outcome: float | Exception
            try:
                outcome = await _broadcast(client, action, self.data)
            except CONNECT_ERRORS as err:
                _LOGGER.debug("%s over the open connection failed: %s", what, err)
                outcome = err
            # removed only now: if this task is cancelled mid-send, _close_queue fails the command
            del self._queue[0]
            if fut.done():
                continue
            if isinstance(outcome, Exception):
                fut.set_exception(outcome)
            else:
                fut.set_result(outcome)

    def _close_queue(self, why: str = "the connection closed before the command was sent") -> None:
        """No connection is open any more: commands still waiting make their own."""
        queued, self._queue = self._queue or [], None
        for _what, _action, fut in queued:
            if not fut.done():
                fut.set_exception(BleakError(why))

    def _path_down(self, tried: bool) -> bool:
        """Stop trying once something was tried and the last connects all failed."""
        return tried and self._connect_failures >= ABORT_AFTER_CONNECT_FAILURES

    async def _read_device(
        self, client: MobiusClient, address: str, adv: p.Advert, target: bytes | None = None
    ) -> DeviceState:
        """Read one device: the connected one, or (with `target`) one the connected device relays to."""
        await self._send_queued(client)
        state = DeviceState(adv.serial, address, adv, read_at=time.monotonic())
        unsupported = self._unsupported.setdefault(adv.model_id, set())
        known = len(unsupported)
        values = await _get_tolerant(client, STATE_ATTRS, target, unsupported)
        if len(unsupported) != known:
            self._save_unsupported()
        if (v := values.get(p.Attr.NAME)) is not None:
            state.name = p.text(v.first)
        if (v := values.get(p.Attr.SERIAL_NUMBER)) is not None:
            state.own_serial = p.text(v.first)
        if (v := values.get(p.Attr.PRIMITIVE_TYPE)) is not None:
            state.primitive = p.u8(v.first)
        if (v := values.get(p.Attr.ERROR_STATE)) is not None:
            state.error_state = p.u16(v.first)
        if (v := values.get(p.Attr.GROUP_BITMAP)) is not None:
            state.group = p.tank_group(p.u64(v.first))
            state.light_group = p.light_group(p.u64(v.first))
        if (v := values.get(p.Attr.OPERATION_STATE)) is not None:
            state.operation_state = p.u8(v.first)
        if (v := values.get(p.Attr.OPERATION_MODE)) is not None:
            state.operation_mode = p.u16(v.first) if len(v.first) >= 2 else p.u8(v.first)
        if (
            state.primitive == p.PrimitiveType.VORTECH
            and state.operation_state == p.OperationState.SCHEDULE
            and self.override("pumps")
        ):
            # once connected to directly, a pump says Schedule for the rest of the override, also via the mesh
            state.operation_state = p.OperationState.LIVE_DEMO
        if state.operation_mode == BLE_CONNECTED_MODE:
            last = self.data.devices.get(adv.serial) if self.data else None
            state.operation_mode = last.operation_mode if last else None
        scene_attrs = (p.Attr.CURRENT_SCENE, p.Attr.SCENE_TIMER, p.Attr.SCENE_TIMEOUT)
        if all(a in values for a in scene_attrs):
            state.scene = SceneState(*(p.u16(values[a].first) for a in scene_attrs))
        try:
            pv = await client.get_attrs([(p.Attr.PHYSICAL_VALUES, 0, 0xFFFF)], target_ipv6=target)
        except p.ProtocolError as err:
            _LOGGER.debug("%s: no physical values (%s)", adv.serial, err)
        else:
            if (v := pv.get(p.Attr.PHYSICAL_VALUES)) is not None:
                last = self.data.devices.get(adv.serial) if self.data else None
                state.physical = _physical_values(adv.serial, v, last.physical if last else {})
        if state.is_light:
            state.channels = await self._light_channels(client, adv.serial, target)
            if state.operation_state == p.OperationState.LIVE_DEMO:
                try:
                    tv = await client.get_attrs([p.Attr.LIVE_DEMO_TIMER], target_ipv6=target)
                except (p.ProtocolError, TimeoutError) as err:
                    _LOGGER.debug("%s: no override timer (%s)", adv.serial, err)
                else:
                    if (v := tv.get(p.Attr.LIVE_DEMO_TIMER)) is not None:
                        state.demo_timer = p.u16(v.first)
        if state.is_light:  # pumps reject Intensity, so it stays out of the shared batch
            try:
                iv = await client.get_attrs([(p.Attr.INTENSITY, 0, 0xFFFF)], target_ipv6=target)
            except p.ProtocolError as err:
                _LOGGER.debug("%s: no intensity (%s)", adv.serial, err)
            else:
                if (v := iv.get(p.Attr.INTENSITY)) is not None:
                    state.intensity = {i: p.u16(b) for i, b in v.items.items() if len(b) >= 2}
        _LOGGER.debug(
            "%s (%s, model %d): primitive %s, operation state %s, mode %s, error %s, physical %s",
            adv.serial, adv.model, adv.model_id, state.primitive, state.operation_state, state.operation_mode,
            state.error_state, state.physical,
        )
        return state

    async def _light_channels(self, client: MobiusClient, serial: str, target: bytes | None) -> tuple[int, ...]:
        """A light's SupportedColorChannels: read until known, then kept. () if it has none."""
        if (channels := self._channels.get(serial)) is not None:
            return channels
        try:
            v = await client.get_attrs([(p.Attr.SUPPORTED_COLOR_CHANNELS, 0, 0xFFFF)], target_ipv6=target)
        except (p.ProtocolError, TimeoutError) as err:
            _LOGGER.debug("%s: no supported channels (%s)", serial, err)
            if isinstance(err, p.StatusError) and err.status == p.Status.UNSUPPORTED_ATTRIBUTE:
                self._channels[serial] = ()  # don't ask again
            return ()
        value = v.get(p.Attr.SUPPORTED_COLOR_CHANNELS)
        channels = tuple(p.u8(e) for _, e in sorted(value.items.items())) if value else ()
        if channels:
            self._channels[serial] = channels
        return channels

    async def _read_tank(
        self, client: MobiusClient, info: Seen, adv: p.Advert, seen: dict[str, tuple[Seen, p.Advert]],
        devices: dict[str, DeviceState],
    ) -> None:
        """Read the bridge directly, then every other mesh device through its relay (~0.5 s each vs ~2 s direct)."""
        bridge = self._own_reading(await self._read_device(client, info.address, adv))
        devices[bridge.serial] = bridge
        try:
            mesh = await client.mesh_devices()
        except (p.ProtocolError, TimeoutError) as err:
            _LOGGER.debug("%s: no mesh list (%s)", adv.serial, err)
            return
        for member in mesh:
            if member.serial == adv.serial:
                continue  # a relay to yourself never answers
            known = self.known.get(member.serial) or p.Advert(member.model_id, member.serial, self.pan_id, False)
            address = seen[member.serial][0].address if member.serial in seen else ""
            try:
                state = self._own_reading(await self._read_device(client, address, known, member.ipv6))
            except (p.ProtocolError, TimeoutError) as err:
                _LOGGER.debug("%s: relayed read failed: %s", member.serial, err)
                continue
            self.known.setdefault(state.serial, known)
            devices[state.serial] = state

    async def _async_update_data(self) -> TankData:
        self._track_addresses()
        seen = self.advertised()
        if not seen and self.data is None:
            # first poll after a restart: wait for an active scan to deliver scan responses
            for _ in range(FIRST_ADVERT_WAIT_SECONDS // 2):
                await asyncio.sleep(2)
                seen = self.advertised()
                if seen:
                    break
        for serial, (_info, adv) in seen.items():
            self.known[serial] = adv
        if not seen:
            raise UpdateFailed("No Mobius device of this tank is advertising")

        last = self.data.devices if self.data else {}
        devices: dict[str, DeviceState] = {}
        errors: dict[str, str] = {}
        tried = False
        # mesh first: one connection to the strongest device that takes one
        for info, adv in _strongest(seen):
            if self._path_down(tried):
                break
            tried = True
            try:
                async with self._lock:
                    await self._with_client(
                        info, lambda c, info=info, adv=adv: self._read_tank(c, info, adv, seen, devices)
                    )
                break
            except CONNECT_ERRORS as err:
                errors[adv.serial] = f"{info.address}: {err}"
        # then direct connections to advertising devices the mesh didn't deliver
        for serial, (info, adv) in seen.items():
            if serial in devices or self._path_down(tried):
                continue
            tried = True
            try:
                async with self._lock:
                    state = self._own_reading(await self._with_client(
                        info, lambda c, info=info, adv=adv: self._read_device(c, info.address, adv)
                    ))
                devices[state.serial] = state
            except CONNECT_ERRORS as err:
                errors[serial] = f"{info.address}: {err}"
        for serial in devices:
            self._failures[serial] = 0
        for serial in (seen.keys() | last.keys()) - devices.keys():
            why = errors.get(serial) or ("skipped: the last connects all failed" if serial in seen else "not seen")
            self._keep_last(serial, last, devices, why)
        if not devices:
            raise UpdateFailed(f"Couldn't read any of {len(seen)} advertising Mobius devices")
        self._check_light_override(devices)
        return TankData(devices)

    def _own_reading(self, state: DeviceState) -> DeviceState:
        """File a reading under the device it came from.

        A garbled advert or mesh list entry names a device wrongly, and the reading would show as a
        new device next to the real one (seen on a Vectra). When the device reports the serial of a
        device already known, the reading is that one's. An unknown reported serial changes nothing:
        some devices may write their serial differently in the advert (AI, docs/01).
        """
        own = state.own_serial
        if own and own != state.serial and own in self.known and p.valid_serial(own):
            _LOGGER.debug("%s answered for %r, a garbled advert or mesh list entry", own, state.serial)
            last = self.data.devices.get(own) if self.data else None
            return replace(state, serial=own, advert=self.known[own], address=last.address if last else state.address)
        return state

    def _keep_last(self, serial: str, last: dict[str, DeviceState], devices: dict[str, DeviceState], why: str) -> None:
        """Count a failed read; the last reading stands in until UNAVAILABLE_AFTER_FAILURES in a row."""
        failures = self._failures[serial] = self._failures.get(serial, 0) + 1
        _LOGGER.debug("%s: read failed (%d in a row): %s", serial, failures, why)
        if failures < UNAVAILABLE_AFTER_FAILURES and serial in last:
            devices[serial] = replace(last[serial], kept=True)

    async def async_tank_command(self, what: str, action: Command) -> float:
        """Start a scene or resume the schedule for the whole tank; this ends any override.

        Returns the time.monotonic() at which the device acknowledged it.
        """
        sent_at = await self._command(what, action)
        self._end_overrides("pumps", "lights")
        return sent_at

    # --- overrides (the app's Live Demo, docs/02) ------------------------------------

    def override(self, kind: str) -> Override | None:
        """The "pumps" or "lights" override running, or None."""
        o = self._overrides.get(kind)
        return o if o is not None and o.ends > dt_util.utcnow() else None

    async def async_load_overrides(self) -> None:
        """The overrides still running from before a restart."""
        for kind, saved in (await self._store.async_load() or {}).items():
            try:
                o = Override.from_dict(saved)
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.debug("Ignoring a saved %s override: %s", kind, err)
                continue
            if o.ends > dt_util.utcnow():
                self._set_override(kind, o, notify=False)

    async def async_override_pumps(self, mode: str, speed: float, duration: timedelta | None = None) -> None:
        """Run every VorTech pump on `mode` at `speed` percent for `duration`, then back to its program."""
        seconds = _override_seconds(self.override_duration if duration is None else duration)
        program = p.pump_program(PUMP_OVERRIDE_MODES[mode], round(speed * 10))
        scene = p.live_demo_scene(p.PrimitiveType.VORTECH, program, seconds)
        sent_at = await self._command("override the pumps", lambda c, group: c.live_demo([scene], group))
        self._set_override("pumps", Override(speed, _ends(seconds), mode=mode, sent_at=sent_at))

    async def async_override_lights(
        self, brightness: float, duration: timedelta | None = None, colours: dict[int, float] | None = None
    ) -> None:
        """Run every light on a fixed colour mix at `brightness` percent for `duration`.

        The mix is `colours` (channel id -> percent; others off), else what each light runs now.
        """
        seconds = _override_seconds(self.override_duration if duration is None else duration)
        lights = self._lights()
        # an empty mapping too: it would send an all-off program
        if colours is not None and not any(ch in d.channels for d in lights for ch in colours):
            raise ServiceValidationError("None of the lights has any of those colours")
        current = self.override("lights")
        mix: dict[tuple[int, ...], dict[int, int]] = {}
        for channels in {d.channels for d in lights}:
            if colours is not None:
                mix[channels] = {ch: round(pct * 10) for ch, pct in colours.items() if ch in channels}
            elif current is not None and channels in current.mix:
                mix[channels] = current.mix[channels]  # a new brightness, same colours
            else:
                # lights whose levels weren't read would count as off
                read = [c for d in lights if d.channels == channels and (c := d.colours())]
                if not read:
                    raise HomeAssistantError(
                        "Can't keep the lights' colours: their levels haven't been read yet, or they're dimmed to 0. "
                        "Give the colours instead"
                    )
                mix[channels] = _average(read)
        dimmer = round(brightness * 10)
        # one Set per program: a Set with one light program per group is what was checked on a tank
        sets: list[tuple[int, bytes]] = []
        for group in sorted({_light_group(d) for d in lights}):
            for channels in sorted({d.channels for d in lights if _light_group(d) == group}):
                levels = dict(mix[channels])
                if p.BRIGHTNESS_CHANNEL in channels:
                    levels[p.BRIGHTNESS_CHANNEL] = dimmer
                else:
                    levels = {ch: round(v * dimmer / 1000) for ch, v in levels.items()}
                program = p.light_program(list(channels), levels)
                sets.append((group, p.live_demo_scene(p.PrimitiveType.VISUAL, program, seconds)))

        async def send(client: MobiusClient, _tank_group: int) -> None:
            for group, scene in sets:
                await client.live_demo([scene], group)

        sent_at = await self._command("override the lights", send)
        self._set_override("lights", Override(brightness, _ends(seconds), mix=mix, sent_at=sent_at))

    async def async_resume(self, what: str) -> None:
        """Back to the schedule: "all" (like the Resume schedule button), "pumps" or "lights"."""
        if what == "all":
            await self.async_tank_command("resume the schedule", lambda c, group: c.exit_scene(group))
            return
        ended = [what]
        if what == "lights":
            # resuming needs only the group, not the channels
            lights = [d for d in (self.data.devices.values() if self.data else []) if d.is_light and _light_group(d)]
            if not lights:
                raise HomeAssistantError("Can't resume the lights: none has been read yet")
            groups = sorted({_light_group(d) for d in lights})
            if any(not d.light_group for d in lights):
                # a light without a sub-group is reached through the tank group: the pumps resume too
                ended.append("pumps")

            async def resume_lights(client: MobiusClient, _tank_group: int) -> None:
                for group in groups:
                    await client.exit_scene(group)

            await self._command("resume the lights' schedule", resume_lights)
        else:
            # pumps have no group of their own: the same override for 1 s ends it (checked on a tank)
            o = self.override("pumps")
            mode, speed = (o.mode or "constant_speed", o.level) if o else ("constant_speed", 50)
            program = p.pump_program(PUMP_OVERRIDE_MODES[mode], round(speed * 10))
            scene = p.live_demo_scene(p.PrimitiveType.VORTECH, program, 1)
            await self._command("resume the pumps' schedule", lambda c, group: c.live_demo([scene], group))
        self._end_overrides(*ended)

    def _lights(self) -> list[DeviceState]:
        """The lights an override can reach: read, with their channels and group known."""
        ready = [d for d in (self.data.devices.values() if self.data else []) if _ready_light(d)]
        if not ready:
            raise HomeAssistantError("Can't control the lights: none has been read yet")
        return ready

    @callback
    def _cancel_override_timers(self) -> None:
        for cancel in self._override_timers.values():
            cancel()
        self._override_timers.clear()

    @callback
    def _set_override(self, kind: str, override: Override, *, notify: bool = True) -> None:
        self._overrides[kind] = override
        if cancel := self._override_timers.pop(kind, None):
            cancel()
        # entities show the end straight away, not at the next poll
        self._override_timers[kind] = async_track_point_in_utc_time(
            self.hass, callback(lambda _now: self._end_overrides(kind)), override.ends
        )
        self._save_overrides()
        if notify:
            self.async_update_listeners()

    @callback
    def _end_overrides(self, *kinds: str, notify: bool = True) -> None:
        for kind in kinds:
            if cancel := self._override_timers.pop(kind, None):
                cancel()
        if "lights" in kinds:
            self._lights_ended_at = time.monotonic()
        if any([self._overrides.pop(kind, None) for kind in kinds]):
            self._save_overrides()
            if notify:
                self.async_update_listeners()

    @callback
    def _save_overrides(self) -> None:
        self._store.async_delay_save(self._overrides_data, OVERRIDES_SAVE_DELAY)

    async def async_save_overrides(self) -> None:
        """Save the overrides now, not after the delay: a reload's coordinator reads them straight away."""
        await self._store.async_save(self._overrides_data())

    def _overrides_data(self) -> dict[str, Any]:
        return {kind: o.as_dict() for kind, o in self._overrides.items()}

    def _check_light_override(self, devices: dict[str, DeviceState]) -> None:
        """Lights say reliably whether an override runs, so a poll corrects what's tracked.

        One ended elsewhere (the Mobius app, a scene) is dropped; one started elsewhere is taken on.
        Only lights an override reaches count, and only readings taken a few seconds after it was
        sent here, or ended here: until then a light may not have taken the broadcast yet.
        """
        tracked = self.override("lights")
        since = tracked.sent_at if tracked else self._lights_ended_at
        if since:
            since += LIGHT_CHECK_GRACE_SECONDS
        lights = [
            d for d in devices.values()
            if _ready_light(d) and not d.kept and d.read_at >= since and d.operation_state is not None
        ]
        if not lights:
            return
        running = [d for d in lights if d.operation_state == p.OperationState.LIVE_DEMO]
        if tracked is not None and not running:
            _LOGGER.debug("The lights' override ended outside Home Assistant")
            self._end_overrides("lights", notify=False)
        elif tracked is None and running and (left := max(d.demo_timer or 0 for d in running)) > 0:
            read = [d for d in running if d.intensity]
            if not read:
                return  # without their levels it would show 100 %: taken on once a poll reads them
            level = max(d.intensity.get(p.BRIGHTNESS_CHANNEL, 1000) for d in read) / 10
            mix: dict[tuple[int, ...], dict[int, int]] = {}
            for channels in {d.channels for d in read}:
                # left out when the colours can't be told: a new brightness reads them again
                if known := [c for d in read if d.channels == channels and (c := d.colours())]:
                    mix[channels] = _average(known)
            _LOGGER.debug("The lights run an override started outside Home Assistant: %s %%, %d s left", level, left)
            self._set_override(
                "lights", Override(level, _ends(left), mix=mix, sent_at=time.monotonic()), notify=False
            )

    async def _command(self, what: str, action: Command) -> float:
        """Send a broadcast; the time.monotonic() at which the device acknowledged it.

        Goes over the open connection if there is one, else through the strongest connectable
        device, else the next. Doesn't wait for the refresh that follows.
        """
        sent_at = await self._send_over_open_connection(what, action)
        if sent_at is None:
            sent_at = await self._send_over_own_connection(what, action)
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{self.name} refresh after {what}"
        )
        return sent_at

    async def _send_over_open_connection(self, what: str, action: Command) -> float | None:
        """Queue the command on the poll's connection; None if no connection is open."""
        while self._queue is not None:
            fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            self._queue.append((what, action, fut))
            try:
                return await fut
            except CONNECT_ERRORS as err:
                # the poll may have moved on to its next connection: queue there, unless the path is down
                if self._path_down(True):
                    raise HomeAssistantError(
                        f"Couldn't {what}: no device of the tank can be connected to right now ({err})"
                    ) from err
        return None

    async def _send_over_own_connection(self, what: str, action: Command) -> float:
        seen = self.advertised()
        if not seen:
            raise HomeAssistantError(f"Can't {what}: no device of this tank is in Bluetooth range")
        last_err: Exception | None = None
        failed = ""
        async with self._lock:  # for all attempts, so poll reads can't slip in between
            for info, _adv in _strongest(seen):
                if self._path_down(last_err is not None):
                    break
                connects = self._connect_failures
                try:
                    return await self._with_client(info, lambda c: _broadcast(c, action, self.data))
                except CONNECT_ERRORS as err:
                    _LOGGER.debug("%s via %s failed: %s", what, info.address, err)
                    last_err = err
                    didnt = "couldn't connect to" if self._connect_failures > connects else "failed via"
                    failed = f"{didnt} {info.address}: {_reason(err)}"
        raise HomeAssistantError(f"Couldn't {what}: {failed}") from last_err


def overrides_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.overrides"


def _ready_light(d: DeviceState) -> bool:
    """A light an override can reach: its channels and group are known."""
    return d.is_light and bool(d.channels) and bool(_light_group(d))


def _light_group(light: DeviceState) -> int:
    """Where light commands go: the light sub-group, else the tank group (as the app does)."""
    return light.light_group or light.group


def _override_seconds(duration: timedelta) -> int:
    seconds = max(1, round(duration.total_seconds())) if duration > timedelta(0) else 0
    if not 0 < seconds <= MAX_OVERRIDE_MINUTES * 60:
        raise HomeAssistantError(f"An override lasts from 1 second to {MAX_OVERRIDE_MINUTES // 60} hours")
    return seconds


def _ends(seconds: int) -> datetime:
    return dt_util.utcnow() + timedelta(seconds=seconds)


def _average(mixes: list[dict[int, int]]) -> dict[int, int]:
    """Channel by channel, like the app's Live Demo does for several lights."""
    channels = {ch for mix in mixes for ch in mix}
    return {ch: round(sum(mix.get(ch, 0) for mix in mixes) / len(mixes)) for ch in sorted(channels)}


def _strongest(seen: dict[str, tuple[Seen, p.Advert]]) -> list[tuple[Seen, p.Advert]]:
    """The two devices to connect to for the whole tank: best signal, pumps before lights."""

    def rank(s: tuple[Seen, p.Advert]) -> tuple[int, bool]:
        light = s[1].is_light
        return s[0].rssi - (LIGHT_BRIDGE_PENALTY_DB if light else 0), not light

    return sorted(seen.values(), key=rank, reverse=True)[:2]


async def _broadcast(client: MobiusClient, action, data: TankData | None) -> float:
    """Send the command; the time.monotonic() at which the device acknowledged it."""
    group = (data.group if data else 0) or await client.tank_group()
    if not group:
        # without a group the Set isn't a broadcast: only the connected device would change
        raise p.ProtocolError("the device reports no tank group")
    await action(client, group)
    return time.monotonic()


async def _get_tolerant(
    client: MobiusClient, attrs: list[int], target: bytes | None, unsupported: set[int]
) -> dict[int, p.AttrValue]:
    """One batched read of `attrs`, less those in `unsupported`; if the device rejects it, one by one.

    Attributes the device answers UNSUPPORTED_ATTRIBUTE for are added to `unsupported`, so the
    next read's batch leaves them out and succeeds in one request.
    """
    wanted = [a for a in attrs if a not in unsupported]
    if not wanted:
        return {}
    try:
        return await client.get_attrs(wanted, target_ipv6=target)
    except p.ProtocolError as err:
        _LOGGER.debug("Batched read failed (%s); reading one by one", err)
    values: dict[int, p.AttrValue] = {}
    for attr in wanted:
        try:
            values.update(await client.get_attrs([attr], target_ipv6=target))
        except p.StatusError as err:
            if err.status == p.Status.UNSUPPORTED_ATTRIBUTE:
                unsupported.add(attr)
                _LOGGER.debug("Attribute %s is unsupported; later reads leave it out", _attr_name(attr))
        except p.ProtocolError:
            continue
    return values


def _physical_values(serial: str, value: p.AttrValue, last: dict[int, int]) -> dict[int, int]:
    """PhysicalValues by element. An element with a no-reading code keeps its `last` value, if any (docs/02)."""
    physical: dict[int, int] = {}
    for i, b in value.items.items():
        if len(b) < 4:
            continue
        if (raw := p.i32(b)) not in p.NO_READING:
            physical[i] = raw
            continue
        _LOGGER.debug("%s: physical value %d has no reading (%d); keeping %s", serial, i, raw, last.get(i))
        if i in last:
            physical[i] = last[i]
    return physical


def _reason(err: BaseException) -> str:
    """An error as text; a TimeoutError has none."""
    if isinstance(err, TimeoutError) and not str(err):
        return "timed out"
    return str(err) or type(err).__name__


def _attr_name(attr: int) -> str:
    try:
        return f"{p.Attr(attr).name} ({attr})"
    except ValueError:
        return str(attr)
