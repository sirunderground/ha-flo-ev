# Changelog

## 0.6.1
Bug fixes from a full code review.
- **Charging schedule:** changing the current limit and then the schedule switch (or the reverse) before FLO reports the first change no longer undoes it.
- **Recorded charging hours are safe during a charge.** They were only written to disk after the charge ended, so a crash or a reload lost them. They are now written every 5 minutes during a charge, and when the integration unloads.
- **Recorded charging hours are used for ordinary charges.** A charge that had already delivered some energy at the first poll fell back to the estimate.
- **FLO login outages:** a timeout, a server error or a rate limit at FLO's login server is now a connection problem (the last values are kept for up to 5 minutes) instead of a request to enter your password again, or an unexpected error.
- Simultaneous requests renew the FLO login once instead of each using the same one-time token.
- **Several chargers:** a history import that fails for one charger no longer stops the others. A charger missing from a single FLO reply keeps its device (it is removed after 5 polls in a row without it), and a charger that comes back gets its entities back without a reload. A brief absence no longer clears its energy rate or skips the history import after a session.
- Diagnostics no longer contain the charger's internal ID inside sessions.
- The minimum Home Assistant version is now 2025.11, the oldest one with everything the integration uses. Earlier versions were listed as supported but couldn't import the history or didn't start.

## 0.6.0
- **Set the energy rate from Home Assistant**, as in the FLO app's Energy cost screen:
  - **Cost calculation** (select): *Custom rate*, *Regional rate* or *Off*.
  - **Custom energy rate** (number, currency/kWh, 0.00001 to 10): your own rate; setting it also selects *Custom rate*.
  - Past sessions keep their cost: FLO is never asked to recalculate them from Home Assistant.
  - Before changing the mode, the rate is read fresh from FLO and your custom rate is sent along, as the app does, so a rate changed in the app since the last read is kept. Nothing is sent if FLO's current rate can't be read.
  - The new value shows right away from FLO's reply (or a fresh read). If the connection drops during the change, the rate is read back before reporting a failure, since FLO may have applied it.
- The rate read every 6 hours no longer puts an old value back over a change saved meanwhile, and replies without rate data are ignored.
- A rejected FLO login during a command now starts re-authentication.
- The **Energy rate** sensor shows no value when cost calculation is off.
- Fix: an unexpected `regionalTariff` format no longer breaks the Energy rate sensor, and true/false values are no longer read as 1 or 0 in number readings.

## 0.5.0
New feature release (0.4.9 added a feature and should have been 0.5.0; this release follows semantic versioning).
- **Energy rate** sensor (introduced in 0.4.9): the electricity rate FLO uses to estimate charging costs, in currency/kWh, with the tariff type, your custom flat rate and the regional rate as attributes. Now listed in the README.
- The rate is fetched in its own step after the history import, so it updates even when the history import fails, and a slow rate call no longer delays the history. The last good value is kept when FLO doesn't answer, and rates of chargers removed from the account are dropped.
- The rate shows no value, instead of a misleading one, when the active custom rate is missing, when FLO reports a custom tariff type other than a flat rate, or when no currency is given.
- Diagnostics show each charger's rate next to that charger.

## 0.4.9
- New **Energy rate** sensor: the electricity rate FLO uses to estimate charging costs, in currency/kWh. It shows your own flat rate when you set one in the FLO app, otherwise your utility's regional rate; both are attributes, with the tariff type. It refreshes every 6 hours and after each session. The rate can't be changed from Home Assistant yet.
- Diagnostics include FLO's energy rate reply.

## 0.4.8
- **History can no longer be lost.** The integration now keeps every charging session it has seen in a local store (`.storage/flo_ev.<entry>.sessions`). Each import is rebuilt from that store, so a shorter answer from FLO (retention limit, page limit, a partial reply) no longer erases older hours from the Energy dashboard. The store is deleted when the integration is removed.
- **Charges land in the hours they really happened.** While a session is in progress, its energy is recorded hour by hour; once it ends, those real hours replace the estimate. Scheduled or paused charging (plug in at 18:00, charge from 22:00) now shows at 22:00 instead of 18:00. Sessions from before this version, or first seen mid-charge after a restart, still use the estimate.
- **Restarted sessions:** when FLO ends a session and starts a new one while the car keeps charging (seen after a settings change), the integration now fires `flo_ev_session_ended` and `flo_ev_session_started`, imports the history shortly after, and keeps the first session's energy in the statistics until FLO lists it. Before, the Energy dashboard could show a negative bar.
- **Access lock** sends only the access setting instead of every charger setting, which is what restarted the session. If FLO refuses that, it falls back to sending all settings, as before.
- **Rolling totals** (energy and cost for the last 31 days and 12 months) no longer have a state class. They go down when old sessions leave the window, which Home Assistant recorded as negative consumption. Home Assistant may offer to delete their old long-term statistics.
- Empty or non-JSON replies from FLO are now treated as connection problems (the last values are kept for up to 5 minutes) instead of errors. A warning is logged if the history has more pages than the integration reads.

## 0.4.7
- Fix: the **Charging** binary sensor is now on only while the car actually takes energy. The charger keeps its status at "Charging" for the whole session, even when the car is full or paused, so the sensor used to stay on for hours at 0 kW. It now follows the session state ("Charging" vs "NotCharging") whenever a session is active. The **Charging session** switch is unchanged: it stays on while a session is open.

## 0.4.6
- The FLO password is now a masked password field in the setup, re-authentication and reconfigure dialogs, so browsers hide it and password managers recognize it. The email field is an email field.
- **Security hardening:**
  - The `flo_ev.import_history` action is now admin-only, since it rewrites the Energy statistics.
  - The password and login cookies are only sent to FLO's login server (`auth.pingone.ca`), even if a login reply names another address.
  - The FLO token is only sent to `emobility.flo.ca`: a history page link to any other host is ignored.
  - Error messages no longer include FLO's raw reply, which could contain account details; they show the HTTP status only.
  - Diagnostics now also hide the charger's serial number, internal IDs and nickname.

## 0.4.5
- Fix: entities no longer flicker to *unavailable* on short network or DNS blips. Reads and token renewals are retried after 1 s and 3 s, and the last values are kept while FLO is unreachable for less than 5 minutes. Commands are never retried, so they can't be sent twice.
- Timeouts are now handled as connection errors.

## 0.4.4
- **Energy dashboard updates live:** while the car charges, the current session is written into the history statistics every 5 minutes (and at each hour change), with FLO's live cost estimate. Before, a session only appeared after it ended and the next 6-hour import ran.
- The history is imported 1 and 10 minutes after each session ends.

## 0.4.3
- Charging history now follows the real charging hours. Each session's energy is placed at the charger's charging power (about 9.2 kW for a 40 A unit) from the start of the session, instead of being spread evenly until the car is unplugged. Daily and monthly totals don't change.
- The history statistics are rewritten cleanly on each import, so no leftover rows remain.

## 0.4.2
- Fix: **Vehicle connected** now turns on when the car is plugged in but not charging (the X3 reports `PluggedIn`). Polling also speeds up to 20 s in that state.
- All controls confirmed on a live session (FLO Home X3): start/stop, Charge now, schedule, current limit, lock.

## 0.4.1
- Fully typed: `mypy --strict` passes, and it's checked in CI (Platinum quality scale).
- Compatible with Home Assistant's new schema library (`probatio`), with a fallback for older versions.
- No behavior changes.

## 0.4.0
- Test suite with 100% coverage, run in CI.
- Repair issue when a charger has been offline for 3 hours.
- Entity icons (`icons.json`).
- All error messages are translated (English and French).
- *Current offered* and *Last update* are disabled by default.
- The login uses a web session managed by Home Assistant.
- Fix: follow-up refreshes after a command are cancelled when the integration unloads.
- Documentation: use cases, automation examples, supported devices, setup fields.

## 0.3.0
- **Charging history:** past sessions are imported into long-term statistics (energy and cost). The import runs at startup, every 6 hours, and on demand with the `flo_ev.import_history` action.
- New sensors: energy and cost over the last 31 days and the last 12 months.
- Chargers added to the FLO account later are picked up on their own, and removed chargers have their device removed.
- **Reconfigure** flow, to change the email or password.
- Error messages from controls are now translated (English and French).
- One command at a time is sent to FLO (`PARALLEL_UPDATES`).
- Neutral brand icon.

## 0.2.1
- `flo_ev_session_started` / `flo_ev_session_ended` events.
- Polling every 20 s while a vehicle is plugged in or charging.

## 0.2.0
- Controls: charging session switch, charging schedule switch, current limit, "Charge now" button, access lock.

## 0.1.0
- First release: read-only status, power, current, voltage, session energy and connectivity sensors.
