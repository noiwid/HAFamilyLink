"""Requests for weekly bedtime slots and one-off overrides."""

import base64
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
    # The account's own slot id, not the static weekday code (issue #288)
    assert json.loads(session.post.call_args.kwargs["data"])[2][0][12][3] == "weekly-slot"


def _camq(day: int, slot_uuid: str) -> str:
    """A slot id of the newer downtime model: protobuf {1: 3, 2: day, 4: uuid} in base64, as CAMQ..."""
    return base64.b64encode(bytes([8, 3, 16, day, 34, len(slot_uuid)]) + slot_uuid.encode()).decode().rstrip("=")


BEDTIME_RULE = "11111111-aaaa-4bbb-8ccc-222222222222"
SCHOOL_RULE = "33333333-aaaa-4bbb-8ccc-444444444444"
SLOT_UUID = "55555555-aaaa-4bbb-8ccc-666666666666"


@pytest.mark.parametrize("slot_id", [_camq(3, SLOT_UUID), SLOT_UUID], ids=["CAMQ id", "bare UUID"])
async def test_today_bedtime_names_the_slot_of_both_account_kinds(bedtime_client, slot_id) -> None:
    """Issue #288: the slot is read from the account's own schedule, whatever the form of its id.

    The school time slot of the same day has the same shape and comes first:
    only the policy id tells the two apart.
    """
    client, session = bedtime_client
    del client._async_get_weekly_bedtime_slot_id  # the real lookup, on a schedule as Google sends it
    client._async_get_weekly_schedule_data = AsyncMock(return_value=[
        [2, [
            [_camq(3, "77777777-aaaa-4bbb-8ccc-888888888888"), 3, 2, [8, 0], [15, 0], "1", "2", SCHOOL_RULE],
            [slot_id, 3, 2, [20, 0], [7, 0], "1", "2", BEDTIME_RULE],
        ], "1", "2", 1],
        [[["CAEQAw", 3, 2, 120, "1", "2"]]],
        None, None, [1],
        [[BEDTIME_RULE, 1, 2, ["1", 0]], [SCHOOL_RULE, 2, 2, ["1", 0]]],
    ])

    assert await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1", scope="today")

    override = json.loads(session.post.call_args.kwargs["data"])[2][0][12]
    assert override == [2, [21, 15], [7, 30], slot_id]


async def test_today_bedtime_falls_back_to_the_static_code(bedtime_client) -> None:
    client, session = bedtime_client
    client._async_get_weekly_bedtime_slot_id = AsyncMock(return_value=None)

    assert await client.async_set_bedtime("21:15", "07:30", day=3, account_id="child-1", scope="today")

    assert json.loads(session.post.call_args.kwargs["data"])[2][0][12][3] == "CAEQAw"


async def test_bedtime_switch_names_the_account_slot(bedtime_client) -> None:
    client, session = bedtime_client
    client.async_get_time_limit = AsyncMock(return_value={"bedtime_rule_id": "rule", "bedtime_schedule": []})

    assert await client.async_disable_bedtime("child-1")

    override = json.loads(session.post.call_args.kwargs["data"])[2][0][12]
    assert (override[0], override[3]) == (1, "weekly-slot")


async def test_overrides_are_removed_with_a_real_delete(bedtime_client) -> None:
    client, session = bedtime_client
    response = session.delete.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(return_value="")

    assert await client.async_cancel_time_bonus("override-1", "child-1")
    assert await client._async_delete_time_limit_override("child-1", "override-2")

    session.post.assert_not_called()
    urls = [call.args[0] for call in session.delete.call_args_list]
    assert [url.rpartition("/people/")[2] for url in urls] == [
        "child-1/timeLimitOverride/override-1", "child-1/timeLimitOverride/override-2",
    ]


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
