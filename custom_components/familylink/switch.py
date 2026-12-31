"""Switch platform for Google Family Link integration."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import (
	CONF_STRICT_MODE,
	DEFAULT_STRICT_MODE,
	ATTR_DEVICE_ID,
	ATTR_DEVICE_NAME,
	ATTR_DEVICE_TYPE,
	ATTR_LAST_SEEN,
	ATTR_LOCKED,
	CAP_ON_DEMAND_LOCK,
	DEVICE_LOCK_ACTION,
	DEVICE_UNLOCK_ACTION,
	DOMAIN,
	INTEGRATION_NAME,
	LOGGER_NAME,
)
from .permissions import async_check_entity_action
from .coordinator import FamilyLinkDataUpdateCoordinator
from .exceptions import SessionExpiredError
from .devices import async_prune_entities, device_is_listed, device_supports, ensure_child_device, via_child

_LOGGER = logging.getLogger(LOGGER_NAME)


async def async_setup_entry(
	hass: HomeAssistant,
	entry: ConfigEntry,
	async_add_entities: AddEntitiesCallback,
) -> None:
	"""Set up Family Link switch entities from a config entry."""
	coordinator = hass.data[DOMAIN][entry.entry_id]

	entities = []
	prune: list[str] = []

	# Create switch entities for each child and their devices
	for child_data in coordinator.data.get("children_data", []) if coordinator.data else []:
		child_id = child_data["child_id"]
		child_name = child_data["child_name"]
		ensure_child_device(hass, coordinator, entry.entry_id, child_id, child_name)

		_LOGGER.debug(f"Creating switches for {child_name}")

		# Create time limit control switches for this child
		entities.append(FamilyLinkBedtimeSwitch(coordinator, child_id, child_name))
		entities.append(FamilyLinkSchoolTimeSwitch(coordinator, child_id, child_name))
		entities.append(FamilyLinkDailyLimitSwitch(coordinator, child_id, child_name))
		entities.append(FamilyLinkDowntimeUnlimitedAppsSwitch(coordinator, child_id, child_name))
		entities.append(FamilyLinkSchoolTimeUnlimitedAppsSwitch(coordinator, child_id, child_name))
		entities.append(FamilyLinkStrictModeSwitch(coordinator, child_id, child_name))

		# Create a device lock switch only for devices that can be locked on
		# demand. A Google TV / Chromecast has no such capability, so its lock
		# switch previously posted a command the device just ignored (#173).
		for device in child_data.get("devices", []):
			switch = FamilyLinkDeviceSwitch(coordinator, device, child_id, child_name)
			if device_supports(device, CAP_ON_DEMAND_LOCK):
				entities.append(switch)
			else:
				prune.append(switch.unique_id)

	async_prune_entities(hass, "switch", prune)
	_LOGGER.debug(f"Created {len(entities)} total switch entities")
	async_add_entities(entities)


class FamilyLinkDeviceSwitch(CoordinatorEntity, SwitchEntity):
	"""Representation of a Family Link device as a smart switch that accounts for all restrictions."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		device: dict[str, Any],
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)

		self._device = device
		self._device_id = device["id"]
		self._child_id = child_id
		self._child_name = child_name
		self._attr_name = device.get("name", f"{child_name} Device {self._device_id}")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{self._device_id}"

	def _get_device_time_data(self) -> dict[str, Any] | None:
		"""Get time data for this device."""
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					devices_time_data = child_data.get("devices_time_data", {})
					return devices_time_data.get(self._device_id)
		return None

	def _get_current_device(self) -> dict[str, Any] | None:
		"""Get current device data."""
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					for device in child_data.get("devices", []):
						if device["id"] == self._device_id:
							return device
		return self._device

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
			name=self._attr_name,
			manufacturer="Google",
			model=self._device.get("model", "Family Link Device"),
			sw_version=self._device.get("version"),
			**via_child(self.coordinator, self._child_id),  # Link to parent (child's account device)
		)

	@property
	def is_on(self) -> bool | None:
		"""Return True if device is usable (not restricted), None when that cannot be told."""
		device = self._get_current_device()
		if not device:
			return True

		# If manually locked, always OFF
		if device.get("locked", False):
			return False

		# Google's applied limits could not be read for so long that the last ones
		# no longer stand in: unknown, not usable (it may be bedtime). The switch
		# stays available, so the device can still be locked
		if any(
			child.get("applied_limits_stale")
			for child in (self.coordinator.data or {}).get("children_data", [])
			if child.get("child_id") == self._child_id
		):
			return None

		# Get time restrictions
		time_data = self._get_device_time_data()
		if time_data:
			bedtime_active = time_data.get("bedtime_active", False)
			schooltime_active = time_data.get("schooltime_active", False)
			daily_limit_remaining = time_data.get("daily_limit_remaining", 1)
			bonus_active = time_data.get("bonus_minutes", 0) > 0

			# If bonus is active, device is usable regardless of other restrictions
			if bonus_active:
				return True

			# If restrictions active and no bonus, device is not usable (issue #176:
			# school time counts like bedtime)
			if bedtime_active or schooltime_active or daily_limit_remaining <= 0:
				return False

		# No restrictions, device is usable
		return True

	@property
	def available(self) -> bool:
		"""Return True if entity is available.

		Not once Google dropped the device, nor while its lock state is unknown
		(None): Google's applied limits were not read since this start, and the
		saved one may be lifted.
		"""
		device = self._get_current_device()
		return (
			self.coordinator.last_update_success
			and device_is_listed(self.coordinator.data, self._child_id, self._device_id)
			and not (device and device.get("locked", False) is None)
		)

	@property
	def icon(self) -> str:
		"""Return dynamic icon based on device state."""
		device = self._get_current_device()
		time_data = self._get_device_time_data()

		if device and device.get("locked", False):
			return "mdi:cellphone-lock"

		if time_data:
			bonus_active = time_data.get("bonus_minutes", 0) > 0
			bedtime_active = time_data.get("bedtime_active", False)
			daily_limit_remaining = time_data.get("daily_limit_remaining", 1)

			if bonus_active:
				return "mdi:timer-plus-outline"  # Bonus active
			if bedtime_active:
				return "mdi:cellphone-off"  # Bedtime
			if time_data.get("schooltime_active", False):
				return "mdi:school"  # School time
			if daily_limit_remaining <= 0:
				return "mdi:cellphone-remove"  # Daily limit reached

		return "mdi:cellphone"  # Normal/usable

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes including restriction info."""
		attributes = {
			ATTR_DEVICE_ID: self._device_id,
			ATTR_DEVICE_NAME: self._attr_name,
			"child_id": self._child_id,
			"child_name": self._child_name,
		}

		# Get device data
		device = self._get_current_device()
		if device:
			if "type" in device:
				attributes[ATTR_DEVICE_TYPE] = device["type"]
			if "last_activity" in device:
				attributes[ATTR_LAST_SEEN] = device["last_activity"]
			if "locked" in device:
				attributes[ATTR_LOCKED] = device["locked"]
			if "model" in device:
				attributes["model"] = device["model"]

		# Get time restrictions
		time_data = self._get_device_time_data()
		# False when Google's applied limits no longer list the device: its lock
		# and restrictions are then unknown, and the switch reads "usable"
		attributes["limits_reported"] = bool(time_data)
		if time_data:
			attributes["bedtime_active"] = time_data.get("bedtime_active", False)
			attributes["school_time_active"] = time_data.get("schooltime_active", False)
			attributes["daily_limit_reached"] = time_data.get("daily_limit_remaining", 1) <= 0
			attributes["bonus_active"] = time_data.get("bonus_minutes", 0) > 0
			attributes["bonus_minutes"] = time_data.get("bonus_minutes", 0)
			attributes["remaining_minutes"] = time_data.get("remaining_minutes", 0)
			# Raw Google override on the device: 1 lock, 7 lock with the allowed
			# apps reachable, 4 unlock, None when there is none (issue #175)
			attributes["lock_override_code"] = time_data.get("lock_override")

			# Add restriction reason
			if device and device.get("locked", False):
				attributes["restriction_reason"] = "manually_locked"
			elif time_data.get("bonus_minutes", 0) > 0:
				attributes["restriction_reason"] = "bonus_active"
			elif time_data.get("bedtime_active", False):
				attributes["restriction_reason"] = "bedtime_active"
			elif time_data.get("schooltime_active", False):
				attributes["restriction_reason"] = "school_time_active"
			elif time_data.get("daily_limit_remaining", 1) <= 0:
				attributes["restriction_reason"] = "daily_limit_reached"
			else:
				attributes["restriction_reason"] = "none"

		return attributes

	async def async_toggle(self, **kwargs: Any) -> None:
		"""Lock when the state is unknown: a toggle must not unlock a device that may be restricted."""
		if self.is_on is None:
			await self.async_turn_off()
		else:
			await super().async_toggle(**kwargs)

	async def _async_control(self, action: str) -> bool:
		"""Lock or unlock through the coordinator; an expired session is an error the parent can read."""
		try:
			return await self.coordinator.async_control_device(self._device_id, action, self._child_id)
		except SessionExpiredError as err:
			raise HomeAssistantError(f"Cannot {action} device {self._device_id}: {err}") from err

	async def async_turn_on(self) -> None:
		"""Unlock device (bypass restrictions without disabling bedtime/daily_limit)."""
		await async_check_entity_action(self)
		_LOGGER.info("Unlocking device %s for child %s (bypass restrictions)", self._device_id, self._child_name)

		# Note: coordinator.async_control_device already schedules a refresh on success
		success = await self._async_control(DEVICE_UNLOCK_ACTION)

		if not success:
			raise HomeAssistantError(f"Failed to unlock device {self._device_id}")
		else:
			_LOGGER.info("Successfully unlocked device %s", self._device_id)

	async def async_turn_off(self) -> None:
		"""Lock device (cancel bonus if active, then lock)."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot lock device: client not connected")
		_LOGGER.info("Locking device %s for child %s", self._device_id, self._child_name)

		# First, cancel any active bonus
		time_data = self._get_device_time_data()
		if time_data:
			override_id = time_data.get("bonus_override_id")
			if override_id:
				_LOGGER.info("Cancelling active bonus (override_id=%s) before locking", override_id)
				bonus_cancelled = await self.coordinator.client.async_cancel_time_bonus(
					override_id=override_id,
					account_id=self._child_id,
				)
				if bonus_cancelled:
					_LOGGER.info("Successfully cancelled bonus for device %s, waiting for API sync", self._device_id)
					await asyncio.sleep(1)
				else:
					_LOGGER.warning("Failed to cancel bonus for device %s, attempting lock anyway", self._device_id)

		# Then lock the device
		# Note: coordinator.async_control_device already schedules a refresh on success
		success = await self._async_control(DEVICE_LOCK_ACTION)

		if not success:
			raise HomeAssistantError(f"Failed to lock device {self._device_id}")
		else:
			_LOGGER.info("Successfully locked device %s", self._device_id)
			# A lock from HA ends any bonus given from HA: strict mode protects none any more
			self.coordinator.restore_ha_bonus(self._device_id, None)


class FamilyLinkBedtimeSwitch(CoordinatorEntity, SwitchEntity):
	"""Representation of bedtime (downtime) control as a switch."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)

		self._child_id = child_id
		self._child_name = child_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "bedtime"
		self.entity_id = "switch." + slugify(f"{child_name} Bedtime")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_bedtime"
		self._attr_entity_category = EntityCategory.CONFIG

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, self._child_id)},
			name=f"{self._child_name} (Family Link)",
			manufacturer="Google",
			model="Family Link Account",
		)

	@property
	def is_on(self) -> bool:
		"""Return True if bedtime is enabled for today.

		Reads the effective state from appliedTimeLimits rather than the
		weekly revision, so that daily overrides (issue #114) are honored.
		Falls back to the weekly revision if the today-effective field is
		not populated (e.g. first refresh before appliedTimeLimits returns).
		"""
		# Check for pending state first (takes precedence for 5 seconds after change)
		pending_state = self.coordinator.get_pending_time_limit_state(self._child_id, "bedtime")
		if pending_state is not None:
			return pending_state

		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					today = child_data.get("bedtime_enabled_today")
					if today is not None:
						return today
					weekly = child_data.get("bedtime_enabled")
					if weekly is not None:
						return weekly
		return False

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def icon(self) -> str:
		"""Return the icon for the switch."""
		return "mdi:sleep" if self.is_on else "mdi:sleep-off"

	async def async_turn_on(self) -> None:
		"""Enable bedtime."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot enable bedtime: client not connected")
		_LOGGER.debug("Enabling bedtime for child %s", self._child_name)

		# Set pending state immediately for instant UI feedback
		self.coordinator.set_pending_time_limit_state(self._child_id, "bedtime", True)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "bedtime", True)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "bedtime", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to enable bedtime for {self._child_name}")
		else:
			_LOGGER.info("Successfully enabled bedtime for %s", self._child_name)
			await self.coordinator.async_request_refresh()

	async def async_turn_off(self) -> None:
		"""Disable bedtime."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot disable bedtime: client not connected")
		_LOGGER.debug("Disabling bedtime for child %s", self._child_name)

		# Set pending state immediately for instant UI feedback
		self.coordinator.set_pending_time_limit_state(self._child_id, "bedtime", False)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "bedtime", False)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "bedtime", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to disable bedtime for {self._child_name}")
		else:
			_LOGGER.info("Successfully disabled bedtime for %s", self._child_name)
			await self.coordinator.async_request_refresh()


class FamilyLinkSchoolTimeSwitch(CoordinatorEntity, SwitchEntity):
	"""Representation of school time (evening limit) control as a switch."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)

		self._child_id = child_id
		self._child_name = child_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "school_time"
		self.entity_id = "switch." + slugify(f"{child_name} School Time")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_school_time"
		self._attr_entity_category = EntityCategory.CONFIG

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, self._child_id)},
			name=f"{self._child_name} (Family Link)",
			manufacturer="Google",
			model="Family Link Account",
		)

	@property
	def is_on(self) -> bool:
		"""Return True if school time is enabled for today.

		Reads the effective state from appliedTimeLimits rather than the
		weekly revision, so that daily overrides (issue #114) are honored.
		Falls back to the weekly revision if the today-effective field is
		not populated.
		"""
		# Check for pending state first (takes precedence for 5 seconds after change)
		pending_state = self.coordinator.get_pending_time_limit_state(self._child_id, "school_time")
		if pending_state is not None:
			return pending_state

		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					today = child_data.get("school_time_enabled_today")
					if today is not None:
						return today
					weekly = child_data.get("school_time_enabled")
					if weekly is not None:
						return weekly
		return False

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Expose why the switch is in its current state (issue #140).

		`school_time_scheduled_today` says a school time window exists in the
		weekly policy for today; `school_time_enabled` is the weekly toggle.
		The switch itself shows the today-effective state, which a "today only"
		override can flip away from both, so surfacing the three side by side
		makes an apparent desync self-explanatory.
		"""
		attributes: dict[str, Any] = {}
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					attributes["school_time_enabled_weekly"] = child_data.get(
						"school_time_enabled"
					)
					attributes["school_time_scheduled_today"] = child_data.get(
						"school_time_scheduled_today"
					)
					break
		return attributes

	@property
	def icon(self) -> str:
		"""Return the icon for the switch."""
		return "mdi:school" if self.is_on else "mdi:school-outline"

	async def async_turn_on(self) -> None:
		"""Enable school time."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot enable school time: client not connected")
		_LOGGER.debug("Enabling school time for child %s", self._child_name)

		self.coordinator.set_pending_time_limit_state(self._child_id, "school_time", True)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "school_time", True)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "school_time", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to enable school time for {self._child_name}")
		else:
			_LOGGER.info("Successfully enabled school time for %s", self._child_name)
			await self.coordinator.async_request_refresh()

	async def async_turn_off(self) -> None:
		"""Disable school time."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot disable school time: client not connected")
		_LOGGER.debug("Disabling school time for child %s", self._child_name)

		self.coordinator.set_pending_time_limit_state(self._child_id, "school_time", False)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "school_time", False)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "school_time", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to disable school time for {self._child_name}")
		else:
			_LOGGER.info("Successfully disabled school time for %s", self._child_name)
			await self.coordinator.async_request_refresh()


class FamilyLinkDailyLimitSwitch(CoordinatorEntity, SwitchEntity):
	"""Representation of daily limit control as a switch."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)

		self._child_id = child_id
		self._child_name = child_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "daily_limit"
		self.entity_id = "switch." + slugify(f"{child_name} Daily Limit")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_daily_limit"
		self._attr_entity_category = EntityCategory.CONFIG

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, self._child_id)},
			name=f"{self._child_name} (Family Link)",
			manufacturer="Google",
			model="Family Link Account",
		)

	@property
	def is_on(self) -> bool:
		"""Return True if daily limit is enabled."""
		# Check for pending state first (takes precedence for 5 seconds after change)
		pending_state = self.coordinator.get_pending_time_limit_state(self._child_id, "daily_limit")
		if pending_state is not None:
			return pending_state

		# Otherwise use actual state from API (read from time limit configuration)
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					daily_limit_enabled = child_data.get("daily_limit_enabled")
					if daily_limit_enabled is not None:
						return daily_limit_enabled
		# Default to False if unknown
		return False

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def icon(self) -> str:
		"""Return the icon for the switch."""
		return "mdi:timer" if self.is_on else "mdi:timer-off"

	async def async_turn_on(self) -> None:
		"""Enable daily limit."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot enable daily limit: client not connected")
		_LOGGER.debug("Enabling daily limit for child %s", self._child_name)

		self.coordinator.set_pending_time_limit_state(self._child_id, "daily_limit", True)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "daily_limit", True)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "daily_limit", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to enable daily limit for {self._child_name}")
		else:
			_LOGGER.info("Successfully enabled daily limit for %s", self._child_name)
			await self.coordinator.async_request_refresh()

	async def async_turn_off(self) -> None:
		"""Disable daily limit."""
		await async_check_entity_action(self)
		if self.coordinator.client is None:
			raise HomeAssistantError("Cannot disable daily limit: client not connected")
		_LOGGER.debug("Disabling daily limit for child %s", self._child_name)

		self.coordinator.set_pending_time_limit_state(self._child_id, "daily_limit", False)
		self.async_write_ha_state()

		success = await self.coordinator.async_set_policy(self._child_id, "daily_limit", False)

		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, "daily_limit", None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to disable daily limit for {self._child_name}")
		else:
			_LOGGER.info("Successfully disabled daily limit for %s", self._child_name)
			await self.coordinator.async_request_refresh()


class FamilyLinkDowntimeUnlimitedAppsSwitch(CoordinatorEntity, SwitchEntity):
	"""The "Allow apps with unlimited time during downtime" setting of a child.

	ON: the apps set to unlimited time in Family Link stay usable during
	downtime. OFF: they are blocked during downtime too. The setting belongs to
	the child, so it applies to every device of that child. The state is
	unknown when Google does not report the setting.
	"""

	_attr_has_entity_name = True
	_attr_entity_category = EntityCategory.CONFIG
	_attr_translation_key = "downtime_unlimited_apps"
	_period = "downtime"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)
		self._child_id = child_id
		self._child_name = child_name
		self._attr_has_entity_name = True
		self.entity_id = "switch." + slugify(f"{child_name} (Family Link) Unlimited apps during {self._period}")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{self._attr_translation_key}"

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, self._child_id)},
			name=f"{self._child_name} (Family Link)",
			manufacturer="Google",
			model="Family Link Account",
		)

	@property
	def is_on(self) -> bool | None:
		"""Return True when the apps with unlimited time stay usable."""
		pending_state = self.coordinator.get_pending_time_limit_state(self._child_id, self._attr_translation_key)
		if pending_state is not None:
			return pending_state

		for child_data in (self.coordinator.data or {}).get("children_data", []):
			if child_data.get("child_id") == self._child_id:
				return child_data.get(self._attr_translation_key)
		return None

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def icon(self) -> str:
		"""Return the icon for the switch."""
		return "mdi:cellphone-off" if self.is_on is False else "mdi:apps"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Child the setting belongs to."""
		return {"child_id": self._child_id, "child_name": self._child_name}

	async def _async_write(self, allow: bool) -> bool:
		"""Send the setting to Google."""
		return await self.coordinator.client.async_set_downtime_unlimited_apps(
			allow=allow, account_id=self._child_id
		)

	async def _async_set(self, allow: bool) -> None:
		"""Write the setting, showing the new state until the next refresh."""
		if self.coordinator.client is None:
			raise HomeAssistantError(f"Cannot change unlimited apps during {self._period}: client not connected")

		self.coordinator.set_pending_time_limit_state(self._child_id, self._attr_translation_key, allow)
		self.async_write_ha_state()

		success = await self._async_write(allow)
		if not success:
			self.coordinator.set_pending_time_limit_state(self._child_id, self._attr_translation_key, None)
			self.async_write_ha_state()
			raise HomeAssistantError(f"Failed to change unlimited apps during {self._period} for {self._child_name}")
		else:
			_LOGGER.info(
				"Unlimited apps during %s %s for %s",
				self._period, "allowed" if allow else "blocked", self._child_name,
			)
			await self.coordinator.async_request_refresh()

	async def async_turn_on(self) -> None:
		"""Allow the apps with unlimited time."""
		await async_check_entity_action(self)
		await self._async_set(True)

	async def async_turn_off(self) -> None:
		"""Block the apps with unlimited time too."""
		await async_check_entity_action(self)
		await self._async_set(False)


class FamilyLinkSchoolTimeUnlimitedAppsSwitch(FamilyLinkDowntimeUnlimitedAppsSwitch):
	"""The same setting for school time, separate from the downtime one (#298)."""

	_attr_translation_key = "school_time_unlimited_apps"
	_period = "school time"

	async def _async_write(self, allow: bool) -> bool:
		"""Send the setting to Google."""
		return await self.coordinator.client.async_set_school_time_unlimited_apps(
			allow=allow, account_id=self._child_id
		)


class FamilyLinkStrictModeSwitch(CoordinatorEntity, SwitchEntity, RestoreEntity):
	"""Per-child switch for strict mode.

	When on, the coordinator reverts, after every refresh, the restriction
	changes made from the Family Link side (bonus, unlock without time left,
	bedtime or daily limit switched off), according to the rules chosen in
	the integration options. The state survives restarts; the option only
	provides the initial value.
	"""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the switch."""
		super().__init__(coordinator)
		self._child_id = child_id
		self._child_name = child_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "strict_mode"
		self.entity_id = "switch." + slugify(f"{child_name} (Family Link) Strict mode")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_strict_mode"
		self._attr_entity_category = EntityCategory.CONFIG

	async def async_added_to_hass(self) -> None:
		"""The last state when the option did not change since, else the option.

		The option mirrors the switches only while every child is in the same
		state: with one child strict and the other not, the option alone would
		put both in the same state at every restart. A changed option (options
		screen) still wins: the option in force is kept with the state. The
		state the integration wrote when the switch was last set comes first:
		Home Assistant's own copy can be 15 minutes old after a crash.
		"""
		await super().async_added_to_hass()
		enabled = self.coordinator.strict_mode_default
		saved = self.coordinator.saved_strict_mode(self._child_id)
		last_state = await self.async_get_last_state()
		last_extra = await self.async_get_last_extra_data()
		if saved is not None:
			enabled = saved
		elif (
			last_state is not None
			and last_state.state in (STATE_ON, STATE_OFF)
			and last_extra is not None
			and last_extra.as_dict().get("option") == enabled
		):
			enabled = last_state.state == STATE_ON
		self.coordinator.set_strict_mode(self._child_id, enabled, enforce_now=False)

	@property
	def extra_restore_state_data(self) -> RestoredExtraData:
		"""The option in force alongside the state, to tell a changed option at the next start."""
		return RestoredExtraData({"option": self.coordinator.strict_mode_default})

	def _write_option(self) -> None:
		"""Mirror the switches into the option: all on -> on, all off -> off, mixed -> unchanged."""
		entry = self.coordinator.entry
		states = [
			self.coordinator.is_strict_mode_enabled(child_data["child_id"])
			for child_data in (self.coordinator.data or {}).get("children_data", [])
			if child_data.get("child_id")
		]
		if not states or len(set(states)) != 1:
			return
		wanted = states[0]
		current = entry.options.get(CONF_STRICT_MODE, entry.data.get(CONF_STRICT_MODE, DEFAULT_STRICT_MODE))
		if bool(current) != wanted:
			self.hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_STRICT_MODE: wanted})

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, self._child_id)},
			name=f"{self._child_name} (Family Link)",
			manufacturer="Google",
			model="Family Link Account",
		)

	@property
	def is_on(self) -> bool:
		"""Return True if strict mode is enforced for this child."""
		return self.coordinator.is_strict_mode_enabled(self._child_id)

	@property
	def icon(self) -> str:
		"""Return the icon for the switch."""
		return "mdi:shield-lock" if self.is_on else "mdi:shield-off-outline"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Rules in force and the last corrective action taken."""
		attributes: dict[str, Any] = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"rules": sorted(self.coordinator.strict_rules),
		}
		attributes.update(self.coordinator.strict_mode_status.get(self._child_id, {"actions_count": 0}))
		intents = self.coordinator.strict_intents_today(self._child_id)
		attributes["ha_decisions_today"] = intents["policies"]
		attributes["ha_device_decisions_today"] = intents["devices"]
		attributes["ha_reference_values"] = intents.get("values", {})
		return attributes

	async def async_turn_on(self) -> None:
		"""Enable strict mode: an enforcement pass runs immediately."""
		await async_check_entity_action(self)
		self.coordinator.set_strict_mode(self._child_id, True)
		self.async_write_ha_state()
		self._write_option()

	async def async_turn_off(self) -> None:
		"""Disable strict mode."""
		await async_check_entity_action(self)
		self.coordinator.set_strict_mode(self._child_id, False)
		self.async_write_ha_state()
		self._write_option()
