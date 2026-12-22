"""Outages, crashes, races and partial failures: nothing is lost, undone or misreported."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.flo_ev import api as api_mod, async_unload_entry, history
from custom_components.flo_ev.api import (
    HOMESTATION_URL,
    IDP_AUTHORIZE_URL,
    IDP_TOKEN_URL,
    FloApi,
    FloAuthError,
    FloCommandError,
    FloConnectionError,
)
from custom_components.flo_ev.const import DOMAIN, MISSING_POLLS_BEFORE_REMOVAL
from custom_components.flo_ev.diagnostics import async_get_config_entry_diagnostics

from .conftest import UID, charging_session, find_device

P = "flo_test123"
CHECK_URL = "https://auth.pingone.ca/flow/check"
RESUME_URL = "https://auth.pingone.ca/flow/resume"
T0 = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ fake server
class Reply:
    def __init__(self, status: int = 200, body: Any = None, exc: Exception | None = None) -> None:
        self.status, self.exc = status, exc
        self.text = body if isinstance(body, str) else json.dumps(body)

    async def __aenter__(self) -> Reply:
        await asyncio.sleep(0)  # let other calls run, as a real request does
        if self.exc:
            raise self.exc
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def json(self, content_type: str | None = None) -> Any:
        return json.loads(self.text)

    async def read(self) -> bytes:
        return self.text.encode()

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise api_mod.aiohttp.ClientError(f"HTTP {self.status}")


class Server:
    """Replies per URL; the last one repeats."""

    def __init__(self, **steps: Any) -> None:
        self.cookie_jar = MagicMock()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.replies: dict[str, list[Any]] = {
            IDP_AUTHORIZE_URL: [
                Reply(body={"status": "USERNAME_PASSWORD_REQUIRED", "_links": {"usernamePassword.check": {"href": CHECK_URL}}})
            ],
            CHECK_URL: [Reply(body={"status": "COMPLETED", "resumeUrl": RESUME_URL})],
            RESUME_URL: [Reply(body={"authorizeResponse": {"code": "the-code"}})],
            IDP_TOKEN_URL: [Reply(body={"access_token": "t1", "refresh_token": "r1", "expires_in": 3600})],
            HOMESTATION_URL: [Reply(body={"ocpiHomeStations": []})],
        }
        names = {"authorize": IDP_AUTHORIZE_URL, "check": CHECK_URL, "resume": RESUME_URL, "token": IDP_TOKEN_URL, "home": HOMESTATION_URL}
        for name, replies in steps.items():
            self.replies[names[name]] = replies if isinstance(replies, list) else [replies]

    def _next(self, url: str, kwargs: dict[str, Any]) -> Reply:
        self.calls.append((url, kwargs))
        replies = self.replies[url]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        return reply(kwargs) if callable(reply) else reply

    def post(self, url: str, **kwargs: Any) -> Reply:
        return self._next(url, kwargs)

    get = post

    def request(self, method: str, url: str, **kwargs: Any) -> Reply:
        return self._next(url, kwargs)

    def count(self, url: str) -> int:
        return sum(1 for u, _ in self.calls if u == url)


def _api(server: Server, refresh_token: str | None = None) -> FloApi:
    api = FloApi(server, "u", "p", refresh_token=refresh_token, login_session=server)  # type: ignore[arg-type]
    api.retry_delays = ()
    return api


# ---------------------------------------------------------------- login outages
BAD_REPLIES = {
    "timeout": Reply(exc=TimeoutError()),
    "500-json": Reply(500, {"code": "UNEXPECTED_ERROR"}),
    "503-html": Reply(503, "<html>maintenance</html>"),
    "429-rate-limit": Reply(429, {"code": "REQUEST_LIMITED"}),
    "200-html": Reply(200, "<html>captive portal</html>"),
    "200-empty": Reply(200, ""),
    "200-null": Reply(200, None),
    "200-list": Reply(200, []),
    "200-string": Reply(200, "\"text\""),
}


@pytest.mark.parametrize("reply", BAD_REPLIES.values(), ids=BAD_REPLIES)
@pytest.mark.parametrize("step", ["authorize", "check", "resume", "token"])
async def test_login_outage_is_never_a_rejected_login(step: str, reply: Reply) -> None:
    """Every login step: an outage is a connection problem, not a wrong password."""
    server = Server(**{step: reply})
    api = _api(server)
    with pytest.raises(FloConnectionError):
        await api.async_get_home_stations()
    server.replies = Server().replies  # the server is back: the next call works
    assert await api.async_get_home_stations() == []


@pytest.mark.parametrize("reply", BAD_REPLIES.values(), ids=BAD_REPLIES)
async def test_refresh_outage_keeps_the_refresh_token(reply: Reply) -> None:
    server = Server(token=reply)
    api = _api(server, "r0")
    with pytest.raises(FloConnectionError):
        await api.async_get_home_stations()
    assert api.refresh_token == "r0"
    assert server.count(IDP_AUTHORIZE_URL) == 0  # no full login for an outage


async def test_wrong_password_is_still_a_rejected_login() -> None:
    server = Server(check=Reply(400, {"status": "FAILED", "details": [{"code": "INVALID_CREDENTIALS"}]}))
    with pytest.raises(FloAuthError, match="Invalid"):
        await _api(server).async_get_home_stations()


async def test_authorization_code_is_sent_once() -> None:
    """A lost reply must not lead to a second, refused use of the one-time code."""
    server = Server(token=[Reply(exc=TimeoutError()), Reply(400, {"error": "invalid_grant"})])
    api = _api(server)
    api.retry_delays = (0, 0)
    with pytest.raises(FloConnectionError):
        await api.async_login()
    assert server.count(IDP_TOKEN_URL) == 1


@pytest.mark.parametrize("token", [None, "", 12, ["t"]])
async def test_token_reply_without_a_usable_token(token: Any) -> None:
    api = _api(Server(token=Reply(body={"access_token": token, "refresh_token": "r9"})), "r0")
    with pytest.raises(FloConnectionError, match="no access token"):
        await api.async_get_home_stations()
    assert api.refresh_token == "r0"


@pytest.mark.parametrize(
    ("extra", "lifetime"),
    [({}, 3600), ({"expires_in": None}, 3600), ({"expires_in": "soon"}, 3600), ({"expires_in": "600"}, 600), ({"expires_in": 0}, 0)],
)
async def test_token_lifetime_variants(extra: dict[str, Any], lifetime: int) -> None:
    api = _api(Server(token=Reply(body={"access_token": "t", **extra})), "r0")
    before = api_mod.time.monotonic()
    await api._ensure_token()
    assert api._expires_at - before == pytest.approx(lifetime, abs=5)


# ------------------------------------------------------------------ token races
async def test_parallel_calls_renew_the_token_once() -> None:
    server = Server()
    api = _api(server, "r0")
    await asyncio.gather(*(api.async_get_home_stations() for _ in range(5)))
    used = [k["data"]["refresh_token"] for u, k in server.calls if u == IDP_TOKEN_URL]
    assert used == ["r0"]


async def test_parallel_logins_run_once() -> None:
    server = Server()
    api = _api(server)
    await asyncio.gather(*(api.async_get_home_stations() for _ in range(5)))
    assert server.count(IDP_AUTHORIZE_URL) == 1


async def test_parallel_401s_renew_once() -> None:
    def home(kwargs: dict[str, Any]) -> Reply:
        ok = kwargs["headers"]["Authorization"] == "Bearer t1"
        return Reply(200, {"ocpiHomeStations": []}) if ok else Reply(401, {})

    server = Server(home=home)
    api = _api(server, "r0")
    api._access_token, api._expires_at = "old", float("inf")
    assert await asyncio.gather(*(api.async_get_home_stations() for _ in range(5))) == [[]] * 5
    assert server.count(IDP_TOKEN_URL) == 1


async def test_late_401_keeps_the_renewed_token() -> None:
    """A 401 for the old token that arrives after a renewal must not discard the new one."""
    late = asyncio.Event()

    class LateReply(Reply):
        async def __aenter__(self) -> Reply:
            await late.wait()
            return self

    def home(kwargs: dict[str, Any]) -> Reply:
        if kwargs["headers"]["Authorization"] == "Bearer t1":
            return Reply(200, {"ocpiHomeStations": []})
        return LateReply(401, {}) if len(server.calls) == 1 else Reply(401, {})

    server = Server(home=home)
    api = _api(server, "r0")
    api._access_token, api._expires_at = "old", float("inf")
    slow = asyncio.create_task(api.async_get_home_stations())
    await asyncio.sleep(0)
    assert await api.async_get_home_stations() == []  # its 401 renewed the token
    late.set()
    assert await slow == []
    assert server.count(IDP_TOKEN_URL) == 1


@pytest.mark.parametrize(
    ("steps", "error", "url"),
    [
        ({"token": Reply(exc=TimeoutError())}, FloConnectionError, IDP_TOKEN_URL),
        ({"check": Reply(400, {"status": "FAILED"}), "token": Reply(400, {"error": "invalid_grant"})}, FloAuthError, CHECK_URL),
    ],
    ids=["outage", "wrong-password"],
)
async def test_waiting_calls_share_a_failed_renewal(steps: dict[str, Any], error: type[Exception], url: str) -> None:
    server = Server(**steps)
    api = _api(server, "r0")
    results = await asyncio.gather(*(api.async_get_home_stations() for _ in range(4)), return_exceptions=True)
    assert [type(r) for r in results] == [error] * 4
    assert server.count(url) == 1  # one attempt, not one per call
    server.replies = Server().replies  # the next call tries again
    assert await api.async_get_home_stations() == []


async def test_cancelled_renewal_releases_the_lock() -> None:
    server = Server()
    api = _api(server, "r0")
    task = asyncio.create_task(api.async_get_home_stations())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await api.async_get_home_stations() == []


# --------------------------------------------------------------- session store
def _session(wh: float, start: datetime = T0) -> dict[str, Any]:
    return charging_session(startDate=start.isoformat(), energyTransferredWh=wh)


async def test_store_is_written_during_a_charge(hass: HomeAssistant) -> None:
    """Changes keep coming every 20 s: the pending write must not be postponed."""
    store = history.SessionStore(hass, "e")
    with patch.object(store._store, "async_delay_save") as save:
        for i in range(10):
            store.record_live("R", _session(i * 50), T0 + timedelta(seconds=20 * (i + 1)))
        assert save.call_count == 1
        data_func, delay = save.call_args.args
        assert delay == history.SAVE_DELAY
        assert data_func() is store._data  # Home Assistant writes now
        store.record_live("R", _session(600), T0 + timedelta(seconds=220))
        assert save.call_count == 2  # the next change asks for the next write
    await store.async_close()


async def test_crash_mid_charge_keeps_every_kwh(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    store = history.SessionStore(hass, "e")
    store.record_live("R", _session(0), T0 + timedelta(minutes=1))
    store.record_live("R", _session(9000), T0 + timedelta(hours=1))
    await store._store.async_save(copy.deepcopy(store._data))
    store.record_live("R", _session(9700), T0 + timedelta(minutes=64))  # lost in the crash
    store._closed = True
    again = history.SessionStore(hass, "e")
    await again.async_load()
    again.record_live("R", _session(12000), T0 + timedelta(minutes=80))
    profile = again.profiles("R")[history.session_key(T0)]
    assert sum(profile.values()) == pytest.approx(12.0)


async def test_close_writes_what_is_pending_then_nothing(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    store = history.SessionStore(hass, "e")
    await store.async_close()  # nothing changed: nothing written
    assert "flo_ev.e.sessions" not in hass_storage

    store = history.SessionStore(hass, "e")
    store.record_live("R", _session(500), T0 + timedelta(minutes=1))
    await store.async_close()
    assert hass_storage["flo_ev.e.sessions"]["data"]["R"]["sessions"]
    with patch.object(store._store, "async_delay_save") as save, patch.object(store._store, "async_save") as now:
        store.record_live("R", _session(900), T0 + timedelta(minutes=2))
        await store.async_close()  # repeated
    save.assert_not_called()
    now.assert_not_called()


async def test_reload_mid_charge_keeps_the_recorded_hours(hass: HomeAssistant, mock_api, station, setup_integration, freezer) -> None:
    entry = setup_integration
    freezer.move_to(T0 + timedelta(minutes=1))
    station["evse"]["status"] = "Charging"
    mock_api.async_get_sessions.return_value = [_session(0)]
    await entry.runtime_data.async_refresh()
    freezer.move_to(T0 + timedelta(hours=1))
    mock_api.async_get_sessions.return_value = [_session(9000)]
    await entry.runtime_data.async_refresh()
    old = entry.runtime_data.store
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    new = entry.runtime_data.store
    assert new is not old
    assert sum(new.profiles("TEST123")[history.session_key(T0)].values()) == pytest.approx(9.0)


async def test_failed_unload_keeps_the_store_open(hass: HomeAssistant, setup_integration) -> None:
    store = setup_integration.runtime_data.store
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        assert not await async_unload_entry(hass, setup_integration)
    assert store._closed is False


async def test_removal_mid_charge_leaves_no_file(hass: HomeAssistant, setup_integration, hass_storage: dict[str, Any]) -> None:
    store = setup_integration.runtime_data.store
    store.record_live("TEST123", _session(500), T0 + timedelta(minutes=1))
    await hass.config_entries.async_remove(setup_integration.entry_id)
    store.record_live("TEST123", _session(900), T0 + timedelta(minutes=2))
    await hass.async_block_till_done()
    assert f"flo_ev.{setup_integration.entry_id}.sessions" not in hass_storage


@pytest.mark.parametrize(
    ("first_seen", "wh", "kept"),
    [
        (timedelta(seconds=1), 0, True),
        (timedelta(seconds=50), 100, True),  # ordinary: already charging at the first poll
        (history.FIRST_SEEN_GRACE, 300, True),
        (history.FIRST_SEEN_GRACE + timedelta(seconds=1), 300, False),
        (timedelta(hours=5), 0, True),  # plugged in for hours, nothing delivered yet
        (timedelta(hours=5), 9000, False),  # HA started mid-charge: earlier hours unknown
    ],
)
def test_first_poll_of_a_session(hass: HomeAssistant, first_seen: timedelta, wh: float, kept: bool) -> None:
    store = history.SessionStore(hass, "e")
    store._closed = True  # no timers in this test
    store.record_live("R", _session(wh), T0 + first_seen)
    store.record_live("R", _session(wh + 1000), T0 + first_seen + timedelta(hours=1))
    profiles = store.profiles("R")
    assert bool(profiles) is kept
    if kept:
        assert sum(profiles[history.session_key(T0)].values()) == pytest.approx((wh + 1000) / 1000)


# ------------------------------------------------------------- schedule changes
def _sent(mock_api) -> list[tuple[bool, list[int]]]:
    out = []
    for call in mock_api.async_set_schedule.await_args_list:
        sched = call.args[1]
        amps = [p["powerOutput"] for s in sched["seasons"] for c in s["chargingSchedules"] for p in c["timePeriods"]]
        out.append((sched["isEnabled"], amps))
    return out


async def _limit(hass: HomeAssistant, amps: int) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": f"number.{P}_current_limit", "value": amps}, blocking=True)


async def _schedule(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call("switch", f"turn_{'on' if on else 'off'}", {"entity_id": f"switch.{P}_charging_schedule"}, blocking=True)


async def test_second_schedule_change_keeps_the_first(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _limit(hass, 11)
    await _schedule(hass, True)
    await _limit(hass, 16)
    assert _sent(mock_api) == [(False, [11, 0, 11]), (True, [11, 0, 11]), (True, [16, 0, 16])]


async def test_simultaneous_schedule_changes(hass: HomeAssistant, mock_api, setup_integration) -> None:
    async def slow(uid: str, sched: dict[str, Any]) -> None:
        await asyncio.sleep(0.01)

    mock_api.async_set_schedule.side_effect = slow
    await asyncio.gather(_limit(hass, 11), _schedule(hass, True))
    assert _sent(mock_api)[-1] == (True, [11, 0, 11])


async def test_failed_schedule_change_is_not_built_on(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_schedule.side_effect = FloCommandError("HTTP 500", 500)
    with pytest.raises(HomeAssistantError):
        await _limit(hass, 11)
    mock_api.async_set_schedule.side_effect = None
    await _schedule(hass, True)  # the lock was released, and 11 A was never accepted
    assert _sent(mock_api)[-1] == (True, [40, 0, 40])


async def test_schedule_from_the_app_wins_once_settled(hass: HomeAssistant, mock_api, station, setup_integration, freezer) -> None:
    await _limit(hass, 11)
    freezer.tick(timedelta(seconds=61))
    await setup_integration.runtime_data.async_refresh()  # FLO shows 40 A: changed back
    await _schedule(hass, True)
    assert _sent(mock_api)[-1] == (True, [40, 0, 40])


async def test_app_change_after_ours_was_reported_wins(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    coordinator = setup_integration.runtime_data
    await _limit(hass, 11)
    station["schedule"] = copy.deepcopy(mock_api.async_set_schedule.await_args.args[1])
    await coordinator.async_refresh()  # FLO reports 11 A
    for period in station["schedule"]["seasons"][0]["chargingSchedules"][1]["timePeriods"]:
        period["powerOutput"] = 20  # then changed in the FLO app, seconds later
    await coordinator.async_refresh()
    await _schedule(hass, True)
    assert _sent(mock_api)[-1] == (True, [11, 0, 20])


async def test_old_data_kept_during_an_outage_is_not_built_on(hass: HomeAssistant, mock_api, setup_integration, freezer) -> None:
    await _limit(hass, 11)
    mock_api.async_get_home_stations.side_effect = FloConnectionError("down")
    freezer.tick(timedelta(minutes=3))
    await setup_integration.runtime_data.async_refresh()  # still shows the old 40 A
    await _schedule(hass, True)
    assert _sent(mock_api)[-1] == (True, [11, 0, 11])


async def test_poll_soon_after_a_change_can_be_outdated(hass: HomeAssistant, mock_api, setup_integration, freezer) -> None:
    await _limit(hass, 11)
    freezer.tick(timedelta(seconds=59))
    await setup_integration.runtime_data.async_refresh()  # FLO is slow: still 40 A
    await _schedule(hass, True)
    assert _sent(mock_api)[-1] == (True, [11, 0, 11])


async def test_no_schedule_to_change(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    station["schedule"] = None
    await setup_integration.runtime_data.async_refresh()
    for change in (_limit(hass, 11), _schedule(hass, True)):
        with pytest.raises(HomeAssistantError):
            await change
    mock_api.async_set_schedule.assert_not_awaited()


# ------------------------------------------------------------- several chargers
@pytest.fixture
def second(station: dict[str, Any]) -> dict[str, Any]:
    other = copy.deepcopy(station)
    other.update(chargingStationUid="uid-2", chargingStationId="id-2", physicalReference="TEST456")
    return other


def _entities(hass: HomeAssistant) -> int:
    return sum("test456" in e for e in hass.states.async_entity_ids())


async def test_charger_missing_briefly_keeps_its_device(hass: HomeAssistant, mock_api, station, second, setup_integration) -> None:
    coordinator = setup_integration.runtime_data

    async def poll(times: int, *stations: dict[str, Any]) -> None:
        mock_api.async_get_home_stations.return_value = list(stations)
        for _ in range(times):
            await coordinator.async_refresh()
            await hass.async_block_till_done()

    await poll(1, station, second)
    count, device = _entities(hass), find_device(hass, "uid-2")
    assert count and device

    await poll(MISSING_POLLS_BEFORE_REMOVAL - 1, station)
    await poll(3)  # empty replies say nothing about one charger
    assert find_device(hass, "uid-2").id == device.id
    await poll(1, station, second)  # back: same device, no duplicate entities
    assert _entities(hass) == count and find_device(hass, "uid-2").id == device.id

    await poll(MISSING_POLLS_BEFORE_REMOVAL, station)  # really gone
    assert _entities(hass) == 0 and find_device(hass, "uid-2") is None
    await poll(1, station, second)  # added to the account again
    assert _entities(hass) == count
    assert hass.states.get("sensor.flo_test456_status").state == "Available"
    assert find_device(hass, UID) is not None


async def test_session_that_ended_while_the_charger_was_missing(
    hass: HomeAssistant, mock_api, station, second, setup_integration
) -> None:
    coordinator = setup_integration.runtime_data
    second["evse"]["status"] = "Charging"
    mock_api.async_get_home_stations.return_value = [station, second]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    coordinator.energy_rate["uid-2"] = {"activeTariffType": "Off"}

    mock_api.async_get_home_stations.return_value = [station]
    await coordinator.async_refresh()
    await hass.services.async_call(DOMAIN, "import_history", {}, blocking=True)
    assert coordinator.energy_rate["uid-2"] == {"activeTariffType": "Off"}  # kept

    second["evse"]["status"] = "Available"
    mock_api.async_get_home_stations.return_value = [station, second]
    with patch("custom_components.flo_ev.async_call_later") as later:
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert later.call_count == 2  # the history import is still scheduled


def _history_failing_for(*uids: str):
    async def get(uid: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if uid in uids:
            raise FloConnectionError(f"{uid} down")
        return [], {}

    return AsyncMock(side_effect=get)


@pytest.mark.parametrize(
    ("failing", "imported"), [((), {UID, "uid-2"}), ((UID,), {"uid-2"}), (("uid-2",), {UID}), ((UID, "uid-2"), set())]
)
async def test_history_failure_of_one_charger(
    hass: HomeAssistant, mock_api, station, second, config_entry, caplog, failing: tuple[str, ...], imported: set[str]
) -> None:
    mock_api.async_get_home_stations.return_value = [station, second]
    mock_api.async_get_session_history = _history_failing_for(*failing)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = config_entry.runtime_data
    assert set(coordinator.history) == imported
    assert set(coordinator.energy_rate) == {UID, "uid-2"}
    assert caplog.text.count("FLO history import failed for") == len(failing)

    call = hass.services.async_call(DOMAIN, "import_history", {}, blocking=True, return_response=True)
    if failing:
        with pytest.raises(HomeAssistantError) as err:
            await call
        assert all(f"{uid} down" in str(err.value.translation_placeholders) for uid in failing)
    else:
        assert set(await call) == {"TEST123", "TEST456"}
    await hass.config_entries.async_unload(config_entry.entry_id)


# ----------------------------------------------------------------- diagnostics
@pytest.mark.parametrize(
    "where", [{"station": {"id": UID}}, {"station": None, "stationId": UID}, {"station": None, "chargingStationUid": UID}]
)
async def test_diagnostics_hide_the_charger_id_in_sessions(hass: HomeAssistant, mock_api, setup_integration, where: dict[str, Any]) -> None:
    mock_api.async_get_sessions.return_value = [charging_session(**where)]
    await setup_integration.runtime_data.async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert UID not in str(diag)
    station = diag["stations"][0]
    assert station["session"]["energyTransferredWh"] == diag["raw_sessions"][0]["energyTransferredWh"] == 5500
    assert station["active"] is True and station["station"]["model"] == "FLO Home X3"


async def test_diagnostics_without_a_session(hass: HomeAssistant, setup_integration) -> None:
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diag["stations"][0]["session"] is None and diag["raw_sessions"] == []
