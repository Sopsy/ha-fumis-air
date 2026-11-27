# Fumis AIR for Home Assistant

Monitor your fireplace and adjust supported controls from Home Assistant. This unofficial integration connects to **Fumis AIR**, **Barbas Opti-Air**, **Austroflamm Air+Control**, and **Tulikivi Senso** over Bluetooth. Controller communication stays local.

## Install and connect

You need **Home Assistant 2026.12.0 or later** and a [Bluetooth adapter](https://www.home-assistant.io/integrations/bluetooth/) or an [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy/) with active connections enabled.

1. Open **Settings → Marketplace → Add from link**. Add `https://github.com/sopsy/ha-fumis-air` and install **Fumis AIR**. Connect GitHub if Marketplace asks.
2. Close the controller's phone app. If the controller requires a PIN, follow the [local adapter](#local-bluetooth-pairing) or [ESPHome proxy](#esphome-bluetooth-proxy) steps before continuing.
3. Select your controller in the setup form, choose its model if asked, and confirm. If the form isn't open, use **Settings → Devices & services → Add integration** and search for **Fumis AIR**. Connection errors appear on the integration entry after you confirm.

## Readings and controls

Open the controller's device page to see its entities. Optional controls and diagnostics may need to be enabled there first.

- **Door open:** Use the `Door open` state of **Controller status** in automations. The status and enabled diagnostic inputs are both polled every second, but an input wired to the door contact can report the change without waiting for the controller to enter its `Door open` operating state. Confirm that the input reliably tracks the door before using it in an automation.
- **Input readings:** **Input 1 reading** through **Input 6 reading** are disabled by default and don't require installer access. Each enabled input polls every second. Enable only the inputs you need: extra Bluetooth requests can slow updates. **Core temperature** updates every 30 seconds.
- **Air control:** Changing **Manual air position** switches to manual control. Turn **Automatic air control** back on to hand control back to the fireplace.
- **Burn history:** Each burn shows its duration and recorded averages, but no timestamp. On Senso, **Burn details - latest** is enabled by default.
- **Senso heat estimate:** **Total heat delivered** uses **Heat output** to estimate cumulative heat in kWh. Leave **Heat output** enabled for the total to update. The total is restored after restart; it isn't a lifetime reading from the controller.

Fumis AIR, Barbas, and Austroflamm offer fixed-power and room-temperature controls. Temperature adjustment needs a configured room-temperature input.

Senso offers fuel selection, brightness and beeper presets, and a room-temperature setpoint. Its **Room temperature control** switch appears only if the installer enabled it on the controller; reload the integration after changing that setting.

### Installer access

Use **Advanced controller access** in the integration options:

- **Hidden** (default): Don't add installer settings or maintenance actions.
- **View only**: Show installer entities without allowing writes.
- **View and edit**: Allow protected writes when the safety checks pass. Consult your installer before changing these settings.

Enable the individual installer entities you need. Protected writes require standby, no sensor faults, and valid readings from 0 °C to 50 °C (inclusive): **Core temperature** and **Firebox temperature** on Senso, or **Flue gas temperature** on the other models.

Maintenance actions include event and service-timer resets, actuator testing, and factory reset (Senso only). After a timed **Actuator test**, Home Assistant tries to stop the output automatically; **Off** also sends a stop command. Don't rely on a Bluetooth disconnect to stop a test. If stopping fails, check the controller before using the fireplace.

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
- **Setup fails:** Check the error on the integration entry and verify that the selected model matches your controller. Home Assistant retries failed startup connections.
- **Insufficient encryption (GATT error 15):** Check the PIN and the pairing setup for the adapter or proxy in use. Pairing on the host won't help if Home Assistant connects through a proxy.
- **Want to use the phone app?** Disable the Fumis AIR integration entry to release the connection. Re-enable it after closing the app.

## Development

The [register profiles](custom_components/fumis_air/profiles/) share definitions in `common.yaml`; each model supplies its differences.

### Design choices

- **Brightness and beeper volume:** Home Assistant uses five named presets (0%, 25%, 50%, 75%, 100%) because those are the only values that change brightness or volume on the Sens controller. The controller can still report intermediate values: 40% displays as **Medium**, the next higher preset, without writing 50% back.
- **Manual air position:** The automatic mode bit and manual position share a register. The percentage spans the model's usable range, so on Senso a manual setting of 0% sends a raw position of 20, not zero.
- **Polling:** Registers are grouped into 1-second, 30-second, and 5-minute polls so slower readings don't fill the fast batch. With the default Senso entities, polling core temperature every 30 seconds leaves room for one optional input in the fast batch without an extra Bluetooth request.
- **Burn-history layout:** Listing addresses by burn slot makes it easier to check a whole record against the model's register map. An address isn't necessarily the same measurement on every model: `11541` holds average water temperature on Airmaster and average heat output on Senso.
- **Live write checks:** Dashboard values can be stale, so the integration checks live limits and safety conditions before writes that depend on them. Switching back to fixed power doesn't require a working room-temperature input, so you can leave temperature adjustment even if that input is unavailable.
- **Timed actuator tests:** The start command contains an output and level, but no duration. Home Assistant times the test and attempts an explicit stop even if the test is cancelled, rather than relying on the controller to stop on disconnect.

### Bluetooth register protocol

[`protocol.py`](custom_components/fumis_air/protocol.py) uses the controller's BLE GATT service `0xFFF0`. Each frame is 10 bytes: five big-endian 16-bit words.

- **Read:** Write up to five register addresses to `0xFFF1`, repeating the last address to fill the frame. Read the values from `0xFFF2` in the same order and discard the padding. The profile determines how to interpret each word (signedness, scale, or bit fields).
- **Write:** Send the target address to `0xFFF1` and the value to `0xFFF2`. Each frame repeats its word five times, but this writes just one register. A value that doesn't fit its signed or unsigned 16-bit word is rejected, not truncated or split across registers.

Both operations wait 150 ms after sending the address to give the controller time to settle. A shared lock keeps another operation from replacing that address before the data step. Multi-step commands are encoded before the first write, but a dropped connection can still interrupt them.

### Tests

Run the simulated Bluetooth read, write, and pairing tests from the repository root with Python 3.12 or later. The tests use only the standard library.

```sh
python -m unittest discover -s tests
```