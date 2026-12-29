"""A start from the saved data: no wait for Google, and no hold lapses meanwhile.

Home Assistant waited for every Google read before it went on with its start
(36 s measured). The entities are now created from the data saved at the last
stop, unavailable, and the first refresh runs in the background. Until it
brings Google's answer nothing is decided on the saved copy: strict mode does
not act, and actions wait for it, then fail. A lock decided from Home
Assistant is put back as soon as fresh data shows it lifted.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.familylink import coordinator as coordinator_module
from custom_components.familylink.const import (
    CAP_BEDTIME,
    CAP_LOCK_WITH_DEADLINE,
    CAP_ON_DEMAND_LOCK,
    CONF_STRICT_MODE,
    DEVICE_LOCK_ACTION,
    DEVICE_UNLOCK_ACTION,
    DOMAIN,
)

CHILD_ID = "child-1"
DEVICE_ID = "device-1"
CAPS = [CAP_ON_DEMAND_LOCK, CAP_BEDTIME, CAP_LOCK_WITH_DEADLINE]
READS = ("async_get", "async_authenticate", "async_cleanup")


class FakeClient:
    """Google as the coordinator sees it: reads wait for the gate, every other call is a write."""

    def __init__(self, *_: Any, **__: Any) -> None:
        self.gate = asyncio.Event()
        self.fail = False
        self.locked = False  # what Google reports now
        self.children = [(CHILD_ID, "Alex")]
        self.devices = [DEVICE_ID]
        self.writes: list[tuple[str, tuple, dict]] = []
        self.request_timeout = 30
        self.lock_keeps_allowed_apps = False
        self.fail_applied = False  # only the applied limits (lock states) read fails
        self.fail_apps = False  # only the apps and usage (device list) read fails

    async def _answer(self) -> None:
        await self.gate.wait()
        if self.fail:
            raise coordinator_module.NetworkError("503")

    async def async_authenticate(self) -> None:
        return None

    async def async_cleanup(self) -> None:
        return None

    async def async_get_family_members(self) -> dict[str, Any]:
        await self._answer()
        return {"members": [
            {"userId": child, "profile": {"displayName": name}, "memberSupervisionInfo": {"isSupervisedMember": True}}
            for child, name in self.children
        ]}

    async def async_get_apps_and_usage(self, account_id: str) -> dict[str, Any]:
        await self._answer()
        if self.fail_apps:
            raise coordinator_module.NetworkError("503")
        return {"apps": [], "appUsageSessions": [], "deviceInfo": [
            {"deviceId": device, "displayInfo": {"friendlyName": "Phone", "model": "Pixel"},
             "capabilityInfo": {"capabilities": CAPS}}
            for device in self.devices
        ]}

    async def async_get_time_limit(self, account_id: str) -> dict[str, Any]:
        await self._answer()
        return {}

    async def async_get_applied_time_limits(self, account_id: str, **_: Any) -> dict[str, Any]:
        await self._answer()
        if self.fail_applied:
            raise coordinator_module.NetworkError("503")
        # Not in the applied limits: the case strict mode puts an HA lock back on
        return {"device_lock_states": {device: self.locked for device in self.devices}, "devices": {}}

    async def async_get_daily_screen_time(self, account_id: str, data: Any = None) -> None:
        return None

    async def async_get_location(self, account_id: str) -> None:
        return None

    async def async_get_contact_restriction(self, account_id: str) -> None:
        return None

    async def async_get_device_batteries(self, account_id: str) -> dict[str, Any]:
        return {}

    async def async_get_website_restrictions(self, *_: Any, **__: Any) -> None:
        return None

    async def async_get_device_restrictions(self, *_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def async_get_play_settings(self, *_: Any, **__: Any) -> None:
        return None

    async def async_control_device(self, device_id: str, action: str, child_id: str | None = None) -> bool:
        self.writes.append(("async_control_device", (device_id, action), {}))
        self.locked = action == DEVICE_LOCK_ACTION
        return True

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("async_") or name.startswith(READS):
            raise AttributeError(name)

        async def write(*args: Any, **kwargs: Any) -> bool:
            self.writes.append((name, args, kwargs))
            return True
        return write


def _saved(locked: bool, devices: list[str] | None = None) -> dict[str, Any]:
    """The data of the last good refresh before the stop, as the coordinator saves it."""
    return {"saved_at": dt_util.now().isoformat(), "data": {
        "family_members": [],
        "supervised_children": [],
        "children_data": [{
            "child_id": CHILD_ID,
            "child_name": "Alex",
            "time_limit_fresh": True,
            "applied_limits_fresh": True,
            "devices": [
                {"id": device, "name": "Phone", "model": "Pixel", "capabilities": CAPS,
                 "child_id": CHILD_ID, "child_name": "Alex", "locked": locked}
                for device in (devices if devices is not None else [DEVICE_ID])
            ],
            "devices_time_data": {},
            "apps": [],
            "app_usage_sessions": [],
        }],
    }}


@pytest.fixture
def client():
    fake = FakeClient()
    with patch.object(coordinator_module, "FamilyLinkClient", return_value=fake):
        yield fake


@pytest.fixture
def entry(hass, hass_storage):
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={}, options={CONF_STRICT_MODE: True})
    entry.add_to_hass(hass)
    # The device was locked from Home Assistant today, before the restart
    hass_storage[f"{DOMAIN}.strict_mode_intents"] = {"version": 1, "minor_version": 1, "key": f"{DOMAIN}.strict_mode_intents", "data": {
        "intents": {CHILD_ID: {
            "date": dt_util.now().date().isoformat(), "policies": {}, "values": {},
            "devices": {DEVICE_ID: DEVICE_LOCK_ACTION}, "device_at": {DEVICE_ID: time.time() - 600},
        }},
        "ha_bonus_until": {},
    }}
    return entry


def _save(hass_storage, entry, payload) -> None:
    key = f"{DOMAIN}.{entry.entry_id}.last_data"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": payload}


def _lock_switch(hass) -> str:
    return next(s.entity_id for s in hass.states.async_all("switch") if s.entity_id.endswith("phone"))


async def _start(hass, entry) -> None:
    async with asyncio.timeout(5):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=False)


async def _release(hass, client) -> None:
    client.gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_setup_does_not_wait_for_google(hass, hass_storage, entry, client) -> None:
    _save(hass_storage, entry, _saved(locked=True))

    # Google does not answer yet: the setup still completes
    await _start(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE

    await _release(hass, client)
    assert hass.states.get(_lock_switch(hass)).state != STATE_UNAVAILABLE


async def test_no_unlock_between_setup_and_the_first_fresh_refresh(hass, hass_storage, entry, client) -> None:
    """The lock decided from HA was lifted on Google's side during the restart: it is put back, nothing unlocks."""
    _save(hass_storage, entry, _saved(locked=True))
    client.locked = False  # lifted while Home Assistant was stopped

    await _start(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # Strict mode switched on again meanwhile: it must not act on the saved copy
    coordinator.set_strict_mode(CHILD_ID, True)
    await hass.async_block_till_done(wait_background_tasks=False)
    assert client.writes == []

    # An action asked now waits for Google's answer
    unlock = hass.async_create_task(hass.services.async_call(
        "switch", "turn_on", {"entity_id": _lock_switch(hass)}, blocking=True,
    ))
    pause = hass.async_create_task(hass.services.async_call(
        DOMAIN, "resume_app", {"child_id": CHILD_ID, "packages": ["com.example.game"]}, blocking=True,
    ))
    await asyncio.sleep(0.2)
    assert client.writes == []

    await _release(hass, client)
    for task in (unlock, pause):
        try:
            await task
        except HomeAssistantError:
            pass

    controls = [call[1] for call in client.writes if call[0] == "async_control_device"]
    # The hold went back on with the first fresh data; no unlock came first
    assert controls[0] == (DEVICE_ID, DEVICE_LOCK_ACTION)
    assert (DEVICE_ID, DEVICE_UNLOCK_ACTION) not in controls
    assert client.locked


async def test_strict_mode_never_acts_on_the_saved_copy(hass, hass_storage, entry, client) -> None:
    """The saved copy shows the HA lock lifted; Google, asked again, has it on: nothing to correct."""
    _save(hass_storage, entry, _saved(locked=False))
    client.locked = True

    await _start(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.set_strict_mode(CHILD_ID, True)
    await hass.async_block_till_done(wait_background_tasks=False)
    await _release(hass, client)

    assert client.writes == []


async def test_an_entity_action_waits_for_fresh_data(hass, hass_storage, entry, client, monkeypatch) -> None:
    """Home Assistant skips an unavailable entity's actions; the entity's own check waits as well."""
    from custom_components.familylink.permissions import async_check_entity_action

    _save(hass_storage, entry, _saved(locked=True))
    monkeypatch.setattr(coordinator_module, "FRESH_DATA_WAIT", 0.2)
    await _start(hass, entry)
    switch = next(
        entity for entity in hass.data["entity_components"]["switch"].entities
        if entity.entity_id == _lock_switch(hass)
    )

    with pytest.raises(HomeAssistantError, match="still loading"):
        await async_check_entity_action(switch)

    await _release(hass, client)
    await async_check_entity_action(switch)


async def test_google_unreachable_keeps_everything_closed(hass, hass_storage, entry, client, monkeypatch) -> None:
    _save(hass_storage, entry, _saved(locked=True))
    client.fail = True
    client.gate.set()
    monkeypatch.setattr(coordinator_module, "FRESH_DATA_WAIT", 0.2)

    await _start(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Still the saved copy: unavailable, no strict mode pass, actions refused
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE
    assert not coordinator.data_fresh
    with pytest.raises(HomeAssistantError, match="still loading"):
        await coordinator.async_wait_fresh(0.1)
    with pytest.raises(HomeAssistantError, match="still loading"):
        await hass.services.async_call(
            DOMAIN, "add_time_bonus", {"child_id": CHILD_ID, "bonus_minutes": 15}, blocking=True,
        )
    assert client.writes == []


async def test_without_saved_data_the_setup_waits_for_google(hass, entry, client) -> None:
    """A first start (nothing saved yet): as before, the setup waits for the first refresh."""
    setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.sleep(0.1)
    assert not setup.done()

    client.gate.set()
    assert await setup
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(_lock_switch(hass)).state != STATE_UNAVAILABLE


async def test_the_fresh_data_is_saved_for_the_next_start(hass, hass_storage, entry, client) -> None:
    client.gate.set()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.last_data"]["data"]["data"]
    assert [d["id"] for d in saved["children_data"][0]["devices"]] == [DEVICE_ID]

    # And read back as the next start's data
    assert await hass.config_entries.async_unload(entry.entry_id)
    client.gate.clear()
    await _start(hass, entry)
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE
    await _release(hass, client)


def test_the_saved_copy_leaves_out_profiles_and_positions() -> None:
    data = {
        "family_members": [{"userId": "1", "profile": {"displayName": "Alex"}}],
        "supervised_children": [{"userId": "2", "profile": {"displayName": "Kim", "email": "kim@example.com"}}],
        "children_data": [{
            "child_id": "2", "devices": [], "location": {"latitude": 1.0, "longitude": 2.0},
            "child": {"profile": {"email": "kim@example.com"}},
        }],
    }
    saved = coordinator_module.FamilyLinkDataUpdateCoordinator._last_data_payload(data)["data"]
    assert "family_members" not in saved and "example.com" not in str(saved)
    assert saved["children_data"] == [{"child_id": "2", "devices": [], "location": None, "child": None}]
    # The live data is untouched
    assert data["children_data"][0]["location"] == {"latitude": 1.0, "longitude": 2.0}


async def test_a_device_added_while_stopped_reloads_the_entry(hass, hass_storage, entry, client) -> None:
    _save(hass_storage, entry, _saved(locked=False, devices=[]))
    client.locked = True

    await _start(hass, entry)
    assert not [s for s in hass.states.async_all("switch") if s.entity_id.endswith("phone")]

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _release(hass, client)
    reload.assert_called_once_with(entry.entry_id)
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.last_data"]["data"]["data"]
    assert [d["id"] for d in saved["children_data"][0]["devices"]] == [DEVICE_ID]


async def test_no_reload_when_the_first_refresh_misses_the_device_list(hass, hass_storage, entry, client) -> None:
    """A 503 on the device list right after the start: the saved devices stand in, nothing is recreated."""
    _save(hass_storage, entry, _saved(locked=True))
    client.locked = True
    client.fail_apps = True
    await _start(hass, entry)

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _release(hass, client)
    reload.assert_not_called()
    assert hass.states.get(_lock_switch(hass)).state == "off"


def test_the_saved_copy_builds_the_same_entities() -> None:
    """Otherwise every start would find a change and reload."""
    data = {"children_data": [{
        "child_id": "2", "child_name": "Alex", "location": {"latitude": 1.0},
        "devices": [{"id": "phone", "capabilities": CAPS}], "devices_time_data": {"tablet": {}},
    }]}
    saved = coordinator_module.FamilyLinkDataUpdateCoordinator._last_data_payload(data)["data"]
    assert coordinator_module.entity_layout(saved) == coordinator_module.entity_layout(data)


async def test_children_are_fetched_together(hass, entry, client, monkeypatch) -> None:
    """Every child's reads are out before the first answer; never more than the cap at once."""
    monkeypatch.setattr(coordinator_module, "MAX_PARALLEL_CHILDREN", 2)
    client.children = [(f"child-{n}", f"Kid {n}") for n in range(1, 5)]
    running: set[str] = set()
    most = 0
    gate = asyncio.Event()
    original = FakeClient.async_get_time_limit

    async def rules(account_id: str) -> dict[str, Any]:
        nonlocal most
        running.add(account_id)
        most = max(most, len(running))
        if len(running) == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), 1)
        running.discard(account_id)
        return await original(client, account_id)

    client.async_get_time_limit = rules
    client.gate.set()
    coordinator = coordinator_module.FamilyLinkDataUpdateCoordinator(hass, entry)
    await coordinator.async_setup_client()

    data = await coordinator._async_fetch_data()

    assert most == 2
    assert [c["child_id"] for c in data["children_data"]] == [f"child-{n}" for n in range(1, 5)]


def _device(hass, entry) -> dict[str, Any]:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return coordinator.data["children_data"][0]["devices"][0]


async def _refresh(hass, entry) -> None:
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_restored_lock_is_never_served_as_live(hass, hass_storage, entry, client) -> None:
    """Restart, and only the applied limits read fails: the saved lock state is not shown.

    The device was locked before the stop and unlocked meanwhile. Shown locked,
    an automation would take the lock as still in force; it stays unknown until
    Google is read.
    """
    _save(hass_storage, entry, _saved(locked=True))
    client.locked = False  # unlocked while Home Assistant was stopped
    client.fail_applied = True

    await _start(hass, entry)
    await _release(hass, client)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    assert coordinator.data_fresh  # the other reads came back
    child = coordinator.data["children_data"][0]
    assert child["applied_limits_fresh"] is False
    assert _device(hass, entry)["locked"] is None
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE
    # Strict mode does not decide on it either
    assert client.writes == []

    # Still failing at the next poll: still unknown, not the saved lock
    await _refresh(hass, entry)
    assert _device(hass, entry)["locked"] is None
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE

    # Google read at last: the lift shows, and strict mode puts the HA lock back
    client.fail_applied = False
    await _refresh(hass, entry)
    assert hass.states.get(_lock_switch(hass)).state != STATE_UNAVAILABLE
    controls = [call[1] for call in client.writes if call[0] == "async_control_device"]
    assert controls == [(DEVICE_ID, DEVICE_LOCK_ACTION)]


async def test_a_lock_read_since_the_start_still_bridges_a_failed_read(hass, hass_storage, entry, client) -> None:
    """Once Google's lock state was read, a later failed read keeps it, as before."""
    _save(hass_storage, entry, _saved(locked=False))
    client.locked = True

    await _start(hass, entry)
    await _release(hass, client)
    assert _device(hass, entry)["locked"] is True

    client.fail_applied = True
    await _refresh(hass, entry)
    assert _device(hass, entry)["locked"] is True
    state = hass.states.get(_lock_switch(hass))
    assert state.state == "off"
    assert state.attributes["locked"] is True


async def test_a_first_start_without_lock_states_shows_none(hass, entry, client) -> None:
    """Nothing saved and the applied limits read fails: unknown, not "unlocked"."""
    client.fail_applied = True
    client.gate.set()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _device(hass, entry)["locked"] is None
    assert hass.states.get(_lock_switch(hass)).state == STATE_UNAVAILABLE


async def test_a_failed_save_does_not_reload_at_every_start(hass, hass_storage, entry, client) -> None:
    """The layout changed but the new copy could not be written: the old one goes, then the reload."""
    _save(hass_storage, entry, _saved(locked=False, devices=[]))
    await _start(hass, entry)
    store = hass.data[DOMAIN][entry.entry_id]._last_data_store

    with patch.object(store, "async_save", side_effect=OSError("disk full")), \
            patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _release(hass, client)
    reload.assert_called_once_with(entry.entry_id)
    # The next start (the reload) waits for Google instead of the old copy
    assert f"{DOMAIN}.{entry.entry_id}.last_data" not in hass_storage


async def test_no_reload_when_the_old_copy_cannot_be_removed(hass, hass_storage, entry, client) -> None:
    _save(hass_storage, entry, _saved(locked=False, devices=[]))
    await _start(hass, entry)
    store = hass.data[DOMAIN][entry.entry_id]._last_data_store

    with patch.object(store, "async_save", side_effect=OSError("disk full")), \
            patch.object(store, "async_remove", side_effect=OSError("read-only")), \
            patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _release(hass, client)
    reload.assert_not_called()
