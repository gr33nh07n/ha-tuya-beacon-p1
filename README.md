# Tuya Beacon P1 for Home Assistant (`ha-tuya-beacon-p1`)

Local, cloud-free Home Assistant custom integration for **Tuya Beacon P1** smart bulbs (tested on the **LED BULB B509Z2**, `product_id: bpqbwf8y`).

Unlike standard Tuya BLE devices (supported by `ha_tuya_ble`), Tuya Beacon P1 bulbs do **not** use GATT connections. They communicate via encrypted, connectionless BLE advertisements (XXTEA + CRC-8).

## ESPHome transmission in 1.0.0

Send commands from a nearby ESP32 Bluetooth proxy with the
[Tuya Beacon P1 component](components/tuya_beacon_p1). An ESPHome-only
installation needs no Bluetooth adapter on the Home Assistant host.
Upgrades keep local Bluetooth selected until you change the bulb settings.

Home Assistant builds the encrypted frame and keeps the Beacon key and
rolling counter. The ESP32 receives the 31-byte packet and duration over
the existing encrypted ESPHome API. It advertises the packet at 100–120 ms
intervals, then reports the Bluetooth controller's stop result. The bulb
usually sends no acknowledgement. **Transmitter health** reports the
radio result. Check the physical light separately.

### Choose the transmitter

Use **Settings → Devices & services → Tuya Beacon P1 (B509Z2) → Configure**.
New installations have the same choices during setup.

| Transmitter | Behaviour |
|---|---|
| Local Bluetooth only (BlueZ) | Default. Use the selected Linux controller. |
| ESPHome only | Use the selected ESPHome node. Ignore the local adapter settings. |
| ESPHome with local Bluetooth backup | Prefer the ESP32. Use BlueZ when the node is offline or cannot start the burst. |
| Local Bluetooth with ESPHome backup | Prefer BlueZ. Use the ESP32 if the local adapter is unavailable or rejects preparation of the burst. |

For either backup setting, set both the preferred local adapter index and
**ESPHome transmitter**. Select a connected node with the component installed.
The integration uses the selected Home Assistant entry, so renaming a device
does not redirect commands. Select the new entry if you replace the node.

Each burst uses one radio. A confirmed failure before transmission can
use the other radio. If the connection drops after dispatch, the result
is uncertain. The integration reports the error and reserves the counter.
It never resends that uncertain frame on the backup. A verified counter
correction from the bulb still allows the normal single retry. A rejection
of the bulb address or frame does not trigger a backup send.

### Prepare the ESP32

Tested with ESPHome 2026.12.2 on an ESP32-C3 running ESP-IDF and Home
Assistant Core 2026.12.3. The component uses ESPHome's native action
responses and BLE event callbacks. Check compatibility before changing
ESPHome versions. Standard Bluetooth proxies remain useful receivers.

1. Back up the node configuration. Keep a working recovery image and a
   USB recovery method. If the node also runs sensors, allow for a brief
   interruption during installation.
2. Copy the [component folder](components/tuya_beacon_p1) from this version
   to `components/tuya_beacon_p1` beside the node's YAML file. Updating
   the Home Assistant integration does not update the ESP32 firmware.
3. Enable ESPHome API encryption with a private per-node key. Use a
   randomly generated 32-byte key in Base64 format. Keep it in ESPHome
   secrets. Secure firmware updates too. For a new device or a device
   without encrypted uploads, use USB for the first protected installation.
4. Merge these settings into the existing node configuration. Keep the
   existing board, network, sensors, Bluetooth tracker and proxy settings.
   Avoid duplicate top-level YAML keys. Replace the example address with
   the bulb's Bluetooth MAC address. Add one entry per permitted bulb.

```yaml
api:
  encryption:
    key: !secret beacon_transmitter_api

ota:
  - platform: esphome
    encryption:

external_components:
  - source:
      type: local
      path: components
    components: [tuya_beacon_p1]

tuya_beacon_p1:
  bulbs:
    - "AA:BB:CC:DD:EE:FF"
```

5. Validate and compile the complete configuration. Check that the image
   fits the device's application partition. Install it and reconnect the
   node to Home Assistant's **ESPHome** integration.
6. Confirm that the node offers the `tuya_beacon_p1_send` action. Select
   the node in the bulb settings. Test a light command while watching
   the physical bulb. Check **Transmitter health → last_transmitter**
   and verify a fresh **Last seen** time.

The [complete example](examples/esp32c3.yaml) includes the tracker and
Bluetooth proxy for a new node. Its relative source path assumes this
repository's layout. Keep `esp32_ble.advertising` disabled. The transmitter
needs exclusive use of legacy advertising and cannot share it with a BLE
server, beacon or another custom advertiser. Passive scanning and normal
Bluetooth proxy connections use separate operations.

The node accepts only P1 envelopes for the configured bulb addresses, with
a duration of 300–1500 ms. The ESP32 cannot authenticate the encrypted
contents independently. Protect the API key and limit access to the native
action. Requests without a response ID and overlapping broadcasts are
rejected. If the radio fails to confirm a stop, the component keeps trying
to stop it and refuses new bursts. Check the device logs if this persists.

### Check or undo the change

The **Bluetooth adapter** sensor shows the selected radio. Its attributes
show the mode and each configured radio's status. **Transmitter health**
records the last successful radio and the most recent failure. An ESPHome
readiness check only inspects the connection and action. It sends nothing.
Receiver RSSI cannot prove that the bulb received a command.

To revert, choose **Local Bluetooth only (BlueZ)** and save. Verify local
control before removing the external component from the ESP32. Keep the
encrypted API and OTA settings. The same bulb entry, light, groups, timer
and automations continue to work.

## Advanced controls in 0.9.4

Open **Settings → Devices & services → Tuya Beacon P1 (B509Z2)**. Select
**Configure** on a bulb to change its settings. The bulb’s device page has a
**Night mode** switch and four **Favourite** buttons. Existing light entities,
groups and credentials carry over when you upgrade.

### When the wall switch comes back on

Select **Light on the same wall switch** first. **Power restoration behaviour**
controls what Home Assistant shows after a detected bulb restart. The bulb’s
firmware determines what the LEDs do when power returns.

| Setting | Displayed state after a detected restart |
|---|---|
| Assume on (default) | On |
| Assume off | Off |
| Previous state | The last estimated state before the cut, including unknown |
| Unknown | Unknown until a command, report or manual correction establishes a state |

**Reapply brightness and colour after a power cut** is off by default.
When enabled, it sends the last known brightness and colour or white
temperature once if the estimated state is on. It needs fresh Bluetooth
reception and an available sibling. An off or unknown estimate skips the
restore. The integration leaves the power switch and timer alone.

A new command, another power cut or loss of the evidence stops the restore.
A normal reconnection without a detected restart sends nothing. **Light state
source** and **Last command sent** show a completed restore.

### Night mode

Switch **Night mode** on to limit brightness and use warm white. The defaults
are **15%** and **2200 K**. Change both in **Configure**. If the light is
already on, the switch applies the limit immediately. A dimmer setting stays
dim. If the light is off or unknown, the switch waits for your next request.

Night mode also applies to favourites, recovery and automatic restoration.
Switching it off removes the limit and leaves the light as it is. Home
Assistant remembers the switch across restarts. Night mode controls commands
from this integration. Other controllers and the bulb’s own start-up behaviour
can still change the light.

### Favourites

1. In **Configure**, expand a favourite.
2. Choose **White** and set a temperature, or choose **Colour** and use the colour picker.
3. Set the brightness and save.
4. On the device page, press the corresponding **Favourite** button.

Each button uses a separate brightness setting. The colour picker sets hue
and saturation. The white temperature stays within your calibrated range.
You can rename a button in its entity settings.

| Initial preset | Setting | Brightness |
|---|---|---|
| Favourite 1 | Warm white, 2700 K | 40% |
| Favourite 2 | Daylight, 5000 K | 100% |
| Favourite 3 | Orange | 65% |
| Favourite 4 | Blue | 50% |

### Transitions

Set **Default transition** to 0–300 seconds. The default is **0** for
immediate changes. The standard Home Assistant `transition` field overrides
this setting, including an explicit zero. Favourites use the default.

For example, this action fades a light to 40% and warm white in about six
seconds. Replace the example entity ID with your bulb.

```yaml
action: light.turn_on
target:
  entity_id: light.example
data:
  brightness_pct: 40
  color_temp_kelvin: 2700
  transition: 6
```

Home Assistant sends up to 32 steps. Short transitions may fit only one.
Brightness and white temperature use separate frames. Colour uses the shorter
path around the colour wheel. The radio is free between bursts. Retries,
mode changes and a busy radio can extend a fade. A new command interrupts
the previous fade. Fading to off retains the original brightness for next time.

### Replace the Beacon key

1. Keep the bulb powered and within Bluetooth range.
2. Open the bulb’s integration entry menu and select **Reconfigure**.
3. Enter the new 16-character Beacon key in the masked field.

Home Assistant listens for up to 75 seconds. Two fresh replies from the same
bulb must validate with different counters. Verification sends no command.
If the check fails or you cancel, the saved key stays unchanged. A successful
change reloads only this bulb and retains its identity, options and counter.
The bulb must already use the new key. This operation updates Home Assistant’s
copy and does not pair the bulb.

### Automatic adapter detection

Automatic detection is on by default. Home Assistant remembers a local
fingerprint of the Bluetooth controller address. If Linux moves that
controller from `hci0` to `hci1`, the integration follows it. The
**Bluetooth adapter** sensor shows the active index. Its attributes show
the preferred index and whether automatic detection is enabled.

On first use, the preferred index wins. If that index is missing, a single
available local controller can be selected. With several alternatives and
no match, check **Transmitter health** and choose the intended index.
A missing controller can trigger one immediate retry before the advertising
data has been sent. The integration never repeats an uncertain write on a
different controller.

To use a fixed index or replace a physical controller, turn off **Automatic
adapter detection**, choose the local index and save. Once the new controller
is ready, you can enable automatic detection again.

## Reliability and device information in 0.9.3

### Correct the display or recover the bulb

Open the bulb under **Settings → Devices & services**.

- If you can see the light and the display is wrong, press **Mark as on** or
  **Mark as off**. This changes the state in Home Assistant only. It preserves
  brightness, colour and the timer. Existing automations can still react to
  a state change.
- To send a recovery command, press **Resynchronise and turn on after power
  loss**. After the radio sequence succeeds, the light shows an assumed on
  state. The bulb usually sends no acknowledgement.
- When **Mains power** shows **Likely off**, the integration rejects radio
  commands. Check the switch and wait for reception to resume. The integration
  never queues a failed command for later. **Unknown** still permits control.

After a detected bulb restart the integration stops any old local countdown.
**Time remaining** shows zero with `interrupted_by_restart` set to true.
The integration cannot tell whether the bulb kept its timer. Set or cancel
the timer explicitly to clear this warning. A simple loss of reception leaves
an active countdown intact.

After a restart or manual recovery, the next brightness, colour or temperature
adjustment sends the requested settings before selecting the correct mode.
By default the integration sends nothing when mains power returns.

### Read the device page

| Sensor | Meaning |
|---|---|
| Light state source | The last reason for the displayed on or off state. This includes a command, correction, timer, restart estimate, bulb report or saved state. |
| Last command sent | The last complete action successfully transmitted for this bulb. The `completed_at` attribute records when the action finished. |
| Last command duration | Seconds from the start of that action through its last reply wait. Includes transition delays, all frames and retries. Excludes queue and slider merge time. |
| Sibling status | Whether the selected light is available. Its own on or off state does not affect this value. |
| Last power interruption | Estimated start of the last interruption detected from a restart heartbeat. |
| Last interruption duration | Estimated seconds without power. The attributes show the full heartbeat gap and the first returning heartbeat time. |
| Estimated power cycles today | Detected restarts since local midnight. Counts each detected restart once, even across an entry reload. |
| Best Bluetooth receiver | The strongest recent verified local adapter or proxy. Its `rssi_dbm` attribute gives the signal strength. |
| Bluetooth reception quality | A grade for that incoming signal. Excellent starts at −65 dBm, good at −75 dBm and fair at −85 dBm. Weaker signals are poor. |

The receiver comparison runs every 15 seconds. Readings expire after 90 seconds.
Signal strength measures reception at the scanner. A successful send means the
local radio advertised the command. Neither measurement confirms the light output.
Corrections and failed actions leave the last completed command unchanged.

The interruption sensors need a configured sibling. Each new estimate uses a
large jump in the Beacon heartbeat sequence. The estimate allows 10 seconds
between each switch operation and the nearest heartbeat, based on a typical
20-second heartbeat interval. The duration stays unknown for gaps of 20 seconds
or less. Missed packets and Home Assistant downtime can increase the estimate.
No sensor measures voltage or watts.

The integration saves command history, the most recent interruption and
limited heartbeat evidence locally. It can compare a fresh heartbeat with a
baseline up to three minutes old, or up to 24 hours old after both signals
were lost. A changed sibling discards previous switch evidence. Saved
evidence alone never declares the bulb online or changes the light on startup.

## Shared wall switches

Open the bulb's device page. Under **Sensors**, **Mains power** estimates
whether the fitting has power. A bulb can be powered while its light is off.

| Mains power | Evidence |
|---|---|
| Likely on | A recent verified Bluetooth packet arrived from this bulb. |
| Likely off | Both bulbs were reachable. Then Bluetooth reception expired and the selected light became unavailable within the same three-minute window. |
| Unknown | Home Assistant has no fresh packet and cannot confirm a joint loss. This includes startup and Bluetooth silence alone. |

The estimate uses the last reception time. Bluetooth expires after 90 seconds.
The other bulb can take longer to become unavailable. During a short cut the
estimate can stay at **Likely on**. A network fault affecting both bulbs can
look like a power cut. **Never use this estimate to check electrical isolation.**

### Configure the shared switch

Use this option only if both bulbs share a mechanical wall switch.
Choose the power restoration behaviour that matches your bulb.

1. Open **Settings → Devices & services → Tuya Beacon P1 (B509Z2)**.
2. Select **Configure** on the Beacon bulb.
3. In **Light on the same wall switch**, select a single light that reports
   its own availability. A Zigbee bulb with availability reporting works well.
4. Save the settings. Allow time for a fresh Beacon heartbeat while the
   other light is available. To disable this feature, clear the field and save.

The setting is optional. Without it, **Mains power** can show **Likely on** or
**Unknown**. The integration makes no changes to the light based on reception.

With the setting enabled, a likely power cut changes the assumed light state
to off. The integration checks for a large forward jump in the incoming
heartbeat sequence when power returns. This can detect a brief interruption
even if the other bulb still reports off. The other bulb must be available
or return within five minutes of the restart heartbeat while fresh heartbeats
continue. A new loss of reception cancels the pending change. If the sequence
continues normally after both links fail, the previous light state resumes.

The light's `power_source` attribute shows how the integration set its
power state. `shared_switch` means an inferred cut or restart. `previous`
means reception resumed without a restart. A command, bulb report or timer
expiry takes priority over a pending recovery.

The shared switch sends no commands unless you enable automatic restoration.
The two bulbs keep independent power controls, brightness and colour.
The estimate cannot confirm the actual light output or detect every restart.
It requires a fresh heartbeat before it applies any saved switch evidence.

## Bulb settings introduced in 0.9.0

Open **Settings → Devices & services**. Find **Tuya Beacon P1 (B509Z2)** and
select **Configure** on the bulb entry. Each bulb has its own settings. Saving
a change reloads that entry. You do not need to enter the Beacon key again.

| Setting | Default | How to use it |
|---|---|---|
| Local Bluetooth adapter index | Existing adapter | Use the number in the detected adapter name. For example, enter `0` for `hci0`. |
| Restore last known light state | On | Keep the last power state, brightness, white temperature, colour and active mode across reloads and restarts. |
| Warmest white | 2000 K | Enter the measured colour temperature at the warm end. |
| Coolest white | 6500 K | Enter the measured colour temperature at the cool end. |
| Reverse white temperature control | Off | Enable this if the bulb gets cooler as you select a warmer white. |
| Combine slider changes within | 75 ms | Use 0–300 ms. Set 0 to send each change separately. |
| Bluetooth transmission duration | 500 ms | Use 300–1500 ms. Shorter transmissions can miss the bulb. Keep the default if reception is unreliable. |

### Restoring the light

**Restore last known light state** updates the display when Home Assistant
starts. This setting sends no Bluetooth commands. Home Assistant also remembers the last brightness and both colour
settings while the light is off. If you upgrade from a version that did not
save the light state, the first startup may show the light as off. Use the
light control once to establish the desired state.

The bulb usually sends a heartbeat without reporting its power or colour.
If another controller changes the light while Home Assistant is offline,
the restored state can differ from what you see.

### Calibrating white

Use measured endpoints between 1000 K and 12000 K. The warm value must be
lower than the cool value. For example, if the endpoints measure 2700 K
and 5700 K, the middle of the slider represents 4200 K. The same mapping
applies to commands and temperature reports. Calibration changes the scale
in Home Assistant. The physical range of the LEDs stays the same.

### Setting a switch-off timer

1. With the light on, set **Switch-off timer** to 1–86400 seconds.
2. Check **Time remaining** on the device page. The `finishes_at` attribute
   gives the estimated finish time.
3. To stop the timer early, press **Cancel switch-off timer** or set the
   duration to 0. Switching off the light from this integration also
   cancels a known active timer.

The integration sends the clock time before a new countdown. The bulb runs
the timer. The editable duration stays still while **Time remaining** updates
every 30 seconds and every second in the final minute. Replacing the timer
sets a new deadline. Home Assistant saves the deadline separately from the
light state and resumes the display after a restart. It never restarts the
hardware countdown automatically.

At expiry, Home Assistant assumes the light switched off. The display
cannot prove that the bulb received the command. A lost transmission,
an undetected mains power cut or another controller can change the outcome.

### Moving the sliders

With transitions off, the integration combines overlapping brightness, colour
and white temperature changes before the next transmission. The latest brightness and the
last requested colour mode take priority. Changes that arrive while a
transmission is in progress can share the next one. Power, timer and recovery
actions keep their place in the queue. You can still repeat a command after
the previous one finishes.

With an idle radio, a single slider change waits for the configured merge
time. The integration keeps the 250 ms counter correction window.
If the controller lacks fast advertising intervals, it uses at least 1.6 s
per transmission. The recovery ping keeps its own timing.

## Colour changes in 0.8.6

When switching between white and colour, the integration sends the new settings
before activating the destination mode. This avoids asking the bulb to display
its previous setting while the next command is in transit. Changes within the
same mode keep their existing command sequence and retry timing.

## Diagnostics in 0.8.5

Open the bulb in **Settings → Devices & services**. The **Diagnostic** section has four sensors.

| Sensor | What it tells you |
|---|---|
| Bluetooth adapter | The selected radio, such as `hci0` or ESPHome. Local controller attributes include detected adapters, power, Bluetooth LE, free and total advertising slots, and interval support. |
| Signal strength (RSSI) | The strength of the latest verified bulb packet in dBm. A value of −60 dBm is stronger than −80 dBm. The `receiver` attribute shows which scanner supplied the reading when available. |
| Last seen | When Home Assistant received the last verified packet. The sensor can restore its timestamp across restarts. |
| Transmitter health | Radio readiness and transmission errors. Attributes show the last successful transmitter and time, last failure and last error since setup. |

### Compare Bluetooth proxies

The **Sensors** section shows one **RSSI via …** sensor for each remote
Bluetooth proxy that hears the bulb. Open a sensor to see its receiver,
`last_seen` time and `last_rssi_dbm`. These sensors use each proxy’s own
verified observations, including those from passive receivers. The local
adapter is separate.

Every 15 seconds, the integration reads Home Assistant’s scanner cache.
It never starts a scan or sends a command for these readings. Once a reading
is 90 seconds old, the next check sets that sensor to `unknown`. The last
reading and timestamp remain in its attributes until the next observation
or entry reload. A proxy needs to report a reception time to appear.

### Where the commands go

By default Home Assistant uses the **local Linux Bluetooth adapter**.
For a virtual machine, pass the adapter through to the guest. The setup form
lists local adapter indexes. Existing entries keep their preferred index.

An ESPHome Bluetooth proxy can hear packets from the bulb. Its standard proxy
API needs the external P1 component to send advertisements. Home Assistant chooses which
receiver supplies a packet. If the receiver changes, RSSI readings can change
even when the bulb stays in the same place. A strong proxy reading does not
measure the signal from the local transmitter to the bulb.

The integration clears RSSI and turns off **Connectivity** after 90 seconds
without a verified packet. **Last seen** retains its timestamp. A cached packet
keeps its original age. Restoring the timestamp alone never turns on connectivity.

### Repairs and troubleshooting

The integration checks the selected radios at setup and once a minute when
the radio is idle. The checks read controller or API information. **Ready** means
the selected transmitter passed the checks or successfully advertised a command. The
bulb does not normally acknowledge a light command.

Open **Settings → System → Repairs** for a failed transmission, a receiver
registration failure or two consecutive failed controller checks. While a
bulb has no mains power, its silence alone does not trigger a repair.
A successful check clears a missing or powered-off adapter warning.
After a denied write, a general transmit error or a slot release failure,
send a normal command after resolving the problem to confirm recovery.

Use **Download diagnostics** on the device or integration entry for a snapshot.
The integration omits the Beacon key, Bluetooth addresses, scanner names,
packet contents and rolling counter. Home Assistant adds its standard system
and integration information. Review the file before sharing it.

## Upgrading from the original integration

This fork builds on [M4th12’s integration](https://github.com/M4th12/ha-tuya-beacon-p1).
It keeps the original domain, entity identifiers and counter storage. Back up your
installation before switching. Keep the device entry and replace the integration
directory as a unit. Use only one update source for this domain.

Each bulb processes one action at a time. Bulbs on the same adapter take turns
advertising. BlueZ checks for a free slot and requests a five-second
timeout where supported and releases the confirmed slot after transmission.
Other applications can still claim a slot between the check and allocation.

A normal command waits an extra 250 ms for a delayed counter correction.
If the bulb requests another correction after one retry, use the recovery button.
For BlueZ error `0x11`, check the adapter index and USB pass-through on the
Home Assistant host. To send through an ESPHome proxy, install the external
component and select it in the bulb settings.

Run `python -m unittest discover -s tests` in a Home Assistant Core Python environment.
Tests use simulated radio traffic. Install the ESPHome integration's
`aioesphomeapi` dependency for those tests. Run `python3 tests/firmware/run.py`
with a C++17 compiler to simulate the firmware's Bluetooth event handling.

## Features

- **ESPHome transmission** supports an encrypted ESP32 proxy, an optional backup radio and hosts without a local Bluetooth adapter.
- **Advanced controls** include a power restoration policy, optional setting restoration, night mode, transitions, four favourites, key replacement and automatic adapter detection.
- **Full RGB + CCT light (`COLOR_TEMP` + `HS`)**: power, white brightness (`10–1000`), white colour temperature (`2000–6500 K`), and HSV colour (`DP 11` + `work_mode` `DP 2`).
- **Switch-off timer** with clock synchronisation, a remaining time sensor and a cancel button.
- **Connectivity sensor (`binary_sensor`)**: tracks the bulb's periodic encrypted `0xD007` heartbeat (~15–25 s interval, 90 s timeout) to show whether Home Assistant is receiving verified packets.
- **Automatic counter resync (`SnReplyResp`)**: listens passively for encrypted `0xD007` `SnReplyResp` packets from the bulb and automatically updates the rolling 24-bit counter (and retries once) after power loss or accidental Tuya app usage.
- **Blackout recovery button (`button`)**: sends a P1 ping (`0x03`), waits for `SnReplyResp` to resync the 24-bit counter, and turns the bulb on (`0x07`).
- **Fast BlueZ transmission**: uses BlueZ Management extended advertising with explicit `100–120 ms` intervals (`MGMT_ADV_PARAM_INTERVALS`) and a default `0.5 s` burst duration (with automatic fallback to `1.6 s` on older kernels/controllers).

## Requirements

- A local Linux Bluetooth controller (for example `hci0`) or an ESPHome node with the P1 component.
- Home Assistant's built-in **Bluetooth** integration enabled (used passively for `0xD007` `SnReplyResp` and heartbeat reception).
- For local BlueZ transmission in Docker, the host must provide access to Bluetooth management operations. ESPHome-only transmission needs no additional host capabilities. A typical BlueZ configuration uses the following settings.

```yaml
network_mode: host
cap_add:
  - NET_ADMIN
  - NET_RAW
```

## Installation

### Via HACS (Custom Repository)

1. Open **HACS** → **Integrations** → menu (`⋮`) → **Custom repositories**.
2. Add `https://github.com/gr33nh07n/ha-tuya-beacon-p1` with category **Integration**.
3. Install **Tuya Beacon P1 (B509Z2)** and restart Home Assistant.

### Manual

1. Copy `custom_components/b509z2_ble` into your Home Assistant `config/custom_components/` directory.
2. Restart Home Assistant.

## Configuration

Go to **Settings → Devices & services → Add integration** and search for **Tuya Beacon P1 (B509Z2)**.

| Field | Description |
|---|---|
| **Name** | Friendly name of the bulb |
| **MAC address** | Bulb Bluetooth MAC address (e.g. `AA:BB:CC:DD:EE:FF`) — used automatically to derive the advertised local name (`Base64(MAC)[:8]`) and header byte (`CRC-8(MAC)`) |
| **Beacon key** | 16-character ASCII Tuya Beacon key for the device/home (never share it publicly!) |
| **Transmitter** | Local Bluetooth, ESPHome or a preferred radio with backup |
| **ESPHome transmitter** | Connected ESPHome entry with the P1 component |
| **Local Bluetooth adapter index** | Linux Bluetooth adapter index (`0` = `hci0`) |
| **Initial counter** | Optional (default `0` — auto-resyncs via `SnReplyResp` on first ping/command) |

> **Upgrading from v0.4–v0.6:** Existing entries without `mac` automatically learn and persist the bulb's MAC address from the first authenticated `0xD007` heartbeat packet (~15–25 s after startup).

## Verified B509Z2 (`bpqbwf8y`) Data Points

| DP | Type | Length | Function | Format |
|---:|---|---:|---|---|
| `1` | Bool (`1`) | 1 | `switch_led` | `0` = off, `1` = on |
| `2` | Enum (`4`) | 1 | `work_mode` | `0` = `white`, `1` = `colour`, `2` = `scene`, `3` = `music` |
| `3` | Int (`2`) | 4 (BE) | `bright_value_v2` | `10..1000` |
| `4` | Int (`2`) | 4 (BE) | `temp_value_v2` | `0..1000` (`2000–6500 K`) |
| `7` | Int (`2`) | 4 (BE) | `countdown_1` | `0..86400` seconds |
| `11` | Raw (`0`) | 4 | HSV colour | `[H u16 BE 0..360][S u8 0..100][V u8 0..100]` |
| `18` | Raw (`0`) | 6 | Time sync | `00 64 [unix_ts u32 BE]` (sent before starting the countdown) |

## Protocol Overview

### Host → Bulb (TX)
Legacy 31-byte BLE advertisement:
- `02 01 01` — Flags
- `09 09 <8 ASCII bytes>` — `Base64(bulb_mac)[:8]`
- `11 07 <16 encrypted bytes>` — big-endian XXTEA block encrypted with the 16-char Beacon key

Plaintext (16 bytes):
- `[0]`: cmd (`0x07` = DP control, `0x03` = ping)
- `[1]`: `CRC-8(bulb_mac)` (poly `0x07`, init `0x00`)
- `[2:5]`: 24-bit big-endian rolling counter (`sn`)
- `[5:14]`: payload (9 bytes, zero-padded; ping uses `02 00 00...`; DP uses `[dp_id, dp_type, dp_len, ...data]`)
- `[14]`: `CRC-8(plaintext[1:14])` (poly `0x07`, init `0x00`, excludes cmd byte)
- `[15]`: flag (`0x00` single-frame, `0x80` first frame of split 16-byte DP)

### Bulb → Host (RX)
`AD Type 0xFF` Manufacturer Specific Data, Company ID **`0xD007`** (`07 d0` LE), followed by 27 bytes:
- `[0]`: `(version << 6) | cmd` (`version = 0`)
- `[1:7]`: 6-byte bulb MAC
- `[7:11]`: 4-byte big-endian `recv_sn`
- `[11:27]`: 16-byte big-endian XXTEA ciphertext (`plaintext[0:4] == recv_sn`)

Key messages in `plaintext[4:14]`:
- `cmd == 4, body[0] == 0x00` (`SnReplyResp`): `bulb_sn = u24_be(body[1:4])` — resync next TX counter to `(bulb_sn + 1) & 0xFFFFFF`.
- `cmd == 4, body[0] == 0x02`: periodic empty heartbeat (~15–25 s).
- `cmd in (5, 6)`: DP upload `[dp_id, dp_type, dp_len, ...data]` (supported if emitted).

## Limitations

- The B509Z2 does not send DP status feedback after normal commands, so power/brightness/colour state is optimistic until a DP upload packet is received.
- Scene and music modes are not exposed yet (music uses the phone microphone).
- Radio tests cover Linux with BlueZ and an ESP32-C3 using the external ESPHome component. Other boards and stacks need hardware validation.

## License

MIT — see [LICENSE](LICENSE).

The bundled icons and logos in `custom_components/b509z2_ble/brand/` (used natively by Home Assistant 2026.3+) are sourced from [home-assistant/brands](https://github.com/home-assistant/brands/tree/master/core_integrations/tuya). Tuya is a trademark of its respective owner.
