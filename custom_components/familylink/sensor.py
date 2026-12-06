"""Sensor platform for Google Family Link integration."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .const import (
    CAP_APP_ACTIVITY,
    CAP_BATTERY_REPORTING,
    CAPS_BONUS,
    CAPS_TIME_LIMIT,
    CONF_ENABLE_LOCATION_TRACKING,
    DOMAIN,
    LOGGER_NAME,
)
from .client.api import FamilyLinkClient
from .app_pause import pause_intact
from .coordinator import FamilyLinkDataUpdateCoordinator
from .devices import (
    account_model,
    async_prune_entities,
    device_model,
    device_supports,
    ensure_child_device,
    is_polish,
    via_child,
)
from .schedules import WINDOW_BEDTIME, describe_time_at, next_scheduled_window

_LOGGER = logging.getLogger(LOGGER_NAME)


class ChildDataMixin:
    """Mixin to provide child-specific data access."""

    def __init__(self, *args, child_id: str, child_name: str, **kwargs):
        """Initialize with child information."""
        self._child_id = child_id
        self._child_name = child_name
        super().__init__(*args, **kwargs)

    def _get_child_data(self) -> dict[str, Any] | None:
        """Get data for this specific child."""
        if not self.coordinator.data or "children_data" not in self.coordinator.data:
            return None

        for child_data in self.coordinator.data["children_data"]:
            if child_data["child_id"] == self._child_id:
                return child_data

        return None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this child."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._child_id)},
            name=f"{self._child_name} (Family Link)",
            manufacturer="Google",
            model=account_model(self.coordinator.hass),
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Family Link sensor entities from a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    prune: list[str] = []

    # Check if data is available (should be after async_config_entry_first_refresh)
    if not coordinator.data or "children_data" not in coordinator.data:
        _LOGGER.error(
            "No children data in coordinator after first refresh — "
            "sensors will NOT be created. "
            "coordinator.data keys: %s",
            list(coordinator.data.keys()) if coordinator.data else None,
        )
        return

    # Create sensor entities for each child and their devices
    for child_data in coordinator.data.get("children_data", []):
        child_id = child_data["child_id"]
        child_name = child_data["child_name"]
        ensure_child_device(hass, coordinator, entry.entry_id, child_id, child_name)

        _LOGGER.debug(f"Creating sensors for {child_name}")

        # Original sensors (apps, screen time, etc.)
        entities.append(FamilyLinkScreenTimeSensor(coordinator, "total", child_id, child_name))
        entities.append(FamilyLinkScreenTimeFormattedSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkAppCountSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkBlockedAppsSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkWebsitesSensor(coordinator, child_id, child_name, "blocked"))
        entities.append(FamilyLinkWebsitesSensor(coordinator, child_id, child_name, "approved"))
        entities.append(FamilyLinkPlaySettingSensor(coordinator, child_id, child_name, "approval"))
        entities.append(FamilyLinkPlaySettingSensor(coordinator, child_id, child_name, "apps_rating"))
        entities.append(FamilyLinkAppsWithLimitsSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkAppsWithoutLimitsSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkAlwaysAllowedAppsSensor(coordinator, child_id, child_name))

        # Top apps sensors (top 10)
        for i in range(1, 11):
            entities.append(FamilyLinkTopAppSensor(coordinator, i, child_id, child_name))

        # Device sensors
        entities.append(FamilyLinkDeviceCountSensor(coordinator, child_id, child_name))
        entities.append(FamilyLinkChildInfoSensor(coordinator, child_id, child_name))

        # Battery sensor (only if location tracking is enabled, as battery comes from location data)
        if entry.options.get(CONF_ENABLE_LOCATION_TRACKING, entry.data.get(CONF_ENABLE_LOCATION_TRACKING, False)):
            entities.append(FamilyLinkBatteryLevelSensor(coordinator, child_id, child_name))

        # Create device sensors for each device. The screen-time sensors are
        # fed by the per-device time-limit block, which Google only fills in
        # for devices that enforce screen-time rules; a Google TV / Chromecast
        # has none, so those sensors stayed unknown for it (#173). Daily screen
        # time comes from app-activity reporting and is kept for any device.
        for device in child_data.get("devices", []):
            device_id = device["id"]
            device_name = device.get("name", "Unknown Device")

            candidates = (
                (ScreenTimeRemainingSensor(coordinator, child_id, child_name, device_id, device_name), CAPS_TIME_LIMIT),
                (NextRestrictionSensor(coordinator, child_id, child_name, device_id, device_name), CAPS_TIME_LIMIT),
                (DailyLimitDeviceSensor(coordinator, child_id, child_name, device_id, device_name), CAPS_TIME_LIMIT),
                (ActiveBonusSensor(coordinator, child_id, child_name, device_id, device_name), CAPS_BONUS),
                (FamilyLinkDeviceDailyScreenTimeSensor(coordinator, child_id, child_name, device_id, device_name), (CAP_APP_ACTIVITY,)),
                (FamilyLinkDeviceBatterySensor(coordinator, child_id, child_name, device_id, device_name), (CAP_BATTERY_REPORTING,)),
            )
            for entity, caps in candidates:
                if device_supports(device, *caps):
                    entities.append(entity)
                else:
                    prune.append(entity.unique_id)

    async_prune_entities(hass, "sensor", prune)
    _LOGGER.debug(f"Created {len(entities)} total sensor entities")
    async_add_entities(entities, update_before_add=True)


class FamilyLinkDeviceDailyScreenTimeSensor(CoordinatorEntity, SensorEntity):
    """Sensor for individual device daily screen time."""

    _attr_icon = "mdi:cellphone-clock"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_device_class = SensorDeviceClass.DURATION
    # Resets to 0 at midnight: TOTAL without last_reset read the reset as a negative change
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
        device_id: str,
        device_name: str,
    ) -> None:
        """Initialize the device screen time sensor."""
        super().__init__(coordinator)
        self._child_id = child_id
        self._child_name = child_name
        self._device_id = device_id
        self._device_name = device_name
        self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_daily_screen_time"
        self._attr_has_entity_name = True
        self._attr_translation_key = "device_daily_screen_time"
        self.entity_id = "sensor." + slugify(f"{device_name} Daily Screen Time")

    @property
    def device_info(self) -> DeviceInfo:
        """Link this sensor to the child device."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
            name=self._device_name,
            manufacturer="Google",
            model=device_model(self.coordinator.hass),
            **via_child(self.coordinator, self._child_id),
        )

    def _get_device_screen_time_data(self) -> dict[str, Any] | None:
        """Get screen time data for this specific device."""
        if not self.coordinator.data or "children_data" not in self.coordinator.data:
            return None
        for child_data in self.coordinator.data["children_data"]:
            if child_data.get("child_id") == self._child_id:
                screen_time = child_data.get("screen_time", {})
                device_st = screen_time.get("device_screen_time", {})
                return device_st.get(self._device_id)
        return None

    @property
    def native_value(self) -> float | None:
        """Return total screen time in minutes for this device."""
        dev_data = self._get_device_screen_time_data()
        if dev_data is None:
            # Missing data (e.g. transient API failure) is unknown, not a confident zero.
            return None
        return dev_data.get("minutes", 0.0)

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return detailed device screen time attributes."""
        attributes = {
            "child_id": self._child_id,
            "child_name": self._child_name,
            "device_id": self._device_id,
            "device_name": self._device_name,
        }

        # Surface Google's per-device capability list so it is visible why the
        # time-limit sensors, lock switch, ring and bonus buttons exist on some
        # devices but not others (e.g. a Google TV / Chromecast — #173).
        if self.coordinator.data and "children_data" in self.coordinator.data:
            for c in self.coordinator.data["children_data"]:
                if c.get("child_id") == self._child_id:
                    for dev in c.get("devices", []):
                        if dev.get("id") == self._device_id:
                            attributes["capabilities"] = dev.get("capabilities", [])
                            break
                    break

        dev_data = self._get_device_screen_time_data()
        if dev_data is None:
            return attributes

        attributes.update({
            "total_seconds": dev_data.get("total_seconds", 0.0),
            "formatted_time": dev_data.get("formatted", "00:00:00"),
            "minutes": dev_data.get("minutes", 0.0),
            "hours": dev_data.get("hours", 0),
        })

        # Build apps list for this device
        app_breakdown = dev_data.get("app_breakdown", {})
        if app_breakdown:
            child_data = None
            if self.coordinator.data and "children_data" in self.coordinator.data:
                for c in self.coordinator.data["children_data"]:
                    if c.get("child_id") == self._child_id:
                        child_data = c
                        break

            app_names: dict[str, str] = {}
            if child_data:
                for app in child_data.get("apps", []):
                    pkg = app.get("packageName", "")
                    if pkg:
                        app_names[pkg] = app.get("title", pkg)

            sorted_apps = sorted(app_breakdown.items(), key=lambda x: x[1], reverse=True)
            apps_list = []
            for pkg, secs in sorted_apps:
                h = int(secs // 3600)
                m = int((secs % 3600) // 60)
                s = int(secs % 60)
                apps_list.append({
                    "name": app_names.get(pkg, pkg),
                    "package": pkg,
                    "time": f"{h:02d}:{m:02d}:{s:02d}",
                    "minutes": round(secs / 60, 1),
                })
            truncated_apps, was_truncated = _truncate_app_list(apps_list, attributes)
            attributes["apps"] = truncated_apps
            if was_truncated:
                attributes["truncated"] = True
        else:
            attributes["apps"] = []

        return attributes


class ScreenTimeRemainingSensor(CoordinatorEntity, SensorEntity):
    """Sensor showing remaining screen time for a device."""

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
        device_id: str,
        device_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)

        self._child_id = child_id
        self._child_name = child_name
        self._device_id = device_id
        self._device_name = device_name
        self._attr_has_entity_name = True
        self._attr_translation_key = "device_screen_time_remaining"
        self.entity_id = "sensor." + slugify(f"{device_name} Screen Time Remaining")
        self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_screen_time_remaining"
        self._attr_icon = "mdi:clock-time-four-outline"
        self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
        self._attr_device_class = SensorDeviceClass.DURATION
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
            name=self._device_name,
            manufacturer="Google",
            model=device_model(self.coordinator.hass),
            **via_child(self.coordinator, self._child_id),
        )

    @property
    def native_value(self) -> int | None:
        """Return remaining screen time in minutes."""
        if self.coordinator.data and "children_data" in self.coordinator.data:
            for child_data in self.coordinator.data["children_data"]:
                if child_data["child_id"] == self._child_id:
                    devices_time_data = child_data.get("devices_time_data", {})

                    _LOGGER.debug(
                        f"ScreenTimeRemaining for device '{self._device_id}': "
                        f"devices_time_data keys = {list(devices_time_data.keys())}"
                    )

                    if self._device_id in devices_time_data:
                        time_data = devices_time_data[self._device_id]
                        # No daily limit and no bonus: there is no allowance to count
                        # down, so the state is unknown rather than a misleading 0.
                        if not time_data.get("daily_limit_enabled") and not time_data.get("bonus_minutes"):
                            return None
                        remaining = time_data.get("remaining_minutes", 0)
                        _LOGGER.debug(
                            f"Found data for {self._device_id}: remaining={remaining}, "
                            f"total={time_data.get('total_allowed_minutes')}, used={time_data.get('used_minutes')}"
                        )
                        return remaining
                    else:
                        _LOGGER.debug(
                            f"Device ID '{self._device_id}' not found in devices_time_data "
                            f"(available: {list(devices_time_data.keys())})"
                        )

        return None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attributes = {
            "child_id": self._child_id,
            "child_name": self._child_name,
            "device_id": self._device_id,
            "device_name": self._device_name,
        }

        if self.coordinator.data and "children_data" in self.coordinator.data:
            for child_data in self.coordinator.data["children_data"]:
                if child_data["child_id"] == self._child_id:
                    devices_time_data = child_data.get("devices_time_data", {})

                    if self._device_id in devices_time_data:
                        time_data = devices_time_data[self._device_id]

                        attributes["total_allowed_minutes"] = time_data.get("total_allowed_minutes", 0)
                        attributes["used_minutes"] = time_data.get("used_minutes", 0)
                        attributes["daily_limit_enabled"] = time_data.get("daily_limit_enabled", False)
                        attributes["daily_limit_minutes"] = time_data.get("daily_limit_minutes", 0)

                        # Calculate percentage used
                        total = time_data.get("total_allowed_minutes", 0)
                        used = time_data.get("used_minutes", 0)
                        if total > 0:
                            attributes["percentage_used"] = round((used / total) * 100, 1)
                        else:
                            attributes["percentage_used"] = 0

        return attributes


class NextRestrictionSensor(CoordinatorEntity, SensorEntity):
    """Sensor showing the next upcoming time restriction."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # The countdown changes every minute: kept out of the recorder (#230)
    _unrecorded_attributes = frozenset({"minutes_until"})

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
        device_id: str,
        device_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)

        self._child_id = child_id
        self._child_name = child_name
        self._device_id = device_id
        self._device_name = device_name
        self._attr_has_entity_name = True
        self._attr_translation_key = "device_next_restriction"
        self.entity_id = "sensor." + slugify(f"{device_name} Next Restriction")
        self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_next_restriction"
        self._attr_icon = "mdi:clock-alert-outline"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
            name=self._device_name,
            manufacturer="Google",
            model=device_model(self.coordinator.hass),
            **via_child(self.coordinator, self._child_id),
        )

    def _next_scheduled_window(self, child_data: dict[str, Any]):
        """Earliest bedtime / school time window from tomorrow on, from the weekly schedule."""
        return next_scheduled_window(
            dt_util.now(),
            child_data.get("bedtime_schedule"),
            child_data.get("school_time_schedule"),
            child_data.get("bedtime_enabled"),
            child_data.get("school_time_enabled"),
        )

    def _child_data(self) -> dict[str, Any] | None:
        for child_data in (self.coordinator.data or {}).get("children_data", []):
            if child_data["child_id"] == self._child_id:
                return child_data
        return None

    def _next_restriction(self, *, polish: bool = False) -> tuple[str, str | None, datetime | None] | None:
        """(state, restriction type, moment it starts or ends), None without data.

        The state names a fixed time, not a countdown: it only changes when the
        next restriction does, so the recorder no longer gets a row a minute
        (#230). The countdown is the unrecorded minutes_until attribute.
        """
        child_data = self._child_data()
        if not child_data:
            return None
        time_data = (child_data.get("devices_time_data") or {}).get(self._device_id)
        if time_data is None:
            return None
        now = dt_util.now()

        def _moment(window: dict[str, Any] | None, key: str) -> datetime | None:
            value = (window or {}).get(key)
            return datetime.fromtimestamp(value / 1000, tz=now.tzinfo) if value else None

        bedtime = "Pora snu" if polish else "Bedtime"
        school_time = "Zajęcia szkolne" if polish else "School time"
        ending = "koniec" if polish else "ends"
        for label, kind, active_key, window_key in (
            (bedtime, "bedtime", "bedtime_active", "bedtime_window"),
            (school_time, "school_time", "schooltime_active", "schooltime_window"),
        ):
            end = _moment(time_data.get(window_key), "end_ms")
            if time_data.get(active_key) and end:
                return f"{label} ({ending} {describe_time_at(end, now, polish=polish)})", kind, end
        for label, kind, window_key in (
            (bedtime, "bedtime", "bedtime_window"),
            (school_time, "school_time", "schooltime_window"),
        ):
            start = _moment(time_data.get(window_key), "start_ms")
            if start and start > now:
                return f"{label} {describe_time_at(start, now, polish=polish)}", kind, start

        remaining = time_data.get("remaining_minutes", 0)
        if time_data.get("daily_limit_enabled") and 0 < remaining <= 30:
            label = "Dzienny limit wkrótce się skończy" if polish else "Daily limit soon reached"
            return label, "daily_limit", now + timedelta(minutes=remaining)

        # Nothing left today: announce the next window of the weekly schedule
        # (tomorrow's bedtime, Monday's school time) instead of "No restrictions"
        upcoming = self._next_scheduled_window(child_data)
        if upcoming:
            window_type, start_dt, _ = upcoming
            when = describe_time_at(start_dt, now, polish=polish)
            if window_type == WINDOW_BEDTIME:
                return f"{bedtime} {when}", "bedtime", start_dt
            return f"{school_time} {when}", "school_time", start_dt
        return ("Brak ograniczeń" if polish else "No restrictions"), None, None

    @property
    def native_value(self) -> str | None:
        """Return description of next restriction."""
        upcoming = self._next_restriction()
        return upcoming[0] if upcoming else None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attributes = {
            "child_id": self._child_id,
            "child_name": self._child_name,
            "device_id": self._device_id,
            "device_name": self._device_name,
        }

        if self.coordinator.data and "children_data" in self.coordinator.data:
            for child_data in self.coordinator.data["children_data"]:
                if child_data["child_id"] == self._child_id:
                    devices_time_data = child_data.get("devices_time_data", {})

                    if self._device_id in devices_time_data:
                        time_data = devices_time_data[self._device_id]

                        attributes["bedtime_active"] = time_data.get("bedtime_active", False)
                        attributes["schooltime_active"] = time_data.get("schooltime_active", False)

                        polish = is_polish(self.coordinator.hass)
                        upcoming_restriction = self._next_restriction(polish=polish)
                        if upcoming_restriction:
                            text, kind, moment = upcoming_restriction
                            if polish:
                                attributes["restriction_description"] = text
                            attributes["restriction_type"] = kind
                            attributes["minutes_until"] = (
                                max(0, int((moment - dt_util.now()).total_seconds() // 60)) if moment else None
                            )

                        upcoming = self._next_scheduled_window(child_data)
                        if upcoming:
                            window_type, start_dt, end_dt = upcoming
                            attributes["next_scheduled_type"] = "bedtime" if window_type == WINDOW_BEDTIME else "school_time"
                            attributes["next_scheduled_start"] = start_dt.isoformat()
                            attributes["next_scheduled_end"] = end_dt.isoformat()

                        # Add window details if available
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


class FamilyLinkScreenTimeSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for daily screen time in minutes."""

	_attr_device_class = SensorDeviceClass.DURATION
	# Resets to 0 at midnight: TOTAL without last_reset read the reset as a negative change
	_attr_state_class = SensorStateClass.TOTAL_INCREASING
	_attr_native_unit_of_measurement = UnitOfTime.MINUTES
	_attr_icon = "mdi:timer-outline"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		sensor_type: str,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)

		self._sensor_type = sensor_type
		self._attr_has_entity_name = True
		self._attr_translation_key = "screen_time"
		self.entity_id = "sensor." + slugify(f"{child_name} Daily Screen Time")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_screen_time_{sensor_type}"

	@property
	def native_value(self) -> float | None:
		"""Return the state of the sensor in minutes."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return None

		screen_time = child_data["screen_time"]
		if not screen_time:
			return None

		# Convert seconds to minutes (rounded to 1 decimal place)
		total_seconds = screen_time.get("total_seconds", 0)
		return round(total_seconds / 60, 1)

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "screen_time" in child_data
			and child_data["screen_time"] is not None
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return {}

		screen_time = child_data["screen_time"]
		if not screen_time:
			return {}

		attributes = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"total_seconds": screen_time.get("total_seconds", 0),
			"formatted_time": screen_time.get("formatted", "00:00:00"),
			"hours": screen_time.get("hours", 0),
			"minutes": screen_time.get("minutes", 0),
			"seconds": screen_time.get("seconds", 0),
			"date": str(screen_time.get("date", datetime.now().date())),
			"app_count": len(screen_time.get("app_breakdown", {})),
		}

		# Add per-device screen time breakdown
		device_screen_time = screen_time.get("device_screen_time", {})
		if device_screen_time:
			# Keyed by device id: friendly names are not unique.
			attributes["by_device"] = {
				did: {
					"name": dinfo["name"],
					"minutes": dinfo["minutes"],
					"seconds": dinfo["total_seconds"],
					"formatted": dinfo["formatted"],
				}
				for did, dinfo in device_screen_time.items()
			}

		# Add all apps by usage (dynamically truncated to fit HA's 16KB limit)
		app_breakdown = screen_time.get("app_breakdown", {})
		if app_breakdown:
			# Build package-to-name lookup from apps data
			app_names: dict[str, str] = {}
			for app in child_data.get("apps", []):
				pkg = app.get("packageName", "")
				if pkg:
					app_names[pkg] = app.get("title", pkg)

			sorted_apps = sorted(
				app_breakdown.items(),
				key=lambda x: x[1],
				reverse=True
			)

			app_list = []
			for package, seconds in sorted_apps:
				hours = int(seconds // 3600)
				mins = int((seconds % 3600) // 60)
				secs = int(seconds % 60)
				app_list.append({
					"name": app_names.get(package, package),
					"package": package,
					"time": f"{hours:02d}:{mins:02d}:{secs:02d}",
					"minutes": round(seconds / 60, 1),
				})

			truncated_apps, was_truncated = _truncate_app_list(app_list, attributes)
			attributes["apps"] = truncated_apps
			if was_truncated:
				attributes["truncated"] = True

		return attributes


class FamilyLinkScreenTimeFormattedSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for daily screen time in formatted HH:MM:SS."""

	_attr_icon = "mdi:clock-time-eight-outline"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)

		self._attr_has_entity_name = True
		self._attr_translation_key = "screen_time_formatted"
		self.entity_id = "sensor." + slugify(f"{child_name} Screen Time Formatted")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_screen_time_formatted"

	@property
	def native_value(self) -> str | None:
		"""Return the state of the sensor as formatted time."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return None

		screen_time = child_data["screen_time"]
		if not screen_time:
			return None

		return screen_time.get("formatted", "00:00:00")

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "screen_time" in child_data
			and child_data["screen_time"] is not None
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return {}

		screen_time = child_data["screen_time"]
		if not screen_time:
			return {}

		return {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"total_seconds": screen_time.get("total_seconds", 0),
			"total_minutes": round(screen_time.get("total_seconds", 0) / 60, 1),
			"hours": screen_time.get("hours", 0),
			"minutes": screen_time.get("minutes", 0),
			"seconds": screen_time.get("seconds", 0),
			"date": str(screen_time.get("date", datetime.now().date())),
		}


class FamilyLinkAppCountSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for total number of installed apps."""

	_attr_icon = "mdi:apps"
	_attr_state_class = SensorStateClass.MEASUREMENT

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "installed_apps"
		self.entity_id = "sensor." + slugify(f"{child_name} Installed Apps")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_app_count"

	@property
	def native_value(self) -> int | None:
		"""Return the number of installed apps."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return None
		return len(child_data["apps"])

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "apps" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return {}

		apps = child_data["apps"]
		blocked = sum(1 for app in apps if app.get("supervisionSetting", {}).get("hidden", False))
		with_limits = sum(1 for app in apps if app.get("supervisionSetting", {}).get("usageLimit"))
		always_allowed = sum(1 for app in apps if app.get("supervisionSetting", {}).get("alwaysAllowedAppInfo"))

		return {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"total_apps": len(apps),
			"blocked_apps": blocked,
			"apps_with_time_limits": with_limits,
			"always_allowed_apps": always_allowed,
		}


MAX_ATTR_SIZE = 15000  # Stay under HA's 16KB state_attributes limit


def _truncate_app_list(apps: list[dict], base_attrs: dict) -> tuple[list[dict], bool]:
	"""Dynamically truncate app list to fit within HA attribute size limit.

	Returns (truncated_list, was_truncated).
	"""
	base_size = len(json.dumps(base_attrs, ensure_ascii=False).encode("utf-8"))
	budget = MAX_ATTR_SIZE - base_size

	if len(json.dumps(apps, ensure_ascii=False).encode("utf-8")) <= budget:
		return apps, False

	# Binary search for max number of apps that fit
	lo, hi = 0, len(apps)
	while lo < hi:
		mid = (lo + hi + 1) // 2
		if len(json.dumps(apps[:mid], ensure_ascii=False).encode("utf-8")) <= budget:
			lo = mid
		else:
			hi = mid - 1

	return apps[:lo], True


class FamilyLinkBlockedAppsSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for blocked/hidden apps."""

	_attr_icon = "mdi:block-helper"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "blocked_apps"
		self.entity_id = "sensor." + slugify(f"{child_name} Blocked Apps")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_blocked_apps"

	@property
	def native_value(self) -> int:
		"""Return the number of blocked apps."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return 0

		apps = child_data["apps"]
		return sum(1 for app in apps if app.get("supervisionSetting", {}).get("hidden", False))

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "apps" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return {}

		apps = child_data["apps"]
		blocked_apps = [
			{
				"name": app.get("title", "Unknown"),
				"package": app.get("packageName", ""),
			}
			for app in apps
			if app.get("supervisionSetting", {}).get("hidden", False)
		]

		base_attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"count": len(blocked_apps),
		}
		truncated_apps, was_truncated = _truncate_app_list(blocked_apps, base_attrs)
		base_attrs["apps"] = truncated_apps
		if was_truncated:
			base_attrs["truncated"] = True
		return base_attrs


class FamilyLinkWebsitesSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Blocked or approved sites in the child's Chrome site lists (Family Link "Google Chrome and Web")."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
		kind: str,
	) -> None:
		"""Initialize the sensor; ``kind`` is "blocked" or "approved"."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._kind = kind
		self._attr_has_entity_name = True
		self._attr_translation_key = f"websites_{kind}"
		self.entity_id = "sensor." + slugify(f"{child_name} {kind.capitalize()} Sites")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{kind}_sites"
		self._attr_icon = "mdi:web-cancel" if kind == "blocked" else "mdi:web-check"

	def _websites(self) -> dict[str, Any] | None:
		child_data = self._get_child_data()
		return child_data.get("websites") if child_data else None

	@property
	def available(self) -> bool:
		"""Available once the site lists have been read."""
		return self.coordinator.last_update_success and self._websites() is not None

	@property
	def native_value(self) -> int | None:
		"""Number of sites in the list."""
		websites = self._websites()
		return len(websites.get(self._kind) or []) if websites else None

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""The sites and the Chrome filter level."""
		websites = self._websites() or {}
		sites = sorted(websites.get(self._kind) or [])
		attrs: dict[str, Any] = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"filter_level": websites.get("filter_level"),
			"count": len(sites),
		}
		shown, truncated = _truncate_app_list(sites, attrs)
		attrs["sites"] = shown
		if truncated:
			attrs["truncated"] = True
		return attrs


class FamilyLinkPlaySettingSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""A Google Play setting of the child (Family Link "Controls" > "Google Play"), read-only (#239).

	``kind`` "approval" is the purchase and download approval mode, under a
	fixed name. "apps_rating" is the highest apps & games rating allowed, as
	Google labels it ("PEGI 16"): the ratings follow the account's region.
	"""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
		kind: str,
	) -> None:
		"""Initialize the sensor; ``kind`` is "approval" or "apps_rating"."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._kind = kind
		if kind == "approval":
			self._attr_has_entity_name = True
			self._attr_translation_key = "play_purchase_approvals"
			self.entity_id = "sensor." + slugify(f"{child_name} Play Purchase Approvals")
			self._attr_icon = "mdi:cart-check"
			self._attr_device_class = SensorDeviceClass.ENUM
			self._attr_options = list(FamilyLinkClient.PLAY_APPROVAL_NAMES.values())
		else:
			self._attr_has_entity_name = True
			self._attr_translation_key = "play_apps_rating"
			self.entity_id = "sensor." + slugify(f"{child_name} Play Apps & Games Rating")
			self._attr_icon = "mdi:google-play"
		self._attr_unique_id = f"{DOMAIN}_{child_id}_play_{kind}"

	def _choice(self) -> dict[str, Any] | None:
		child_data = self._get_child_data()
		return ((child_data or {}).get("play_settings") or {}).get(self._kind)

	@property
	def available(self) -> bool:
		"""Available once the Google Play settings have been read."""
		child_data = self._get_child_data()
		return self.coordinator.last_update_success and bool(child_data) and child_data.get("play_settings") is not None

	@property
	def native_value(self) -> str | None:
		"""The approval mode's name, or the rating's label; None for a setting or a value not known here."""
		choice = self._choice()
		if not choice:
			return None
		if self._kind == "approval":
			return FamilyLinkClient.PLAY_APPROVAL_NAMES.get(choice["value"])
		return choice["label"]

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Google's own value and label, and the labels of every choice."""
		choice = self._choice() or {}
		return {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"value": choice.get("value"),
			"label": choice.get("label"),
			"choices": list((choice.get("options") or {}).values()),
		}


class FamilyLinkAppsWithLimitsSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for apps with time limits."""

	_attr_icon = "mdi:timer-sand"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "apps_with_limits"
		self.entity_id = "sensor." + slugify(f"{child_name} Apps with Time Limits")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_apps_with_limits"

	@property
	def native_value(self) -> int:
		"""Return the number of apps with time limits."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return 0

		apps = child_data["apps"]
		return sum(1 for app in apps if app.get("supervisionSetting", {}).get("usageLimit"))

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "apps" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return {}

		apps = child_data["apps"]
		apps_with_limits = []

		for app in apps:
			usage_limit = app.get("supervisionSetting", {}).get("usageLimit")
			if usage_limit:
				apps_with_limits.append({
					"name": app.get("title", "Unknown"),
					"package": app.get("packageName", ""),
					"limit_minutes": usage_limit.get("dailyUsageLimitMins", 0),
					"enabled": usage_limit.get("enabled", False),
				})

		base_attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"count": len(apps_with_limits),
			"paused_apps": self._paused_apps(apps),
		}
		truncated_apps, was_truncated = _truncate_app_list(apps_with_limits, base_attrs)
		base_attrs["apps"] = truncated_apps
		if was_truncated:
			base_attrs["truncated"] = True
		return base_attrs

	def _paused_apps(self, apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
		"""Apps pause_app paused for this child, also those a parent changed since.

		``pause_intact`` is False once the app's setting is no longer the pause
		limit (a parent changed it in the Family Link app); ``prior`` is the
		setting resume_app puts back while the pause is intact (minutes, -1 no
		limit, -2 unlimited).
		"""
		saved = (getattr(self.coordinator, "paused_apps", None) or {}).get(self._child_id) or {}
		by_package = {app.get("packageName"): app for app in apps}
		return [
			{"package": package, "pause_intact": pause_intact(by_package.get(package)), "prior": prior}
			for package, prior in saved.items()
		]


class FamilyLinkAppsWithoutLimitsSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for apps that are neither blocked nor time-limited."""

	_attr_icon = "mdi:lock-open-outline"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "apps_without_limits"
		self.entity_id = "sensor." + slugify(f"{child_name} Apps Without Limits")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_apps_without_limits"

	def _get_apps_without_limits(self) -> list[dict]:
		"""Return list of apps that follow device limits (not blocked, no app limit, not always-allowed)."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return []

		result = []
		for app in child_data["apps"]:
			supervision = app.get("supervisionSetting", {})
			if supervision.get("hidden", False):
				continue
			if supervision.get("usageLimit"):
				continue
			if supervision.get("alwaysAllowedAppInfo"):
				continue
			result.append({
				"name": app.get("title", "Unknown"),
				"package": app.get("packageName", ""),
			})
		return result

	@property
	def native_value(self) -> int:
		"""Return the number of apps without limits."""
		return len(self._get_apps_without_limits())

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "apps" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		apps_without_limits = self._get_apps_without_limits()

		if not apps_without_limits:
			return {}

		base_attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"count": len(apps_without_limits),
		}
		truncated_apps, was_truncated = _truncate_app_list(apps_without_limits, base_attrs)
		base_attrs["apps"] = truncated_apps
		if was_truncated:
			base_attrs["truncated"] = True
		return base_attrs


class FamilyLinkAlwaysAllowedAppsSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for always-allowed apps (bypass all device limits)."""

	_attr_icon = "mdi:shield-star-outline"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "always_allowed_apps"
		self.entity_id = "sensor." + slugify(f"{child_name} Always Allowed Apps")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_always_allowed_apps"

	def _get_always_allowed_apps(self) -> list[dict]:
		"""Return list of apps that bypass all device limits."""
		child_data = self._get_child_data()
		if not child_data or "apps" not in child_data:
			return []

		result = []
		for app in child_data["apps"]:
			supervision = app.get("supervisionSetting", {})
			if supervision.get("alwaysAllowedAppInfo"):
				result.append({
					"name": app.get("title", "Unknown"),
					"package": app.get("packageName", ""),
				})
		return result

	@property
	def native_value(self) -> int:
		"""Return the number of always-allowed apps."""
		return len(self._get_always_allowed_apps())

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "apps" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		always_allowed_apps = self._get_always_allowed_apps()

		if not always_allowed_apps:
			return {}

		base_attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"count": len(always_allowed_apps),
		}
		truncated_apps, was_truncated = _truncate_app_list(always_allowed_apps, base_attrs)
		base_attrs["apps"] = truncated_apps
		if was_truncated:
			base_attrs["truncated"] = True
		return base_attrs


class FamilyLinkTopAppSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for individual top app usage."""

	_attr_device_class = SensorDeviceClass.DURATION
	_attr_native_unit_of_measurement = UnitOfTime.MINUTES
	_attr_icon = "mdi:star"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		rank: int,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._rank = rank
		self._attr_has_entity_name = True
		self._attr_translation_key = "top_app"
		self.entity_id = "sensor." + slugify(f"{child_name} Top App #{rank}")
		self._attr_translation_placeholders = {"rank": str(rank)}
		self._attr_unique_id = f"{DOMAIN}_{child_id}_top_app_{rank}"

	@property
	def native_value(self) -> float | None:
		"""Return usage time in minutes for this top app."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return None

		screen_time = child_data["screen_time"]
		if not screen_time:
			return None

		app_breakdown = screen_time.get("app_breakdown", {})
		if not app_breakdown:
			return None

		# Sort apps by usage
		sorted_apps = sorted(app_breakdown.items(), key=lambda x: x[1], reverse=True)

		# Check if this rank exists
		if len(sorted_apps) < self._rank:
			return None

		# Return usage in minutes
		package, seconds = sorted_apps[self._rank - 1]
		return round(seconds / 60, 1)

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		if not (
			self.coordinator.last_update_success
			and child_data is not None
			and "screen_time" in child_data
		):
			return False

		screen_time = child_data["screen_time"]
		if not screen_time:
			return False

		app_breakdown = screen_time.get("app_breakdown", {})
		return len(app_breakdown) >= self._rank

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "screen_time" not in child_data:
			return {}

		screen_time = child_data["screen_time"]
		if not screen_time:
			return {}

		app_breakdown = screen_time.get("app_breakdown", {})
		if not app_breakdown or len(app_breakdown) < self._rank:
			return {}

		sorted_apps = sorted(app_breakdown.items(), key=lambda x: x[1], reverse=True)
		package, seconds = sorted_apps[self._rank - 1]

		# Find app details
		app_name = package
		apps = child_data.get("apps", [])
		for app in apps:
			if app.get("packageName") == package:
				app_name = app.get("title", package)
				break

		hours = int(seconds // 3600)
		mins = int((seconds % 3600) // 60)
		secs = int(seconds % 60)

		return {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"rank": self._rank,
			"app_name": app_name,
			"package_name": package,
			"total_seconds": seconds,
			"formatted_time": f"{hours:02d}:{mins:02d}:{secs:02d}",
			"hours": hours,
			"minutes": mins,
		}


class FamilyLinkDeviceCountSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for number of devices."""

	_attr_icon = "mdi:devices"
	_attr_state_class = SensorStateClass.MEASUREMENT

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "device_count"
		self.entity_id = "sensor." + slugify(f"{child_name} Device Count")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_device_count"

	@property
	def native_value(self) -> int:
		"""Return the number of devices."""
		child_data = self._get_child_data()
		if not child_data or "devices" not in child_data:
			return 0
		return len(child_data["devices"])

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "devices" in child_data
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "devices" not in child_data:
			return {}

		devices = child_data["devices"]
		device_list = [
			{
				"name": device.get("name", "Unknown"),
				"model": device.get("model", "Unknown"),
				"id": device.get("id", ""),
			}
			for device in devices
		]

		return {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"count": len(devices),
			"devices": device_list,
		}


class FamilyLinkChildInfoSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for supervised child information."""

	_attr_icon = "mdi:account-child"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._attr_has_entity_name = True
		self._attr_translation_key = "child_info"
		self.entity_id = "sensor." + slugify(f"{child_name} Child Info")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_child_info"

	@property
	def native_value(self) -> str | None:
		"""Return the child's display name."""
		child_data = self._get_child_data()
		if not child_data or "child" not in child_data:
			return None

		child = child_data["child"]
		if not child:
			return None

		return child.get("profile", {}).get("displayName", "Unknown")

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		return (
			self.coordinator.last_update_success
			and child_data is not None
			and "child" in child_data
			and child_data["child"] is not None
		)

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "child" not in child_data:
			return {}

		child = child_data["child"]
		if not child:
			return {}

		profile = child.get("profile", {})
		birthday = profile.get("birthday", {})

		attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"user_id": child.get("userId"),
			"role": child.get("role"),
			"display_name": profile.get("displayName"),
			"given_name": profile.get("givenName"),
			"family_name": profile.get("familyName"),
			"email": profile.get("email"),
		}

		if birthday and all(birthday.get(k) is not None for k in ("year", "month", "day")):
			attrs["birthday"] = f"{birthday['year']}-{birthday['month']:02d}-{birthday['day']:02d}"

		if "ageBandLabel" in child:
			attrs["age_band"] = child["ageBandLabel"]

		return attrs


class DailyLimitDeviceSensor(CoordinatorEntity, SensorEntity):
	"""Sensor showing daily limit quota for a specific device."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
		device_id: str,
		device_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator)

		self._child_id = child_id
		self._child_name = child_name
		self._device_id = device_id
		self._device_name = device_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "device_daily_limit"
		self.entity_id = "sensor." + slugify(f"{device_name} Daily Limit")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_daily_limit"
		self._attr_icon = "mdi:timer-outline"
		self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
		self._attr_device_class = SensorDeviceClass.DURATION
		self._attr_state_class = SensorStateClass.MEASUREMENT

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
			name=self._device_name,
			manufacturer="Google",
			model=device_model(self.coordinator.hass),
			**via_child(self.coordinator, self._child_id),
		)

	@property
	def native_value(self) -> int | None:
		"""Return configured daily limit in minutes."""
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					devices_time_data = child_data.get("devices_time_data", {})

					if self._device_id in devices_time_data:
						time_data = devices_time_data[self._device_id]
						# The row keeps its last value after the limit is switched off;
						# showing it as the state read as an active limit (issue #155).
						if not time_data.get("daily_limit_enabled"):
							return None
						return time_data.get("daily_limit_minutes", 0)

		return None

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"device_id": self._device_id,
			"device_name": self._device_name,
		}

		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					devices_time_data = child_data.get("devices_time_data", {})

					if self._device_id in devices_time_data:
						time_data = devices_time_data[self._device_id]
						attributes["enabled"] = time_data.get("daily_limit_enabled", False)
						attributes["configured_minutes"] = time_data.get("daily_limit_minutes", 0)

		return attributes


class ActiveBonusSensor(CoordinatorEntity, SensorEntity):
	"""Sensor showing active time bonus for a device."""

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
		device_id: str,
		device_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator)

		self._child_id = child_id
		self._child_name = child_name
		self._device_id = device_id
		self._device_name = device_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "device_active_bonus"
		self.entity_id = "sensor." + slugify(f"{device_name} Active Bonus")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_active_bonus"
		self._attr_icon = "mdi:clock-plus-outline"
		self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
		self._attr_device_class = SensorDeviceClass.DURATION
		self._attr_state_class = SensorStateClass.MEASUREMENT

	@property
	def device_info(self) -> DeviceInfo:
		"""Return device information."""
		return DeviceInfo(
			identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
			name=self._device_name,
			manufacturer="Google",
			model=device_model(self.coordinator.hass),
			**via_child(self.coordinator, self._child_id),
		)

	@property
	def native_value(self) -> int | None:
		"""Return active bonus time in minutes."""
		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					devices_time_data = child_data.get("devices_time_data", {})

					if self._device_id in devices_time_data:
						time_data = devices_time_data[self._device_id]
						# 0 when no bonus is active
						return time_data.get("bonus_minutes", 0)

		return None

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		return self.coordinator.last_update_success

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		attributes = {
			"child_id": self._child_id,
			"child_name": self._child_name,
			"device_id": self._device_id,
			"device_name": self._device_name,
		}

		if self.coordinator.data and "children_data" in self.coordinator.data:
			for child_data in self.coordinator.data["children_data"]:
				if child_data["child_id"] == self._child_id:
					devices_time_data = child_data.get("devices_time_data", {})

					if self._device_id in devices_time_data:
						time_data = devices_time_data[self._device_id]
						bonus_mins = time_data.get("bonus_minutes", 0)
						attributes["has_bonus"] = bonus_mins > 0
						attributes["bonus_granted_minutes"] = time_data.get("bonus_granted_minutes", 0)

		return attributes


class FamilyLinkDeviceBatterySensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Battery level of one device, read from the child's device list."""

	_attr_device_class = SensorDeviceClass.BATTERY
	_attr_state_class = SensorStateClass.MEASUREMENT
	_attr_native_unit_of_measurement = PERCENTAGE

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
		device_id: str,
		device_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)
		self._device_id = device_id
		self._device_name = device_name
		self._attr_has_entity_name = True
		self._attr_translation_key = "device_battery_level"
		self.entity_id = "sensor." + slugify(f"{device_name} Battery Level")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_{device_id}_battery_level"

	@property
	def device_info(self) -> DeviceInfo:
		"""Link this sensor to the child device."""
		return DeviceInfo(
			identifiers={(DOMAIN, f"{self._child_id}_{self._device_id}")},
			name=self._device_name,
			manufacturer="Google",
			model=device_model(self.coordinator.hass),
			**via_child(self.coordinator, self._child_id),
		)

	@property
	def native_value(self) -> int | None:
		"""Return the battery level percentage."""
		child_data = self._get_child_data()
		return (child_data or {}).get("device_batteries", {}).get(self._device_id)

	@property
	def available(self) -> bool:
		"""Return True while Google reports a level for this device."""
		return self.coordinator.last_update_success and self.native_value is not None


class FamilyLinkBatteryLevelSensor(ChildDataMixin, CoordinatorEntity, SensorEntity):
	"""Sensor for device battery level (from location data)."""

	_attr_device_class = SensorDeviceClass.BATTERY
	_attr_state_class = SensorStateClass.MEASUREMENT
	_attr_native_unit_of_measurement = PERCENTAGE
	_attr_icon = "mdi:battery"

	def __init__(
		self,
		coordinator: FamilyLinkDataUpdateCoordinator,
		child_id: str,
		child_name: str,
	) -> None:
		"""Initialize the sensor."""
		super().__init__(coordinator=coordinator, child_id=child_id, child_name=child_name)

		self._attr_has_entity_name = True
		self._attr_translation_key = "child_battery_level"
		self.entity_id = "sensor." + slugify(f"{child_name} Battery Level")
		self._attr_unique_id = f"{DOMAIN}_{child_id}_battery_level"

	@property
	def native_value(self) -> int | None:
		"""Return the battery level percentage."""
		child_data = self._get_child_data()
		if not child_data or "location" not in child_data:
			return None

		location = child_data["location"]
		if not location:
			return None

		return location.get("battery_level")

	@property
	def available(self) -> bool:
		"""Return True if entity is available."""
		child_data = self._get_child_data()
		if not (
			self.coordinator.last_update_success
			and child_data is not None
			and "location" in child_data
			and child_data["location"] is not None
		):
			return False

		# Only available if we have battery data
		return child_data["location"].get("battery_level") is not None

	@property
	def icon(self) -> str:
		"""Return the icon based on battery level."""
		child_data = self._get_child_data()
		if not child_data or not child_data.get("location"):
			return "mdi:battery-unknown"

		location = child_data["location"]
		battery_level = location.get("battery_level")

		if battery_level is None:
			return "mdi:battery-unknown"

		if battery_level >= 90:
			return "mdi:battery"
		elif battery_level >= 70:
			return "mdi:battery-80"
		elif battery_level >= 50:
			return "mdi:battery-60"
		elif battery_level >= 30:
			return "mdi:battery-40"
		elif battery_level >= 10:
			return "mdi:battery-20"
		else:
			return "mdi:battery-alert-variant-outline"

	@property
	def extra_state_attributes(self) -> dict[str, Any]:
		"""Return extra state attributes."""
		child_data = self._get_child_data()
		if not child_data or "location" not in child_data:
			return {}

		location = child_data["location"]
		if not location:
			return {}

		attrs = {
			"child_id": self._child_id,
			"child_name": self._child_name,
		}

		if location.get("source_device_name"):
			attrs["source_device"] = location["source_device_name"]

		if location.get("timestamp_iso"):
			attrs["last_update"] = location["timestamp_iso"]

		return attrs
