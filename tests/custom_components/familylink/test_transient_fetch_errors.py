"""A transient read error keeps the last lock state and the last position.

A 503 on appliedTimeLimits restored the time data from the cache but not the
lock states, so every device read unlocked for one poll; a failed location
read cleared the position, so the tracker went to unknown and zone
automations fired.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.familylink.client.api import FamilyLinkClient
from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator
from custom_components.familylink.exceptions import NetworkError

CHILD_ID = "child-1"
DEVICE_ID = "device-1"
HOME = {"latitude": 1.0, "longitude": 2.0, "accuracy": 10}

LAST_KNOWN = {
    "children_data": [
        {
            "child_id": CHILD_ID,
            "devices": [{"id": DEVICE_ID, "name": "Phone", "locked": True}],
            "devices_time_data": {DEVICE_ID: {"used_minutes": 30}},
            "location": HOME,
        }
    ]
}


def _coordinator() -> FamilyLinkDataUpdateCoordinator:
    coordinator = FamilyLinkDataUpdateCoordinator.__new__(FamilyLinkDataUpdateCoordinator)
    client = MagicMock()
    client.async_get_family_members = AsyncMock(return_value={"members": [{
        "userId": CHILD_ID,
        "profile": {"displayName": "Kid"},
        "memberSupervisionInfo": {"isSupervisedMember": True},
    }]})
    client.async_get_apps_and_usage = AsyncMock(return_value={
        "apps": [],
        "deviceInfo": [{"deviceId": DEVICE_ID, "displayInfo": {"friendlyName": "Phone"}}],
        "appUsageSessions": [],
    })
    client.async_get_time_limit = AsyncMock(return_value={})
    client.async_get_applied_time_limits = AsyncMock(side_effect=NetworkError("503"))
    client.async_get_daily_screen_time = AsyncMock(return_value=None)
    client.async_get_location = AsyncMock(side_effect=NetworkError("503"))
    client.async_get_contact_restriction = AsyncMock(return_value=None)
    client.async_get_device_batteries = AsyncMock(return_value={})
    coordinator.client = client
    coordinator._last_known_data = LAST_KNOWN
    coordinator._last_known_at = dt_util.now()
    # A coordinator that has run: its lock states were read from Google (test_fast_start
    # covers a start from the saved copy, whose lock states are never served)
    coordinator._locks_read = {CHILD_ID}
    coordinator._location_tracking_enabled = True
    coordinator._pending_lock_states = {}
    coordinator._pending_time_limit_states = {}
    coordinator._async_child_websites = AsyncMock(return_value=None)
    coordinator._async_child_play_settings = AsyncMock(return_value=None)
    coordinator._async_child_device_restrictions = AsyncMock(return_value=None)
    return coordinator


async def test_failed_reads_keep_the_lock_state_and_the_position() -> None:
    data = await _coordinator()._async_fetch_data()

    child = data["children_data"][0]
    assert [d["locked"] for d in child["devices"] if d["id"] == DEVICE_ID] == [True]
    assert child["location"] == HOME


@pytest.mark.parametrize(("cached_at", "served"), [(timedelta(minutes=5), True), (timedelta(days=1), False)])
async def test_a_failed_read_does_not_serve_yesterday_as_today(cached_at: timedelta, served: bool) -> None:
    """The values of the day fall back on _recent_data() only: yesterday's bedtime is not today's."""
    coordinator = _coordinator()
    coordinator.client.async_get_time_limit = AsyncMock(side_effect=NetworkError("503"))
    coordinator._last_known_data = {"children_data": [{
        **LAST_KNOWN["children_data"][0],
        "bedtime_enabled_today": True,
        "school_time_enabled_today": True,
    }]}
    coordinator._last_known_at = dt_util.now() - cached_at

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert child["bedtime_enabled_today"] is (True if served else None)
    assert child["school_time_enabled_today"] is (True if served else None)
    # What does not depend on the day is kept whatever its age: a cleared
    # position fires zone automations, a lock read as lifted fires relocks
    assert child["applied_limits_stale"] is not served
    assert child["location"] == HOME
    assert [d["locked"] for d in child["devices"]] == [True]
    assert child["devices_time_data"] == (LAST_KNOWN["children_data"][0]["devices_time_data"] if served else {})


async def test_one_failed_read_right_after_midnight_does_not_make_the_device_unknown(freezer) -> None:
    """Read at 23:59:50, a 503 at 00:00:20: yesterday's time data goes, the device is not unknown for that."""
    midnight = dt_util.start_of_local_day()
    freezer.move_to(midnight - timedelta(seconds=10))
    coordinator = _coordinator()
    coordinator._last_known_at = dt_util.now()
    coordinator._read_at = {f"{CHILD_ID}:applied": dt_util.now()}
    freezer.move_to(midnight + timedelta(seconds=20))

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert child["devices_time_data"] == {}
    assert child["applied_limits_stale"] is False


async def test_a_read_failing_for_long_is_not_kept_fresh_by_the_others() -> None:
    """The other reads succeed and renew the cache every minute: the reads of the day failing for 20 min still lose their values."""
    coordinator = _coordinator()
    coordinator.client.async_get_time_limit = AsyncMock(side_effect=NetworkError("503"))
    coordinator._last_known_data = {"children_data": [{**LAST_KNOWN["children_data"][0], "bedtime_enabled_today": True}]}
    coordinator._last_known_at = dt_util.now()
    stale = dt_util.now() - timedelta(minutes=20)
    coordinator._read_at = {f"{CHILD_ID}:rules": stale, f"{CHILD_ID}:applied": stale}

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert child["bedtime_enabled_today"] is None


async def test_screen_time_from_old_cached_sessions_is_not_served() -> None:
    """apps/usage failing for 20 min: the screen time computed from the cached sessions is dropped."""
    coordinator = _coordinator()
    coordinator.client.async_get_apps_and_usage = AsyncMock(side_effect=NetworkError("503"))
    coordinator.client.async_get_daily_screen_time = AsyncMock(return_value={"total_seconds": 600, "formatted": "00:10:00", "app_breakdown": {}})
    coordinator._read_at = {f"{CHILD_ID}:screen": dt_util.now() - timedelta(minutes=20)}

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert child.get("screen_time") is None


async def test_a_failed_apps_and_usage_read_keeps_the_screen_time_as_it_was() -> None:
    """Computed again without the device list, by_device lost the names and the devices at 0 min."""
    coordinator = _coordinator()
    coordinator.client.async_get_apps_and_usage = AsyncMock(side_effect=NetworkError("503"))
    screen_time = {"total_seconds": 600, "device_screen_time": {DEVICE_ID: {"name": "Phone"}, "tablet": {"name": "Tablet"}}}
    coordinator._last_known_data = {"children_data": [{**LAST_KNOWN["children_data"][0], "screen_time": screen_time}]}

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert child["screen_time"] is screen_time
    coordinator.client.async_get_daily_screen_time.assert_not_awaited()


def test_children_names_are_shortened_in_the_log(caplog) -> None:
    """Logs are pasted in public issues: a first name, alone or in a device name, is not written out."""
    import logging

    from custom_components.familylink.coordinator import _LOGGER, _NAME_MASK

    _NAME_MASK.add(["Zoé Dupont", None, "X"])
    caplog.set_level(logging.INFO)
    _LOGGER.info("Locking %s for child %s", "Galaxy de Zoé", "Zoé Dupont")
    _LOGGER.info("Zoélie and X keep their names, %d apps", 3)

    assert [r.getMessage() for r in caplog.records] == [
        "Locking Galaxy de Z*** for child Z***", "Zoélie and X keep their names, 3 apps",
    ]


async def test_a_failed_apps_and_usage_read_keeps_the_cached_devices() -> None:
    """The cache holds parsed devices, not deviceInfo: they are restored as they are."""
    coordinator = _coordinator()
    coordinator.client.async_get_apps_and_usage = AsyncMock(side_effect=NetworkError("503"))

    child = (await coordinator._async_fetch_data())["children_data"][0]

    assert [(d["id"], d["locked"]) for d in child["devices"]] == [(DEVICE_ID, True)]


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def text(self) -> str:
        return "{}"


def _client(status: int) -> FamilyLinkClient:
    client = FamilyLinkClient.__new__(FamilyLinkClient)
    client.is_authenticated = MagicMock(return_value=True)
    client._get_cookie_header = MagicMock(return_value="SID=x")
    session = MagicMock()
    session.get = MagicMock(return_value=_Response(status))
    client._get_session = AsyncMock(return_value=session)
    return client


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_location_server_error_raises(status: int) -> None:
    with pytest.raises(NetworkError):
        await _client(status).async_get_location(account_id=CHILD_ID)


@pytest.mark.parametrize("status", [403, 404])
async def test_lasting_location_refusal_is_no_position(status: int) -> None:
    """Sharing turned off is not frozen on the last zone: no position."""
    assert await _client(status).async_get_location(account_id=CHILD_ID) is None
