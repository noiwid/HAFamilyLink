"""familylink.reset_bonus ends the bonuses of one device, as its Reset Bonus button does.

The button and the action share coordinator.async_reset_bonus, as the bonus
buttons and add_time_bonus share async_add_ha_bonus.
"""

from __future__ import annotations

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.familylink import async_setup_services
from custom_components.familylink.button import CancelTimeBonusButton
from custom_components.familylink.const import DOMAIN
from custom_components.familylink.exceptions import FamilyLinkException

CHILD = "child-1"
PHONE = "device-phone"
PHONE_SWITCH = "switch.phone"


@pytest.fixture
async def services(hass, coordinator):
    coordinator.data = {
        "children_data": [
            {
                "child_id": CHILD,
                "devices": [{"id": PHONE}],
                "devices_time_data": {PHONE: {"bonus_override_id": "bonus-1"}},
            }
        ]
    }
    hass.states.async_set(PHONE_SWITCH, "on", {"device_id": PHONE, "child_id": CHILD})
    await async_setup_services(hass, coordinator)
    return coordinator


async def _call(hass, data: dict) -> None:
    await hass.services.async_call(DOMAIN, "reset_bonus", data, blocking=True)


async def test_reset_bonus_by_the_device_switch(hass, services) -> None:
    await _call(hass, {"entity_id": PHONE_SWITCH})

    services.client.async_cancel_all_time_bonuses.assert_awaited_once_with(device_id=PHONE, account_id=CHILD)
    services.client.async_cancel_time_bonus.assert_not_awaited()
    services.async_request_refresh.assert_awaited_once()


async def test_reset_bonus_by_device_id_finds_its_child(hass, services) -> None:
    await _call(hass, {"device_id": PHONE})

    services.client.async_cancel_all_time_bonuses.assert_awaited_once_with(device_id=PHONE, account_id=CHILD)


async def test_reset_bonus_ends_the_strict_mode_protection(hass, services) -> None:
    services.ha_bonus_allowance.return_value = 1234.0

    await _call(hass, {"entity_id": PHONE_SWITCH})

    services.drop_ha_bonus.assert_called_once_with(PHONE, 1234.0)


async def test_reset_bonus_falls_back_to_the_reported_bonus(hass, services) -> None:
    """The override block could not be read: the id the applied limits report is cancelled (#142)."""
    services.client.async_cancel_all_time_bonuses.return_value = 0
    services.client.async_cancel_time_bonus.return_value = True

    await _call(hass, {"entity_id": PHONE_SWITCH})

    services.client.async_cancel_time_bonus.assert_awaited_once_with(override_id="bonus-1", account_id=CHILD)


async def test_reset_bonus_raises_when_google_keeps_the_bonus(hass, services) -> None:
    services.client.async_cancel_all_time_bonuses.return_value = 0
    services.client.async_cancel_time_bonus.return_value = False

    with pytest.raises(HomeAssistantError, match="did not reset"):
        await _call(hass, {"entity_id": PHONE_SWITCH})

    services.drop_ha_bonus.assert_not_called()
    services.async_request_refresh.assert_not_awaited()


async def test_reset_bonus_without_a_bonus_does_nothing(hass, services) -> None:
    """An automation that resets every night must not fail on a night without a bonus."""
    services.client.async_cancel_all_time_bonuses.return_value = 0
    services.data["children_data"][0]["devices_time_data"] = {PHONE: {"bonus_override_id": None}}

    await _call(hass, {"entity_id": PHONE_SWITCH})

    services.client.async_cancel_time_bonus.assert_not_awaited()
    services.drop_ha_bonus.assert_not_called()
    services.async_request_refresh.assert_not_awaited()


async def test_reset_bonus_needs_a_connected_client(hass, services) -> None:
    services.client = None

    with pytest.raises(FamilyLinkException, match="not connected"):
        await _call(hass, {"entity_id": PHONE_SWITCH})


async def test_the_reset_button_without_a_bonus_only_logs(hass, services, caplog) -> None:
    services.client.async_cancel_all_time_bonuses.return_value = 0
    services.data["children_data"][0]["devices_time_data"] = {}
    button = CancelTimeBonusButton(services, {"id": PHONE, "name": "Phone"}, CHILD, "Alex")
    button.hass = hass

    await button.async_press()

    assert "no active bonus found" in caplog.text
    services.async_request_refresh.assert_not_awaited()


async def test_reset_bonus_needs_a_device(hass, services) -> None:
    with pytest.raises(ValueError, match="device_id"):
        await _call(hass, {"child_id": CHILD})

    services.client.async_cancel_all_time_bonuses.assert_not_awaited()


async def test_the_reset_button_shares_the_action_path(hass, services) -> None:
    button = CancelTimeBonusButton(services, {"id": PHONE, "name": "Phone"}, CHILD, "Alex")
    button.hass = hass
    services.ha_bonus_allowance.return_value = 1234.0

    await button.async_press()

    services.client.async_cancel_all_time_bonuses.assert_awaited_once_with(device_id=PHONE, account_id=CHILD)
    services.drop_ha_bonus.assert_called_once_with(PHONE, 1234.0)
    services.async_request_refresh.assert_awaited_once()
