"""Binary sensor platform for Google Family Link integration."""
from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.binary_sensor import (
	BinarySensorDeviceClass,
	BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .const import (
	CAP_BEDTIME,
	CAP_SCHOOL_TIME,
	CAPS_TIME_LIMIT,
	DEVICE_RESTRICTION_CODES,
	DEVICE_RESTRICTIONS_MAX_AGE,
	DOMAIN,
	LOGGER_NAME,
)
from .coordinator import FamilyLinkDataUpdateCoordinator
from .devices import async_prune_entities, device_supports, ensure_child_device, via_child

_LOGGER = logging.getLogger(LOGGER_NAME)


async def async_setup_entry(
	hass: HomeAssistant,
	entry: ConfigEntry,
	async_add_entities: AddEntitiesCallback,
) -> None:
	"""Set up Family Link binary sensor entities from a config entry."""
	coordinator = hass.data[DOMAIN][entry.entry_id]

	entities = []
	prune: list[str] = []

	# Check if data is available (should be after async_config_entry_first_refresh)
	if not coordinator.data or "children_data" not in coordinator.data:
		_LOGGER.error(
			"No children data in coordinator after first refresh — "
			"binary sensors will NOT be created. "
			"coordinator.data keys: %s",
			list(coordinator.data.keys()) if coordinator.data else None,
		)
		return

	# Create binary sensors for each child's devices
	for child_data in coordinator.data.get("children_data", []):
		child_id = child_data["child_id"]
		child_name = child_data["child_name"]

		_LOGGER.debug(f"Creating binary sensors for child: {child_name}")

		# Ensure parent device (child account) exists in device registry
		ensure_child_device(hass, coordinator, entry.entry_id, child_id, child_name)

		# Create binary sensors for each device, but only the ones the device
		# can actually back with data. A Google TV / Chromecast advertises no
		# bedtime, school-time or daily-limit capability, so these sensors would
		# be permanently unavailable for it (#173).
		for device in child_data.get("devices", []):
			device_id = device["id"]
			device_name = device.get("name", f"Device {device_id}")

			candidates = (
				(
					BedtimeActiveBinarySensor(
						coordinator, device_id, device_name, device, child_id, child_name
					),
					(CAP_BEDTIME,),
				),
				(
					SchoolTimeActiveBinarySensor(
						coordinator, device_id, device_name, device, child_id, child_name
					),
					(CAP_SCHOOL_TIME,),
				),
				(
					DailyLimitReachedBinarySensor(
						coordinator, device_id, device_name, device, child_id, child_name
					),
					CAPS_TIME_LIMIT,
				),
				*(
					(
						DeviceSettingAllowedBinarySensor(
							coordinator, device_id, device_name, device, child_id, child_name, setting
						),
						CAPS_TIME_LIMIT,
					)
					for setting in DEVICE_RESTRICTION_CODES.values()
				),
			)
			for entity, caps in candidates:
				if device_supports(device, *caps):
					entities.append(entity)
				else:
					prune.append(entity.unique_id)

	async_prune_entities(hass, "binary_sensor", prune)
	_LOGGER.debug(f"Created {len(entities)} binary sensor entities")
	async_add_entities(entities)


class DeviceTimeBinarySensor(CoordinatorEntity, BinarySensorEntity):
	"""Base class for device time binary sensors."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device_id: str,
		device_name: str,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the binary sensor."""
		super().__init__(coordinator)

		self._device_id = device_id
		self._device_name = device_name
		self._device = device
		self._child_id = child_id
		self._child_name = child_name

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
			name=self._device_name,
			manufacturer="Google",
			model=self._device.get("model", "Family Link Device"),
			sw_version=self._device.get("version"),
			**via_child(self.coordinator, self._child_id),
		)

	def _get_device_time_data(self) -> dict[str, Any] | None:
		"""Get time data for this specific device."""
		if not self.coordinator.data or "children_data" not in self.coordinator.data:
			return None

		for child_data in self.coordinator.data["children_data"]:
			if child_data["child_id"] == self._child_id:
				devices_time_data = child_data.get("devices_time_data", {})
				return devices_time_data.get(self._device_id)

		return None

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return (
			self.coordinator.last_update_success
			and self._get_device_time_data() is not None
		)


class BedtimeActiveBinarySensor(DeviceTimeBinarySensor):
	"""Binary sensor indicating if device is currently in bedtime window."""

	_attr_device_class = BinarySensorDeviceClass.RUNNING

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device_id: str,
		device_name: str,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the bedtime active sensor."""
		super().__init__(coordinator, device_id, device_name, device, child_id, child_name)

		self._attr_has_entity_name = True
		self._attr_translation_key = "bedtime_active"
		self.entity_id = "binary_sensor." + slugify(f"{device_name} Bedtime Active")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_bedtime_active"

	@property
	def is_on(self) -> bool:
		"""Return True if device is currently in bedtime window."""
		time_data = self._get_device_time_data()
		if not time_data:
			return False

		return time_data.get("bedtime_active", False)

	@property
	def icon(self) -> str:
		"""Return the icon for the sensor."""
		return "mdi:sleep" if self.is_on else "mdi:sleep-off"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"device_id": self._device_id,
			"device_name": self._device_name,
			"child_id": self._child_id,
			"child_name": self._child_name,
		}
		time_data = self._get_device_time_data()
		if not time_data:
			return attributes

		bedtime_window = time_data.get("bedtime_window")
		if bedtime_window:
			start_ms = bedtime_window.get("start_ms")
			end_ms = bedtime_window.get("end_ms")
			if start_ms:
				try:
					attributes["bedtime_start"] = dt_util.as_local(dt_util.utc_from_timestamp(start_ms / 1000)).isoformat()
				except (ValueError, OSError):
					pass
			if end_ms:
				try:
					attributes["bedtime_end"] = dt_util.as_local(dt_util.utc_from_timestamp(end_ms / 1000)).isoformat()
				except (ValueError, OSError):
					pass

		return attributes


class SchoolTimeActiveBinarySensor(DeviceTimeBinarySensor):
	"""Binary sensor indicating if device is currently in school time window."""

	_attr_device_class = BinarySensorDeviceClass.RUNNING

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device_id: str,
		device_name: str,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the school time active sensor."""
		super().__init__(coordinator, device_id, device_name, device, child_id, child_name)

		self._attr_has_entity_name = True
		self._attr_translation_key = "school_time_active"
		self.entity_id = "binary_sensor." + slugify(f"{device_name} School Time Active")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_schooltime_active"

	@property
	def is_on(self) -> bool:
		"""Return True if device is currently in school time window."""
		time_data = self._get_device_time_data()
		if not time_data:
			return False

		return time_data.get("schooltime_active", False)

	@property
	def icon(self) -> str:
		"""Return the icon for the sensor."""
		return "mdi:school" if self.is_on else "mdi:school-outline"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"device_id": self._device_id,
			"device_name": self._device_name,
			"child_id": self._child_id,
			"child_name": self._child_name,
		}
		time_data = self._get_device_time_data()
		if not time_data:
			return attributes

		schooltime_window = time_data.get("schooltime_window")
		if schooltime_window:
			start_ms = schooltime_window.get("start_ms")
			end_ms = schooltime_window.get("end_ms")
			if start_ms:
				try:
					attributes["schooltime_start"] = dt_util.as_local(dt_util.utc_from_timestamp(start_ms / 1000)).isoformat()
				except (ValueError, OSError):
					pass
			if end_ms:
				try:
					attributes["schooltime_end"] = dt_util.as_local(dt_util.utc_from_timestamp(end_ms / 1000)).isoformat()
				except (ValueError, OSError):
					pass

		return attributes


class DailyLimitReachedBinarySensor(DeviceTimeBinarySensor):
	"""Binary sensor indicating if device has reached its daily time limit."""

	# No device_class = returns on/off (true/false) instead of OK/PROBLEM

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device_id: str,
		device_name: str,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the daily limit reached sensor."""
		super().__init__(coordinator, device_id, device_name, device, child_id, child_name)

		self._attr_has_entity_name = True
		self._attr_translation_key = "daily_limit_reached"
		self.entity_id = "binary_sensor." + slugify(f"{device_name} Daily Limit Reached")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_daily_limit_reached"

	@property
	def is_on(self) -> bool:
		"""Return True if device has reached or exceeded its daily limit (ignoring bonus)."""
		time_data = self._get_device_time_data()
		if not time_data:
			return False

		# Use daily_limit_remaining which ignores bonus time
		daily_limit_remaining = time_data.get("daily_limit_remaining")
		if daily_limit_remaining is None:
			return False

		return daily_limit_remaining <= 0

	@property
	def icon(self) -> str:
		"""Return the icon for the sensor."""
		return "mdi:timer-alert" if self.is_on else "mdi:timer-check"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"device_id": self._device_id,
			"device_name": self._device_name,
			"child_id": self._child_id,
			"child_name": self._child_name,
		}
		time_data = self._get_device_time_data()
		if not time_data:
			return attributes

		remaining_minutes = time_data.get("remaining_minutes")
		if remaining_minutes is not None:
			attributes["remaining_minutes"] = remaining_minutes

		return attributes


class DeviceSettingAllowedBinarySensor(DeviceTimeBinarySensor):
	"""Whether the child may change a sensitive setting of the device; on means allowed.

	The setting as Family Link holds it, not proof that the device enforces it.
	"""

	_attr_entity_category = EntityCategory.DIAGNOSTIC

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device_id: str,
		device_name: str,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
		setting: str,
	) -> None:
		"""Initialize the sensor of one setting."""
		super().__init__(coordinator, device_id, device_name, device, child_id, child_name)

		self._setting = setting
		self._attr_has_entity_name = True
		self._attr_translation_key = f"{setting}_allowed"
		self.entity_id = "binary_sensor." + slugify(f"{device_name} {setting} allowed")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_{setting}_allowed"

	def _restrictions(self) -> dict[str, Any] | None:
		"""The child's last answer, None when missing or too old to trust."""
		for child_data in (self.coordinator.data or {}).get("children_data", []):
			if child_data["child_id"] == self._child_id:
				answer = child_data.get("device_restrictions")
				if answer and time.time() - answer["read_at"] <= DEVICE_RESTRICTIONS_MAX_AGE:
					return answer
		return None

	def _device_settings(self) -> dict[str, int | None]:
		return ((self._restrictions() or {}).get("devices") or {}).get(self._device_id) or {}

	@property
	def available(self) -> bool:
		"""Return True while Google lists the setting for this device."""
		return self.coordinator.last_update_success and self._setting in self._device_settings()

	@property
	def is_on(self) -> bool | None:
		"""Return True when allowed (1), False when not (0), None for anything else."""
		return {1: True, 0: False}.get(self._device_settings().get(self._setting))

	@property
	def icon(self) -> str:
		"""Return the icon for the sensor."""
		return {True: "mdi:lock-open-alert", False: "mdi:lock"}.get(self.is_on, "mdi:lock-question")

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"device_id": self._device_id,
			"device_name": self._device_name,
			"child_id": self._child_id,
			"child_name": self._child_name,
			"raw_state": self._device_settings().get(self._setting),
		}
		if answer := self._restrictions():
			attributes["last_read"] = dt_util.as_local(dt_util.utc_from_timestamp(answer["read_at"])).isoformat()
		return attributes
