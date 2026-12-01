# 03 — Home Assistant integration behaviour

What `custom_components/mobius` does, built on the protocol in [01](01-ble-transport.md) and [02](02-attributes-and-control.md). Tests in `tests/` are derived from this spec; when behaviour changes, this file changes first.

## Discovery and setup

- The manifest matches adverts by the Mobius service UUID (`01ff0100-…`) on connectable devices. The local name `MOBIUS` is also accepted.
- Model, serial and panId are only in **scan responses**, so they need active scans. HA runs ESPHome proxies passively, so the integration asks for active scans itself: it registers an ACTIVE callback per Mobius address.
  - It asks only for addresses that belong to this tank, or that it can't place yet. Once a scan response shows an address belongs to another tank, its active scan is dropped. A neighbour's tank doesn't keep our proxy busy.
- One config entry per tank. Its unique id is the panId as 4 hex digits.
  - A discovery flow waits up to 60 s for a scan response, then aborts with `no_scan_response`.
  - The user flow lists the tanks in range that aren't set up yet.
    - If every tank in range is already set up, it aborts straight away with `all_configured`. It doesn't scan.
    - If no tank is in range yet, it runs an active scan (up to 60 s) as a progress step, so the wizard shows it's scanning. It then lists what it found, or aborts with `no_devices_found` or `all_configured`.
- The entry stores `devices`, a map of address → `[model id, serial]`. It is updated whenever a scan response adds or changes an address. After a restart, passive adverts are then enough to know which device is at which address.

## Devices and entities

- A **tank** device is identified by `tank_<panId>`. Every pump and light hangs off it through `via_device`. The tank device holds:
  - the `scene` sensor (`feed_mode`, `all_off`, `all_on`, … or `none`),
  - `scene_remaining` (duration; 0 when no scene is active),
  - the `feed_mode` switch: on while Feed mode runs; turning it on starts Feed mode, turning it off resumes the schedule,
  - the buttons `all_off`, `all_on` and `resume`,
  - the override controls (Overrides, below): the `pump_override` and `light_override` sliders, the `pump_override_mode` select and the `override_duration` setting.
- The tank's scene comes from the devices read in the latest poll. A reading kept from an earlier poll (see Polling) doesn't count: it may show a scene that has since ended. When no device was read in the latest poll, the scene is unknown.
- Earlier versions had a `feed_mode` button and binary sensor. Setup removes them from the entity registry.
  - The switch takes over the button's entity ID, in the `switch` domain (`button.mobius_tank_405f_feed_mode` → `switch.mobius_tank_405f_feed_mode`), so it matches the tank's other entities. Without this, Home Assistant would build a new ID, which since 2026.10 starts with the device's area (e.g. `switch.tank_mobius_tank_405f_feed_mode`).
  - A switch that already exists keeps its ID.
- Each pump or light is a device, identified by its serial and named by its own name, or else its model, plus the last 4 characters of the serial. Its entities are:
  - `mode` (OperationMode name; unknown values show as `unknown_<n>`, with `raw` as an attribute). Its icon shows the device type, using Material Design icons that ship with HA (no EcoTech artwork):
    - lights (PrimitiveType 1): `mdi:light-flood-down`,
    - VorTech wave pumps (4): `mdi:waves`,
    - Vectra and other return pumps (2, 5): `mdi:pump`,
    - dosers (3): `mdi:beaker-outline`,
    - anything else: `mdi:help-circle-outline`.
  - `operation_state` and `error` (diagnostic),
  - a `problem` binary sensor,
  - one sensor per supported PhysicalValues element the device reports (see `PHYSICAL_SENSORS`). AI devices report driver temperature in tenths of a °C and input voltage in mV (doc 02); their sensors are scaled to °C and V (`AI_PHYSICAL_SCALES`).
  - **Lights:** one `channel_<name>` sensor per colour channel the light reports in `Intensity` (e.g. Royal Blue, UV, Cool White), in % with one decimal. Brightness and unknown ids get no sensor. These sensors show the colour mix the light is running right now.
  - **Battery voltage** is created only once it reads above 0 V. Pumps without a battery backup attached report 0 V.
  - Devices that report motor power also get an `energy` sensor (below).
- Entities are added when a poll first reports their device or value. They are never removed while the entry is loaded.
- AI (Aqua Illumination) devices get `Aqua Illumination` as their manufacturer; all others get `EcoTech Marine`.
- **Removing a device:** a pump or light that the last poll didn't report (e.g. it left the tank) can be deleted from its device page. One that's still reported can't be deleted, because it would come straight back. The tank device can't be deleted either.

## Polling

- The tank is polled every 60 s. Reading a device means one batched state read and one PhysicalValues read; lights (PrimitiveType 1) also get one `Intensity` read. A light's `SupportedColorChannels` is read once, the first time it's read; overrides need it. If the device rejects the batch, the state attributes are read one by one. An attribute a device answers with status 7 (unsupported) is remembered for its model, so later reads of any device of that model leave it out of the batch. The entry stores these as `unsupported` (model id → attribute ids), so they survive restarts. Removing and re-adding the integration clears them, e.g. after a firmware update adds an attribute.
- **Mesh first, then direct.** Relayed reads take ~0.5 s per device and a direct connection ~2 s (measured, doc 02), so the mesh is the default.
  1. **Bridge.** Connect to the strongest advertising device of the tank; if that fails, try the next strongest. Read the bridge itself directly.
     - **Pumps bridge before lights.** A light read over a direct connection reports OperationMode 50 instead of its real mode (doc 02), so lights count as 10 dB weaker when ranking. A pump within 10 dB of the strongest light is picked first. A light still bridges when no pump is close.
     - A light that bridges anyway keeps the mode of its last reading (from the mesh) instead of 50. With no earlier reading, its mode is unknown.
  2. **Mesh.** In the same connection, read the mesh list (`NetworkedThreadDevices`). Read every other listed device through the relay. This reaches devices no proxy can hear, such as a return pump under the stand.
  3. **Direct fallback.** A device whose relayed read failed, but which advertised in the last 300 s, gets its own direct connection after the bridge is released.
- Relayed requests wait 5 s, with one retry. A device that's off the mesh can't stall a poll for long.
- Devices learned from the mesh list get entities like any other device. Their model and serial come from the list.
- **Garbled serials don't make devices.** An answer can arrive garbled; once, a mesh list entry with a mangled serial made a second Vectra, with the real one's readings.
  - Adverts and mesh list entries whose serial isn't printable ASCII are ignored (doc 01).
  - Each read includes the device's own SerialNumber (attribute 3). When it's the serial of another device the integration already knows, the reading is filed under that one. An unknown reported serial changes nothing, in case a device writes its serial differently in its advert (AI devices, doc 01).
  - At setup, devices whose serial isn't printable ASCII (made by 0.4.x) are removed with their entities.
- **No-reading codes aren't values.** A PhysicalValues element that reads 65534 or 65535 (doc 02) keeps the device's previous value for that element. If there's none, the element is left out of the reading. The sensors and the energy total (below) never take the code: before 0.5.1, one 65534 W reading added about 1.5 kWh to a pump's energy.
- A device seen at several addresses is reached at the one with the strongest RSSI.
- The first poll after a restart waits up to 40 s for adverts before failing. HA then retries setup.
- **Keep the last reading.** A device that fails to read, or isn't seen, keeps its last reading. After **3** failed polls in a row its entities go unavailable. The next successful read brings them back.
- **Fail fast.** When **2 connection attempts in a row** fail, anywhere in the integration (poll or command), the integration treats the radio path (proxy or adapter) as down. The current poll then stops making connections: the devices it hasn't read count as failed reads, as above. Every poll still makes at least one attempt, so recovery is noticed on the next poll.
- **One connection at a time.** The integration holds one BLE connection at a time, under a lock.
  - A poll takes the lock per connection (the bridge, then each direct fallback). A command doesn't wait for it: it uses the poll's connection (see Commands).
  - Each attempt is a single connect; there's no retry inside a poll.
  - A failed disconnect doesn't lose the reading.
  - The GetOpCodes result is cached per device after the first connection, so later connections skip that round trip.

## Commands (switch and buttons)

- A command sends one tank-wide broadcast through one connected device. The firmware relays it over the Thread mesh to the rest of the tank.
  - Feed mode (switch on), All off and All on set `CurrentScene` with the tank group in `rsv0`.
  - Resume schedule and Feed mode off set `OperationState = 3` (Schedule).
  - The tank group comes from the last poll, or is read from the device if the integration has none yet.
- The command tries the device with the strongest signal first, then the next strongest. It stops after 2 connection failures in a row, counting failures from polls just before it. So with a radio path that is down, a press makes one attempt.
- **A command goes ahead of polling.**
  - While a poll's connection is open, or being opened, the command is sent over that connection instead of a new one. The poll sends it before its next device read, so the command waits for at most one device read and never for a connect of its own.
  - When no poll connection is open, the command connects on its own. It holds the connection lock for all of its attempts, so poll reads can't run in between.
  - If the poll's connection fails before the command is sent, the command connects on its own too.
- Failure raises `HomeAssistantError("Couldn't <what>: <reason>")`, which the UI shows.
- Success triggers a refresh, so the scene sensors update. The command returns as soon as the device has acknowledged it; it doesn't wait for that refresh.
- If the device reports no tank group (0), the command fails rather than reaching only the connected device: a Set without a group isn't a broadcast.
- The switch and buttons are always available, because commands don't depend on the last poll. The switch's state is unknown until a poll reads the scene.
- **The switch shows the new state straight away.** Once the device acknowledges a command, the switch shows on (or off) without waiting for a poll. It shows what the devices report again once a device has been read after the command. A reading from before the command, even in the same poll, doesn't count. If no device is read after the command within 120 s, the switch goes back to the last reported state.

## Overrides

An override runs the pumps or the lights on a fixed program for a while, then they go back to the schedule by themselves. It's the Mobius app's Live Demo (doc 02).

- **Pumps:** every VorTech pump (PrimitiveType 4) runs one program at one speed: constant speed, Lagoon, Reefcrest, Nutrient Transport or Tidal Swell. Return pumps (Vectra) aren't changed.
- **Lights:** every light holds one colour mix at a master brightness. Without given colours, each colour stays where the lights run it at the moment the override starts (averaged over lights with the same channels whose levels were read). Given colours set those channels; the others are off.
  - Changing the brightness of a running light override keeps its colours.
  - Before the first poll has read a light (and its channels), a light override fails with "none has been read yet". Keeping the current colours also needs their levels.
  - Given colours none of the lights has, or an empty `colours`, are refused, rather than sending an all-off program.
  - Each light program goes out in a Set of its own, to the light's sub-group: lights of two models (different channels) in one sub-group get two Sets. One program per Set is what was checked on a tank.
  - A light's channels are read until it answers with some, then kept. A light that doesn't support the attribute isn't asked again.
- An override lasts from 1 second to 9 hours. 3 hours was checked on a tank; the app always uses 2.
- **Actions** (`services.yaml`):
  - `mobius.override_pumps`: `speed` (%), `mode` (default constant speed), `duration`.
  - `mobius.override_lights`: `brightness` (%, default 100), `colours` (channel name → %, e.g. `royal_blue: 40`), `duration`.
  - `mobius.resume_schedule`: `what`: `all` (default, like the Resume schedule button), `pumps` or `lights`.
  - Without `duration`, the tank's `override_duration` setting applies. `config_entry_id` picks the tank; it's needed only with more than one.
- **Dashboard controls** on the tank device:
  - `pump_override` and `light_override` (0–100 %): the running override's speed or brightness, unknown when none runs. Setting one starts an override for `override_duration`, or changes the running one (which starts the duration again).
  - `pump_override_mode`: the program `pump_override` starts; while a pump override runs, it shows that override's program. Changing it changes the running override too, for the time it had left. If that command fails, the setting stays as it was. A restart restores the setting, not a program an action chose.
  - `override_duration` (minutes, default 120): a configuration setting, restored after a restart, like the mode.
  - Like the buttons, they're always available.
- **Ending one:** `resume_schedule` with `lights` resumes the light sub-groups only; it needs a light's group, not its channels. A light without a sub-group can only be reached through the tank group, which resumes the pumps too, so the pump override is ended as well. With `pumps`, it sends the pump override again with a 1 s timeout, since pumps have no sub-group (doc 02). Feed mode, All off, All on and Resume schedule end both overrides, as far as the integration is concerned.
- **The integration keeps track of overrides itself.** Pumps can't be asked reliably: a pump connected to directly reports Schedule from then on, though it keeps running the override (doc 02). The sliders show an override until its end time, and go unknown then without waiting for a poll.
  - Overrides are saved in Home Assistant's storage (`.storage/mobius.<entry id>.overrides`), so a restart doesn't forget them: one that hasn't ended is restored with its level, program or colours, and end time. Removing the tank's entry deletes the file.
  - **Lights correct it.** A light reports its override reliably (OperationState 1 and LiveDemoTimer), even read directly. So after each poll, the lights an override reaches (channels and group known) decide, if they were read freshly: none in an override means it ended elsewhere (the Mobius app, a scene), and it's dropped. With none tracked, lights in an override mean one was started elsewhere: it's taken on, with the brightness the lights report, their colours before the dimmer, and the time left of the longest timer. It's taken on only once a light's levels have been read; otherwise it would show 100 %. Colours dimmed to 0 can't be told, so they aren't kept: a new brightness then needs the colours given.
  - Only readings taken at least 5 s after the integration last started or ended a light override count. A light read right after the command may not have taken the broadcast yet, and a poll that was reading while a resume went out mustn't bring the override back.
  - A light's LiveDemoTimer is read only while it reports an override, so polls cost nothing extra otherwise.
  - **Pumps can't correct it.** A pump override started or ended in the Mobius app isn't known.
  - A VorTech pump that reports `schedule` while a pump override runs shows `live_demo` instead, whether read directly or through the mesh: once connected to directly, it keeps saying Schedule.
- Unloading the tank cancels the end-of-override timers and saves the overrides straight away, so a reload reads them at once rather than before the delayed save; they stay for the next load.

## Energy

- `energy` (kWh, `total_increasing`) integrates motor power over time, between fresh readings only. A kept reading isn't counted twice.
  - On MP40s, motor power matches a plug-in meter at the wall within 1 W (doc 02). So this is the pump's real consumption, power brick included.
  - The pump reports whole watts, so at a few watts the total is approximate.
  - Gaps longer than 1 hour (e.g. HA was stopped) add nothing.
  - The total is restored after a restart, even when the pump was unavailable at the time.
- Voltage and power sensors use the `measurement` state class, so they get long-term statistics.

## Known gaps

- Model 195's product name isn't known, so it shows as "Radion (model 195)".
- A Radion read over a direct connection reports OperationMode 50 instead of its real mode (docs/02). Pumps are preferred as the bridge, and a bridging light keeps its last mode (see Polling). Only on a tank with no pump in range, right after setup, is its mode unknown.
- Vectra pumps are read-tested through the mesh only (a Vectra L2). Whether a Vectra reports flow is unknown: GallonsPerHour read 0.
- Overrides were checked on VorTech MP40s and Radions (model 195) only. AI devices may need `LiveDemoSceneNero` (404) instead (doc 02), which isn't sent.
- Whether a scene such as Feed mode ends a running override is assumed, not checked (doc 02).
