"""Energy rate controls: the Cost calculation select and the Custom energy rate number."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.flo_ev.api import FloCommandError, FloConnectionError
from custom_components.flo_ev.helpers import custom_flat_rate, energy_rate, rate_currency

from .conftest import ENERGY_RATE, UID

P = "flo_test123"
SELECT = f"select.{P}_cost_calculation"
NUMBER = f"number.{P}_custom_energy_rate"
SENSOR = f"sensor.{P}_energy_rate"


def rate(**changes: Any) -> dict[str, Any]:
    out = copy.deepcopy(ENERGY_RATE)
    out.update(changes)
    return out


async def _setup(hass: HomeAssistant, mock_api, config_entry, raw: Any) -> None:
    mock_api.async_get_energy_rate.return_value = raw
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)


async def _set(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": value}, blocking=True)


# ------------------------------------------------------------------ helpers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(rate(), 0.11142, id="custom"),
        pytest.param(rate(activeTariffType="RegionalFlat"), 0.11142, id="kept-while-regional"),
        pytest.param(rate(activeTariffType="Off"), 0.11142, id="kept-while-off"),
        pytest.param(rate(customFlatRate="0.2"), 0.2, id="numeric-string"),
        pytest.param(rate(customFlatRate=None), None, id="none"),
        pytest.param(rate(customFlatRate=0), None, id="zero"),
        pytest.param(rate(customFlatRate=-0.1), None, id="negative"),
        pytest.param(rate(customFlatRate="abc"), None, id="text"),
        pytest.param(rate(customFlatRate=True), None, id="bool"),
        pytest.param({}, None, id="missing"),
        pytest.param(None, None, id="no-reply"),
        pytest.param("oops", None, id="string-reply"),
    ],
)
def test_custom_flat_rate(raw, expected) -> None:
    assert custom_flat_rate(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(rate(), "CAD", id="custom-currency"),
        pytest.param(rate(customFlatRateCurrency=None), "CAD", id="from-regional"),
        pytest.param(rate(customFlatRateCurrency=" USD "), "USD", id="trimmed"),
        pytest.param(rate(customFlatRateCurrency="", regionalTariff={"currency": "  "}), None, id="blank"),
        pytest.param(rate(customFlatRateCurrency=12, regionalTariff=[1]), None, id="wrong-types"),
        pytest.param({}, None, id="missing"),
        pytest.param(None, None, id="no-reply"),
    ],
)
def test_rate_currency(raw, expected) -> None:
    assert rate_currency(raw) == expected


@pytest.mark.parametrize(
    ("tariff", "expected"),
    [
        pytest.param("CustomFlat", (0.11142, "CAD"), id="custom"),
        pytest.param("RegionalFlat", (0.078, "CAD"), id="regional"),
        pytest.param("Off", (None, None), id="off"),
    ],
)
def test_energy_rate_by_tariff(tariff, expected) -> None:
    assert energy_rate(rate(activeTariffType=tariff)) == expected


# ------------------------------------------------------------------ select


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(rate(), "custom", id="custom"),
        pytest.param(rate(activeTariffType="RegionalFlat"), "regional", id="regional"),
        pytest.param(rate(activeTariffType="Off"), "off", id="off"),
        pytest.param(rate(activeTariffType="Regional"), STATE_UNKNOWN, id="unknown-type"),
        pytest.param(rate(activeTariffType=None), STATE_UNKNOWN, id="type-none"),
        pytest.param({}, STATE_UNKNOWN, id="type-missing"),
        pytest.param(None, STATE_UNKNOWN, id="no-reply"),
        pytest.param("oops", STATE_UNKNOWN, id="string-reply"),
    ],
)
async def test_select_state(hass: HomeAssistant, mock_api, config_entry, raw, expected) -> None:
    await _setup(hass, mock_api, config_entry, raw)
    state = hass.states.get(SELECT)
    assert state.state == expected
    assert state.attributes["options"] == ["custom", "regional", "off"]


@pytest.mark.parametrize(
    ("option", "tariff"),
    [("custom", "CustomFlat"), ("regional", "RegionalFlat"), ("off", "Off")],
)
async def test_select_sends_tariff_with_custom_rate(hass: HomeAssistant, mock_api, setup_integration, option, tariff) -> None:
    """The custom rate is always sent along (as the app does); past sessions untouched."""
    await _select(hass, option)
    mock_api.async_set_energy_rate.assert_awaited_once_with(UID, tariff, 0.11142, False)


async def test_select_off_without_custom_rate(hass: HomeAssistant, mock_api, config_entry) -> None:
    await _setup(hass, mock_api, config_entry, rate(customFlatRate=None, activeTariffType="RegionalFlat"))
    await _select(hass, "off")
    mock_api.async_set_energy_rate.assert_awaited_once_with(UID, "Off", None, False)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(rate(customFlatRate=None, activeTariffType="RegionalFlat"), id="none"),
        pytest.param(rate(customFlatRate=0, activeTariffType="RegionalFlat"), id="zero"),
        pytest.param(rate(customFlatRate="abc", activeTariffType="RegionalFlat"), id="text"),
        pytest.param(rate(customFlatRate=-0.1, activeTariffType="RegionalFlat"), id="negative"),
    ],
)
async def test_select_custom_needs_a_custom_rate(hass: HomeAssistant, mock_api, config_entry, raw) -> None:
    await _setup(hass, mock_api, config_entry, raw)
    with pytest.raises(ServiceValidationError) as err:
        await _select(hass, "custom")
    assert err.value.translation_key == "no_custom_rate"
    mock_api.async_set_energy_rate.assert_not_awaited()


async def test_select_rejects_unknown_option(hass: HomeAssistant, mock_api, setup_integration) -> None:
    with pytest.raises(ServiceValidationError):
        await _select(hass, "cheap")
    mock_api.async_set_energy_rate.assert_not_awaited()


async def test_select_failure_keeps_state(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_energy_rate.side_effect = FloCommandError("POST -> HTTP 400", 400)
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "off")
    assert err.value.translation_key == "command_failed"
    assert hass.states.get(SELECT).state == "custom"
    assert setup_integration.runtime_data.energy_rate[UID]["activeTariffType"] == "CustomFlat"


async def test_select_uses_flo_reply(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """FLO's reply is shown at once; the sensor follows (no value when off)."""
    mock_api.async_set_energy_rate.return_value = rate(activeTariffType="Off")
    calls = mock_api.async_get_energy_rate.await_count
    await _select(hass, "off")
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "off"
    assert hass.states.get(SENSOR).state == STATE_UNKNOWN
    assert mock_api.async_get_energy_rate.await_count == calls + 1  # the fresh read only


@pytest.mark.parametrize("reply", [None, "", "ok", [1]])
async def test_select_reads_rate_when_reply_is_not_a_rate(hass: HomeAssistant, mock_api, setup_integration, reply) -> None:
    mock_api.async_set_energy_rate.return_value = reply
    mock_api.async_get_energy_rate.return_value = rate(activeTariffType="RegionalFlat")
    await _select(hass, "regional")
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "regional"
    assert float(hass.states.get(SENSOR).state) == pytest.approx(0.078)


async def test_select_reply_and_read_back_both_missing(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """The change went through but can't be read back: show what was sent, no error."""
    mock_api.async_set_energy_rate.return_value = None
    mock_api.async_get_energy_rate.side_effect = [rate(), FloConnectionError("down")]
    await _select(hass, "regional")
    await hass.async_block_till_done()
    stored = setup_integration.runtime_data.energy_rate[UID]
    assert stored["activeTariffType"] == "RegionalFlat"
    assert stored["customFlatRate"] == 0.11142
    assert stored["regionalTariff"]["rate"] == 0.078  # the rest is kept
    assert hass.states.get(SELECT).state == "regional"
    assert float(hass.states.get(SENSOR).state) == pytest.approx(0.078)


async def test_select_sends_fresh_custom_rate_not_stale_one(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """The rate was changed in the FLO app since the last read: that one is sent."""
    mock_api.async_get_energy_rate.return_value = rate(customFlatRate=0.09)
    await _select(hass, "regional")
    mock_api.async_set_energy_rate.assert_awaited_once_with(UID, "RegionalFlat", 0.09, False)


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(FloConnectionError("down"), id="network"),
        pytest.param(FloCommandError("HTTP 500", 500), id="server-error"),
        pytest.param(None, id="empty"),
        pytest.param({}, id="no-tariff"),
        pytest.param("oops", id="not-json"),
    ],
)
@pytest.mark.parametrize("option", ["custom", "regional", "off"])
async def test_select_refuses_without_a_fresh_rate(hass: HomeAssistant, mock_api, setup_integration, read, option) -> None:
    """Without FLO's current rate nothing is sent, so the custom rate can't be wiped."""
    if isinstance(read, Exception):
        mock_api.async_get_energy_rate.side_effect = read
    else:
        mock_api.async_get_energy_rate.return_value = read
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, option)
    assert err.value.translation_key == "rate_unavailable"
    mock_api.async_set_energy_rate.assert_not_awaited()
    assert setup_integration.runtime_data.energy_rate[UID] == ENERGY_RATE


@pytest.mark.parametrize("reply", [{}, {"status": "ok"}, {"error": "x"}])
async def test_reply_without_rate_is_not_stored(hass: HomeAssistant, mock_api, setup_integration, reply) -> None:
    """A reply object without rate data doesn't blank the values: FLO is read again."""
    mock_api.async_set_energy_rate.return_value = reply
    mock_api.async_get_energy_rate.side_effect = [rate(), rate(activeTariffType="Off")]
    await _select(hass, "off")
    assert setup_integration.runtime_data.energy_rate[UID]["activeTariffType"] == "Off"
    assert hass.states.get(SELECT).state == "off"


async def test_timeout_but_change_applied(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """The POST timed out after FLO applied it: no error, the new value is shown."""
    mock_api.async_set_energy_rate.side_effect = FloConnectionError("timeout")
    mock_api.async_get_energy_rate.side_effect = [rate(), rate(activeTariffType="Off")]
    await _select(hass, "off")
    assert hass.states.get(SELECT).state == "off"


@pytest.mark.parametrize(
    "read_back",
    [
        pytest.param(rate(), id="not-applied"),
        pytest.param(FloConnectionError("down"), id="read-fails"),
    ],
)
async def test_timeout_and_change_not_applied(hass: HomeAssistant, mock_api, setup_integration, read_back) -> None:
    mock_api.async_set_energy_rate.side_effect = FloConnectionError("timeout")
    mock_api.async_get_energy_rate.side_effect = [rate(), read_back]
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "off")
    assert err.value.translation_key == "command_failed"
    assert hass.states.get(SELECT).state == "custom"


async def test_number_timeout_checks_the_rate_too(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_energy_rate.side_effect = FloConnectionError("timeout")
    mock_api.async_get_energy_rate.return_value = rate(customFlatRate=0.11)  # not 0.2
    with pytest.raises(HomeAssistantError):
        await _set(hass, 0.2)
    mock_api.async_get_energy_rate.return_value = rate(customFlatRate=0.2)
    mock_api.async_set_energy_rate.side_effect = FloConnectionError("timeout")
    await _set(hass, 0.2)
    assert hass.states.get(NUMBER).state == "0.2"


async def test_rejected_login_starts_reauth(hass: HomeAssistant, mock_api, setup_integration) -> None:
    from custom_components.flo_ev.api import FloAuthError

    mock_api.async_set_energy_rate.side_effect = FloAuthError("expired")
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, 0.2)
    assert err.value.translation_key == "command_failed"
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_refresh_does_not_undo_a_saved_change(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """A rate read that started before a change and ends after it is dropped."""
    from custom_components.flo_ev import _async_refresh_energy_rates

    coordinator = setup_integration.runtime_data

    async def slow_old_read(uid: str):
        # A change is saved while this read is in flight.
        coordinator.energy_rate_writes[uid] = coordinator.energy_rate_writes.get(uid, 0) + 2
        coordinator.energy_rate[uid] = rate(activeTariffType="Off")
        return rate()  # the old value

    mock_api.async_get_energy_rate.side_effect = slow_old_read
    await _async_refresh_energy_rates(coordinator, dict(coordinator.data.stations))
    assert coordinator.energy_rate[UID]["activeTariffType"] == "Off"


@pytest.mark.parametrize("reply", [None, {}, "oops", [1], {"customFlatRate": 0.2}])
async def test_refresh_ignores_replies_without_rate(hass: HomeAssistant, mock_api, setup_integration, reply) -> None:
    from custom_components.flo_ev import _async_refresh_energy_rates

    coordinator = setup_integration.runtime_data
    mock_api.async_get_energy_rate.return_value = reply
    await _async_refresh_energy_rates(coordinator, dict(coordinator.data.stations))
    assert coordinator.energy_rate[UID] == ENERGY_RATE


async def test_number_reads_back_when_reply_has_no_rate(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_energy_rate.return_value = None
    mock_api.async_get_energy_rate.return_value = rate(customFlatRate=0.15)
    await _set(hass, 0.15)
    assert hass.states.get(NUMBER).state == "0.15"


async def test_number_shows_sent_value_when_nothing_can_be_read(hass: HomeAssistant, mock_api, config_entry) -> None:
    await _setup(hass, mock_api, config_entry, None)
    mock_api.async_get_energy_rate.side_effect = FloConnectionError("down")
    await _set(hass, 0.15)
    await hass.async_block_till_done()
    assert hass.states.get(NUMBER).state == "0.15"
    assert hass.states.get(SELECT).state == "custom"


@pytest.mark.parametrize(("stored", "shown"), [(12, "12.0"), (0.000001, "1e-06")])
async def test_number_shows_stored_rate_outside_bounds(hass: HomeAssistant, mock_api, config_entry, stored, shown) -> None:
    """A rate set in the app outside the HA bounds is still shown as FLO has it."""
    await _setup(hass, mock_api, config_entry, rate(customFlatRate=stored))
    assert hass.states.get(NUMBER).state == shown


async def test_controls_are_configuration_entities(hass: HomeAssistant, setup_integration) -> None:
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    for entity_id in (SELECT, NUMBER):
        assert registry.async_get(entity_id).entity_category == er.EntityCategory.CONFIG


def test_translations_have_the_same_keys() -> None:
    import json
    import pathlib

    base = pathlib.Path(__file__).parent.parent / "custom_components" / "flo_ev"

    def keys(data: Any, prefix: str = "") -> set[str]:
        if not isinstance(data, dict):
            return {prefix}
        return {k for key, value in data.items() for k in keys(value, f"{prefix}{key}.")}

    files = [base / "strings.json", base / "translations" / "en.json", base / "translations" / "fr.json"]
    key_sets = [keys(json.loads(f.read_text(encoding="utf-8"))) for f in files]
    assert key_sets[0] == key_sets[1] == key_sets[2]


async def test_select_repeated(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _select(hass, "custom")
    await _select(hass, "custom")
    assert mock_api.async_set_energy_rate.await_count == 2


# ------------------------------------------------------------------ number


@pytest.mark.parametrize(
    ("raw", "value", "unit"),
    [
        pytest.param(rate(), "0.11142", "CAD/kWh", id="custom"),
        pytest.param(rate(activeTariffType="RegionalFlat"), "0.11142", "CAD/kWh", id="shown-while-regional"),
        pytest.param(rate(customFlatRateCurrency=None), "0.11142", "CAD/kWh", id="currency-from-regional"),
        pytest.param(rate(customFlatRate=None), STATE_UNKNOWN, "CAD/kWh", id="no-custom-rate"),
        pytest.param(rate(customFlatRate=-1), STATE_UNKNOWN, "CAD/kWh", id="negative"),
        pytest.param(rate(customFlatRateCurrency=None, regionalTariff=None), "0.11142", None, id="no-currency"),
        pytest.param(None, STATE_UNKNOWN, None, id="no-rate-data"),
    ],
)
async def test_number_state(hass: HomeAssistant, mock_api, config_entry, raw, value, unit) -> None:
    await _setup(hass, mock_api, config_entry, raw)
    state = hass.states.get(NUMBER)
    assert state.state == value
    assert state.attributes.get("unit_of_measurement") == unit
    assert state.attributes["min"] == 0.00001
    assert state.attributes["max"] == 10.0
    assert state.attributes["mode"] == "box"


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        pytest.param(0.1, 0.1, id="plain"),
        pytest.param(0.11142, 0.11142, id="same-as-now"),
        pytest.param(0.123456789, 0.12346, id="rounded-to-5-decimals"),
        pytest.param(0.00001, 0.00001, id="minimum"),
        pytest.param(10, 10.0, id="maximum"),
    ],
)
async def test_number_sets_custom_rate(hass: HomeAssistant, mock_api, setup_integration, value, sent) -> None:
    await _set(hass, value)
    mock_api.async_set_energy_rate.assert_awaited_once_with(UID, "CustomFlat", sent, False)


async def test_number_set_also_selects_custom(hass: HomeAssistant, mock_api, config_entry) -> None:
    await _setup(hass, mock_api, config_entry, rate(activeTariffType="RegionalFlat"))
    mock_api.async_set_energy_rate.return_value = rate(customFlatRate=0.09)
    await _set(hass, 0.09)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "custom"
    assert hass.states.get(NUMBER).state == "0.09"
    assert float(hass.states.get(SENSOR).state) == pytest.approx(0.09)


async def test_number_set_without_rate_data(hass: HomeAssistant, mock_api, config_entry) -> None:
    await _setup(hass, mock_api, config_entry, None)
    await _set(hass, 0.1)
    mock_api.async_set_energy_rate.assert_awaited_once_with(UID, "CustomFlat", 0.1, False)


@pytest.mark.parametrize("value", [0, -0.1, 10.5, 1000])
async def test_number_out_of_range_rejected(hass: HomeAssistant, mock_api, setup_integration, value) -> None:
    with pytest.raises(ServiceValidationError):
        await _set(hass, value)
    mock_api.async_set_energy_rate.assert_not_awaited()


@pytest.mark.parametrize("value", [0.000004, 10.000006, float("nan")])
async def test_number_guard_after_rounding(hass: HomeAssistant, mock_api, setup_integration, value) -> None:
    """Values that slip past Home Assistant's bounds (rounding, NaN) are still refused."""
    from custom_components.flo_ev.number import FloCustomEnergyRate

    entity = FloCustomEnergyRate(setup_integration.runtime_data, UID)
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_native_value(value)
    assert err.value.translation_key == "invalid_rate"
    mock_api.async_set_energy_rate.assert_not_awaited()


async def test_number_failure_keeps_value(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_energy_rate.side_effect = FloConnectionError("down")
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, 0.2)
    assert err.value.translation_key == "command_failed"
    assert hass.states.get(NUMBER).state == "0.11142"
