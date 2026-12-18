"""Decisions of the strict mode planner (pure module, no Home Assistant)."""

from __future__ import annotations

from custom_components.familylink.strict_mode import (
    ACTION_LOCK_DEVICE,
    DEVICE_INTENT_AUTO_LOCK,
    LOCK_OVERRIDE_LOCKED_ALLOWED_APPS,
    LOCK_OVERRIDE_UNLOCKED,
    STRICT_RULES,
    device_is_usable,
    plan_strict_actions,
)

CHILD = "child-1"
DEVICE = "device-1"


def _child(*, locked: bool, bonus_minutes: int = 0, bonus_override_id: str | None = None,
           bedtime_active: bool = False, schooltime_active: bool = False,
           lock_override: int | None = None) -> dict:
    return {
        "child_id": CHILD,
        "child_name": "Kid",
        "devices": [{"id": DEVICE, "name": "Phone", "locked": locked}],
        "devices_time_data": {
            DEVICE: {
                "bonus_minutes": bonus_minutes,
                "bonus_override_id": bonus_override_id,
                "bedtime_active": bedtime_active,
                "schooltime_active": schooltime_active,
                "daily_limit_enabled": True,
                "daily_limit_remaining": 120,
                "lock_override": lock_override,
            }
        },
        "daily_limit_enabled": True,
        "bedtime_enabled": True,
        "bedtime_enabled_today": True,
        "school_time_enabled": False,
        "school_time_enabled_today": False,
    }


def _intents(device_intent: str | None) -> dict:
    return {
        "policies": {"bedtime": True, "daily_limit": True, "school_time": False},
        "devices": {DEVICE: device_intent} if device_intent else {},
        "values": {},
    }


def _actions(child, intents, ha_bonus_devices=frozenset()):
    return [a["action"] for a in plan_strict_actions(child, set(STRICT_RULES), ha_bonus_devices, intents, today=1)]


def test_locked_from_ha_and_unlocked_on_google_side_is_relocked():
    child = _child(locked=False)
    assert _actions(child, _intents("lock")) == [ACTION_LOCK_DEVICE]


def test_bonus_granted_from_ha_suspends_the_relock():
    """The +30 min button on a device locked from HA today: no relock, no bonus cancel."""
    child = _child(locked=False, bonus_minutes=30, bonus_override_id="ovr-1")
    assert _actions(child, _intents("lock"), frozenset({DEVICE})) == []


def test_bonus_from_google_side_on_a_locked_device_is_cancelled_then_relocked():
    child = _child(locked=False, bonus_minutes=30, bonus_override_id="ovr-1")
    assert _actions(child, _intents("lock")) == ["cancel_bonus", ACTION_LOCK_DEVICE]


def test_relock_resumes_once_the_ha_bonus_is_over():
    """The HA bonus allowance expired (device no longer in ha_bonus_devices)."""
    child = _child(locked=False)
    assert _actions(child, _intents("lock"), frozenset()) == [ACTION_LOCK_DEVICE]


def test_ha_bonus_also_suspends_a_strict_mode_auto_lock():
    child = _child(locked=False, bonus_minutes=15, bonus_override_id="ovr-2", bedtime_active=True,
                   lock_override=LOCK_OVERRIDE_UNLOCKED)
    assert _actions(child, _intents(DEVICE_INTENT_AUTO_LOCK), frozenset({DEVICE})) == []


def test_locked_device_with_lock_intent_needs_nothing():
    child = _child(locked=True)
    assert _actions(child, _intents("lock")) == []

def test_school_time_makes_the_device_unusable_like_bedtime():
    """Issue #176: the usability reading counted bedtime and the daily limit, never school time."""
    child = _child(locked=False, schooltime_active=True)
    device = child["devices"][0]
    time_data = child["devices_time_data"][DEVICE]
    assert device_is_usable(device, time_data) is False
    assert device_is_usable(device, {**time_data, "schooltime_active": False}) is True
    # A running bonus still wins, as it does for bedtime
    assert device_is_usable(device, {**time_data, "bonus_minutes": 15}) is True


def test_unlock_override_during_school_time_is_countered():
    """A Google-side unlock bypassing school time is locked again, like a bedtime bypass."""
    child = _child(locked=False, schooltime_active=True, lock_override=LOCK_OVERRIDE_UNLOCKED)
    assert _actions(child, _intents(None)) == [ACTION_LOCK_DEVICE]

def test_unlock_from_the_app_during_bedtime_is_countered():
    """2026-11-09 02:48: the app's Unlock wrote code 3, read as no override, phone free until 22:00."""
    child = _child(locked=False, bedtime_active=True, lock_override=3)
    assert _actions(child, _intents(None)) == [ACTION_LOCK_DEVICE]


def test_lock_with_allowed_apps_is_a_lock_for_strict_mode():
    """Issue #175: a code 7 lock (allowed apps reachable) must not be fought or countered."""
    child = _child(locked=True, lock_override=LOCK_OVERRIDE_LOCKED_ALLOWED_APPS)
    # Locked from HA today: nothing to relock, the code 7 lock stands
    assert _actions(child, _intents("lock")) == []
    # No HA decision and bedtime running: a lock is not a bypass, nothing to counter
    child = _child(locked=True, bedtime_active=True, lock_override=LOCK_OVERRIDE_LOCKED_ALLOWED_APPS)
    assert _actions(child, _intents(None)) == []


def test_failed_refresh_plans_nothing():
    """2026-09-26: one 503 on the rules read as bedtime off and seven slots missing."""
    child = _child(locked=False, lock_override=LOCK_OVERRIDE_UNLOCKED, bedtime_active=True)
    # Sanity: with fresh data this bypass is countered
    assert _actions(child, _intents(None)) == [ACTION_LOCK_DEVICE]
    for flag in ("time_limit_fresh", "applied_limits_fresh"):
        stale = {**child, flag: False}
        assert _actions(stale, _intents(None)) == []


def test_a_strict_mode_lock_survives_midnight(monkeypatch) -> None:
    """A lock placed by strict mode before midnight is still lifted when bedtime ends.

    The day change wiped every device intent, so a bypass countered at 22:30
    left the phone locked the next morning: nothing knew the lock was strict
    mode's to lift. A lock decided from HA holds until 7:00, an unlock expires.
    """
    from datetime import datetime
    from types import SimpleNamespace

    from custom_components.familylink import coordinator as coordinator_module
    from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator

    fake = SimpleNamespace(_strict_intents={
        CHILD: {
            "date": "2026-11-03",
            "policies": {},
            "values": {},
            "devices": {DEVICE: DEVICE_INTENT_AUTO_LOCK, "device-2": "lock", "device-3": "unlock"},
        }
    })
    clock = [datetime(2026, 11, 4, 0, 5)]
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: clock[0])

    entry = FamilyLinkDataUpdateCoordinator._intents_for(fake, CHILD)

    assert entry["date"] == "2026-11-04"
    assert entry["devices"] == {DEVICE: DEVICE_INTENT_AUTO_LOCK, "device-2": "lock"}

    clock[0] = datetime(2026, 11, 4, 6, 59)
    assert FamilyLinkDataUpdateCoordinator._intents_for(fake, CHILD)["devices"]["device-2"] == "lock"
    clock[0] = datetime(2026, 11, 4, 7, 0)
    assert FamilyLinkDataUpdateCoordinator._intents_for(fake, CHILD)["devices"] == {DEVICE: DEVICE_INTENT_AUTO_LOCK}


def test_a_lock_decided_again_in_the_day_holds_the_next_night_too(monkeypatch) -> None:
    from datetime import datetime

    from custom_components.familylink import coordinator as coordinator_module
    from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator

    coordinator = FamilyLinkDataUpdateCoordinator.__new__(FamilyLinkDataUpdateCoordinator)
    coordinator._strict_intents = {}
    coordinator._save_strict_intents = lambda: None
    clock = [datetime(2026, 11, 3, 22, 0)]
    monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: clock[0])
    for day in (3, 4, 5):
        clock[0] = datetime(2026, 11, day, 22, 0)
        coordinator.record_device_intent(CHILD, DEVICE, "lock")
        clock[0] = datetime(2026, 11, day + 1, 1, 0)
        assert coordinator._intents_for(CHILD)["devices"] == {DEVICE: "lock"}
        clock[0] = datetime(2026, 11, day + 1, 8, 0)
        assert coordinator._intents_for(CHILD)["devices"] == {}


def test_a_strict_mode_lock_is_carried_over_one_night_only(monkeypatch) -> None:
    """A lock rule switched off meanwhile must not lift a lock days later."""
    from datetime import datetime
    from types import SimpleNamespace

    from custom_components.familylink import coordinator as coordinator_module
    from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator

    fake = SimpleNamespace(_strict_intents={
        CHILD: {"date": "2026-11-03", "policies": {}, "values": {}, "devices": {DEVICE: DEVICE_INTENT_AUTO_LOCK}}
    })
    for day, expected in ((4, {DEVICE: DEVICE_INTENT_AUTO_LOCK}), (5, {})):
        monkeypatch.setattr(coordinator_module.dt_util, "now", lambda day=day: datetime(2026, 11, day, 9, 0))
        assert FamilyLinkDataUpdateCoordinator._intents_for(fake, CHILD)["devices"] == expected

    # Stored for days with the rule off: dropped, not carried
    fake._strict_intents[CHILD].update(date="2026-11-01", devices={DEVICE: DEVICE_INTENT_AUTO_LOCK}, carried=[])
    assert FamilyLinkDataUpdateCoordinator._intents_for(fake, CHILD)["devices"] == {}
