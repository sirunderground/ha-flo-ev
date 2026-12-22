"""Async client for the FLO eMobility cloud API (the API used by the FLO mobile app).

This module has no Home Assistant dependency so it can be tested standalone.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import aiohttp

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://emobility.flo.ca"
ACCOUNT_ID = "6cedc65f-98e2-4651-bdb8-88ee4936c9ba"
CLIENT_ID = "f270e301-24ae-45fb-804d-98b9639f6183"
IDP_ORIGIN = "https://auth.pingone.ca"
IDP_BASE_URL = f"{IDP_ORIGIN}/{ACCOUNT_ID}/as"
IDP_AUTHORIZE_URL = f"{IDP_BASE_URL}/authorize"
IDP_TOKEN_URL = f"{IDP_BASE_URL}/token"
SCOPE = "eMobility:all"

HOMESTATION_URL = f"{BASE_URL}/v3.1/homestation"
SESSIONS_URL = f"{BASE_URL}/v3.1/user/sessions"

TIMEOUT = aiohttp.ClientTimeout(total=30)
TOKEN_MARGIN_SECS = 120
RETRY_DELAYS: tuple[float, ...] = (1, 3)


class FloError(Exception):
    """Base error."""


class FloAuthError(FloError):
    """Credentials or tokens rejected."""


class FloConnectionError(FloError):
    """Network or server problem."""


class FloCommandError(FloError):
    """The API refused a request (HTTP 4xx/5xx other than 401)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _same_origin(url: str, origin: str) -> bool:
    """True if `url` is https on exactly the host of `origin` (no other host or port)."""
    a, b = urlsplit(url), urlsplit(origin)
    return a.scheme == "https" and a.netloc.lower() == b.netloc.lower()


def _login_url(url: Any) -> str:
    """A URL taken from a login reply; the password and cookies only go to PingOne."""
    if not isinstance(url, str) or not _same_origin(url, IDP_ORIGIN):
        raise FloConnectionError("Login flow pointed to an unexpected server")
    return url


async def _login_reply(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    """The JSON object in a login server reply.

    An outage, a rate limit or an unreadable reply is a connection problem: it says
    nothing about the password, so it must never ask the user to sign in again.
    """
    if resp.status == 429 or resp.status >= 500:
        raise FloConnectionError(f"Login server error (HTTP {resp.status})")
    try:
        body = await resp.json(content_type=None)
    except ValueError as err:
        raise FloConnectionError(
            f"Unreadable reply from the login server (HTTP {resp.status})"
        ) from err
    if not isinstance(body, dict):
        raise FloConnectionError(f"Unexpected login server reply: {type(body).__name__}")
    return body


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


class FloApi:
    """FLO cloud API client.

    `session` is used for API and token calls. The interactive PingOne login relies on
    cookies, so it uses `login_session` (a session with its own cookie jar, e.g. from
    Home Assistant's async_create_clientsession) or, if none is given, a temporary one.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        refresh_token: str | None = None,
        on_refresh_token: Callable[[str], None] | None = None,
        login_session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._session = session
        self._login_session = login_session
        self._username = username
        self._password = password
        self._refresh_token = refresh_token
        self._on_refresh_token = on_refresh_token
        self._access_token: str | None = None
        self._expires_at = 0.0
        # One token renewal at a time: FLO's refresh token only works once, and
        # logins share one cookie jar.
        self._auth_lock = asyncio.Lock()
        self._auth_failure: tuple[float, FloError] | None = None
        # Seconds to wait before each retry of a read after a network/DNS error.
        self.retry_delays: tuple[float, ...] = RETRY_DELAYS

    @property
    def refresh_token(self) -> str | None:
        return self._refresh_token

    # ------------------------------------------------------------------ auth
    async def async_login(self) -> None:
        """Full PingOne username/password + PKCE login."""
        verifier, challenge = _pkce_pair()
        try:
            if self._login_session is not None:
                # Shared session from Home Assistant: start each login with no cookies.
                self._login_session.cookie_jar.clear()
                code = await self._async_authorize(self._login_session, challenge)
            else:
                async with aiohttp.ClientSession(
                    cookie_jar=aiohttp.CookieJar(), timeout=TIMEOUT
                ) as flow:
                    code = await self._async_authorize(flow, challenge)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise FloConnectionError(str(err) or type(err).__name__) from err

        # Not retried: the code only works once, so a second try after a lost reply
        # would be refused and look like a rejected login.
        await self._token_request_once(
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "client_id": CLIENT_ID,
            }
        )

    async def _async_authorize(self, flow: aiohttp.ClientSession, challenge: str) -> str:
        """Run the PingOne pi.flow steps and return the authorization code."""
        async with flow.post(
            IDP_AUTHORIZE_URL,
            data={
                "client_id": CLIENT_ID,
                "response_mode": "pi.flow",
                "response_type": "code",
                "scope": SCOPE,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            },
            timeout=TIMEOUT,
        ) as resp:
            step = await _login_reply(resp)
        if step.get("status") != "USERNAME_PASSWORD_REQUIRED":
            raise FloConnectionError(f"Unexpected login flow status: {step.get('status')}")

        check_url = _login_url(((step.get("_links") or {}).get("usernamePassword.check") or {}).get("href"))
        async with flow.post(
            check_url,
            json={"username": self._username, "password": self._password},
            headers={"Content-Type": "application/vnd.pingidentity.usernamePassword.check+json"},
            timeout=TIMEOUT,
        ) as resp:
            step = await _login_reply(resp)
        if step.get("status") != "COMPLETED":
            codes = [d.get("code") for d in step.get("details") or []]
            if "INVALID_CREDENTIALS" in codes or resp.status in (400, 401):
                raise FloAuthError("Invalid FLO username or password")
            raise FloAuthError(
                f"Login needs an extra step ({step.get('status')}). "
                "Open the FLO app once and accept any prompt."
            )

        async with flow.get(_login_url(step.get("resumeUrl")), timeout=TIMEOUT) as resp:
            step = await _login_reply(resp)
        code = (step.get("authorizeResponse") or {}).get("code")
        if not code:
            raise FloAuthError(f"No authorization code ({step.get('status')})")
        return str(code)

    async def _async_refresh(self) -> None:
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": CLIENT_ID,
        }
        await self._with_retries(lambda: self._token_request_once(data))

    async def _token_request_once(self, data: dict[str, Any]) -> None:
        try:
            async with self._session.post(
                IDP_TOKEN_URL, data=data, timeout=TIMEOUT
            ) as resp:
                body = await _login_reply(resp)
                if resp.status in (400, 401):
                    raise FloAuthError(f"Token request rejected: {body.get('error')}")
                resp.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise FloConnectionError(str(err) or type(err).__name__) from err

        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise FloConnectionError("The login server sent no access token")
        try:
            lifetime = int(body["expires_in"])
        except (KeyError, TypeError, ValueError):
            lifetime = 3600
        self._access_token = token
        self._expires_at = time.monotonic() + lifetime
        new_refresh = body.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            if self._on_refresh_token:
                self._on_refresh_token(new_refresh)

    async def _ensure_token(self) -> None:
        asked = time.monotonic()
        async with self._auth_lock:
            if self._auth_failure and self._auth_failure[0] > asked:
                # It failed while this call was waiting: share that result instead of
                # trying again, which would delay a command by minutes in an outage
                # and send a wrong password several times.
                failure = self._auth_failure[1]
                raise type(failure)(str(failure)) from failure
            try:
                await self._renew_token()
            except FloError as err:
                self._auth_failure = (time.monotonic(), err)
                raise

    async def _renew_token(self) -> None:
        """Renew the access token if needed (called with the lock held)."""
        # Checked inside the lock: another call may just have renewed it.
        if self._access_token and time.monotonic() < self._expires_at - TOKEN_MARGIN_SECS:
            return
        if self._refresh_token:
            try:
                await self._async_refresh()
                return
            except FloAuthError:
                _LOGGER.debug("Refresh token rejected, doing a full login")
        await self.async_login()

    # ------------------------------------------------------------------- API
    async def _request(self, method: str, url: str, json: Any = None) -> Any:
        """Send a request; GETs are retried on network errors (commands never are)."""
        if method != "GET":
            return await self._request_once(method, url, json)
        return await self._with_retries(lambda: self._request_once(method, url, json))

    async def _with_retries(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """Retry `call` after short delays when the network or DNS fails."""
        for delay in self.retry_delays:
            try:
                return await call()
            except FloConnectionError as err:
                _LOGGER.debug("FLO unreachable (%s), retrying in %s s", err, delay)
                await asyncio.sleep(delay)
        return await call()

    async def _request_once(self, method: str, url: str, json: Any = None) -> Any:
        await self._ensure_token()
        for attempt in (1, 2):
            token = self._access_token
            try:
                async with self._session.request(
                    method,
                    url,
                    json=json,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                    timeout=TIMEOUT,
                ) as resp:
                    if resp.status == 401 and attempt == 1:
                        # Another call may have renewed it meanwhile: keep that one.
                        if self._access_token == token:
                            self._access_token = None
                        await self._ensure_token()
                        continue
                    if resp.status == 401:
                        raise FloAuthError("API rejected the access token")
                    if resp.status >= 400:
                        # Only the status: the reply body may hold account details.
                        raise FloCommandError(
                            f"{method} {urlsplit(url).path} -> HTTP {resp.status}",
                            resp.status,
                        )
                    body = await resp.read()
                    if not body:
                        return None
                    try:
                        return await resp.json(content_type=None)
                    except ValueError:
                        return body.decode(errors="replace")
            except (aiohttp.ClientError, TimeoutError) as err:
                raise FloConnectionError(str(err) or type(err).__name__) from err
        raise FloError("unreachable")  # pragma: no cover

    async def _get(self, url: str) -> Any:
        return await self._request("GET", url)

    # -------------------------------------------------------------- commands
    # See docs/API_NOTES.md. `uid` is the
    # station's chargingStationUid.
    async def async_start_session(self, uid: str, evse_id: str = "1") -> None:
        await self._request(
            "POST",
            f"{BASE_URL}/v3.1/homestation/chargingstation/{uid}/session/start",
            {"evseId": evse_id, "connectorId": None},
        )

    async def async_stop_session(self, uid: str) -> None:
        await self._request(
            "POST", f"{BASE_URL}/v3.1/homestation/chargingstation/{uid}/session/stop"
        )

    async def async_opt_out_restrictions(
        self, uid: str, restrictions: list[str] | None = None
    ) -> None:
        await self._request(
            "POST",
            f"{BASE_URL}/v3.1/homestation/chargingstation/{uid}/session/optoutrestrictions",
            {"restrictions": restrictions or ["PowerRestrictionSchedule"]},
        )

    async def async_get_session_history(
        self, uid: str, max_pages: int = 200
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return (all past sessions, summary) for a home station, following nextLink."""
        url: str | None = f"{BASE_URL}/v3.1/homestation/chargingstation/{uid}/session/history"
        sessions: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        seen: set[str] = set()
        for _ in range(max_pages):
            if not url or url in seen:
                break
            seen.add(url)
            page = await self._request("GET", url)
            if not isinstance(page, dict):
                raise FloConnectionError(f"Unexpected history reply: {type(page).__name__}")
            sessions.extend(page.get("sessions") or [])
            summary = summary or (page.get("summary") or {})
            nxt = page.get("nextLink")
            if nxt and not nxt.startswith("http"):
                nxt = f"{BASE_URL}/{nxt.lstrip('/')}"
            if nxt and not _same_origin(nxt, BASE_URL):
                # Never send the FLO token to another host.
                _LOGGER.warning("Ignoring a history page link outside %s", BASE_URL)
                break
            url = nxt
        else:
            if url and url not in seen:
                _LOGGER.warning("FLO history has more than %d pages; stopped there", max_pages)
        return sessions, summary

    async def async_get_month_summary(self, uid: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"{BASE_URL}/v3.1/homestation/chargingstation/{uid}/session/summary"
        ) or {}

    async def async_set_schedule(self, uid: str, schedule: dict[str, Any]) -> Any:
        return await self._request(
            "PUT", f"{BASE_URL}/v3.1/homestation/{uid}/schedule", schedule
        )

    async def async_set_configuration(
        self, uid: str, configurations: dict[str, Any]
    ) -> Any:
        return await self._request(
            "PUT", f"{BASE_URL}/v3.1/homestation/{uid}/configuration", configurations
        )

    async def async_get_energy_rate(self, uid: str) -> Any:
        """The electricity rate FLO uses to estimate charging costs."""
        return await self._get(f"{BASE_URL}/v3.1/homestation/{uid}/energyRate")

    async def async_set_energy_rate(
        self,
        uid: str,
        tariff_type: str,
        custom_flat_rate: float | None,
        backfill_sessions_cost: bool = False,
    ) -> Any:
        """Set how FLO estimates charging costs, as the app does (POST energyRate).

        `tariff_type` is "CustomFlat", "RegionalFlat" or "Off". With
        `backfill_sessions_cost`, FLO also recalculates the cost of past sessions.
        Returns FLO's reply (the new energy rate, same shape as GET).
        """
        return await self._request(
            "POST",
            f"{BASE_URL}/v3.1/homestation/{uid}/energyRate",
            {
                "tariffType": tariff_type,
                "customFlatRate": custom_flat_rate,
                "backfillSessionsCost": backfill_sessions_cost,
            },
        )

    async def async_get_home_stations(self) -> list[dict[str, Any]]:
        """Return the account's home stations (OCPI / v3.1 generation, e.g. X3, X6)."""
        data = await self._get(HOMESTATION_URL)
        if not isinstance(data, dict):
            raise FloConnectionError(f"Unexpected home stations reply: {type(data).__name__}")
        stations = list(data.get("ocpiHomeStations") or [])
        if data.get("legacyHomeStations"):
            _LOGGER.info(
                "Found %d legacy (v3.0) stations; they are not supported yet",
                len(data["legacyHomeStations"]),
            )
        return stations

    async def async_get_sessions(self) -> list[dict[str, Any]]:
        """Return the user's charging sessions (active session first when present)."""
        data = await self._get(SESSIONS_URL)
        if isinstance(data, list):
            return list(data)
        if not isinstance(data, dict):
            raise FloConnectionError(f"Unexpected sessions reply: {type(data).__name__}")
        for key in ("items", "sessions", "data"):
            if isinstance(data.get(key), list):
                return list(data[key])
        return []
