"""A child with no device sharing location: no position, and no warning at every refresh."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.familylink.client.api import FamilyLinkClient

CHILD_ID = "child-1"


class _Response:
    status = 200

    def __init__(self, data: list) -> None:
        self._data = data

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def json(self) -> list:
        return self._data


def _client(data: list) -> FamilyLinkClient:
    client = FamilyLinkClient.__new__(FamilyLinkClient)
    client.is_authenticated = MagicMock(return_value=True)
    client._get_cookie_header = MagicMock(return_value="SID=x")
    session = MagicMock()
    session.get = MagicMock(return_value=_Response(data))
    client._get_session = AsyncMock(return_value=session)
    return client


async def test_no_shared_location_is_none_without_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    # Google's answer for a child whose devices don't share their location: the slot is null
    assert await _client([[None, "1762300000000"], [CHILD_ID, 2, None, None, 0]]).async_get_location(
        account_id=CHILD_ID
    ) is None

    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert "No location shared" in caplog.text


async def test_a_malformed_location_still_warns(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    assert await _client([[None, "1762300000000"], [CHILD_ID, 2, ["not-a-location"], None, 0]]).async_get_location(
        account_id=CHILD_ID
    ) is None

    assert [record for record in caplog.records if record.levelno == logging.WARNING]
    assert "Invalid location array" in caplog.text
