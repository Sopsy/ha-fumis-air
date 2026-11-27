# Fumis AIR for Home Assistant

Monitor your fireplace and adjust supported controls from Home Assistant. This unofficial integration connects to **Fumis AIR**, **Barbas Opti-Air**, **Austroflamm Air+Control**, and **Tulikivi Senso** over Bluetooth. Controller communication stays local.

The Fumis WiRCU Wi-Fi module and other Fumis controllers are not supported by this integration.

<!-- ha-marketplace:exclude-start -->
![Fumis AIR icon](custom_components/fumis_air/brand/icon.png)
<!-- ha-marketplace:exclude-end -->

## Install and connect

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-fumis-air&category=integration)
<!-- ha-marketplace:exclude-end -->

You need **Home Assistant 2026.12.0 or later** and a [Bluetooth adapter](https://www.home-assistant.io/integrations/bluetooth/) or an [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy/) with active connections enabled.

1. Open **Settings → Marketplace → Add from link**. Add `https://github.com/sopsy/ha-fumis-air` and install **Fumis AIR**. Connect GitHub if Marketplace asks.
2. Close the controller's phone app. If the controller requires a PIN, follow the [local adapter](#local-bluetooth-pairing) or [ESPHome proxy](#esphome-bluetooth-proxy) steps before continuing.
3. Open **Settings → Devices & services** and configure the discovered controller, or select **Add device or integration** and search for **Fumis AIR**. Make sure the selected model matches your controller's label; Home Assistant checks communication before saving, but it can't verify the model. If the check fails, fix the problem and try again in the same form.

## Change or remove a controller

In **Settings → Devices & services**, open **Fumis AIR** and use the controller entry's menu:

- **Reconfigure** corrects the model without removing the entry. Home Assistant checks communication before applying the change. Entities supported by both models keep their IDs; model-specific entities may change.
- **Delete** removes the controller from Home Assistant and releases its connection. It doesn't reset or unpair the controller.

The controller's Bluetooth address identifies it in Home Assistant. There's no separate network address to update when you change adapters or proxies.

## Readings and controls

Open the controller's device page to see its entities. Optional controls and diagnostics may need to be enabled there first.

| Entities | Fumis AIR, Barbas Opti-Air, Austroflamm Air+Control | Tulikivi Senso |
| --- | --- | --- |
| Status and temperatures | Controller status, core and flue gas temperatures, flue draft | Controller status, core and firebox temperatures, flue draft |
| Air control | Automatic air control, manual air position | Automatic air control, manual air position, manual air duration (installer setting) |
| Heating controls | Heat control mode, power level, room temperature target | Fuel type, room temperature setpoint, room temperature control |
| Burn readings | Burn history | Burn history, fuel advice, heat charge, heat output, total heat delivered |
| Diagnostics | Controller, motor and sensor faults; input readings | Controller, motor and sensor faults; input readings |
| Installer maintenance | Reset event records, reset service timer, actuator test | Reset event records, reset service timer, actuator test, factory reset |

Availability depends on your controller's settings and connected sensors.

- **Input readings:** **Input 1 reading** through **Input 6 reading** are disabled by default and don't require installer access. Each enabled input polls every second. Enable only the inputs you need: extra Bluetooth requests can slow updates. **Core temperature** updates every 30 seconds.
- **Air control:** Changing **Manual air position** switches to manual control. Turn **Automatic air control** back on to hand control back to the fireplace.
- **Burn history:** Each burn shows its duration and recorded averages, but no timestamp. On Senso, **Burn details - latest** is enabled by default.
- **Senso heat estimate:** **Heat output** and **Heat charge** calculate calibrated thermal power (rounded to 10 W) and stored core charge (%) from **Core temperature**, **Heat output reference**, and **Maximum core temperature** with 5-minute core smoothing, auto-calibrating the cold baseline whenever the fireplace stays flat in standby for 24 hours so K-type cold-junction bias and floor-sensor drafts don't leave idle power stuck at 100 W or cold charge at 4–10%. Optional Senso settings in the integration options add an external room temperature sensor (auto-calibrating the core offset and tracking room swings), an outer stone thermal lag (1st-order time constant, ~0.55× the measured core-to-surface peak delay; typically 1–2 h uninsulated or 2–3.5 h insulated, applied to **Heat output** only), and active-fire radiant heat from the firebox glass area and glazing type (applied to **Heat output** only). The controller's raw registers remain available as the disabled diagnostic **Controller heat charge** and **Controller heat output** sensors (note that the controller's own 80% add-wood advice and 120% overheating alarm follow its raw reading). **Total heat delivered** integrates the calibrated **Heat output** into cumulative kWh independently of whether **Heat output** is enabled or displayed in another unit, and restores both the cumulative total and auto-calibration across restarts.

Fumis AIR, Barbas, and Austroflamm offer fixed-power, room-temperature, and LED brightness controls. Temperature adjustment needs a configured room-temperature input.

Senso offers fuel selection, brightness and beeper presets, and a room-temperature setpoint. Its **Room temperature control** switch and **Room temperature setpoint** appear only if the installer enabled room-temperature control on the controller; reload the integration after changing that setting.

### Example: Notify when the door opens

Paste this into a new automation in YAML mode and replace `sensor.fireplace_status` with your **Controller status** entity ID. The displayed state is **Door open** in English; use `door_open` in YAML.

```yaml
alias: Fireplace door opened
triggers:
  - trigger: state
    entity_id: sensor.fireplace_status
    to: "door_open"
actions:
  - action: persistent_notification.create
    data:
      title: Fireplace
      message: The fireplace door is open.
```

The status and enabled diagnostic inputs are polled every second. An input wired to the door contact can report the change first; verify that it reliably tracks the door before using it instead.

### Installer access

Only Home Assistant administrators can change **Advanced controller access** in the integration options. The setting applies to the whole controller:

- **Hidden** (default): Don't add installer settings or maintenance actions.
- **View only**: Show installer entities without allowing writes.
- **View and edit**: Allow protected writes when the safety checks pass. Consult your installer before changing these settings.

Enable the individual installer entities you need. Protected writes require standby, no sensor faults, and valid readings from 0 °C to 50 °C (inclusive): **Core temperature** and **Firebox temperature** on Senso, or **Flue gas temperature** on the other models.

On Senso, **Heat output reference** is used to estimate heat output and skips the live temperature check. It still requires **View and edit**, standby, no sensor faults, and a value from 0 to 50 kW in 0.1 kW steps.

Maintenance actions include event and service-timer resets, actuator testing, and factory reset (Senso only). An **Actuator test** runs for two seconds before Home Assistant tries to stop the output. Selecting **Off** stops a running test early or sends a standalone stop command. Don't rely on a Bluetooth disconnect to stop a test. If stopping fails, check the controller before using the fireplace.

## Bluetooth pairing

Pair on the adapter or proxy Home Assistant actually uses. Pairing with your phone doesn't pair Home Assistant. Put the controller in pairing mode if its manual requires it.

### Local Bluetooth pairing

Run `bluetoothctl` on the Linux host that owns the adapter. On Home Assistant OS, type `login` at the [local host console](https://contributors.home-assistant.io/os/operating-system/debugging/#the-local-console), not in the Terminal & SSH app. For Home Assistant Container, use the host shell, not the container.

1. In `bluetoothctl`, use `list` and `select <adapter-address>` first if there are multiple adapters. Then run:

   ```text
   power on
   agent KeyboardOnly
   default-agent
   scan le
   ```

2. When the controller appears, run `pair AA:BB:CC:DD:EE:FF` with its actual address. Enter the PIN, including any leading zeroes.
3. Check `info AA:BB:CC:DD:EE:FF` for `Paired: yes`, then run `trust AA:BB:CC:DD:EE:FF`. If it's still connected, run `disconnect AA:BB:CC:DD:EE:FF`. Run `scan off` and `exit`, then return to Home Assistant.

### ESPHome Bluetooth proxy

If a read fails because the Bluetooth link isn't encrypted, Fumis AIR requests pairing and retries the read. For a controller with a fixed PIN, merge this example into the ESP32 proxy's existing configuration and keep `esp32_ble_tracker`. Replace the example address and set `fumis_air_passkey` in ESPHome's `secrets.yaml` to your PIN as an integer (`0` if your PIN is `000000`).

```yaml
esp32_ble:
  io_capability: keyboard_only
  max_connections: 4

bluetooth_proxy:
  active: true
  connection_slots: 3

ble_client:
  - mac_address: "AA:BB:CC:DD:EE:FF"
    id: fumis_air_pairing
    auto_connect: false
    on_passkey_request:
      then:
        - ble_client.passkey_reply:
            id: fumis_air_pairing
            passkey: !secret fumis_air_passkey
```

Allow one slot for the passkey helper in addition to your proxy slots. Keep `auto_connect: false` so Home Assistant owns the connection and the helper only answers the PIN request. Install the updated proxy configuration and retry setup. See ESPHome's [passkey examples](https://esphome.io/components/ble_client/#passkey-examples) for other methods.

## Troubleshooting

- **No controller found:** Close the phone app, check Bluetooth range, and confirm your adapter or proxy supports active connections. If the controller is already added, reload its entry rather than adding it again.
- **Setup fails:** Check the error in the confirmation form and verify that the selected model matches your controller. For an existing entry, check its error message; Home Assistant retries failed startup connections.
- **Pairing fails:** Check the PIN and the pairing setup for the adapter or proxy in use. Pairing on the host won't help if Home Assistant connects through a proxy. For a configured controller that can no longer be paired, check **Settings → System → Repairs**. The warning clears when the controller can be read again.
- **Want to use the phone app?** Disable the Fumis AIR integration entry to release the connection. Re-enable it after closing the app.
- **Reporting an issue:** Choose **Download diagnostics** from the integration entry's menu. The report includes the model, integration settings, Bluetooth reachability, supported optional features, firmware version, and polling status. The integration doesn't export Bluetooth addresses, PINs, custom device names, or raw register values.

## Development

The [register profiles](custom_components/fumis_air/profiles/) share definitions in `common.yaml`; each model supplies its differences. Entity names and labels for state and option keys are in [`translations/en.json`](custom_components/fumis_air/translations/en.json).

### Design choices

- **Brightness and beeper volume:** Home Assistant uses five named presets (0%, 25%, 50%, 75%, 100%) because those are the only values that change brightness or volume on the Senso controller. The controller can still report intermediate values: 40% displays as **Medium**, the next higher preset, without writing 50% back.
- **Manual air position:** The automatic mode bit and manual position share a register. The percentage spans the model's usable range, so on Senso a manual setting of 0% sends a raw position of 20, not zero.
- **Polling:** Registers are grouped into 1-second, 30-second, and 5-minute tiers so slower readings don't fill the fast batch, and due tiers are coalesced into shared Bluetooth requests to minimize frame overhead. With the default Senso entities, polling core temperature every 30 seconds leaves room for one optional input in the fast batch without an extra Bluetooth request.
- **Reconnecting:** A failed connection attempt can keep the adapter or proxy busy for over a minute, so polls wait 5 seconds before trying again, doubling up to one minute. Changes you make still connect at once, and polling resumes immediately when Home Assistant sees the controller again after losing track of it.
- **Burn-history layout:** Listing addresses by burn slot makes it easier to check a whole record against the model's register map. An address isn't necessarily the same measurement on every model: `11541` holds average water temperature on Airmaster and average heat output on Senso.
- **Live write checks:** Dashboard values can be stale, so the integration checks live limits and safety conditions before writes that depend on them. Switching back to fixed power doesn't require a working room-temperature input, so you can leave temperature adjustment even if that input is unavailable.
- **Showing changes:** A write reads back the written registers (and any directly mirrored registers) that enabled entities use, on the same connection, and shows the result before the action finishes. Otherwise the dashboard would flip back to the old value while a poll runs. Controls that affect live readings (such as air control, actuator tests, and Senso heat-reference settings) then refresh the 30-second tier without re-polling 5-minute settings or burn history.
- **Upstream parameter range fix:** The official AirMaster apps' parameter table lists `NominalDraft` (register `7703`, 0.1 Pa scale) with a factory default of `120` (12.0 Pa) alongside a typo range of `0-30`. The profile allows `0-300` (0.0–30.0 Pa) so factory-default readings remain valid.
- **Timed actuator tests:** The start command contains an output and level, but no duration. Home Assistant times the test and attempts an explicit stop even if the test is cancelled, rather than relying on the controller to stop on disconnect.

### Bluetooth register protocol

[`protocol.py`](custom_components/fumis_air/protocol.py) uses the controller's BLE GATT service `0xFFF0`. Each frame is 10 bytes: five big-endian 16-bit words.

- **Read:** Write up to five register addresses to `0xFFF1`, repeating the last address to fill the frame. Read the values from `0xFFF2` in the same order and discard the padding. The profile determines how to interpret each word (signedness, scale, or bit fields).
- **Write:** Send the target address to `0xFFF1` and the value to `0xFFF2`. Each frame repeats its word five times, but this writes just one register. A value that doesn't fit its signed or unsigned 16-bit word is rejected, not truncated or split across registers.

Both operations wait after sending the address so the controller can settle: 300 ms by default (matching all four official apps), and 150 ms on Tulikivi Senso (verified working on hardware). A shared lock keeps another operation from replacing that address before the data step. Multi-step commands are encoded before the first write, but a dropped connection can still interrupt them.

### Tests

Run the test suite, branch coverage, lint, and strict type checks with Python 3.14:

```sh
python -m pip install -r tests/requirements.txt ruff==0.17.6
ruff check custom_components tests
ruff format --check custom_components tests
python -m mypy --strict custom_components/fumis_air
python -m coverage run --branch --source=custom_components/fumis_air -m pytest tests
python -m coverage report --show-missing
```

CI requires more than 95% coverage for each integration module and 100% for the config flow.