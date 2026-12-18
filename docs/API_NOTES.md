# FLO v3.1 home-station API reference

Unofficial notes on the cloud API this integration uses. FLO doesn't document this API, and it may change without notice.

- **Base URL:** `https://emobility.flo.ca/`
- **Auth:** `Authorization: Bearer <PingOne access token>`
- `{uid}` is the station's **`chargingStationUid`** from `GET v3.1/homestation` → `ocpiHomeStations[]`.

## Charging control
| Action | Method | Path | Body | Response |
|---|---|---|---|---|
| Start session | POST | `v3.1/homestation/chargingstation/{uid}/session/start` | `{"evseId": "<evse.id>", "connectorId": null}` (evse.id is `"1"` on an X3) | empty |
| Stop session | POST | `v3.1/homestation/chargingstation/{uid}/session/stop` | none | empty |
| Opt out of a restriction ("charge now") | POST | `v3.1/homestation/chargingstation/{uid}/session/optoutrestrictions` | `{"restrictions": ["PowerRestrictionSchedule"]}` | empty |
| Opt out of a demand-response event | POST | `v3.1/homestation/chargingstation/{uid}/demand-response-event/{eventID}/optout` | none | empty |

Restriction values: `NoRestriction`, `PowerRestrictionSchedule`, `DemandResponse`, `PowerSharing`, `VoltageDropRecovery`.

## Schedule (current limit per time period)
| Action | Method | Path | Body |
|---|---|---|---|
| Read | GET | `v3.1/homestation/{uid}/schedule` | |
| Write | PUT | `v3.1/homestation/{uid}/schedule` | Same shape as the `schedule` object in `GET v3.1/homestation`: `{"kind": "manual", "isEnabled": bool, "seasons": [{"startDate": {"month", "day"}, "endDate": {"month", "day"}, "chargingSchedules": [{"days": [0..6], "timePeriods": [{"startTime": min, "endTime": min, "powerOutput": amps}]}]}]}` |

## Configuration (lock and more)
| Action | Method | Path | Body |
|---|---|---|---|
| Write | PUT | `v3.1/homestation/{uid}/configuration` | `{"recurringChargingProfile": {"version": "1.0.0", "value": bool}, "restrictedAccess": {"version": "1.0.0", "value": bool}, "timezone": {"version": "1.0.0", "value": "America/Toronto"}}` |
| Preferences | PUT | `v3.1/homestation/{uid}/preferences` | `StationPreferences` (nickname, configurations) |

## Read-only extras
- `GET v3.1/homestation/chargingstation/{uid}/session/summary`: one-month energy summary
- `GET v3.1/homestation/chargingstation/{uid}/session/history`: session history
- `GET v3.1/homestation/{uid}/energyRate`: electricity rate used for cost estimates. Reply: `{"activeTariffType": "CustomFlat", "customFlatRate": 0.11142, "customFlatRateCurrency": "CAD", "regionalTariff": {"regionalTariffUid", "country", "province", "rate": 0.078, "currency": "CAD"}}`. `activeTariffType` is `CustomFlat`, `RegionalFlat` or `Off`.
- `POST v3.1/homestation/{uid}/energyRate`: set the rate, as the app's Energy cost screen does. Body `{"tariffType": "CustomFlat" | "RegionalFlat" | "Off", "customFlatRate": 0.11142 | null, "backfillSessionsCost": bool}`; the reply has the same shape as the GET. `backfillSessionsCost: true` is the app's "Apply changes to previous charging sessions?" (FLO recalculates past session costs). From the app's code (v3.8.70, `EnergyCostUpdate`, `EnergyCostType`).
- `GET v3.1/homestation/{uid}/warranty`
- `POST v3.1/homestation/power-sharing`, `DELETE v3.1/homestation/{uid}/power-sharing`: power sharing between chargers

## Verification status (FLO Home X3, firmware 3.2.4)
| Command | Status |
|---|---|
| `PUT configuration` (restricted access) | ✅ Confirmed |
| `PUT schedule` (enable/disable, powerOutput) | ✅ Confirmed (turning it on pauses a charge in a 0 A period within about 10 s) |
| Session start / stop | ✅ Confirmed (charging starts or stops about 30 s after the command) |
| Opt-out of restrictions ("charge now") | ✅ Confirmed (overrides a paused schedule period within about 30 s) |

`PUT configuration` is always sent with all three keys. Partial bodies haven't been tested.

## EVSE statuses seen on an X3
| `evse.status` | Meaning |
|---|---|
| `Available` | Nothing plugged in |
| `PluggedIn` | Car connected, not charging |
| `Charging` | Charging |

Session fields confirmed during a live charge: `sessionState` (`Charging`), `amperage`, `voltage`, `energyTransferredWh`.
