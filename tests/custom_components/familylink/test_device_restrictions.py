"""Sensitive device settings: the client's reading of ListRestrictionsByGroups, the sensors."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.familylink.binary_sensor import DeviceSettingAllowedBinarySensor
from custom_components.familylink.client.api import FamilyLinkClient
from custom_components.familylink.const import DEVICE_RESTRICTIONS_MAX_AGE, WEBSITES_REFRESH
from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator
from custom_components.familylink.exceptions import NetworkError

CHILD = "child-1"
USERS = "DISALLOW_ADD_USER,DISALLOW_REMOVE_USER"


def _rule(device_id: str, code: str | None, number: int, state: object) -> list:
    texts = ["Title", None, 1, [0], None, None, [["on", "off"], None, None, [["Warning"]]], [120]]
    return [[None, None, None, None, [code, number], 2, None, None, device_id], texts, state, "a2V5"]


def _answer(*devices: tuple[str, list]) -> list:
    return [[None, "1798574727073"], [[2, None, rules, None, None, [device_id]] for device_id, rules in devices]]


def test_answer_as_google_sends_it() -> None:
    data = _answer(
        ("phone", [
            _rule("phone", USERS, 1, [0]),
            _rule("phone", "DISALLOW_INSTALL_UNKNOWN_SOURCES", 1, [1, None, None, None, [None, "1791025478622"]]),
            _rule("phone", None, 5, [0]),
            _rule("phone", None, 6, [1]),
        ]),
        ("watch", [_rule("watch", "DISALLOW_DEBUGGING_FEATURES", 1, [0]), _rule("watch", None, 5, [1])]),
    )
    assert FamilyLinkClient._parse_device_restrictions(data) == {
        "phone": {"users": 0, "unknown_sources": 1, "date_time": 0},
        "watch": {"developer_options": 0, "date_time": 1},
    }


@pytest.mark.parametrize("state", [None, [], [None], ["1"], [True], {}])
def test_unclear_state_is_not_guessed(state: object) -> None:
    data = _answer(("phone", [_rule("phone", None, 5, state)]))
    assert FamilyLinkClient._parse_device_restrictions(data) == {"phone": {"date_time": None}}


@pytest.mark.parametrize("data", [
    None, [], {}, [None], "x", 1, [None, None], [None, [None, [], [2, None, None], [2, None, [None, [], [None], [[]], "x"]]]],
    [None, [[2, None, [[[None, None, None, None, [[], {}], 2, None, None, "phone"], [], [0]]]]]],
])
def test_parser_survives_an_unexpected_shape(data: object) -> None:
    assert FamilyLinkClient._parse_device_restrictions(data) == {}


async def test_request_is_the_one_the_web_app_sends() -> None:
    client = FamilyLinkClient.__new__(FamilyLinkClient)
    client.is_authenticated = MagicMock(return_value=True)
    client._get_cookie_header = MagicMock(return_value="SID=x")
    response = MagicMock(status=200, json=AsyncMock(return_value=_answer(("phone", [_rule("phone", None, 5, [1])]))))
    context = MagicMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False))
    session = MagicMock(post=MagicMock(return_value=context))
    client._get_session = AsyncMock(return_value=session)

    assert await client.async_get_device_restrictions(CHILD) == {"phone": {"date_time": 1}}
    assert session.post.call_args.args[0].endswith("/$rpc/google.kidsmanagement.v1.KidsManagementService/ListRestrictionsByGroups")
    assert json.loads(session.post.call_args.kwargs["data"]) == [None, CHILD, None, None, None, None, [[2]]]


def test_debug_log_holds_no_id_or_name() -> None:
    logged = json.dumps(FamilyLinkClient._redact_strings([["aannnppapwuz", [[USERS, "Alex's phone", 0]]]]))
    assert "aannn" not in logged and "Alex" not in logged
    assert USERS in logged


async def test_failed_read_keeps_the_time_of_the_last_good_one(monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = FamilyLinkDataUpdateCoordinator.__new__(FamilyLinkDataUpdateCoordinator)
    coordinator._device_restrictions = {}
    coordinator._device_restrictions_warned = set()
    read = AsyncMock(return_value={"phone": {"date_time": 0}})
    coordinator.client = SimpleNamespace(async_get_device_restrictions=read)

    first = await coordinator._async_child_device_restrictions(CHILD, "Alex")
    assert first["devices"] == {"phone": {"date_time": 0}}

    read.side_effect = NetworkError("503")
    later = time.monotonic() + WEBSITES_REFRESH + 1
    monkeypatch.setattr("custom_components.familylink.coordinator.time.monotonic", lambda: later)
    assert await coordinator._async_child_device_restrictions(CHILD, "Alex") is first
    assert read.await_count == 2


def _sensor(settings: dict, age: float = 0) -> DeviceSettingAllowedBinarySensor:
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.data = {"children_data": [{
        "child_id": CHILD,
        "device_restrictions": {"read_at": time.time() - age, "devices": {"phone": settings}},
    }]}
    return DeviceSettingAllowedBinarySensor(coordinator, "phone", "Phone", {}, CHILD, "Alex", "date_time")


@pytest.mark.parametrize(("raw", "state"), [(1, True), (0, False), (2, None), (None, None)])
def test_sensor_state(raw: int | None, state: bool | None) -> None:
    sensor = _sensor({"date_time": raw})
    assert sensor.available
    assert sensor.is_on is state
    assert sensor.extra_state_attributes["raw_state"] == raw


def test_sensor_unavailable_when_not_listed_or_too_old() -> None:
    assert not _sensor({"users": 0}).available
    assert not _sensor({"date_time": 0}, age=DEVICE_RESTRICTIONS_MAX_AGE + 1).available


def test_sensor_unavailable_before_a_first_read() -> None:
    sensor = _sensor({})
    sensor.coordinator.data["children_data"][0]["device_restrictions"] = None
    assert not sensor.available
    assert sensor.is_on is None
