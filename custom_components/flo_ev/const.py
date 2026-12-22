"""Constants for the FLO EV Charger integration."""

from datetime import timedelta

DOMAIN = "flo_ev"
MANUFACTURER = "FLO"

CONF_REFRESH_TOKEN = "refresh_token"

UPDATE_INTERVAL = timedelta(seconds=60)
FAST_UPDATE_INTERVAL = timedelta(seconds=20)  # while plugged in / charging

# Session states reported by FLO while a vehicle is plugged in.
ACTIVE_SESSION_STATES = {"Charging", "NotCharging", "SuspendedEV", "SuspendedEVSE"}

# Polls in a row without a charger before its device is removed: a single incomplete
# reply from FLO must not delete it.
MISSING_POLLS_BEFORE_REMOVAL = 5

# After a schedule change, the next change builds on what was sent, until FLO reports
# it or a poll made at least this long after the change shows something else.
SCHEDULE_SETTLE_TIME = timedelta(seconds=60)

# Events fired on the Home Assistant bus.
EVENT_SESSION_STARTED = "flo_ev_session_started"
EVENT_SESSION_ENDED = "flo_ev_session_ended"

# Raise a repair issue when a charger stays offline this long.
OFFLINE_ISSUE_AFTER = timedelta(hours=3)

# While charging, write the live session into the history statistics this often
# (and at every hour change).
LIVE_WRITE_INTERVAL = timedelta(minutes=5)

# After a session ends, import the history after these delays (seconds).
SESSION_END_IMPORT_DELAYS = (60, 600)

# Keep showing the last values while FLO is briefly unreachable (DNS/network
# blips); entities only become unavailable after this long without contact.
STALE_DATA_TOLERANCE = timedelta(minutes=5)
