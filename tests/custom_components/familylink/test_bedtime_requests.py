"""Requests for weekly bedtime slots and one-off overrides."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.familylink.client.api import FamilyLinkClient
from custom_components.familylink.exceptions import SessionExpiredError


@pytest.fixture
def bedtime_client(hass):
    client = FamilyLinkClient(hass, {})
    client.is_authenticated = MagicMock(return_value=True)
    client._get_cookie_header = MagicMock(return_value="SID=fake")
    client._async_get_weekly_bedtime_slot_id = AsyncMock(return_value="weekly-slot")
    session = MagicMock()
    session.put.return_value.__aenter__.return_value.status = 200
    session.post.return_value.__aenter__.return_value.status = 200
    client._get_session = AsyncMock(return_value=session)
    return client, session


async def test_weekly_bedtime_uses_direct_put(bedtime_client) -> None:
    client, session = bedtime_client

    assert await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1")

    session.post.assert_not_called()
    session.put.assert_called_once()
    url = session.put.call_args.args[0]
    kwargs = session.put.call_args.kwargs
    assert url.endswith("/people/child-1/timeLimit:update")
    assert "$httpMethod" not in kwargs.get("params", {})
    assert kwargs["allow_redirects"] is False
    assert json.loads(kwargs["data"]) == [
        None, "child-1", [[None, None, None, [["weekly-slot", [21, 15], [7, 30]]]], None, None, None, []], None, [1]
    ]


async def test_today_bedtime_still_posts_an_override(bedtime_client) -> None:
    client, session = bedtime_client

    assert await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1", scope="today")

    session.put.assert_not_called()
    session.post.assert_called_once()
    assert session.post.call_args.args[0].endswith("/people/child-1/timeLimitOverrides:batchCreate")
    client._async_get_weekly_bedtime_slot_id.assert_not_awaited()


@pytest.mark.parametrize("status", [307, 401, 404])
async def test_failed_weekly_write_does_not_retry_as_post(bedtime_client, status) -> None:
    client, session = bedtime_client
    response = session.put.return_value.__aenter__.return_value
    response.status = status
    response.text = AsyncMock(return_value="")

    if status == 401:
        with pytest.raises(SessionExpiredError):
            await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1")
    else:
        assert not await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1")

    session.put.assert_called_once()
    session.post.assert_not_called()
