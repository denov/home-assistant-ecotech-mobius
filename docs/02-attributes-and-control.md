# 02 — Attributes, state and control

What the integration reads from and sends to a device. Transport and framing are in [01-ble-transport.md](01-ble-transport.md). Everything below was checked on the test tank (end of this file) unless it says otherwise.

## Test tank

Observed 2026-10-17 to 2026-10-18 through an ESPHome proxy. Tank panId `0x405f`, tank group 2:

- 2 × VorTech MP40w G3 QD (model 42), one of them the sync partner of the other
- 3 × Radion (model 195), PrimitiveType 1
- 1 × Vectra L2 (model 149), PrimitiveType 5. No proxy could hear it over BLE; it was reached through the mesh only.

## Attributes

An attribute has a u16 id and holds one or more elements. Each element is a fixed-size little-endian value.

| id | name | encoding / notes |
|---|---|---|
| 3 | SerialNumber | ASCII, 14 characters: the serial in the advert and the mesh list (`751600B76DRBBA` on an MP40, `B05F0120DCRBCB` on a Radion, read 2026-11-30) |
| 4 | Model | u16, the same model id as in the advert |
| 5 | Name | ASCII, NUL padded. The MP40s report "MP40"; the Radions report it blank |
| 8 | PrimitiveType | u8, the device kind: 1 light, 2 pump, 3 doser, 4 VorTech wave pump, 5 Vectra return pump. 1, 4 and 5 were seen; 2 and 3 weren't |
| 101 | PhysicalValues | i32 per element, element index = the measurement (below) |
| 104 | OperationState | u8: 1 Live Demo (an override, below), 2 scene running, 3 following the schedule |
| 105 | OperationMode | u8, the running program (below) |
| 107 | ErrorState | u16, 0 = no error. The names the integration shows for other values are `ERROR_STATES` in `sensor.py`; none were seen |
| 108 | GroupBitmap | u64, the device's groups (below) |
| 401 | CurrentScene | u16 scene id; 0 = none |
| 402 | SceneTimeout | u16 seconds, the length of the scene |
| 403 | SceneTimer | u16 seconds left |
| 405 | LiveDemoTimeout | u16 seconds, the length of the last Live Demo (below). Read 3600 before any |
| 406 | LiveDemoTimer | u16 seconds left of a Live Demo; 0 when none runs |
| 407 | LiveDemoScene | the Live Demo to run (below). Readable: a light answered with its channel list, all at 0 |
| 901 | SupportedColorChannels | lights: one u8 channel id per element |
| 1001 | NetworkedThreadDevices | 28-byte elements, the mesh device list (below) |
| 1005 | MeshLocalAddresses | 16-byte IPv6 elements; element 0 is the device's own mesh-local address |
| 1500 | Intensity | lights: u16 per element, element index = channel id (below) |
| 1504 | MaxPower | lights: i32 per channel id (e.g. 45600 for cool white, 500 for moonlight). Not used |

`protocol.py` (`Attr`) names a few more ids that the integration doesn't read.

The integration reads ids 5, 8, 107, 108, 104, 105, 401, 403 and 402 together in **one** Get. PhysicalValues and, for lights, Intensity are read in separate Gets. A pump answers a Get of 1500 with status 7 (unsupported attribute), which fails the whole request, so it isn't put in the shared batch.

AI devices (issue #1) reject the shared batch the same way, with status 7, so at least one of its attributes is unsupported on them. Which one isn't known yet.

## PhysicalValues (101)

The answer comes back as **several blocks** of the same attribute, each with its own start index, e.g. MP40 indices 1–2, 4–7 and 10–11. Unreported indices are absent, not zero.

| index | value | unit | seen on |
|---|---|---|---|
| 1 | driver temperature | °C | MP40 (41), Radion (55–59), MP10 (38, issue #2) |
| 2 | motor temperature | °C | MP40 (45), MP10 (34, issue #2) |
| 3 | cluster temperature | °C | Radion (50–55) |
| 4 | motor power: what the whole pump draws (below) | W | MP40 (1–38), Vectra (127), MP10 (1–2 at ~1100 rpm, issue #2) |
| 5 | motor speed | RPM | MP40 (494–2842), Vectra, MP10 (1136, issue #2) |
| 6 | battery voltage | V | Vectra (0: no battery backup attached) |
| 7 | input voltage | V | MP40 (31), Radion (34–35), Vectra, MP10 (23, issue #2) |
| 8 | internal temperature | °C | |
| 10 | motor temperature from stator resistance | unknown | MP40 (0). No sensor |
| 11 | flow, calculated from speed (below) | GPH | MP40 (800–4985); Vectra reported 0 |
| 14 | module temperature | °C | Radion (75–79) |
| 16 | second cluster temperature | °C | |

The Vectra also reported temperatures. Indices 8 and 16 weren't seen; their meaning and unit are assumed. The MP10 values come from a user's screenshot (issue #2), not raw frames.

**No reading: 65534 and 65535.** An element sometimes reads 65534 or 65535 (`0xFFFE`, `0xFFFF`: a u16 code in the i32), which no measurement can be. In Home Assistant's history of the test tank from 2026-11-20 to 11-30 it happened 7 times, always on "MP40 - 2"'s motor power (index 4) and always during its nightly Nutrient Transport (23:51 to 23:57). The other values of the same read were normal, and so was the next poll. MP40 1 ran Reefcrest at that time and never reported it. The pump's hourly energy statistics show the same jump at 23:00 on 21 nights since 2026-10-18, so it has happened from the start.

The names come from the Mobius app's list. It also names 9 fan speed, 12 supply current, 13 fan voltage and 15 motor spinning. The app never reads 12, and it shows motor power (4) only for Vectra pumps.

**AI devices use other units** (reported in issue #1, not yet checked against raw frames):

| index | AI value | read as |
|---|---|---|
| 1 | 644, 876 | tenths of a °C (64.4 °C, 87.6 °C); assumed |
| 7 | 24555 | mV (24.6 V) |

The sensors the integration creates are `PHYSICAL_SENSORS` in `const.py`.

### Motor power at the wall (4)

Checked on 2026-11-30 on both test-tank MP40s, with a Kill A Watt plug-in meter between the pump's power brick and the wall. Speeds were set with the Mobius app's Live Demo (Constant Speed); Feed mode was started from the integration.

| MP40 | speed | Kill A Watt | index 4 |
|---|---|---|---|
| 1 | 494 rpm (Feed mode) | 1.1 W | 1 |
| 1 | 1542 rpm | 6.5 W | 6 |
| 1 | 2101 rpm | 14.7 W | 15 |
| 1 | 2824 rpm | 35.9 W | 36 |
| 2, after cleaning | 2105 rpm | 15 W | 15 |
| 2, after cleaning | 2832 rpm | 37 W | 38 |

- **Index 4 is what the whole pump draws at the wall**, power brick included, within 1 W. Despite its name it isn't the motor alone, and nothing is left over for the driver. So the `energy` sensor (doc 03) is the pump's real consumption.
- It's whole watts only, so readings of a few watts are coarse.
- EcoTech's [QuietDrive datasheet](https://www.marine-aquatics.eu/inshop/files/ecotech-marine/VorTech_QD_QUIETDRIVE_Datasheet_info-en.pdf) rates the MP40wQD at 9–38 W (the test pumps are the later G3 QD). Full speed fits, but 9 W isn't a floor: at 1542 rpm the pump drew 6.5 W.
- **A dirty wet side shows up as more power at the same speed.** Before its wet side was cleaned, MP40 2 reported 19 W at 2099 rpm against MP40 1's 15 W at 2097 rpm, and 8 W at 1570 rpm against 6 W at 1546 rpm. After cleaning it matched MP40 1.

### Flow (11) is calculated

Both MP40s report the same flow at the same speed, whatever they draw: 3608 and 3611 GPH at 2097 and 2099 rpm, while one drew 15 W and the other 19 W. So the pump calculates flow from its speed; nothing measures it. The ratio isn't fixed: 1.57 GPH per rpm at 999 rpm, 1.68 at ~1550, 1.72 at ~2100 and 1.75 at ~2840.

## OperationMode (105)

Values seen:

| value | mode |
|---|---|
| 2 | Schedule (lights) |
| 32 | Constant speed (Vectra; MP40s during a Live Demo) |
| 34 | Reefcrest (MP40) |
| 37 | Sync slave (the MP40 paired to the other one) |
| 40 | Feed mode (both MP40s, during Feed mode) |
| 50 | see below |
| 66 | EcoSmart Back slave (an MP40 set to the app's "EcoSmart Back" mode; it ran at 999 rpm while its master ran at full speed) |

A Radion reports **50** while it's the device the client is connected to over BLE. Read through the mesh at the same moment, it reports its real mode (2). This was seen whenever a light was read directly, and the next mesh read showed Schedule again. So the integration prefers a pump as the bridge (doc 03).

The integration names more modes (`OPERATION_MODES` in `const.py`). Unknown values show as `unknown_<n>`.

## Groups (108)

`GroupBitmap` is a u64. Bit 0 is always set. The **tank group** is `g` for the lowest set bit at position `g − 1` with `g` from 2 to 31. Bits 32–63 hold light sub-groups.

The **light sub-group** is `g` for the lowest set bit at position `g − 1` with `g` from 32 to 63 (the app's `parseSubGroupBitmap`). Commands meant only for lights go to it.

Seen: pumps `0x03` (group 2), lights `0x2000000000000003` (group 2, light sub-group 62).

## Scenes

A scene is a temporary program that runs on the whole tank, then hands back to the schedule.

- A scene is **active** when `CurrentScene != 0` and `SceneTimeout > 0`. `SceneTimeout` read 3600 with no scene active, so `CurrentScene` alone decides.
- Time left is `SceneTimer` in seconds.

Scene ids the integration uses:

| id | scene |
|---|---|
| 1 | Feed mode |
| 3 | All off |
| 8 | All on |

Other ids are shown as `custom_<n>`.

## Control

Each command is a single **group broadcast**: one Set frame sent to the BLE-connected device, with the tank group in the top 6 bits of `rsv0` (`rsv0 = (rsv0 & 0x03) | group << 2`). The firmware passes it to every device in that group over the mesh. No CoAP relay is needed.

### Start a scene

Set `CurrentScene` (401) to one 4-byte element: `scene id u16 | 0 u16`.

Feed mode on the test tank, op 24, group 2:
```
payload = 91 01 | 00 | 01 | 04 | 01 00 00 00
          attr401 idx0 count1 len4  id=1, 0
rsv0    = 2 << 2 = 0x08
```

- The device answered status 0.
- On the next poll both MP40s were in OperationMode 40 (Feed mode) at ~800 GPH and 1 W, and the scene was active with ~10 min left. The device picks the length itself.
- The second MP40 was reached by the broadcast through the mesh. So one Set is enough for the whole tank.

The trailing u16 was always sent as 0. Whether another value changes the scene length hasn't been tested.

### Resume the schedule

Set `OperationState` (104) to `03`, as the same group broadcast:
```
payload = 68 00 | 00 | 01 | 01 | 03
```

The device answered status 0. On the next poll no scene was active and the MP40s were back on Reefcrest and Sync slave.

## Mesh device list (1001)

Read with start index 0 and count "all". The test tank's device list has 30 elements of 28 bytes; unused ones are all zero.

| bytes | field |
|---|---|
| 0–7 | interface id: the low 8 bytes of the device's mesh-local IPv6 |
| 8–9 | u16, varies per device (e.g. `0x1fb0`). Not used |
| 10–11 | always 0 so far |
| 12–13 | model (u16 LE) |
| 14–27 | serial, 14 ASCII characters |

- A device's mesh-local IPv6 is the first 8 bytes (the mesh prefix) of the connected device's own `MeshLocalAddresses[0]`, followed by the entry's interface id.
- **The list includes the connected device itself.** A relayed request to yourself gets no answer, so read the connected device directly.
- On the test tank, the list from one MP40 held all 6 devices, including the Vectra that no proxy could hear.
- Through one connection, the state batch plus PhysicalValues took 0.3–0.5 s per device. A direct BLE connection takes ~2 s per device.

## Light channels (901, 1500)

`SupportedColorChannels` lists the channel ids a light has. `Intensity` holds one u16 per channel, at **element index = channel id**, in tenths of a percent (1000 = 100 %).

Channel ids seen on the test tank's Radions:

| id | channel | | id | channel |
|---|---|---|---|---|
| 1 | Brightness (master dimmer, not a colour) | | 21 | UV |
| 16 | Cool white | | 22 | Warm white |
| 17 | Blue | | 23 | Violet |
| 18 | Royal blue | | 31 | Moonlight white |
| 19 | Green | | 32 | Moonlight blue |
| 20 | Red | | 100, 101 | storm and cloud probability (effects, not colours) |

The integration also names ids 24–30 and 33–38 for other Radion models (`CHANNELS` in `const.py`); those weren't seen.

At 11:30 local time: blues, UV and violet at 770 (77.0 %), whites, green and red at 128–129 (12.9 %). Moonlight read 0 in daytime.

## Live Demo: overrides (404–407)

The Mobius app's **Live Demo** runs a program for a while, then the device goes back to its schedule by itself. The integration uses it for pump and light overrides (doc 03). Checked on the test tank on 2026-11-30 with `tools/mobius_cli.py` (`pumps`, `lights`, `resume-lights`).

### The command

One Set of `LiveDemoScene` (407), as a group broadcast like the other commands (Control, below). Each element:

```
primitive u8 | 00 00 00 | scene id u16 = 1 | timeout u16 (s) | name: 16 bytes of 0 | program
```

- A device runs the element whose primitive type (attribute 8) is its own and ignores the others. So a pump program can go to the tank group: the lights carry on.
- The app puts one element per program in the same Set, each as its own attribute entry (start index 0, count 1).
- The app always sends 7200 s (2 h). **10800 s (3 h) also worked**: both MP40s counted down from it. Longer wasn't tried; the field is a u16.
- When no device of the tank supports 407, the app sends `LiveDemoSceneNero` (404) instead: the scene record without the 4-byte prefix. The name suggests AI's Nero pumps. Not tried; the Radion answered 404 with status 7.

**Pump program** (13 bytes): the mode, then its parameters, zero padded. Constant speed (1), Lagoon (2), Reefcrest (3), Nutrient Transport (4) and Tidal Swell (5) take only a speed: i16, in tenths of a percent (750 = 75 %). The app's other modes take more parameters (`M.PumpParameterEntry`).

Constant speed at 50 % for 60 s, to tank group 2:

```
04 000000 | 0100 | 3c00 | 00 × 16 | 01 f401 00 × 10
```

Both MP40s ran OperationMode 32 (constant speed) at ~1910 rpm and 11 W for 60 s, then went back to Reefcrest and Anti-Sync. At 70 % they ran ~2270 rpm.

**Light program**: one `channel id u8 | level i16` per channel, in tenths of a percent. It must list **every** channel in `SupportedColorChannels` (901), in that order. A Radion silently ignored a program that left out 100 and 101 and listed the rest sorted by id (the Set still answered status 0). Channel 1 (Brightness) dims the colours: at 200 (20 %), 1000 showed as 199 and 239 as 46 in `Intensity`. The app sends light programs to the **light sub-group** (Groups), so the pumps carry on.

### While it runs, and ending it

- Read through the mesh, a device in a Live Demo reports OperationState 1 and counts LiveDemoTimer down. Its `Intensity` shows the dimmed levels, with the dimmer in channel 1.
- **A pump connected to directly reports OperationState 3 from then on**, and its LiveDemoTimer stops, even read later through the mesh. It keeps running the program and still ends on time. So whether an override runs can't be read reliably; the integration keeps track itself (doc 03). Hanging up after sending changes nothing. A light connected to directly still reported state 1.
- Under the schedule, channel 1 of `Intensity` keeps whatever the last Live Demo set; read 0 before any.
- **Resume the schedule** (OperationState 3, Control) ends it: to the tank group for everything, to the light sub-group for the lights only (checked).
- Pumps have no sub-group. **Sending the same program with a 1 s timeout ends a pump Live Demo**: both MP40s were back on their programs within 3 s (checked).
- A sync partner (Sync, Anti-Sync, EcoSmart Back) runs the Live Demo too. Once, "MP40 - 2" (Anti-Sync) went back to Anti-Sync after ~15 s while its master kept going; in 4 other runs it held to the end. Not explained yet.

## Open questions

1. The byte order of the source IPv6 in a `DF 1A` relay response (not needed so far).
2. Whether the trailing u16 of a `CurrentScene` set overrides the scene length.
3. What a Vectra reports as flow: index 11 read 0 on a running Vectra L2.
4. The 2 bytes after the status in a Set answer (`00 ffff`).
5. Why a sync partner once left a Live Demo early (Live Demo, above).
6. Whether starting a scene (e.g. Feed mode) ends a Live Demo. The integration assumes it does.
7. Live Demo timeouts above 3 h, and whether the u16 is read as signed.
