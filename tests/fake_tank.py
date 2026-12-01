"""A fake tank: devices in Bluetooth range whose BLE connections are FakeDevices."""

import asyncio
import struct
from types import SimpleNamespace

from bleak.exc import BleakError

from custom_components.mobius import protocol as p

from .test_client import FakeDevice

PAN = 0x405F
MOD = "custom_components.mobius.coordinator"


def device_attrs(name: bytes, serial: bytes | None = None) -> dict[int, bytes]:
    """A pump's attributes; its SerialNumber is `serial`, else its name."""
    return {
        p.Attr.NAME: name.ljust(16, b"\x00"),
        p.Attr.SERIAL_NUMBER: (name if serial is None else serial).ljust(14, b"\x00"),
        p.Attr.PRIMITIVE_TYPE: b"\x04",
        p.Attr.ERROR_STATE: b"\x00\x00",
        p.Attr.GROUP_BITMAP: struct.pack("<Q", 0b11),
        p.Attr.OPERATION_STATE: b"\x03",
        p.Attr.OPERATION_MODE: struct.pack("<H", 34),
        p.Attr.CURRENT_SCENE: b"\x00\x00\x00\x00",
        p.Attr.SCENE_TIMER: b"\x00\x00",
        p.Attr.SCENE_TIMEOUT: struct.pack("<H", 3600),
        p.Attr.PHYSICAL_VALUES: struct.pack("<i", 2330),
    }


class Tank:
    """Two pumps in range; `down` addresses fail to connect, `log` records connections in order."""

    def __init__(self):
        self.seen = {
            serial: (SimpleNamespace(address=addr, rssi=rssi), p.Advert(42, serial, PAN, False))
            for serial, addr, rssi in (("SERIAL_A", "AA:AA", -70), ("SERIAL_B", "BB:BB", -60))
        }
        self.down: set[str] = set()
        self.attempts: list[str] = []  # every connect, in order, failed or not
        self.connections: list[FakeDevice] = []
        self.log: list[str] = []
        self.gate: dict[str, asyncio.Event] = {}
        self.disconnect_error = False
        # address -> attributes that differ from device_attrs()
        self.attrs: dict[str, dict[int, bytes]] = {}

    async def connect(self, _cls, ble_device, _name, **_kw):
        addr = ble_device.address
        self.attempts.append(addr)
        if addr in self.gate:
            await self.gate[addr].wait()
        if addr in self.down:
            raise BleakError(f"{addr} timed out")
        serial = next((s for s, (info, _adv) in self.seen.items() if info.address == addr), addr)
        dev = FakeDevice(device_attrs(addr.encode(), serial.encode()) | self.attrs.get(addr, {}))

        async def disconnect():
            # log what this connection was for, in the order connections finish
            sets = any(f.op in (p.Op.SET_ATTR_V1, p.Op.SET_ATTR_V2) for f in dev.received)
            self.log.append((addr, "command" if sets else "read"))
            if self.disconnect_error:
                raise BleakError("disconnect failed")
            return True

        dev.disconnect = disconnect
        self.connections.append(dev)
        return dev
