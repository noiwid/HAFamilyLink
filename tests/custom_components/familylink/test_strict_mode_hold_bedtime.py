"""Strict mode let bedtime go after 3 tries (night of 2026-12-04 to 05).

Its lock held (locked, code 7, at 00:34:47 and 01:05:39), then 30-60 s later
a new unlock override (code 3) showed up on both devices. Three tries in the
day and the correction was given up: phone free until 3 am. An unlock
override is now deleted, each new one is a new correction, one that resists
is countered more slowly but never given up, and the parent is notified.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.familylink import coordinator as coordinator_module
from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator
from custom_components.familylink.strict_mode import (
    ACTION_UNLOCK_DEVICE,
    DEVICE_INTENT_AUTO_LOCK,
    STRICT_RULES,
    plan_strict_actions,
)

TRANSLATIONS = Path(coordinator_module.__file__).parent / "translations"
CHILD = "child-1"


async def _translations(hass, language, category, integrations):
    """The integration's own translation files, as Home Assistant flattens them."""
    path = TRANSLATIONS / f"{language}.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))[category]
    return {f"component.familylink.{category}.{k}.message": v["message"] for k, v in data.items()}


@pytest.fixture(autouse=True)
def _ha_translations(monkeypatch):
    monkeypatch.setattr(coordinator_module, "async_get_translations", _translations)
DEVICE = "device-1"


def _coordinator() -> FamilyLinkDataUpdateCoordinator:
    coordinator = FamilyLinkDataUpdateCoordinator.__new__(FamilyLinkDataUpdateCoordinator)
    coordinator.hass = MagicMock()
    coordinator.hass.config.language = "en"
    coordinator.hass.services.async_call = AsyncMock()
    coordinator.client = MagicMock()
    coordinator.client.async_cancel_time_bonus = AsyncMock(return_value=True)
    coordinator.client.async_control_device = AsyncMock(return_value=True)
    coordinator.data = {"family_members": [{"userId": "42", "profile": {"displayName": "Kid"}}]}
    coordinator.strict_mode_default = True
    coordinator._strict_mode_children = {}
    coordinator.strict_rules = frozenset(STRICT_RULES)
    coordinator._pending_time_limit_states = {}
    coordinator._pending_lock_states = {}
    coordinator._strict_cooldown = {}
    coordinator._strict_attempts = {}
    coordinator._ha_writes_running = {}
    coordinator._ha_write_ended = {}
    coordinator._ha_bonus_until = {}
    coordinator.strict_mode_status = {}
    coordinator._save_strict_intents = MagicMock()
    coordinator._strict_intents = {}
    coordinator._intents_for(CHILD)["policies"] = {"bedtime": True, "daily_limit": True, "school_time": False}
    return coordinator


def _child(override_id: str | None, bedtime_active: bool = True) -> dict:
    return {
        "child_id": CHILD,
        "child_name": "Kid",
        "devices": [{"id": DEVICE, "name": "Phone", "locked": False}],
        "devices_time_data": {DEVICE: {
            "bedtime_active": bedtime_active,
            "daily_limit_enabled": True,
            "daily_limit_remaining": 120,
            "lock_override": 3 if override_id else None,
            "lock_override_id": override_id,
            "override_by": "42" if override_id else None,
        }},
        "daily_limit_enabled": True,
        "bedtime_enabled": True,
        "bedtime_enabled_today": True,
        "school_time_enabled": False,
        "school_time_enabled_today": False,
    }


def _notifications(coordinator) -> list[dict]:
    return [c.args[2] for c in coordinator.hass.services.async_call.await_args_list]


async def test_every_unlock_of_the_night_is_countered(monkeypatch) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(coordinator_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 0, 35))
    coordinator = _coordinator()

    async def poll(override_id: str | None, seconds: float = 100, bedtime_active: bool = True) -> None:
        clock[0] += seconds
        coordinator._pending_lock_states.clear()  # the 5 s optimistic state is long gone
        await coordinator._async_enforce_strict_mode({"children_data": [_child(override_id, bedtime_active)]})

    # A new unlock after each correction: deleted every time, more than 3 times
    for override_id in ("A", "B", "C", "D", "E"):
        await poll(override_id)
    deleted = [c.kwargs["override_id"] for c in coordinator.client.async_cancel_time_bonus.await_args_list]
    assert deleted == ["A", "B", "C", "D", "E"]
    coordinator.client.async_control_device.assert_not_awaited()
    # Deleted, not locked: no strict mode lock to lift in the morning
    assert coordinator._intents_for(CHILD)["devices"] == {}

    # One notification per device and night (00:35 still counts on the day before), updated from the 2nd unlock on
    notes = _notifications(coordinator)
    assert len(notes) == 4
    assert {n["notification_id"] for n in notes} == {f"familylink_lock_bypassed_{CHILD}_{DEVICE}_2026-12-04"}
    assert "Unlocked 5 times" in notes[-1]["message"]
    assert "00:35" in notes[-1]["message"]
    assert notes[-1]["title"] == "Google Family Link - Lock bypassed"
    assert "Phone" in notes[-1]["message"]

    # The same unlock survives its delete: locked instead, never given up
    await poll("E")
    await poll("E")
    assert coordinator.client.async_control_device.await_count == 2
    assert coordinator._intents_for(CHILD)["devices"] == {DEVICE: DEVICE_INTENT_AUTO_LOCK}
    assert "keeps countering" in _notifications(coordinator)[-1]["message"]
    events = [c.args[1] for c in coordinator.hass.bus.async_fire.call_args_list]
    assert not any(e["last_try"] for e in events)
    # Slower pace, but still countered
    await poll("E", seconds=100)
    assert coordinator.client.async_control_device.await_count == 2
    for _ in range(3):
        await poll("E", seconds=300)
    assert coordinator.client.async_control_device.await_count == 5

    # Morning: the lock strict mode placed is lifted
    plan = plan_strict_actions(
        _child(None, bedtime_active=False), set(STRICT_RULES), frozenset(),
        coordinator._intents_for(CHILD), today=6,
    )
    assert [a["action"] for a in plan] == [ACTION_UNLOCK_DEVICE]


async def test_after_a_night_of_deletes_nothing_is_unlocked_in_the_morning(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 0, 35))
    coordinator = _coordinator()
    # A strict mode lock placed earlier, replaced by the unlock override now deleted
    coordinator._intents_for(CHILD)["devices"][DEVICE] = DEVICE_INTENT_AUTO_LOCK
    await coordinator._async_enforce_strict_mode({"children_data": [_child("A")]})
    coordinator.client.async_cancel_time_bonus.assert_awaited_once()
    assert coordinator._intents_for(CHILD)["devices"] == {}
    plan = plan_strict_actions(
        _child(None, bedtime_active=False), set(STRICT_RULES), frozenset(),
        coordinator._intents_for(CHILD), today=6,
    )
    assert plan == []


async def test_a_failed_delete_locks_the_device(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 0, 35))
    for failure in ({"return_value": False}, {"side_effect": RuntimeError("401")}):
        coordinator = _coordinator()
        coordinator.client.async_cancel_time_bonus = AsyncMock(**failure)
        await coordinator._async_enforce_strict_mode({"children_data": [_child("A")]})
        coordinator.client.async_control_device.assert_awaited_once()
        assert coordinator._intents_for(CHILD)["devices"] == {DEVICE: DEVICE_INTENT_AUTO_LOCK}


async def test_names_from_google_carry_no_link(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 0, 35))
    coordinator = _coordinator()
    child = {**_child("A"), "child_name": "[x](https://evil.example)\nwww.evil.example"}
    await coordinator._async_notify_lock_bypassed(child, DEVICE, "Phone", {"A": "00:35", "B": "00:40"}, False)
    message = _notifications(coordinator)[0]["message"]
    assert "https:" not in message and "www." not in message and "](" not in message


def test_an_unlock_from_ha_before_bedtime_does_not_cover_it(monkeypatch) -> None:
    """2026-12-03: an automation unlocked both devices at 08:09, every bedtime unlock was then left alone."""
    def at(hour: int, minute: int) -> float:
        return datetime(2026, 12, 5, hour, minute).timestamp()

    coordinator = _coordinator()
    monkeypatch.setattr(coordinator_module.time, "time", lambda: at(8, 9))
    coordinator.record_device_intent(CHILD, DEVICE, "unlock")
    intents = coordinator._intents_for(CHILD)
    child = _child("A")
    child["devices_time_data"][DEVICE]["bedtime_window"] = {
        "start_ms": int(at(22, 30) * 1000), "end_ms": int(at(23, 59) * 1000),
    }

    def plan() -> list[dict]:
        return plan_strict_actions(child, set(STRICT_RULES), frozenset(), intents, today=6)

    # Unlock override at 22:40, decision of 08:09: deleted
    assert [(a["action"], a.get("override_id")) for a in plan()] == [("lock_device", "A")]
    # Stored before decisions were dated: read as before the restriction
    intents["device_at"] = {}
    assert [a.get("override_id") for a in plan()] == ["A"]
    # Unlocked from HA at 22:45, during bedtime: the parent gives time, kept
    intents["device_at"] = {DEVICE: at(22, 45)}
    assert plan() == []


async def test_a_lock_decided_from_ha_is_never_given_up(monkeypatch) -> None:
    """Locked from HA, unlocked again and again on Google's side: relocked, the override kept."""
    clock = [1_000_000.0]
    monkeypatch.setattr(coordinator_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 15, 0))
    coordinator = _coordinator()
    coordinator._intents_for(CHILD)["devices"][DEVICE] = "lock"

    async def poll(override_id: str, seconds: float) -> None:
        clock[0] += seconds
        coordinator._pending_lock_states.clear()
        await coordinator._async_enforce_strict_mode({"children_data": [_child(override_id, bedtime_active=False)]})

    for override_id in ("A", "B", "C", "D"):
        await poll(override_id, 100)
    assert coordinator.client.async_control_device.await_count == 4
    coordinator.client.async_cancel_time_bonus.assert_not_awaited()
    assert "Unlocked 4 times" in _notifications(coordinator)[-1]["message"]
    # The same unlock resists: slower, never given up
    for _ in range(3):
        await poll("D", 100)
    assert coordinator.client.async_control_device.await_count == 6
    await poll("D", 300)
    assert coordinator.client.async_control_device.await_count == 7
    assert coordinator._intents_for(CHILD)["devices"] == {DEVICE: "lock"}


async def test_a_lock_from_ha_that_vanished_without_an_override_is_never_given_up(monkeypatch) -> None:
    """Google answers 200 to the lock and shows the device free, with no unlock to name (2026-12-18)."""
    clock = [1_000_000.0]
    monkeypatch.setattr(coordinator_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 18, 9, 0))
    coordinator = _coordinator()
    coordinator._intents_for(CHILD)["devices"][DEVICE] = "lock"
    for seconds in (100, 100, 100, 300, 300):
        clock[0] += seconds
        coordinator._pending_lock_states.clear()
        await coordinator._async_enforce_strict_mode({"children_data": [_child(None, bedtime_active=False)]})
    assert coordinator.client.async_control_device.await_count == 5


async def test_unlocks_on_both_sides_of_midnight_add_up(monkeypatch) -> None:
    """Unlocked at 23:50 and at 00:10: the second one notifies, the count does not restart at midnight."""
    clock, now = [1_000_000.0], [datetime(2026, 12, 5, 23, 50)]
    monkeypatch.setattr(coordinator_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: now[0])
    coordinator = _coordinator()
    coordinator._intents_for(CHILD)["devices"][DEVICE] = "lock"

    for override_id, at in (("A", now[0]), ("B", datetime(2026, 12, 6, 0, 10))):
        clock[0] += 1200
        now[0] = at
        coordinator._pending_lock_states.clear()
        assert not _notifications(coordinator)
        await coordinator._async_enforce_strict_mode({"children_data": [_child(override_id, bedtime_active=False)]})

    note = _notifications(coordinator)[-1]
    assert "Unlocked 2 times" in note["message"] and "00:10" in note["message"]
    assert note["notification_id"].endswith("2026-12-05")


async def test_notification_in_the_language_of_home_assistant(monkeypatch) -> None:
    """French HA, French notification; a language the integration lacks falls back to English."""
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: datetime(2026, 12, 5, 0, 35))
    for language, title, line in (
        ("fr", "Google Family Link - Verrou contourné", "Déverrouillé 2 fois aujourd'hui"),
        ("it", "Google Family Link - Lock bypassed", "Unlocked 2 times today"),
    ):
        coordinator = _coordinator()
        coordinator.hass.config.language = language
        await coordinator._async_notify_lock_bypassed(_child("A"), DEVICE, "Phone", {"A": "00:35", "B": "00:40"}, True)
        note = _notifications(coordinator)[0]
        assert note["title"] == title
        assert line in note["message"] and "00:40" in note["message"] and "Phone" in note["message"]
        assert "{" not in note["message"]
