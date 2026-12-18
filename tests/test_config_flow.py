"""Config flow tests."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.flo_ev.api import FloAuthError, FloConnectionError
from custom_components.flo_ev.const import CONF_REFRESH_TOKEN, DOMAIN

from .conftest import USERNAME


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_user_flow_success(hass: HomeAssistant, mock_api) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: f" {USERNAME} ", CONF_PASSWORD: "pw"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == USERNAME
    assert result["data"] == {
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: "pw",
        CONF_REFRESH_TOKEN: "refresh-1",
    }
    assert result["result"].unique_id == USERNAME


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        ({"login": FloAuthError("bad")}, "invalid_auth"),
        ({"login": FloConnectionError("down")}, "cannot_connect"),
        ({"login": RuntimeError("boom")}, "unknown"),
        ({"stations": []}, "no_stations"),
    ],
)
async def test_user_flow_errors_then_recover(hass: HomeAssistant, mock_api, station, setup, error) -> None:
    if "login" in setup:
        mock_api.async_login.side_effect = setup["login"]
    else:
        mock_api.async_get_home_stations.return_value = setup["stations"]

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    # The user fixes the problem and submits again.
    mock_api.async_login.side_effect = None
    mock_api.async_get_home_stations.return_value = [station]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "pw"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_already_configured(hass: HomeAssistant, mock_api, config_entry) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME.upper(), CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_flow(hass: HomeAssistant, mock_api, setup_integration: MockConfigEntry) -> None:
    entry = setup_integration
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    mock_api.async_login.side_effect = FloAuthError("bad")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}

    mock_api.async_login.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "new-pw"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-pw"
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-1"


async def test_reconfigure_flow(hass: HomeAssistant, mock_api, setup_integration: MockConfigEntry) -> None:
    entry = setup_integration
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    mock_api.async_login.side_effect = FloConnectionError("down")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "x"}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    mock_api.async_login.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "new-pw"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new-pw"


async def test_reconfigure_other_account(hass: HomeAssistant, mock_api, setup_integration: MockConfigEntry) -> None:
    result = await setup_integration.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "someone@else.com", CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"


def _selector_type(result, key: str) -> str | None:
    for field, validator in result["data_schema"].schema.items():
        if field == key:
            return validator.config.get("type")
    return None


async def test_password_fields_are_masked(
    hass: HomeAssistant, mock_api, setup_integration: MockConfigEntry
) -> None:
    """The password is a password selector in the user, reauth and reconfigure forms."""
    user = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    reauth = await setup_integration.start_reauth_flow(hass)
    reconfigure = await setup_integration.start_reconfigure_flow(hass)
    for result in (user, reauth, reconfigure):
        assert _selector_type(result, CONF_PASSWORD) == "password"
    for result in (user, reconfigure):
        assert _selector_type(result, CONF_USERNAME) == "email"
