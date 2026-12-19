"""Device registry helpers: link a child's devices to the child's hub device.

Home Assistant 2026.8 replaced ``DeviceInfo``'s ``via_device`` (an identifier
tuple) with ``via_device_id`` (the registry id of the parent device) and
deprecated the old key; the deprecation report raises a ``RuntimeError`` when
the calling frame cannot be attributed to an integration, which is the case
for a ``DeviceInfo`` consumed by ``entity_platform``: the first entity that
creates a device with ``via_device`` fails to be added (issue #155, seen on
2026.8.3 and 2026.9).

The key is feature-detected so releases older than 2026.8 keep the old link.
Every platform creates (or finds) the child's hub device before adding its
entities and keeps the registry id on the coordinator, so no registry lookup
by identifier is needed (that lookup is deprecated too).
"""
from __future__ import annotations

from collections.abc import Iterable
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo

from .const import CAPS_TIME_LIMIT, DOMAIN, LOGGER_NAME

_LOGGER = logging.getLogger(LOGGER_NAME)

SUPPORTS_VIA_DEVICE_ID = "via_device_id" in getattr(DeviceInfo, "__annotations__", {})


def device_supports(device: dict[str, Any], *capabilities: str) -> bool:
	"""Whether ``device`` advertises at least one of ``capabilities``.

	Capabilities come from Google's per-device ``capabilityInfo`` and are the
	authoritative feature list for a device (#173). When the list is empty or
	missing — an older cached device list, or a response Google answered without
	it — this returns ``True`` so entity creation falls back to the historical
	behaviour (create everything) rather than silently dropping entities.
	"""
	caps = device.get("capabilities")
	if not caps:
		return True
	return any(capability in caps for capability in capabilities)


def time_limit_device_ids(data: dict[str, Any] | None, child_id: str) -> list[str]:
	"""Ids of the child's devices that enforce a daily limit.

	A daily limit for a child is a per-device override on Google's side, so it
	is fanned out to the child's devices. A Google TV / Chromecast takes no
	time limits (#173): Google never applies the override there, the readback
	reports it as not applied and the whole call failed, although the phone
	and tablet had taken it.
	"""
	return [
		device["id"]
		for child in (data or {}).get("children_data", [])
		if child.get("child_id") == child_id
		for device in child.get("devices", [])
		if device.get("id") and device_supports(device, *CAPS_TIME_LIMIT)
	]


def child_of_device(data: dict[str, Any] | None, device_id: str) -> str | None:
	"""Id of the child that owns ``device_id`` in the coordinator data (None if unknown)."""
	for child in (data or {}).get("children_data", []):
		if any(device.get("id") == device_id for device in child.get("devices", [])):
			return child.get("child_id")
	return None


def devices_with_entities(data: dict[str, Any] | None) -> set[tuple[str | None, str | None]]:
	"""What the platforms build entities for: (child id, device id) per device, (child id, None) per child."""
	return {
		(child.get("child_id"), device_id)
		for child in (data or {}).get("children_data", [])
		for device_id in (None, *(device.get("id") for device in child.get("devices") or []))
	}


def device_is_listed(data: dict[str, Any] | None, child_id: str, device_id: str) -> bool:
	"""False once Google dropped the device (about 30 days offline): it refuses every command to it."""
	children = [c for c in (data or {}).get("children_data", []) if c.get("child_id") == child_id]
	return not children or any(
		device_id in (child.get("devices_time_data") or {})
		or any(device.get("id") == device_id for device in child.get("devices") or [])
		for child in children
	)


def devices_not_listed_yet(data: dict[str, Any] | None, device_ids: Iterable[str]) -> list[str]:
	"""Ids among ``device_ids`` that take time limits but that Google lists none for yet.

	A newly supervised device has no applied time limits for a while, so an
	override sent to it is accepted and never applied. Only a device found in
	the coordinator data is judged, under the child that owns it, so the answer
	does not depend on a child_id having been passed with the device_id. A
	device the coordinator does not know is left out, and so is a device with no
	time-limit capability (a Google TV): it is never listed, and waiting does
	not help it.
	"""
	wanted = set(device_ids)
	not_listed = {
		device["id"]
		for child in (data or {}).get("children_data", [])
		for device in child.get("devices", [])
		if device.get("id") in wanted
		and device_supports(device, *CAPS_TIME_LIMIT)
		and device["id"] not in (child.get("devices_time_data") or {})
	}
	return [device_id for device_id in device_ids if device_id in not_listed]


def async_prune_entities(
	hass: HomeAssistant, platform: str, unique_ids: Iterable[str]
) -> None:
	"""Remove this integration's entities named by ``unique_ids`` if they exist.

	Used on setup to clear entities an existing install created for a device
	before we knew the device could not support them (e.g. a lock switch or a
	bedtime sensor on a Google TV), so upgrading installs don't keep a row of
	permanently unavailable entities. ``platform`` is the entity domain, e.g.
	``"switch"`` or ``"binary_sensor"``.
	"""
	registry = er.async_get(hass)
	for unique_id in unique_ids:
		entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
		if entity_id:
			_LOGGER.debug("Removing unsupported entity %s (%s)", entity_id, unique_id)
			registry.async_remove(entity_id)


def ensure_child_device(hass: HomeAssistant, coordinator: Any, entry_id: str, child_id: str, child_name: str) -> str:
	"""Create the child's hub device if needed, remember and return its registry id."""
	device = dr.async_get(hass).async_get_or_create(
		config_entry_id=entry_id,
		identifiers={(DOMAIN, child_id)},
		name=f"{child_name} (Family Link)",
		manufacturer="Google",
		model="Family Link Account",
	)
	coordinator.child_device_ids[child_id] = device.id
	return device.id


def via_child(coordinator: Any, child_id: str) -> dict[str, Any]:
	"""DeviceInfo keys linking a device entity to its child's hub device."""
	if not SUPPORTS_VIA_DEVICE_ID:
		return {"via_device": (DOMAIN, child_id)}
	device_id = getattr(coordinator, "child_device_ids", {}).get(child_id)
	return {"via_device_id": device_id} if device_id else {}
