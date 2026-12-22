# FLO EV Charger for Home Assistant

Unofficial Home Assistant integration for **FLO home EV chargers** (tested with the **FLO Home X3**; should also work with the X6 and other units on FLO's newer "v3.1 / OCPI" platform).

It talks **directly to the FLO cloud** (the same API the FLO mobile app uses). No MQTT broker or extra container is needed.

**Quality:** meets every rule of Home Assistant's [integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/) up to **Platinum** (self-assessed: see `custom_components/flo_ev/quality_scale.yaml`), with 100% test coverage and strict typing.

> ⚠️ Not affiliated with FLO / AddEnergie. FLO's API is undocumented and may change without notice.

## Features

### Sensors
| Entity | Type | Notes |
|---|---|---|
| Status | sensor | Charger status (`Available`, `Charging`, …) |
| Session state | sensor | `Idle` when nothing is plugged in |
| Power | sensor (kW) | From the session (or amps × volts) |
| Current / Current offered | sensor (A) | During a session |
| Voltage | sensor (V) | During a session |
| Session energy | sensor (kWh) | `total_increasing`, so it works with the Energy dashboard |
| Maximum current | sensor (A) | Connector maximum (diagnostic) |
| Last update | sensor | Last time FLO heard from the charger (diagnostic) |
| Online / Vehicle connected / Charging | binary_sensor | |
| Energy / Cost – last 31 days, last 12 months | sensor | From FLO's charging history summary |
| Energy rate | sensor (currency/kWh) | Rate FLO uses for cost estimates: your own flat rate, or the regional utility rate. No value when cost calculation is off |

### Controls
| Entity | Type | What it does |
|---|---|---|
| Charging session | switch | **On** starts a charging session, **Off** stops it. A vehicle must be plugged in. |
| Cost calculation | select | How FLO estimates charging costs, as in the app: **Custom rate**, **Regional rate** or **Off**. Past sessions keep their cost. |
| Custom energy rate | number (currency/kWh) | Your own electricity rate. Setting it also selects **Custom rate**. Past sessions keep their cost. |
| Charging schedule | switch | Turns the FLO charging schedule on or off |
| Current limit | number (6 A – connector max) | Sets the amps of every charging period in the schedule. Paused periods (0 A) stay paused. **Only takes effect while the schedule is on.** |
| Charge now | button | Ignores the schedule for the current session (same as "charge now" in the app) |
| Access | lock | Locked = restricted access (only your account can charge) |

They use FLO's cloud API (see [docs/API_NOTES.md](docs/API_NOTES.md)). Every control is confirmed on a FLO Home X3. After each command, the state refreshes right away and again after 10 and 30 seconds. If FLO refuses a command, the error appears in the Home Assistant UI.

Data is refreshed every 60 seconds, and every 20 seconds while a vehicle is plugged in or charging.

## Use cases
- **Charge off-peak:** turn the charging schedule on, or start and stop the session from an automation based on your electricity rate.
- **Peak events:** during a utility peak (for example Hydro-Québec winter credits), lower the current limit or pause charging, then restore it.
- **Solar:** raise or lower the current limit to follow your solar production.
- **Know when it's done:** get a notification when a session ends, with the energy delivered.
- **Track energy and cost:** add the charger's energy to the Energy dashboard, with your past history imported.

### Events
The integration fires these events on the Home Assistant bus, which you can use as automation triggers:

| Event | When |
|---|---|
| `flo_ev_session_started` | A charging session starts |
| `flo_ev_session_ended` | The session ends |

Event data: `station_uid`, `station_reference`, `session_id`, `session_state`, `energy_kwh`. Nothing is fired on the first poll after Home Assistant starts.

```yaml
triggers:
  - trigger: event
    event_type: flo_ev_session_ended
actions:
  - action: notify.notify
    data:
      message: "Charging finished: {{ trigger.event.data.energy_kwh }} kWh"
```

## Automation examples

Lower the charging current during a utility peak period, then restore it. The schedule must be on for the limit to apply:

```yaml
triggers:
  - trigger: time
    at: "06:00:00"
    id: peak
  - trigger: time
    at: "09:00:00"
    id: normal
actions:
  - action: number.set_value
    target:
      entity_id: number.flo_abc1234_current_limit
    data:
      value: "{{ 16 if trigger.id == 'peak' else 40 }}"
```

Pause charging when the house uses too much power, and resume when it drops:

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.house_power
    above: 15000
    id: pause
  - trigger: numeric_state
    entity_id: sensor.house_power
    below: 10000
    for: "00:05:00"
    id: resume
conditions:
  - condition: state
    entity_id: binary_sensor.flo_abc1234_vehicle_connected
    state: "on"
actions:
  - action: "switch.turn_{{ 'off' if trigger.id == 'pause' else 'on' }}"
    target:
      entity_id: switch.flo_abc1234_charging_session
```

Replace `flo_abc1234` with your charger's entity IDs.

### Charging history
Past charging sessions (energy and cost) are imported into Home Assistant's long-term statistics as `flo_ev:<reference>_energy` (kWh) and `flo_ev:<reference>_cost`. You can add them to **Energy → Individual devices** to see your history from before the integration was installed.

- The import runs at startup, every 6 hours, and 1 and 10 minutes after each charging session ends.
- **While the car charges**, the current session is added to these statistics every 5 minutes, so the Energy dashboard updates live (cost uses FLO's live estimate).
- Run it on demand with the `flo_ev.import_history` action.
- Each import recalculates everything, so running it again never double-counts.
- FLO only reports when a session starts and ends, not when charging actually happened. Each session's energy is placed at your charger's charging power (about 9.2 kW for 40 A) from the start of the session. Hourly values are therefore a close estimate; daily and monthly totals are exact.

## Supported devices
| Device | Status |
|---|---|
| FLO Home X3 | ✅ Tested (firmware 3.2.4) |
| FLO Home X6 / X8 | Expected to work (same platform), not tested |
| FLO Home X5 and older units on FLO's "legacy" API | ❌ Not supported yet |
| FLO public or commercial stations | ❌ Not supported |

## Requirements and limitations
- Home Assistant **2025.11** or newer.
- A FLO account with a FLO **home** charger on FLO's newer platform. Tested on the **FLO Home X3** (firmware 3.2.4). Older X5 units on the "legacy" API aren't supported yet.
- **Cloud only.** The charger has no local API, so the integration needs internet access and FLO's servers. If FLO is unreachable, entities become unavailable and come back on their own.
- **Unofficial API.** FLO doesn't document it and can change it at any time. The controls are confirmed on an X3, not yet on other models.
- Region: FLO operates in Canada and the US.

## Installation

### Marketplace (HACS)
[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=sirunderground&repository=ha-flo-ev&category=integration)

1. Click the button above, or go to **Settings → Marketplace → ⋮ → Custom repositories** and add `https://github.com/sirunderground/ha-flo-ev` (category **Integration**).
2. Install **FLO EV Charger**, then restart Home Assistant.

### Manual
Copy `custom_components/flo_ev` into your Home Assistant `config/custom_components/` folder, then restart.

## Configuration
Settings → Devices & services → **Add integration** → **FLO EV Charger**, then fill in:

| Field | What to enter |
|---|---|
| **Email** | The email you use to sign in to the FLO mobile app. |
| **Password** | Your FLO app password. If you sign in to the app with Google or Apple, first create a password with **Forgot password** in the app. |

The integration has no other options.

The password is stored in the config entry so the integration can log in again when the refresh token expires. If your password changes, Home Assistant asks you to re-authenticate. You can also change the email or password at any time with **⋮ → Reconfigure** on the integration.

Chargers added to your FLO account later appear on their own. A charger removed from the account has its device removed after 5 updates in a row without it (a few minutes). If it was the account's only charger, delete the integration instead.

## How data is updated
- The FLO cloud is polled every **60 seconds**, or every **20 seconds** while a vehicle is plugged in or charging.
- Network or DNS errors are retried after 1 s and 3 s, and the last values are kept for up to 5 minutes before entities become unavailable.
- After a control is used, the state refreshes right away, then again after 10 and 30 seconds.
- Charging history is imported every 6 hours and right after each session ends. While charging, the Energy dashboard statistics are updated every 5 minutes.

## Troubleshooting
| Symptom | What to do |
|---|---|
| "Invalid email or password" during setup | Log out and back in to the FLO app with your email and password to check them. If you sign in to the app with Google or Apple, use **Forgot password** in the app to create a FLO password. |
| Voltage, Current offered or Session energy show *unknown* | That's normal while no session is active. They fill in during a charge. |
| A control shows "FLO refused the command: …" | Note the message, then open an issue with your diagnostics file. |
| Entities are *unavailable* | FLO's cloud has been unreachable for more than 5 minutes (shorter blips keep the last values), or the charger is offline. Check the **Online** sensor and the FLO app. |
| Log shows `Cannot connect to host emobility.flo.ca … [Network unreachable]` | Home Assistant's network can't reach FLO, often because FLO's server also has an IPv6 address and your network has no IPv6 internet. The integration retries and keeps the last values, so occasional lines are harmless; frequent ones point to a DNS or network problem on the Home Assistant side. |
| A repair says the charger is offline | FLO hasn't reached the charger for 3 hours. Check its power and Wi-Fi. The repair clears itself once the charger is back online. |
| *Current offered* or *Last update* is missing | These are disabled by default. Enable them on the device page. |

## Debugging
Add this to `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.flo_ev: debug
```

Use **Download diagnostics** on the device page. Secrets (password, tokens, pairing code) are redacted.

To test the API client outside Home Assistant:

```bash
pip install aiohttp
python scripts/check_api.py
```

## Removal
1. **Settings → Devices & services → FLO EV Charger → ⋮ → Delete.**
2. Uninstall it from the Marketplace, or delete `custom_components/flo_ev`.
3. Restart Home Assistant.

Imported history statistics stay in the database until you delete them under **Developer tools → Statistics**.

## Credits
The FLO login flow and endpoints were first figured out in [glavoie/flo-x5-mqtt](https://github.com/glavoie/flo-x5-mqtt) and the [appaquet fork](https://github.com/appaquet/flo-x5-mqtt) (MIT).
