"""A bedtime start of 00:00 written from HA is sent to Google as 23:59.

Google's slot of day N starts on day N: 00:00 on Saturday is the night of
Friday to Saturday, while "Saturday, midnight" means Saturday to Sunday.
"""

from __future__ import annotations

from datetime import time as dtime
from unittest.mock import AsyncMock

import pytest

from custom_components.familylink import async_setup_services
from custom_components.familylink.const import DOMAIN
from custom_components.familylink.time import BOUND_END, BOUND_START, FamilyLinkBedtimeTime

from test_strict_mode_own_clicks import CHILD, _coordinator

CHILD_ID = "child-1"


@pytest.mark.parametrize(
    ("start", "end", "sent_start", "sent_end"),
    [("00:00", "07:00", "23:59", "07:00"), ("22:30", "00:00", "22:30", "00:00"), ("22:30", "07:00", "22:30", "07:00")],
)
async def test_service_start_midnight_is_written_as_2359(hass, coordinator, start, end, sent_start, sent_end) -> None:
    await async_setup_services(hass, coordinator)

    await hass.services.async_call(
        DOMAIN, "set_bedtime", {"child_id": CHILD_ID, "start_time": start, "end_time": end, "day": "6"}, blocking=True
    )

    coordinator.client.async_set_bedtime.assert_awaited_once_with(
        start_time=sent_start, end_time=sent_end, day=6, account_id=CHILD_ID, scope="weekly"
    )
    # strict mode's reference is what Google got, or it would fight it
    coordinator.record_bedtime_hours.assert_called_once_with(
        CHILD_ID, 6, [int(x) for x in sent_start.split(":")], [int(x) for x in sent_end.split(":")]
    )


async def _set(bound: str, value: dtime, slot: dict) -> tuple[list, list]:
    coordinator = _coordinator()
    coordinator.async_request_refresh = AsyncMock()
    writes = []

    async def set_bedtime(start, end, **kwargs):
        writes.append((start, end))
        return True

    coordinator.client.async_set_bedtime = set_bedtime
    entity = FamilyLinkBedtimeTime(coordinator, CHILD, "Child", 6, bound)
    entity._slot = lambda: slot
    await entity.async_set_value(value)
    return writes, coordinator._intents_for(CHILD)["values"]["bedtime"]["6"]


async def test_time_entity_start_midnight_is_written_as_2359() -> None:
    writes, reference = await _set(BOUND_START, dtime(0, 0), {"start": [22, 0], "end": [7, 0]})

    assert writes == [("23:59", "07:00")]
    assert reference == [[23, 59], [7, 0]]


async def test_time_entity_end_leaves_a_midnight_start_already_at_google() -> None:
    writes, reference = await _set(BOUND_END, dtime(8, 0), {"start": [0, 0], "end": [7, 0]})

    assert writes == [("00:00", "08:00")]
    assert reference == [[0, 0], [8, 0]]
