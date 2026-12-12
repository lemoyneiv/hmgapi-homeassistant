# Hyundai / Kia / Genesis Gen5W — Home Assistant Integration & HMG-API Mod

Local-first Home Assistant integration (`custom_components/gen5w`) and Gen5W head-unit mod (`hmgapi-homeassistant`) for Hyundai, Kia, and Genesis vehicles running **HMG-API 2.0+** with Home Wi-Fi enabled.

**Zero cloud relays, zero subscriptions, zero cellular dependency.** Everything stays on your own Home Wi-Fi LAN (`wlan0` / `table 95`).

---

## Features

- **Zero-USB Wireless ADB Bootstrap**: Add the integration in Home Assistant via **HACS**, enter your car's Home Wi-Fi IP (`:5555`), and Home Assistant automatically downloads the signed `hmgapi-homeassistant` mod `.zip`, installs it through `hmgapid`, provisions a scoped per-car token, and cleanly disables legacy `hmgapi-openlink`.
- **Caddy Split-DNS & LAN HTTP Ready**: Resolves internal split-DNS hostnames directly against your Home Wi-Fi DHCP router (`wlan0`) and includes a pure-Java TLS 1.2 (`ECDHE-AES-GCM`) + modern ISRG/Sectigo/DigiCert CA stack for Android 4.4 KitKat.
- **Scoped Per-Car Security**: Mints a dedicated per-vehicle token that can only push telemetry for that car — never exposing a global Home Assistant Long-Lived Access Token on the head unit.
- **Live Entities & Queued Wake Inbox**:
  - **Battery & EV**: HV Battery SoC (`%`), BMS Energy (`kWh`), BMS SOH (`%`), Pack Min Temp (`°C`), Est. Range, Remaining Charge Time, AC/DC Charge Limits (`50–100%`), EVSE Plugged In, Charging, Battery Conditioning, Charge Port Door open/close.
  - **Vehicle & Comfort**: 12V Aux Battery (`%`) + 12V Saver, Odometer, Outside Temp, Speed, PIN-protected Door `lock`, Cabin `climate` (temperature + defrost), Seat Heat/Vent, Steering Wheel Heat, and local GPS `device_tracker`.
  - **Wake Queue**: Commands triggered while the car is asleep queue automatically and execute within `<2 s` on the car's next ~30-minute silent wake or arrival (plus `gen5w.schedule_wake` to arm a Micom wake ahead of morning departure).
- **Historical Driving Backfill & Built-In `Gen5W` Sidebar Panel**:
  - Backfills offline driving curves into Home Assistant's Recorder Long-Term Statistics (`async_add_external_statistics`) without bloating `home-assistant_v2.db`.
  - Adds a **`Gen5W`** panel in Home Assistant's sidebar with `1 Hz` interactive speed/battery charts, local GPS route maps, searchable `logcat`/crash browser, **1-click Scrubbed Diagnostic Bundle download** (strips GPS, IPs, MACs, SSIDs, VINs, & tokens for safe sharing), and a **Wireless ADB Mod `.zip` Installer**.
- **In-Car Dashboard & Dead `CONNECT` Button Repurposing**:
  - Glove-friendly dark landscape status screen (`Sync Now`, `Keep Awake +30m`, `Allow Sleep`, `Valet Pause`) plus **2–4 allowlisted Home Assistant Quick-Action tiles** (e.g., Garage Door, Driveway Lights) and `gen5w_button_pressed` events when holding the overhead/bezel `CONNECT` button on Home Wi-Fi.

---

## Quick Start (HACS + Wireless Bootstrap)

1. In Home Assistant, open **HACS → Integrations → ⋮ → Custom repositories**, add `https://github.com/lemoyneiv/hmgapi-homeassistant` as category **Integration**, install **Hyundai / Kia / Genesis Gen5W (HMG-API)**, and restart Home Assistant.
2. Ensure **Home Wi-Fi** and **ADB over TCP while connected (port 5555)** are enabled in the **HMG-API** app on your head unit.
3. Go to **Settings → Devices & Services → Add Integration → Hyundai / Kia / Genesis Gen5W**:
   - Confirm your Home Assistant URL (supports `http://<lan-ip>:8123` or Caddy split-DNS `https://...`).
   - Enter your car's Home Wi-Fi IP address (while the car is connected to Home Wi-Fi) and leave **Bootstrap & pair wirelessly over ADB (:5555)** checked.
   - *(Fallback if the car is asleep)*: Open the **Gen5W** sidebar panel later and click **Wireless Bootstrap & Pair** once the car parks at home, or copy the generated JSON to `HomeAssistant/config.json` on a USB stick.

---

## Building From Source

```sh
sh ./build.sh
```

Produces signed HMG-API and NEMESIS packages under `dist/` and runs all Java unit tests, HMG-API engine tests, head-unit script checks, and Home Assistant Python integration tests.
