"""FloApi tests against a mocked HTTP layer (nothing reaches FLO)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.core import HomeAssistant

from custom_components.flo_ev import api as api_mod
from custom_components.flo_ev.api import (
    BASE_URL,
    HOMESTATION_URL,
    IDP_AUTHORIZE_URL,
    IDP_TOKEN_URL,
    SESSIONS_URL,
    FloApi,
    FloAuthError,
    FloCommandError,
    FloConnectionError,
    FloError,
)

CHECK_URL = "https://auth.pingone.ca/flow/check"
RESUME_URL = "https://auth.pingone.ca/flow/resume"
UID = "uid-1"


def mock_login(aioclient_mock: AiohttpClientMocker, *, check=None, check_status=200, resume=None, token=None, token_status=200):
    aioclient_mock.post(
        IDP_AUTHORIZE_URL,
        json={"status": "USERNAME_PASSWORD_REQUIRED", "_links": {"usernamePassword.check": {"href": CHECK_URL}}},
    )
    aioclient_mock.post(CHECK_URL, status=check_status, json=check or {"status": "COMPLETED", "resumeUrl": RESUME_URL})
    aioclient_mock.get(RESUME_URL, json=resume or {"status": "COMPLETED", "authorizeResponse": {"code": "the-code"}})
    aioclient_mock.post(
        IDP_TOKEN_URL,
        status=token_status,
        json=token or {"access_token": "access-1", "expires_in": 3600, "refresh_token": "refresh-new"},
    )


@pytest.fixture
async def client(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker):
    session = aioclient_mock.create_session(hass.loop)
    saved = MagicMock()
    api = FloApi(session, "user@example.com", "pw", refresh_token=None, on_refresh_token=saved, login_session=session)
    api.retry_delays = (0, 0)
    api.saved = saved
    yield api
    await session.close()


async def test_login_success(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    mock_login(aioclient_mock)
    await client.async_login()
    assert client.refresh_token == "refresh-new"
    client.saved.assert_called_once_with("refresh-new")
    # The check step sends the credentials as JSON.
    check_call = next(c for c in aioclient_mock.mock_calls if str(c[1]) == CHECK_URL)
    assert check_call[2] == {"username": "user@example.com", "password": "pw"}
    token_call = next(c for c in aioclient_mock.mock_calls if str(c[1]) == IDP_TOKEN_URL)
    assert token_call[2]["grant_type"] == "authorization_code"
    assert token_call[2]["code"] == "the-code"


async def test_login_with_temporary_session(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Without a login session the client creates (and closes) its own."""
    mock_login(aioclient_mock)
    session = aioclient_mock.create_session(hass.loop)
    flow_session = aioclient_mock.create_session(hass.loop)
    api = FloApi(session, "u", "p")
    with patch.object(api_mod.aiohttp, "ClientSession", return_value=flow_session):
        await api.async_login()
    assert api.refresh_token == "refresh-new"
    await session.close()
    await flow_session.close()


@pytest.mark.parametrize(
    ("kwargs", "error", "message"),
    [
        ({"check": {"status": "FAILED", "details": [{"code": "INVALID_CREDENTIALS"}]}}, FloAuthError, "Invalid"),
        ({"check": {"status": "FAILED"}, "check_status": 400}, FloAuthError, "Invalid"),
        ({"check": {"status": "MUST_ACCEPT_TERMS"}}, FloAuthError, "extra step"),
        ({"resume": {"status": "FAILED"}}, FloAuthError, "No authorization code"),
        ({"token": {"error": "invalid_grant"}, "token_status": 400}, FloAuthError, "Token request rejected"),
        ({"token": {"error": "server"}, "token_status": 500}, FloConnectionError, "500"),
    ],
)
async def test_login_failures(client: FloApi, aioclient_mock: AiohttpClientMocker, kwargs, error, message) -> None:
    mock_login(aioclient_mock, **kwargs)
    with pytest.raises(error, match=message):
        await client.async_login()


async def test_login_unexpected_first_step(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(IDP_AUTHORIZE_URL, json={"status": "MAINTENANCE"})
    with pytest.raises(FloConnectionError, match="MAINTENANCE"):
        await client.async_login()


async def test_login_network_error(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(IDP_AUTHORIZE_URL, exc=aiohttp.ClientError("boom"))
    with pytest.raises(FloConnectionError):
        await client.async_login()


async def test_token_network_error(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(IDP_TOKEN_URL, exc=aiohttp.ClientError("boom"))
    client._refresh_token = "r"
    with pytest.raises(FloConnectionError):
        await client._async_refresh()


async def test_refresh_then_get(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = aioclient_mock.create_session(hass.loop)
    api = FloApi(session, "u", "p", refresh_token="refresh-old")
    aioclient_mock.post(IDP_TOKEN_URL, json={"access_token": "a", "expires_in": 3600})
    aioclient_mock.get(HOMESTATION_URL, json={"ocpiHomeStations": [{"chargingStationUid": UID}], "legacyHomeStations": [{"x": 1}]})
    stations = await api.async_get_home_stations()
    assert stations == [{"chargingStationUid": UID}]
    assert api.refresh_token == "refresh-old"  # not rotated
    # Second call reuses the valid token: no second token request.
    await api.async_get_home_stations()
    assert sum(1 for c in aioclient_mock.mock_calls if str(c[1]) == IDP_TOKEN_URL) == 1
    await session.close()


async def test_rejected_refresh_falls_back_to_login(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._refresh_token = "expired"
    aioclient_mock.post(IDP_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with patch.object(client, "async_login") as login:
        await client._ensure_token()
    login.assert_awaited_once()


async def test_401_retries_once(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "stale", float("inf")
    calls = {"n": 0}

    async def ensure():
        calls["n"] += 1
        client._access_token, client._expires_at = "fresh", float("inf")

    aioclient_mock.get(SESSIONS_URL, status=401)
    with patch.object(client, "_ensure_token", side_effect=ensure):
        with pytest.raises(FloAuthError):
            await client.async_get_sessions()
    assert calls["n"] == 2  # once before the request, once after the first 401


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ([{"id": 1}], [{"id": 1}]),
        ({"items": [{"id": 2}]}, [{"id": 2}]),
        ({"sessions": [{"id": 3}]}, [{"id": 3}]),
        ({"data": [{"id": 4}]}, [{"id": 4}]),
        ({"other": 1}, []),
    ],
)
async def test_sessions_shapes(client: FloApi, aioclient_mock: AiohttpClientMocker, body, expected) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    aioclient_mock.get(SESSIONS_URL, json=body)
    assert await client.async_get_sessions() == expected


async def test_request_errors_and_bodies(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    stop = f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}/session/stop"
    aioclient_mock.post(stop, status=409, text="conflict for user@example.com")
    with pytest.raises(FloCommandError, match="409") as err:
        await client.async_stop_session(UID)
    assert "user@example.com" not in str(err.value)  # the reply body is not echoed

    aioclient_mock.clear_requests()
    aioclient_mock.post(stop, text="")
    assert await client._request("POST", stop) is None
    aioclient_mock.clear_requests()
    aioclient_mock.post(stop, text="plain text")
    assert await client._request("POST", stop) == "plain text"
    aioclient_mock.clear_requests()
    aioclient_mock.post(stop, exc=aiohttp.ClientError("down"))
    with pytest.raises(FloConnectionError):
        await client.async_stop_session(UID)


async def test_commands_send_the_right_requests(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    cs = f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}"
    hs = f"{BASE_URL}/v3.1/homestation/{UID}"
    aioclient_mock.post(f"{cs}/session/start", text="")
    aioclient_mock.post(f"{cs}/session/optoutrestrictions", text="")
    aioclient_mock.put(f"{hs}/schedule", json={"isEnabled": True})
    aioclient_mock.put(f"{hs}/configuration", json={"ok": True})
    aioclient_mock.get(f"{cs}/session/summary", text="")

    await client.async_start_session(UID, "1")
    await client.async_opt_out_restrictions(UID)
    assert await client.async_set_schedule(UID, {"isEnabled": True}) == {"isEnabled": True}
    assert await client.async_set_configuration(UID, {"a": 1}) == {"ok": True}
    assert await client.async_get_month_summary(UID) == {}

    bodies = {str(c[1]): c[2] for c in aioclient_mock.mock_calls}
    assert bodies[f"{cs}/session/start"] == {"evseId": "1", "connectorId": None}
    assert bodies[f"{cs}/session/optoutrestrictions"] == {"restrictions": ["PowerRestrictionSchedule"]}
    auth = aioclient_mock.mock_calls[0][3]
    assert auth["Authorization"] == "Bearer t"


async def test_session_history_pagination(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    first = f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}/session/history"
    second = f"{BASE_URL}/v3.1/page2"
    aioclient_mock.get(first, json={"sessions": [{"id": 1}], "summary": {"s": 1}, "nextLink": "/v3.1/page2"})
    # page 2 links back to itself: the loop guard stops it.
    aioclient_mock.get(second, json={"sessions": [{"id": 2}], "summary": {"s": 2}, "nextLink": second})
    sessions, summary = await client.async_get_session_history(UID)
    assert sessions == [{"id": 1}, {"id": 2}]
    assert summary == {"s": 1}


def test_error_hierarchy() -> None:
    assert issubclass(FloCommandError, FloError)
    assert issubclass(FloAuthError, FloError)


async def test_get_is_retried_after_network_error(client: FloApi) -> None:
    with (
        patch.object(client, "_request_once", side_effect=[FloConnectionError("dns"), FloConnectionError("v6"), [{"id": 1}]]) as once,
        patch("custom_components.flo_ev.api.asyncio.sleep") as sleep,
    ):
        assert await client.async_get_sessions() == [{"id": 1}]
    assert once.await_count == 3
    assert sleep.await_count == 2


async def test_get_gives_up_after_retries(client: FloApi) -> None:
    with patch.object(client, "_request_once", side_effect=FloConnectionError("down")) as once:
        with pytest.raises(FloConnectionError):
            await client.async_get_sessions()
    assert once.await_count == 3  # first try + 2 retries


async def test_commands_are_not_retried(client: FloApi) -> None:
    """A command may have reached FLO even if the reply was lost: never send it twice."""
    with patch.object(client, "_request_once", side_effect=FloConnectionError("down")) as once:
        with pytest.raises(FloConnectionError):
            await client.async_stop_session(UID)
    assert once.await_count == 1


async def test_timeout_is_a_connection_error(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    aioclient_mock.get(SESSIONS_URL, exc=TimeoutError())
    with pytest.raises(FloConnectionError, match="TimeoutError"):
        await client.async_get_sessions()
    aioclient_mock.post(IDP_TOKEN_URL, exc=TimeoutError())
    client._refresh_token = "r"
    with pytest.raises(FloConnectionError):
        await client._async_refresh()


@pytest.mark.parametrize(
    ("check", "resume"),
    [
        ("https://evil.example/flow/check", RESUME_URL),
        ("http://auth.pingone.ca/flow/check", RESUME_URL),
        (None, RESUME_URL),
        (CHECK_URL, "https://auth.pingone.ca.evil.example/resume"),
    ],
)
async def test_login_only_talks_to_pingone(
    client: FloApi, aioclient_mock: AiohttpClientMocker, check, resume
) -> None:
    """The password and login cookies never go to a server named in a reply."""
    links = {"usernamePassword.check": {"href": check}} if check else {}
    aioclient_mock.post(IDP_AUTHORIZE_URL, json={"status": "USERNAME_PASSWORD_REQUIRED", "_links": links})
    aioclient_mock.post(CHECK_URL, json={"status": "COMPLETED", "resumeUrl": resume})
    with pytest.raises(FloConnectionError, match="unexpected server"):
        await client.async_login()
    for _method, url, *_ in aioclient_mock.mock_calls:
        assert str(url).startswith("https://auth.pingone.ca/")


async def test_session_history_stays_on_flo(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    """A next-page link to another host is not followed, so the token is not sent there."""
    client._access_token, client._expires_at = "t", float("inf")
    first = f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}/session/history"
    aioclient_mock.get(first, json={"sessions": [{"id": 1}], "nextLink": "https://evil.example/page2"})
    sessions, _ = await client.async_get_session_history(UID)
    assert sessions == [{"id": 1}]
    assert [str(c[1]) for c in aioclient_mock.mock_calls] == [first]


@pytest.mark.parametrize("body", [{"text": ""}, {"text": "<html>oops</html>"}, {"json": []}])
async def test_odd_replies_are_connection_errors(client: FloApi, aioclient_mock: AiohttpClientMocker, body) -> None:
    """An empty or non-JSON 200 reply is a connection problem, not a crash."""
    client._access_token, client._expires_at = "t", float("inf")
    client.retry_delays = ()
    aioclient_mock.get(HOMESTATION_URL, **body)
    with pytest.raises(FloConnectionError, match="home stations"):
        await client.async_get_home_stations()


@pytest.mark.parametrize("body", [{"text": ""}, {"text": "oops"}])
async def test_odd_session_replies(client: FloApi, aioclient_mock: AiohttpClientMocker, body) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    client.retry_delays = ()
    aioclient_mock.get(SESSIONS_URL, **body)
    with pytest.raises(FloConnectionError, match="sessions"):
        await client.async_get_sessions()


async def test_odd_history_reply(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    client.retry_delays = ()
    aioclient_mock.get(f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}/session/history", text="")
    with pytest.raises(FloConnectionError, match="history"):
        await client.async_get_session_history(UID)


async def test_history_page_cap_is_logged(client: FloApi, aioclient_mock: AiohttpClientMocker, caplog) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    first = f"{BASE_URL}/v3.1/homestation/chargingstation/{UID}/session/history"
    aioclient_mock.get(first, json={"sessions": [{"id": 1}], "nextLink": "/v3.1/page2"})
    sessions, _ = await client.async_get_session_history(UID, max_pages=1)
    assert sessions == [{"id": 1}]
    assert "more than 1 pages" in caplog.text


async def test_command_error_keeps_status(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    aioclient_mock.put(f"{BASE_URL}/v3.1/homestation/{UID}/configuration", status=400)
    with pytest.raises(FloCommandError) as err:
        await client.async_set_configuration(UID, {})
    assert err.value.status == 400


async def test_energy_rate(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    aioclient_mock.get(f"{BASE_URL}/v3.1/homestation/{UID}/energyRate", json={"activeTariffType": "CustomFlat"})
    assert await client.async_get_energy_rate(UID) == {"activeTariffType": "CustomFlat"}
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE_URL}/v3.1/homestation/{UID}/energyRate", status=404)
    with pytest.raises(FloCommandError, match="404"):
        await client.async_get_energy_rate(UID)


async def test_set_energy_rate(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    """Same call as the FLO app: POST with tariffType, customFlatRate, backfillSessionsCost."""
    client._access_token, client._expires_at = "t", float("inf")
    url = f"{BASE_URL}/v3.1/homestation/{UID}/energyRate"
    aioclient_mock.post(url, json={"activeTariffType": "Off"})
    assert await client.async_set_energy_rate(UID, "Off", 0.11142) == {"activeTariffType": "Off"}
    assert aioclient_mock.mock_calls[-1][2] == {"tariffType": "Off", "customFlatRate": 0.11142, "backfillSessionsCost": False}

    aioclient_mock.clear_requests()
    aioclient_mock.post(url, text="")
    assert await client.async_set_energy_rate(UID, "CustomFlat", None, True) is None
    assert aioclient_mock.mock_calls[-1][2]["backfillSessionsCost"] is True
    assert aioclient_mock.mock_calls[-1][2]["customFlatRate"] is None


async def test_set_energy_rate_errors(client: FloApi, aioclient_mock: AiohttpClientMocker) -> None:
    client._access_token, client._expires_at = "t", float("inf")
    url = f"{BASE_URL}/v3.1/homestation/{UID}/energyRate"
    aioclient_mock.post(url, status=400, text="bad rate")
    with pytest.raises(FloCommandError) as err:
        await client.async_set_energy_rate(UID, "CustomFlat", 0.1)
    assert err.value.status == 400 and "bad rate" not in str(err.value)
    assert len(aioclient_mock.mock_calls) == 1  # commands are never retried

    aioclient_mock.clear_requests()
    aioclient_mock.post(url, exc=aiohttp.ClientConnectionError("down"))
    with pytest.raises(FloConnectionError):
        await client.async_set_energy_rate(UID, "CustomFlat", 0.1)
    assert len(aioclient_mock.mock_calls) == 1
