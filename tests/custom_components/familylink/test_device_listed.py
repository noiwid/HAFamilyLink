"""A device Google no longer lists (about 30 days offline) refuses every command: its controls are unavailable."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.familylink.button import FamilyLinkTimeBonusButton, RingDeviceButton
from custom_components.familylink.devices import listed_devices
from custom_components.familylink.switch import FamilyLinkDeviceSwitch

CHILD = "child-1"


def _coordinator(devices=(), limits=(), ok=True):
	child = {"child_id": CHILD, "devices": [{"id": d} for d in devices], "devices_time_data": {d: {} for d in limits}}
	return SimpleNamespace(last_update_success=ok, data={"children_data": [child]})


def _entities(coordinator):
	for cls in (FamilyLinkDeviceSwitch, FamilyLinkTimeBonusButton, RingDeviceButton):
		entity = cls.__new__(cls)
		entity.coordinator, entity._child_id, entity._device_id = coordinator, CHILD, "tablet"
		yield entity


def test_controls_are_available_while_google_lists_the_device_anywhere():
	for coordinator in (_coordinator(devices=["tablet"]), _coordinator(limits=["tablet"])):
		assert all(entity.available for entity in _entities(coordinator))


def test_controls_are_unavailable_once_dropped_or_without_data():
	for coordinator in (_coordinator(devices=["phone"]), _coordinator(devices=["tablet"], ok=False)):
		assert not any(entity.available for entity in _entities(coordinator))


def test_a_child_missing_from_the_data_says_nothing_about_its_devices():
	coordinator = SimpleNamespace(last_update_success=True, data={"children_data": []})
	assert all(entity.available for entity in _entities(coordinator))


def test_listed_devices():
	assert listed_devices(None) == set()
	assert listed_devices(_coordinator(["a"], ["b"]).data) == {(CHILD, None), (CHILD, "a"), (CHILD, "b")}
