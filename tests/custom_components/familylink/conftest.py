"""Fixtures for mocked Home Assistant integration tests."""

from __future__ import annotations

import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if sys.platform == "win32":
    # Running the tests on Windows. Home Assistant looks for "custom_components/" in frame paths: with backslashes the
    # integration is not found, and a usage it only warns a custom integration about raises
    from homeassistant.helpers import frame

    _report_usage = frame.report_usage

    def _report_usage_on_windows(what, *args, **kwargs):
        if "relies on ContextVar" in what:
            return None
        return _report_usage(what, *args, **kwargs)

    frame.report_usage = _report_usage_on_windows

from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow loading integrations from custom_components."""
    yield


@pytest.fixture
def coordinator():
    """Return a coordinator whose API surface is entirely mocked."""
    client = AsyncMock()
    for method_name in (
        "async_add_time_bonus",
        "async_block_app",
        "async_disable_bedtime",
        "async_disable_daily_limit",
        "async_disable_school_time",
        "async_enable_bedtime",
        "async_enable_daily_limit",
        "async_enable_school_time",
        "async_ring_device",
        "async_set_app_daily_limit",
        "async_set_bedtime",
        "async_set_daily_limit",
        "async_set_downtime_unlimited_apps",
        "async_set_school_time",
        "async_unblock_app",
    ):
        getattr(client, method_name).return_value = True
    client.async_is_daily_limit_off.return_value = False
    client.async_block_device_for_school.return_value = {
        "blocked_count": 1,
        "unblocked_count": 0,
        "failed_count": 0,
    }
    client.async_unblock_all_apps.return_value = {
        "unblocked_count": 1,
        "failed_count": 0,
    }
    client.async_get_location.return_value = {
        "latitude": 12.345678,
        "longitude": 98.765432,
    }
    async def async_set_policy(child_id, policy, enable):
        # As the coordinator: the client call, then the intent on success
        method = getattr(client, f"async_{'enable' if enable else 'disable'}_{policy}")
        if not await method(account_id=child_id):
            return False
        fake.record_policy_intent(child_id, policy, enable)
        return True

    async def async_add_ha_bonus(device_id, minutes, child_id):
        # The coordinator's own sequence, on the mocked client and hooks
        return await FamilyLinkDataUpdateCoordinator.async_add_ha_bonus(fake, device_id, minutes, child_id)

    # One bonus of the day cancelled unless a test says otherwise
    client.async_cancel_all_time_bonuses.return_value = 1

    async def async_reset_bonus(device_id, child_id):
        return await FamilyLinkDataUpdateCoordinator.async_reset_bonus(fake, device_id, child_id)

    fake = SimpleNamespace(
        client=client,
        async_set_policy=async_set_policy,
        async_add_ha_bonus=async_add_ha_bonus,
        async_reset_bonus=async_reset_bonus,
        ha_bonus_allowance=MagicMock(return_value=None),
        drop_ha_bonus=MagicMock(),
        # One supervised child: services without a child target resolve to it
        data={"children_data": [{"child_id": "child-1", "devices": []}]},
        async_request_refresh=AsyncMock(),
        # Strict mode hooks the service handlers call before hitting the API
        register_ha_bonus=MagicMock(return_value=None),
        restore_ha_bonus=MagicMock(),
        record_policy_intent=MagicMock(),
        record_daily_limit_minutes=MagicMock(return_value=None),
        restore_daily_limit_minutes=MagicMock(),
        record_bedtime_hours=MagicMock(),
        _ha_write=lambda key: nullcontext(),
    )
    return fake
