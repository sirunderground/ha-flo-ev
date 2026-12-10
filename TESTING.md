# Testing the integration on your Home Assistant

## 1. Copy the integration into Home Assistant

Install it from the Marketplace (see the README), or copy it by hand:

1. Download the code: on GitHub → **Code** → **Download ZIP** (or `git clone`).
2. Copy the folder `custom_components/flo_ev` to Home Assistant at `/config/custom_components/flo_ev`. Create `custom_components` if it doesn't exist. Any of these work:
   - **Samba share** add-on: open `\\homeassistant\config\` from Windows and paste the folder there.
   - **Studio Code Server** or **File editor** add-on: create the folder and upload the files.
   - **SSH / Terminal** add-on: `scp -r custom_components/flo_ev root@homeassistant.local:/config/custom_components/`
3. Check that the result looks like this:
   ```
   /config/custom_components/flo_ev/__init__.py
   /config/custom_components/flo_ev/manifest.json
   /config/custom_components/flo_ev/translations/en.json
   ...
   ```

## 2. Turn on debug logging (recommended for the first test)

Add this to `configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.flo_ev: debug
```

## 3. Restart and add the integration

1. **Settings → System → Restart** (a full restart, not a quick reload).
2. **Settings → Devices & services → + Add integration →** search for **FLO EV Charger**.
   - If it doesn't show up, refresh the browser (Ctrl+F5) and check the logs (step 5).
3. Enter your FLO app email and password.
4. A device **FLO <your charger's reference>** (for example model *FLO Home X3*) should appear with its entities.

## 4. Checklist

**Car NOT plugged in**

| Entity | Expected |
|---|---|
| Online | On (Connected) |
| Status | `Available` |
| Session state | `Idle` |
| Vehicle connected / Charging | Off |
| Power / Current | 0 |
| Maximum current | 40 A |
| Access | Unlocked (restricted access is off) |
| Charging schedule enabled | Off |

**Car plugged in and charging** (wait 1–2 minutes after the state changes)

| Entity | Expected |
|---|---|
| Status | `Charging` |
| Vehicle connected / Charging | On |
| Current, Voltage, Power | Live values, close to what the FLO app shows |
| Session energy | Goes up during the session |

**Also check:**
- The values match the FLO app.
- Values survive a Home Assistant restart, and you aren't asked to log in again.
- **Optional:** add *Session energy* to **Settings → Dashboards → Energy → Individual devices**.

## 5. If something is wrong

- **Logs:** Settings → System → Logs, search for `flo_ev`.
- **Diagnostics:** Settings → Devices & services → FLO EV Charger → ⋮ → **Download diagnostics**. Secrets are redacted.
  - **Do this once while the car is charging and send the file back.** It contains the raw session data, which is needed to confirm the field names of FLO's v3.1 API (current, voltage, energy) and to build the start/stop controls.
- To check the API without Home Assistant: `pip install aiohttp`, then `python scripts/check_api.py`.

## 6. Uninstall
Remove the integration in Devices & services, delete `/config/custom_components/flo_ev`, then restart.
