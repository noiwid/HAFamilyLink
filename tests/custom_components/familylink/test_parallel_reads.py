"""A child's independent reads go out together, and none outlives the refresh.

They were awaited one after the other: about 2.5 s per child per refresh.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.familylink.exceptions import SessionExpiredError

from test_transient_fetch_errors import _coordinator


async def test_the_reads_start_before_the_first_one_answers() -> None:
    coordinator = _coordinator()
    started: list[str] = []
    all_started = asyncio.Event()
    expected = {"rules", "location", "contacts", "batteries"}

    def _read(name, answer):
        async def read(**_):
            started.append(name)
            if expected <= set(started):
                all_started.set()
            return answer
        return read

    async def apps(**_):
        # Answers only once every other read is already on its way; one at a
        # time, they would wait for it
        try:
            await asyncio.wait_for(all_started.wait(), timeout=1)
        except TimeoutError:
            started.append("apps alone")
        return {"apps": [], "deviceInfo": [], "appUsageSessions": []}

    client = coordinator.client
    client.async_get_apps_and_usage = AsyncMock(side_effect=apps)
    client.async_get_time_limit = AsyncMock(side_effect=_read("rules", {}))
    client.async_get_location = AsyncMock(side_effect=_read("location", None))
    client.async_get_contact_restriction = AsyncMock(side_effect=_read("contacts", None))
    client.async_get_device_batteries = AsyncMock(side_effect=_read("batteries", {}))

    data = await coordinator._async_fetch_data()

    assert "apps alone" not in started
    assert data["children_data"][0]["child_id"] == "child-1"


async def test_an_expired_session_leaves_no_read_running() -> None:
    coordinator = _coordinator()
    still_running = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(**_):
        still_running.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def expired(**_):
        await still_running.wait()
        raise SessionExpiredError("401")

    client = coordinator.client
    client.async_get_apps_and_usage = AsyncMock(side_effect=expired)
    client.async_get_device_batteries = AsyncMock(side_effect=slow)

    with pytest.raises(SessionExpiredError):
        # One at a time, the expired read would wait for one never started
        async with asyncio.timeout(2):
            await coordinator._async_fetch_data()

    # Stopped before the auth refresh that follows closes their session
    assert cancelled.is_set()
