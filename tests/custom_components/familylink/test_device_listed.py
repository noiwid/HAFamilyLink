"""A device Google no longer lists (about 30 days offline) refuses every command: its controls are unavailable."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components.familylink import _reload_for_new_devices
from custom_components.familylink.button import FamilyLinkTimeBonusButton, RingDeviceButton
from custom_components.familylink.devices import devices_with_entities
from custom_components.familylink.switch import FamilyLinkDeviceSwitch

CHILD = "child-1"


def _coordinator(devices=(), limits=(), ok=True):
	child = {"child_id": CHILD, "devices": [{"id": d} for d in devices], "devices_time_data": {d: {} for d in limits}}
	return SimpleNamespace(last_update_success=ok, data={"children_data": [child]})


def _entities(coordinator):
	for cls in (FamilyLinkDeviceSwitch, FamilyLinkTimeBonusButton, RingDeviceButton):
		entity = cls.__new__(cls)
		entity.coordinator, entity._child_id, entity._device_id = coordinator, CHILD, "tablet"
		entity._device = None
		yield entity


def test_controls_are_available_while_google_lists_the_device_anywhere():
	for coordinator in (_coordinator(devices=["tablet"]), _coordinator(limits=["tablet"])):
		assert all(entity.available for entity in _entities(coordinator))


def test_controls_are_unavailable_once_dropped_or_without_data():
	for coordinator in (_coordinator(devices=["phone"]), _coordinator(devices=["tablet"], ok=False)):
		assert not any(entity.available for entity in _entities(coordinator))


def test_a_device_whose_limits_could_not_be_read_for_long_is_not_shown_usable():
	"""The applied limits read fails for long: unknown unless locked, and still available to lock it."""
	from custom_components.familylink.binary_sensor import BedtimeActiveBinarySensor

	for stale, locked, state in ((False, False, True), (True, False, None), (True, True, False)):
		child = {"child_id": CHILD, "devices": [{"id": "tablet", "locked": locked}], "applied_limits_stale": stale}
		coordinator = SimpleNamespace(last_update_success=True, data={"children_data": [child]})
		switch = next(_entities(coordinator))
		assert (switch.is_on, switch.available) == (state, True)
	# The bedtime sensor has no time data left to read: unavailable, not "off"
	sensor = BedtimeActiveBinarySensor.__new__(BedtimeActiveBinarySensor)
	sensor.coordinator, sensor._child_id, sensor._device_id = coordinator, CHILD, "tablet"
	assert not sensor.available


async def test_toggling_an_unknown_device_locks_it():
	"""Home Assistant's toggle turns on whatever is not on: it would unlock a device that may be in its bedtime."""
	child = {"child_id": CHILD, "devices": [{"id": "tablet", "locked": False}], "applied_limits_stale": True}
	switch = next(_entities(SimpleNamespace(last_update_success=True, data={"children_data": [child]})))
	switch.async_turn_off, switch.async_turn_on = AsyncMock(), AsyncMock()

	await switch.async_toggle()

	switch.async_turn_off.assert_awaited_once()
	switch.async_turn_on.assert_not_awaited()


def test_a_child_missing_from_the_data_says_nothing_about_its_devices():
	coordinator = SimpleNamespace(last_update_success=True, data={"children_data": []})
	assert all(entity.available for entity in _entities(coordinator))


def test_a_device_that_appears_after_setup_reloads_the_entry_once():
	assert devices_with_entities(None) == set()
	hass, entry = MagicMock(), SimpleNamespace(entry_id="entry", async_on_unload=MagicMock())
	# apps and usage failed at start: the phone has time limits, but no entity was built for it
	coordinator = _coordinator(limits=["phone"])
	coordinator.async_add_listener = MagicMock()
	_reload_for_new_devices(hass, entry, coordinator)
	check = coordinator.async_add_listener.call_args.args[0]
	check()
	hass.config_entries.async_schedule_reload.assert_not_called()
	coordinator.data = _coordinator(devices=["phone"], limits=["phone"]).data
	check()
	check()
	hass.config_entries.async_schedule_reload.assert_called_once_with("entry")
	# dropped, then back: its entities still exist, nothing to rebuild
	coordinator.data = _coordinator().data
	check()
	coordinator.data = _coordinator(devices=["phone"]).data
	check()
	hass.config_entries.async_schedule_reload.assert_called_once()
