"""The Google Family Link integration."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
import voluptuous as vol
from homeassistant.util import dt as dt_util

from .const import (
	AUTH_SOURCE_MANAGED,
	AUTH_SOURCE_MANUAL,
	CONF_API_KEY,
	CONF_AUTH_SOURCE,
	CONF_AUTH_URL,
	CONF_STRICT_MODE,
	CONF_STRICT_MODE_RULES,
	CONF_LOCK_KEEPS_ALLOWED_APPS,
	DEFAULT_LOCK_KEEPS_ALLOWED_APPS,
	DEFAULT_STRICT_MODE_RULES,
	CONF_ALLOWED_USERS,
	DEFAULT_STRICT_MODE,
	DOMAIN,
	LOGGER_NAME,
	MAX_UPDATE_INTERVAL,
	MIN_UPDATE_INTERVAL,
	SERVICE_ADD_TIME_BONUS,
	SERVICE_BLOCK_APP,
	SERVICE_BLOCK_DEVICE_FOR_SCHOOL,
	SERVICE_DISABLE_BEDTIME,
	SERVICE_DISABLE_DAILY_LIMIT,
	SERVICE_DISABLE_SCHOOL_TIME,
	SERVICE_ENABLE_BEDTIME,
	SERVICE_ENABLE_DAILY_LIMIT,
	SERVICE_ENABLE_SCHOOL_TIME,
	SERVICE_SET_APP_DAILY_LIMIT,
	SERVICE_SET_BEDTIME,
	SERVICE_SET_SCHOOL_TIME,
	SERVICE_SET_DAILY_LIMIT,
	SERVICE_SET_DOWNTIME_UNLIMITED_APPS,
	SERVICE_SET_UPDATE_INTERVAL,
	SERVICE_REFRESH_LOCATION,
	SERVICE_RESET_BONUS,
	SERVICE_RING_DEVICE,
	SERVICE_UNBLOCK_ALL_APPS,
	SERVICE_UNBLOCK_APP,
)
from .app_pause import async_remove_app_pause_services, async_setup_app_pause_services
from .card import async_register_card
from .coordinator import LAST_DATA_STORE_VERSION, FamilyLinkDataUpdateCoordinator
from .devices import child_of_device, devices_not_listed_yet, devices_with_entities, time_limit_device_ids
from .permissions import async_register_guarded_service
from .website_services import async_remove_website_services, async_setup_website_services
from .exceptions import FamilyLinkException, NetworkError
from .schedules import bedtime_start_from_ha, parse_time_string

_LOGGER = logging.getLogger(LOGGER_NAME)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.DEVICE_TRACKER, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH, Platform.SELECT, Platform.TIME]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
	"""Migrate legacy credential-bearing authentication URLs."""
	from .auth.addon_client import split_legacy_auth_url

	if entry.version == 2:
		return True
	if entry.version != 1:
		_LOGGER.error(
			"Unsupported Family Link config entry version: %s",
			entry.version,
		)
		return False

	new_data = dict(entry.data)
	auth_url = new_data.get(CONF_AUTH_URL)
	if CONF_AUTH_URL in new_data:
		if not isinstance(auth_url, str) or not auth_url.strip():
			_LOGGER.error("Unable to migrate empty authentication server URL")
			return False

		try:
			clean_url, legacy_key = split_legacy_auth_url(auth_url)
		except (TypeError, ValueError):
			_LOGGER.error("Unable to migrate unsafe authentication server URL")
			return False
		existing_key = new_data.get(CONF_API_KEY)
		if existing_key and legacy_key and existing_key != legacy_key:
			_LOGGER.error("Unable to migrate conflicting authentication credentials")
			return False
		new_data[CONF_AUTH_URL] = clean_url
		if legacy_key:
			new_data[CONF_API_KEY] = existing_key or legacy_key
		if legacy_key or existing_key:
			new_data[CONF_AUTH_SOURCE] = AUTH_SOURCE_MANUAL
		else:
			# Older auto-detection stored the Supervisor endpoint exactly like an
			# unprotected manual URL. Keep that ambiguous, keyless entry on the
			# compatibility path: runtime may bind it to the current Supervisor
			# endpoint and shared key, but never sends that key elsewhere.
			new_data.pop(CONF_AUTH_SOURCE, None)
		unique_id = clean_url
	else:
		new_data[CONF_AUTH_SOURCE] = AUTH_SOURCE_MANAGED
		unique_id = "familylink_default"

	for other_entry in hass.config_entries.async_entries(DOMAIN):
		if other_entry.entry_id == entry.entry_id:
			continue
		other_unique_id = other_entry.unique_id
		other_auth_url = other_entry.data.get(CONF_AUTH_URL)
		if other_entry.data.get(CONF_AUTH_SOURCE) == AUTH_SOURCE_MANAGED:
			other_unique_id = "familylink_default"
		elif isinstance(other_auth_url, str) and other_auth_url.strip():
			try:
				other_unique_id, _ = split_legacy_auth_url(other_auth_url)
			except (TypeError, ValueError):
				pass
		elif other_unique_id is None:
			other_unique_id = "familylink_default"
		if other_unique_id == unique_id:
			_LOGGER.error("Unable to migrate duplicate authentication server entry")
			return False

	hass.config_entries.async_update_entry(
		entry,
		data=new_data,
		unique_id=unique_id,
		version=2,
	)
	return True

# Service schemas
SCHEMA_BLOCK_DEVICE_FOR_SCHOOL = vol.Schema({
	vol.Optional("whitelist"): vol.All(cv.ensure_list, [cv.string]),
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
	vol.Optional("all_children", default=False): cv.boolean,
})

SCHEMA_UNBLOCK_ALL_APPS = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
	vol.Optional("all_children", default=False): cv.boolean,
})

SCHEMA_BLOCK_APP = vol.Schema({
	vol.Required("package_name"): cv.string,
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
	vol.Optional("all_children", default=False): cv.boolean,
})

SCHEMA_UNBLOCK_APP = vol.Schema({
	vol.Required("package_name"): cv.string,
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
	vol.Optional("all_children", default=False): cv.boolean,
})

SCHEMA_SET_APP_DAILY_LIMIT = vol.Schema({
	vol.Required("package_name"): cv.string,
	vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(min=-2, max=1440)),
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
	vol.Optional("all_children", default=False): cv.boolean,
})

# Time management service schemas
# Note: entity_id is optional - if provided, device_id/child_id are extracted from entity attributes
SCHEMA_ADD_TIME_BONUS = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("device_id"): cv.string,
	vol.Required("bonus_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
	vol.Optional("child_id"): cv.string,
})

SCHEMA_RESET_BONUS = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("device_id"): cv.string,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_ENABLE_BEDTIME = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_DISABLE_BEDTIME = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_ENABLE_SCHOOL_TIME = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_DISABLE_SCHOOL_TIME = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_ENABLE_DAILY_LIMIT = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_DISABLE_DAILY_LIMIT = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_SET_DAILY_LIMIT = vol.Schema({
	vol.Optional("day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("device_id"): cv.string,
	vol.Required("daily_minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
	vol.Optional("child_id"): cv.string,
})

SCHEMA_SET_BEDTIME = vol.Schema({
	vol.Required("start_time"): vol.Match(r"^\d{1,2}:\d{2}(:\d{2})?$"),
	vol.Required("end_time"): vol.Match(r"^\d{1,2}:\d{2}(:\d{2})?$"),
	vol.Optional("day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
	vol.Optional("scope", default="weekly"): vol.In(["weekly", "today"]),
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

def _hhmm(value: Any) -> str:
	"""The UI time selector sends HH:MM:SS; the API wants HH:MM."""
	return ":".join(str(value).strip().split(":")[:2])


SCHEMA_SET_SCHOOL_TIME = vol.Schema({
	vol.Optional("start_time"): vol.Match(r"^\d{1,2}:\d{2}(:\d{2})?$"),
	vol.Optional("end_time"): vol.Match(r"^\d{1,2}:\d{2}(:\d{2})?$"),
	# Every window of a school day with a break, "HH:MM-HH:MM" each, in order
	# (one or two: Family Link allows one break per day)
	vol.Optional("windows"): vol.All(
		cv.ensure_list,
		[vol.Match(r"^\s*\d{1,2}:\d{2}(:\d{2})?\s*-\s*\d{1,2}:\d{2}(:\d{2})?\s*$")],
		vol.Length(min=1, max=2),
	),
	# Switch the day's school time on or off in the weekly schedule (hours kept)
	vol.Optional("enabled"): cv.boolean,
	vol.Optional("day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
	vol.Optional("scope", default="weekly"): vol.In(["weekly", "today"]),
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_SET_DOWNTIME_UNLIMITED_APPS = vol.Schema({
	vol.Required("allow"): cv.boolean,
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_REFRESH_LOCATION = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_RING_DEVICE = vol.Schema({
	vol.Optional("entity_id"): cv.entity_id,
	vol.Optional("device_id"): cv.string,
	vol.Optional("child_id"): cv.string,
})

SCHEMA_SET_UPDATE_INTERVAL = vol.Schema({
	vol.Required("seconds"): vol.All(
		vol.Coerce(int), vol.Range(min=MIN_UPDATE_INTERVAL, max=MAX_UPDATE_INTERVAL)
	),
})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
	"""Set up Google Family Link from a config entry."""
	_LOGGER.debug("Setting up Family Link integration")

	coordinator: FamilyLinkDataUpdateCoordinator | None = None
	try:
		# Create coordinator for data updates
		coordinator = FamilyLinkDataUpdateCoordinator(hass, entry)

		# Today's strict mode decisions survive a restart
		await coordinator.async_load_strict_intents()

		# Start from the data saved at the last stop when there is some: the
		# entities are created right away, unavailable, and the first refresh
		# runs in the background (Google took 10 to 40 s to answer every read,
		# all that time Home Assistant's start waited). Otherwise wait for it.
		restored = await coordinator.async_restore_last_data()
		if restored:
			# Only the cookies, read from the add-on: actions can reach Google
			# as soon as the first refresh has brought fresh data
			await coordinator.async_setup_client()
		else:
			await coordinator.async_config_entry_first_refresh()

		# Store coordinator in hass data
		hass.data.setdefault(DOMAIN, {})
		hass.data[DOMAIN][entry.entry_id] = coordinator

		# Add options update listener
		entry.async_on_unload(entry.add_update_listener(async_options_updated))

		# Forward setup to platforms
		await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
		if not restored:
			# The strict mode switches are restored: the pass the first refresh
			# skipped runs now, not one update interval later
			entry.async_create_background_task(
				hass, coordinator._async_enforce_strict_mode(coordinator.data), "familylink strict mode first pass"
			)

		_reload_for_new_devices(hass, entry, coordinator)

		# Register services
		await async_setup_services(hass, coordinator)
		await async_setup_app_pause_services(hass, coordinator)
		await async_setup_website_services(hass, coordinator)

		# The dashboard card is a convenience: a failure there must not stop the integration
		try:
			await async_register_card(hass)
		except Exception:  # noqa: BLE001
			_LOGGER.exception("Could not register the Family Link dashboard card")

		if restored:
			# The switches are restored by now: strict mode runs on the fresh data
			# this refresh brings, never on the saved copy
			entry.async_create_background_task(hass, coordinator.async_refresh(), "familylink first refresh")

		_LOGGER.info("Successfully set up Family Link integration")
		return True

	except Exception as err:
		# Each retry builds a new client: close this one's aiohttp session
		if coordinator is not None:
			await coordinator.async_cleanup()
		if isinstance(err, FamilyLinkException):
			_LOGGER.debug("Failed to set up Family Link, will retry: %s", err)
			raise ConfigEntryNotReady(f"Failed to connect: {err}") from err
		_LOGGER.debug("Unexpected error setting up Family Link, will retry: %s", err)
		raise ConfigEntryNotReady(f"Unexpected error: {err}") from err


def _reload_for_new_devices(hass: HomeAssistant, entry: ConfigEntry, coordinator: FamilyLinkDataUpdateCoordinator) -> None:
	"""Reload the entry when Google lists a device without entities.

	Entities are built once, at setup: a device back online after weeks, or
	missed by a failed read at start, would stay without them.
	"""
	built = devices_with_entities(coordinator.data)

	@callback
	def _check() -> None:
		new = devices_with_entities(coordinator.data) - built
		if new:
			built.update(new)
			if getattr(coordinator, "layout_reload_planned", False):
				return  # the first refresh after a fast start reloads once the new copy is saved
			_LOGGER.info("Google lists %d new Family Link child or device, reloading to add it", len(new))
			hass.config_entries.async_schedule_reload(entry.entry_id)

	entry.async_on_unload(coordinator.async_add_listener(_check))


async def async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
	"""Handle options update.

	The Strict mode flag drives the per-child switches live (it is also
	written back when a switch is toggled), and the allowed users are read
	from the options at every action; any other change reloads the entry,
	which recreates the entities.
	"""
	coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
	if coordinator is not None:
		before = dict(coordinator.applied_options)
		after = dict(entry.options)
		other_changed = any(
			before.get(key) != after.get(key)
			for key in set(before) | set(after)
			if key not in (CONF_STRICT_MODE, CONF_ALLOWED_USERS, CONF_STRICT_MODE_RULES, CONF_LOCK_KEEPS_ALLOWED_APPS)
		)
		if not other_changed:
			wanted = bool(after.get(CONF_STRICT_MODE, entry.data.get(CONF_STRICT_MODE, DEFAULT_STRICT_MODE)))
			coordinator.applied_options = after
			# Read at every refresh and every lock: applied without recreating the entities
			coordinator.strict_rules = frozenset(after.get(
				CONF_STRICT_MODE_RULES, entry.data.get(CONF_STRICT_MODE_RULES, DEFAULT_STRICT_MODE_RULES)
			) or ())
			if coordinator.client is not None:
				coordinator.client.lock_keeps_allowed_apps = bool(after.get(
					CONF_LOCK_KEEPS_ALLOWED_APPS,
					entry.data.get(CONF_LOCK_KEEPS_ALLOWED_APPS, DEFAULT_LOCK_KEEPS_ALLOWED_APPS),
				))
			if wanted != coordinator.strict_mode_default:
				_LOGGER.info(f"Strict mode option set to {wanted}, applied to every child without reload")
				coordinator.apply_strict_mode_option(wanted)
			return
	_LOGGER.debug("Options updated, reloading integration")
	await hass.config_entries.async_reload(entry.entry_id)


def _child_id_from_device(hass: HomeAssistant, entity_id: str) -> str | None:
	"""Child id from the familylink device an entity belongs to (None if unknown)."""
	from homeassistant.helpers import device_registry as dr, entity_registry as er

	reg_entry = er.async_get(hass).async_get(entity_id)
	if reg_entry is None or not reg_entry.device_id:
		return None
	device = dr.async_get(hass).async_get(reg_entry.device_id)
	if device is None:
		return None
	for domain, identifier in device.identifiers:
		if domain == DOMAIN and identifier:
			# Child hub: "<child_id>"; supervised phone: "<child_id>_<device_token>"
			return str(identifier).split("_", 1)[0]
	return None


def extract_ids_from_entity(hass: HomeAssistant, entity_id: str | None, require_device_id: bool = False) -> tuple[str | None, str | None]:
	"""Extract device_id and child_id from entity attributes.

	Args:
		hass: Home Assistant instance
		entity_id: Entity ID to get attributes from
		require_device_id: If True, raises error if device_id not found

	Returns:
		Tuple of (device_id, child_id) - either or both may be None

	Raises:
		ValueError: If entity not found or required attributes missing
	"""
	if not entity_id:
		return None, None

	state = hass.states.get(entity_id)
	if not state:
		raise ValueError(f"Entity {entity_id} not found")

	attributes = state.attributes
	device_id = attributes.get("device_id")
	child_id = attributes.get("child_id")

	if not child_id:
		child_id = _child_id_from_device(hass, entity_id)

	if require_device_id and not device_id:
		raise ValueError(f"Entity {entity_id} does not have a device_id attribute. Please select a device switch entity.")

	_LOGGER.debug(f"Extracted from {entity_id}: device_id={device_id}, child_id={child_id}")
	return device_id, child_id


def resolve_app_service_child(hass: HomeAssistant, call: ServiceCall) -> str | None:
	"""Child targeted by an app service: its id, or None for every child.

	Every child is only targeted on an explicit ``all_children: true``. A call
	without a child used to change every supervised child, which an automation
	could do by mistake (an empty templated ``child_id``, or an entity without a
	child as in #73); it now raises instead.
	"""
	entity_id = call.data.get("entity_id")
	child_id = (call.data.get("child_id") or "").strip()
	# A template that rendered nothing gives "" or "None": no child, not an id
	if child_id.lower() == "none":
		child_id = ""
	all_children = call.data.get("all_children", False)
	if entity_id and not child_id:
		try:
			_, child_id = extract_ids_from_entity(hass, entity_id)
		except ValueError as err:
			raise ServiceValidationError(str(err)) from err
		if not child_id:
			raise ServiceValidationError(
				f"Entity {entity_id} does not belong to a Family Link child. Select an "
				"entity of the child, or pass child_id."
			)
	if child_id and all_children:
		raise ServiceValidationError("Pass either a child (entity_id or child_id) or all_children: true, not both.")
	if not child_id and not all_children:
		raise ServiceValidationError(
			"No child given. Pass child_id, a Family Link entity of the child, or "
			"all_children: true to apply it to every supervised child."
		)
	return child_id or None


def resolve_service_child(hass: HomeAssistant, data: dict[str, Any] | None, call: ServiceCall, device_id: str | None = None) -> str:
	"""Child targeted by a per-child service, never guessed among several.

	Without a child the client used to fall back to the first supervised child,
	so with two children a call naming only the second one's device (or an
	empty templated child_id) changed the first one. The child comes from
	child_id, else from the entity, else from the device; a family with a
	single child still needs no target.
	"""
	entity_id = call.data.get("entity_id")
	child_id = (call.data.get("child_id") or "").strip()
	# A template that rendered nothing gives "" or "None": no child, not an id
	if child_id.lower() == "none":
		child_id = ""
	if entity_id and not child_id:
		try:
			_, child_id = extract_ids_from_entity(hass, entity_id)
		except ValueError as err:
			raise ServiceValidationError(str(err)) from err
		if not child_id:
			raise ServiceValidationError(
				f"Entity {entity_id} does not belong to a Family Link child. Select an "
				"entity of the child, or pass child_id."
			)
	if not child_id and device_id:
		child_id = child_of_device(data, device_id)
	if not child_id:
		children = [c.get("child_id") for c in (data or {}).get("children_data", []) if c.get("child_id")]
		if len(children) != 1:
			raise ServiceValidationError(
				f"Device {device_id} is not a known device of a supervised child: pass child_id."
				if device_id
				else "No child given. Pass child_id or a Family Link entity of the child."
			)
		child_id = children[0]
	return child_id


async def async_setup_services(hass: HomeAssistant, coordinator: FamilyLinkDataUpdateCoordinator) -> None:
	"""Set up services for Family Link."""

	def _require_client():
		"""Raise if the API client is not available."""
		if coordinator.client is None:
			raise FamilyLinkException("Family Link client is not connected. Please re-authenticate via the add-on.")

	async def handle_block_device_for_school(call: ServiceCall) -> None:
		"""Handle block_device_for_school service call."""
		_require_client()
		whitelist = call.data.get("whitelist")
		# A child, or every child on an explicit all_children: true
		child_id = resolve_app_service_child(hass, call)

		try:
			if child_id:
				_LOGGER.info(f"Service called: block_device_for_school (child_id: {child_id})")
				result = await coordinator.client.async_block_device_for_school(
					account_id=child_id, whitelist=whitelist
				)
				_LOGGER.info(
					f"School mode activated for child {child_id}: {result['blocked_count']} apps blocked, "
					f"{result.get('unblocked_count', 0)} unblocked, {result['failed_count']} failed"
				)
			else:
				_LOGGER.info("Service called: block_device_for_school (all children)")
				children = await coordinator.client.async_get_all_supervised_children()
				failed = []
				for child in children:
					child_account_id = child["id"]
					child_name = child["name"]
					try:
						result = await coordinator.client.async_block_device_for_school(
							account_id=child_account_id, whitelist=whitelist
						)
						_LOGGER.info(
							f"School mode activated for {child_name}: {result['blocked_count']} apps blocked, "
							f"{result.get('unblocked_count', 0)} unblocked, {result['failed_count']} failed"
						)
					except Exception as child_err:
						_LOGGER.error(f"Failed to block device for school for {child_name}: {child_err}")
						failed.append(child_name)
				if failed:
					# every child is tried, then the caller is told which ones failed
					await coordinator.async_request_refresh()
					raise HomeAssistantError(f"School mode failed for {', '.join(failed)} (see the log for details)")
			await coordinator.async_request_refresh()
		except Exception as err:
			_LOGGER.error(f"Failed to block device for school: {err}")
			raise

	async def handle_unblock_all_apps(call: ServiceCall) -> None:
		"""Handle unblock_all_apps service call."""
		_require_client()
		# A child, or every child on an explicit all_children: true
		child_id = resolve_app_service_child(hass, call)

		try:
			if child_id:
				_LOGGER.info(f"Service called: unblock_all_apps (child_id: {child_id})")
				result = await coordinator.client.async_unblock_all_apps(account_id=child_id)
				_LOGGER.info(
					f"All apps unblocked for child {child_id}: {result['unblocked_count']} apps unblocked, "
					f"{result['failed_count']} failed"
				)
			else:
				_LOGGER.info("Service called: unblock_all_apps (all children)")
				children = await coordinator.client.async_get_all_supervised_children()
				failed = []
				for child in children:
					child_account_id = child["id"]
					child_name = child["name"]
					try:
						result = await coordinator.client.async_unblock_all_apps(account_id=child_account_id)
					except Exception as child_err:
						# one child failing must not leave the others blocked
						_LOGGER.error(f"Failed to unblock all apps for {child_name}: {child_err}")
						failed.append(child_name)
						continue
					_LOGGER.info(
						f"All apps unblocked for {child_name}: {result['unblocked_count']} apps unblocked, "
						f"{result['failed_count']} failed"
					)
				if failed:
					await coordinator.async_request_refresh()
					raise HomeAssistantError(f"Unblocking all apps failed for {', '.join(failed)} (see the log for details)")
			await coordinator.async_request_refresh()
		except Exception as err:
			_LOGGER.error(f"Failed to unblock all apps: {err}")
			raise

	async def _run_app_service(call: ServiceCall, label: str, write) -> None:
		"""Apply ``write(account_id)`` to the child, or every child on all_children: true."""
		_require_client()
		child_id = resolve_app_service_child(hass, call)
		if child_id:
			targets = [(child_id, f"child {child_id}")]
		else:
			targets = [(c["id"], c["name"]) for c in await coordinator.client.async_get_all_supervised_children()]
		_LOGGER.info(f"Service called: {label} ({'all children' if not child_id else f'child_id: {child_id}'})")
		failed = []
		for account_id, name in targets:
			if await write(account_id):
				_LOGGER.info(f"Successfully did {label} for {name}")
			else:
				failed.append(name)
		await coordinator.async_request_refresh()
		if failed:
			raise HomeAssistantError(f"Family Link did not {label} for {', '.join(failed)} (see the log for details)")

	async def handle_block_app(call: ServiceCall) -> None:
		"""Handle block_app service call."""
		package_name = call.data["package_name"]
		await _run_app_service(
			call, f"block app {package_name}",
			lambda account_id: coordinator.client.async_block_app(package_name, account_id=account_id),
		)

	async def handle_unblock_app(call: ServiceCall) -> None:
		"""Handle unblock_app service call."""
		package_name = call.data["package_name"]
		await _run_app_service(
			call, f"unblock app {package_name}",
			lambda account_id: coordinator.client.async_unblock_app(package_name, account_id=account_id),
		)

	async def handle_set_app_daily_limit(call: ServiceCall) -> None:
		"""Handle set_app_daily_limit service call."""
		package_name = call.data["package_name"]
		minutes = call.data["minutes"]
		await _run_app_service(
			call, f"set the daily limit of {package_name} to {minutes} min",
			lambda account_id: coordinator.client.async_set_app_daily_limit(package_name, minutes, account_id=account_id),
		)

	async def handle_add_time_bonus(call: ServiceCall) -> None:
		"""Handle add_time_bonus service call."""
		_require_client()
		bonus_minutes = call.data["bonus_minutes"]

		# Get device_id and child_id from entity or direct parameters
		entity_id = call.data.get("entity_id")
		device_id = call.data.get("device_id")
		child_id = call.data.get("child_id")

		# If entity_id provided, extract IDs from entity attributes
		if entity_id:
			extracted_device_id, extracted_child_id = extract_ids_from_entity(hass, entity_id, require_device_id=True)
			device_id = device_id or extracted_device_id
			child_id = child_id or extracted_child_id

		if not device_id:
			raise ValueError("device_id is required. Either select an entity or provide device_id manually.")
		if not child_id:
			child_id = resolve_service_child(hass, coordinator.data, call, device_id)

		_LOGGER.info(f"Service called: add_time_bonus ({bonus_minutes} minutes) for device {device_id}")

		try:
			success = await coordinator.async_add_ha_bonus(device_id, bonus_minutes, child_id)
		except Exception as err:
			_LOGGER.error(f"Error adding time bonus: {err}")
			raise
		if not success:
			raise HomeAssistantError(f"Family Link did not add the time bonus to device {device_id} (see the log for details)")
		_LOGGER.info(f"Successfully added {bonus_minutes} minutes bonus to device {device_id}")
		await coordinator.async_request_refresh()

	async def handle_reset_bonus(call: ServiceCall) -> None:
		"""Handle reset_bonus service call (as the Reset Bonus button)."""
		_require_client()
		entity_id = call.data.get("entity_id")
		device_id = call.data.get("device_id")
		child_id = call.data.get("child_id")

		if entity_id:
			extracted_device_id, extracted_child_id = extract_ids_from_entity(hass, entity_id, require_device_id=True)
			device_id = device_id or extracted_device_id
			child_id = child_id or extracted_child_id

		if not device_id:
			raise ValueError("device_id is required. Either select an entity or provide device_id manually.")
		if not child_id:
			child_id = resolve_service_child(hass, coordinator.data, call, device_id)

		_LOGGER.info(f"Service called: reset_bonus for device {device_id}")
		success = await coordinator.async_reset_bonus(device_id, child_id)
		if success is None:
			_LOGGER.debug(f"No time bonus to reset on device {device_id}")
			return
		if not success:
			raise HomeAssistantError(f"Family Link did not reset the time bonus of device {device_id} (see the log for details)")
		_LOGGER.info(f"Successfully reset the time bonus of device {device_id}")
		await coordinator.async_request_refresh()

	def _policy_toggle_handler(policy: str, label: str, enable: bool):
		"""Handler of enable_/disable_ bedtime, school_time and daily_limit."""
		action = f"{'enable' if enable else 'disable'} {label}"

		async def handler(call: ServiceCall) -> None:
			_require_client()
			child_id = resolve_service_child(hass, coordinator.data, call)
			_LOGGER.info(f"Service called: {action} (child_id: {child_id})")
			if not await coordinator.async_set_policy(child_id, policy, enable):
				raise HomeAssistantError(f"Family Link did not {action} (see the log for details)")
			_LOGGER.info(f"Successfully did {action}")
			await coordinator.async_request_refresh()

		return handler

	handle_enable_bedtime = _policy_toggle_handler("bedtime", "bedtime", True)
	handle_disable_bedtime = _policy_toggle_handler("bedtime", "bedtime", False)
	handle_enable_school_time = _policy_toggle_handler("school_time", "school time", True)
	handle_disable_school_time = _policy_toggle_handler("school_time", "school time", False)
	handle_enable_daily_limit = _policy_toggle_handler("daily_limit", "daily limit", True)
	handle_disable_daily_limit = _policy_toggle_handler("daily_limit", "daily limit", False)

	async def handle_set_daily_limit(call: ServiceCall) -> None:
		"""Handle set_daily_limit service call."""
		_require_client()
		daily_minutes = call.data["daily_minutes"]

		# Get device_id and child_id from entity or direct parameters
		entity_id = call.data.get("entity_id")
		device_id = call.data.get("device_id")
		child_id = call.data.get("child_id")

		# If entity_id provided, extract IDs from entity attributes
		if entity_id:
			extracted_device_id, extracted_child_id = extract_ids_from_entity(hass, entity_id, require_device_id=True)
			device_id = device_id or extracted_device_id
			child_id = child_id or extracted_child_id

		day = call.data.get("day")
		today = dt_util.now().isoweekday()

		# A child_id on its own targets every device of that child (issue
		# #148): the daily limit is a per-device override on Google's side,
		# so the call is fanned out to each known device of the child that
		# takes time limits (not a Google TV, #173).
		if device_id:
			device_ids = [device_id]
			if not child_id:
				child_id = resolve_service_child(hass, coordinator.data, call, device_id)
		elif child_id:
			device_ids = time_limit_device_ids(coordinator.data, child_id)
		else:
			raise ValueError(
				"device_id or child_id is required. Either select an entity or "
				"provide one of them manually."
			)

		# Limit switched off: only the weekly row is written and the limit stays
		# off. Google enforces today's override even then, which blocked the
		# phone during a week without limit (2026-11-09)
		limit_on = not await coordinator.client.async_is_daily_limit_off(child_id)
		if not limit_on and day is None:
			day = today
		# Today's quota is a per-device override; another weekday is a weekly
		# row of the child and needs no device at all
		posts_override = limit_on and (day is None or day == today)
		if posts_override and not device_ids:
			raise ValueError(
				f"No device of child_id {child_id} takes a daily limit. Check the "
				"child_id or select a device entity instead."
			)

		_LOGGER.info(
			f"Service called: set_daily_limit ({daily_minutes} minutes) for "
			f"child {child_id}, {len(device_ids)} device(s): {', '.join(device_ids)}"
		)

		results: dict[str, bool] = {}
		# Declared to strict mode BEFORE the writes: the client verifies
		# each override for several seconds, and a refresh in between must
		# not find the old reference and put the old quota back
		recorded: dict[int, tuple[int | None, bool | None] | None] = {}
		recorded_devices: dict[str, tuple[int | None, bool | None] | None] = {}

		def restore_references() -> None:
			"""Put back the references of the writes Google did not take.

			Last recorded first, so the daily limit reference ends as before.
			"""
			for target_device_id, previous in reversed(list(recorded_devices.items())):
				if not results.get(target_device_id):
					coordinator.restore_daily_limit_minutes(child_id, today, previous, device_id=target_device_id)
			if not results.get("weekly"):
				for ref_day, previous in reversed(list(recorded.items())):
					coordinator.restore_daily_limit_minutes(child_id, ref_day, previous)

		try:
			if day is not None:
				# A weekday: the weekly quota of that day, as the app's weekly
				# screen writes it. Today also gets the override below so the
				# change applies at once.
				recorded[day] = coordinator.record_daily_limit_minutes(child_id, daily_minutes, day, limit_on)
				results["weekly"] = await coordinator.client.async_set_weekly_daily_limit(
					day, daily_minutes, child_id, limit_on
				)
			# Today's quota is an override per device, for today only: strict mode
			# keeps it per device until midnight and leaves the weekly row alone
			# (a child-wide reference for today rewrote the weekday's weekly quota)
			if posts_override:
				if today not in recorded:
					for target_device_id in device_ids:
						recorded_devices[target_device_id] = coordinator.record_daily_limit_minutes(
							child_id, daily_minutes, today, device_id=target_device_id
						)
				for target_device_id in device_ids:
					results[target_device_id] = await coordinator.client.async_set_daily_limit(
						daily_minutes=daily_minutes,
						device_id=target_device_id,
						account_id=child_id,
					)
			failed = [d for d, ok in results.items() if not ok]
			if failed:
				_LOGGER.error(f"Failed to set daily limit for device(s): {', '.join(failed)}")
			if failed and len(failed) == len(results):
				# Nothing was taken: the references go back to what they were
				restore_references()
			if len(failed) < len(results):
				_LOGGER.info(
					f"Successfully set daily limit to {daily_minutes} minutes for "
					f"{len(device_ids) - len(failed)} device(s)"
				)
				await coordinator.async_request_refresh()
			if failed:
				# Surface the failure to the caller (automation trace, UI)
				# instead of a silent log line: since #157 the client reads
				# the value back, so a False here means Google accepted the
				# request but did not apply it, or rejected it outright.
				# A device that takes time limits but has no time-limit data yet
				# (newly supervised) cannot take an override; say so rather than
				# send the user to the log. "weekly" and devices the coordinator
				# does not know or that never take time limits get no hint.
				untimed = devices_not_listed_yet(coordinator.data, failed)
				hint = (
					f" Google has no time limits for device(s) {', '.join(untimed)} yet: "
					"a newly supervised device is only listed after a while (about 30 "
					"minutes seen), try again later."
					if untimed
					else ""
				)
				raise HomeAssistantError(
					f"Daily limit of {daily_minutes} minutes was not applied for "
					f"device(s): {', '.join(failed)}.{hint} See the Family Link log for "
					"the slot used and the value observed."
				)
		except Exception as err:
			if not isinstance(err, HomeAssistantError):
				# A write that raised (expired session, network): its reference
				# goes back too. A HomeAssistantError reports failed results,
				# whose references were handled above.
				restore_references()
			_LOGGER.error(f"Error setting daily limit: {err}")
			raise

	async def handle_set_bedtime(call: ServiceCall) -> None:
		"""Handle set_bedtime service call."""
		_require_client()
		start_time = bedtime_start_from_ha(_hhmm(call.data["start_time"]))
		end_time = _hhmm(call.data["end_time"])
		day = call.data.get("day")  # Optional, defaults to today
		scope = call.data.get("scope", "weekly")
		child_id = resolve_service_child(hass, coordinator.data, call)

		# Convert day to int if provided as string (from UI selector)
		if day is not None:
			day = int(day)

		_LOGGER.info(f"Service called: set_bedtime ({start_time}-{end_time}) for day={day or 'today'} scope={scope}")

		# Strict mode leaves the hours alone while they are written (they are
		# the reference only once Google took them)
		async with coordinator._ha_write(f"{child_id}:bedtime_hours"):
			try:
				success = await coordinator.client.async_set_bedtime(
					start_time=start_time,
					end_time=end_time,
					day=day,
					account_id=child_id,
					scope=scope,
				)
			except Exception as err:
				_LOGGER.error(f"Error setting bedtime: {err}")
				raise
			if not success:
				raise HomeAssistantError(f"Family Link rejected bedtime {start_time}-{end_time} (see the log for details)")
			_LOGGER.info(f"Successfully set bedtime {start_time}-{end_time}")
			if scope == "weekly":
				coordinator.record_bedtime_hours(child_id, day, parse_time_string(start_time), parse_time_string(end_time))
		await coordinator.async_request_refresh()

	async def handle_set_school_time(call: ServiceCall) -> None:
		"""Handle set_school_time service call (school time start and finish)."""
		_require_client()

		start_time = _hhmm(call.data["start_time"]) if call.data.get("start_time") else None
		end_time = _hhmm(call.data["end_time"]) if call.data.get("end_time") else None
		windows = call.data.get("windows")
		enabled = call.data.get("enabled")
		day = call.data.get("day")
		scope = call.data.get("scope", "weekly")

		if enabled is not None and (windows is not None or start_time or end_time):
			raise ServiceValidationError("enabled switches the day on or off on its own: no start_time, end_time or windows with it.")
		if windows is not None and (start_time or end_time):
			raise ServiceValidationError("Pass either start_time and end_time, or windows, not both.")
		if enabled is None and windows is None and not (start_time and end_time):
			raise ServiceValidationError("Pass start_time and end_time, windows (every window of the day), or enabled.")
		if (windows is not None or enabled is not None) and scope != "weekly":
			raise ServiceValidationError("windows and enabled edit the weekly schedule only: use scope weekly.")

		child_id = resolve_service_child(hass, coordinator.data, call)

		if day is not None:
			day = int(day)

		if enabled is not None:
			_LOGGER.info(f"Service called: set_school_time enabled={enabled} for day={day or 'today'}")
			success = await coordinator.client.async_set_school_time_day_enabled(
				enabled=enabled,
				day=day,
				account_id=child_id,
			)
			if not success:
				raise HomeAssistantError(
					f"Family Link rejected switching the school time of day {day or 'today'} "
					f"{'on' if enabled else 'off'} (see the log for details)"
				)
			await coordinator.async_request_refresh()
			return

		if windows is not None:
			# "08:00-12:00" -> ("08:00", "12:00"); the schema already checked the shape
			pairs = [tuple(_hhmm(part) for part in window.split("-", 1)) for window in windows]
			shown = ", ".join(f"{s}-{e}" for s, e in pairs)
			_LOGGER.info(f"Service called: set_school_time windows {shown} for day={day or 'today'}")
			success = await coordinator.client.async_set_school_time_windows(
				windows=pairs,
				day=day,
				account_id=child_id,
			)
			if not success:
				raise HomeAssistantError(
					f"Family Link rejected the school time windows {shown} (see the log for details)"
				)
			await coordinator.async_request_refresh()
			return

		_LOGGER.info(f"Service called: set_school_time ({start_time}-{end_time}) for day={day or 'today'} scope={scope}")

		success = await coordinator.client.async_set_school_time(
			start_time=start_time,
			end_time=end_time,
			day=day,
			account_id=child_id,
			scope=scope,
		)
		if not success:
			raise HomeAssistantError(
				f"Family Link rejected school time {start_time}-{end_time} (see the log for details)"
			)
		await coordinator.async_request_refresh()

	async def handle_set_downtime_unlimited_apps(call: ServiceCall) -> None:
		"""Handle set_downtime_unlimited_apps service call (apps with unlimited time during downtime)."""
		_require_client()
		allow = call.data["allow"]
		child_id = resolve_service_child(hass, coordinator.data, call)

		_LOGGER.info(f"Service called: set_downtime_unlimited_apps (allow={allow})")

		success = await coordinator.client.async_set_downtime_unlimited_apps(allow=allow, account_id=child_id)
		if not success:
			raise HomeAssistantError(
				"Family Link rejected the unlimited apps during downtime setting (see the log for details)"
			)
		await coordinator.async_request_refresh()

	async def handle_refresh_location(call: ServiceCall) -> None:
		"""Handle refresh_location service call - request fresh location from device."""
		_require_client()
		entity_id = call.data.get("entity_id")
		child_id = call.data.get("child_id")

		# If entity_id provided, extract child_id from entity attributes
		if entity_id and not child_id:
			_, child_id = extract_ids_from_entity(hass, entity_id)
			if not child_id:
				# Not every child: a wrong entity must not refresh them all
				raise ServiceValidationError(
					f"Entity {entity_id} does not belong to a Family Link child. Select an "
					"entity of the child, or pass child_id."
				)

		if child_id:
			targets = [(child_id, f"child {child_id}")]
		else:
			targets = [(c["id"], c["name"]) for c in await coordinator.client.async_get_all_supervised_children()]
		_LOGGER.info(f"Service called: refresh_location ({'all children' if not child_id else f'child_id: {child_id}'})")
		failed = []
		for account_id, name in targets:
			# One child failing must not leave the next ones without a refresh
			try:
				location = await coordinator.client.async_get_location(account_id=account_id, refresh=True)
			except NetworkError as err:
				_LOGGER.warning(f"Failed to refresh the location of {name}: {err}")
				failed.append(name)
				continue
			# No coordinates in the log: it ends up pasted in public issues
			if location:
				_LOGGER.info(f"Refreshed the location of {name}")
			else:
				_LOGGER.warning(f"No location data returned for {name}")
		await coordinator.async_request_refresh()
		if failed:
			raise HomeAssistantError(f"Family Link did not refresh the location of {', '.join(failed)} (see the log for details)")

	# Register services
	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_BLOCK_DEVICE_FOR_SCHOOL,
		handle_block_device_for_school,
		schema=SCHEMA_BLOCK_DEVICE_FOR_SCHOOL,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_UNBLOCK_ALL_APPS,
		handle_unblock_all_apps,
		schema=SCHEMA_UNBLOCK_ALL_APPS,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_BLOCK_APP,
		handle_block_app,
		schema=SCHEMA_BLOCK_APP,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_UNBLOCK_APP,
		handle_unblock_app,
		schema=SCHEMA_UNBLOCK_APP,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_APP_DAILY_LIMIT,
		handle_set_app_daily_limit,
		schema=SCHEMA_SET_APP_DAILY_LIMIT,
	)

	async def handle_set_update_interval(call: ServiceCall) -> None:
		"""Handle set_update_interval - change the polling interval at runtime (issue #156).

		The new interval applies to every coordinator of the integration and lasts
		until the next restart or reload, after which the value from the options
		takes over again. Not persisted on purpose: an automation that lengthens
		the interval at bedtime and shortens it in the morning must not leave the
		configured value changed behind the user's back.
		"""
		seconds = call.data["seconds"]
		interval = timedelta(seconds=seconds)
		coordinators = [
			c for c in hass.data.get(DOMAIN, {}).values()
			if isinstance(c, FamilyLinkDataUpdateCoordinator)
		]
		for coord in coordinators:
			previous = coord.update_interval
			coord.update_interval = interval
			_LOGGER.info(
				f"Service called: set_update_interval - polling every {seconds}s "
				f"(was {int(previous.total_seconds()) if previous else '?'}s, "
				f"until the next reload or restart)"
			)

	async def handle_ring_device(call: ServiceCall) -> None:
		"""Handle ring_device service call - make the device sound."""
		_require_client()
		entity_id = call.data.get("entity_id")
		device_id = call.data.get("device_id")
		child_id = call.data.get("child_id")

		# If entity_id provided, extract IDs from entity attributes
		if entity_id:
			extracted_device_id, extracted_child_id = extract_ids_from_entity(hass, entity_id, require_device_id=True)
			device_id = device_id or extracted_device_id
			child_id = child_id or extracted_child_id

		if not device_id:
			raise ValueError("device_id is required. Either select an entity or provide device_id manually.")
		if not child_id:
			child_id = resolve_service_child(hass, coordinator.data, call, device_id)

		_LOGGER.info(f"Service called: ring_device for device {device_id}")

		try:
			success = await coordinator.client.async_ring_device(
				device_id=device_id,
				child_id=child_id,
			)
		except Exception as err:
			_LOGGER.error(f"Error ringing device: {err}")
			raise
		if not success:
			raise HomeAssistantError(f"Family Link did not ring device {device_id} (see the log for details)")
		_LOGGER.info(f"Successfully rang device {device_id}")

	# Register time management services
	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_ADD_TIME_BONUS,
		handle_add_time_bonus,
		schema=SCHEMA_ADD_TIME_BONUS,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_RESET_BONUS,
		handle_reset_bonus,
		schema=SCHEMA_RESET_BONUS,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_ENABLE_BEDTIME,
		handle_enable_bedtime,
		schema=SCHEMA_ENABLE_BEDTIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_DISABLE_BEDTIME,
		handle_disable_bedtime,
		schema=SCHEMA_DISABLE_BEDTIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_ENABLE_SCHOOL_TIME,
		handle_enable_school_time,
		schema=SCHEMA_ENABLE_SCHOOL_TIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_DISABLE_SCHOOL_TIME,
		handle_disable_school_time,
		schema=SCHEMA_DISABLE_SCHOOL_TIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_ENABLE_DAILY_LIMIT,
		handle_enable_daily_limit,
		schema=SCHEMA_ENABLE_DAILY_LIMIT,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_DISABLE_DAILY_LIMIT,
		handle_disable_daily_limit,
		schema=SCHEMA_DISABLE_DAILY_LIMIT,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_DAILY_LIMIT,
		handle_set_daily_limit,
		schema=SCHEMA_SET_DAILY_LIMIT,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_BEDTIME,
		handle_set_bedtime,
		schema=SCHEMA_SET_BEDTIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_SCHOOL_TIME,
		handle_set_school_time,
		schema=SCHEMA_SET_SCHOOL_TIME,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_DOWNTIME_UNLIMITED_APPS,
		handle_set_downtime_unlimited_apps,
		schema=SCHEMA_SET_DOWNTIME_UNLIMITED_APPS,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_REFRESH_LOCATION,
		handle_refresh_location,
		schema=SCHEMA_REFRESH_LOCATION,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_RING_DEVICE,
		handle_ring_device,
		schema=SCHEMA_RING_DEVICE,
	)

	async_register_guarded_service(
		hass,
		DOMAIN,
		SERVICE_SET_UPDATE_INTERVAL,
		handle_set_update_interval,
		schema=SCHEMA_SET_UPDATE_INTERVAL,
	)

	_LOGGER.debug("Family Link services registered")


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
	"""Delete the data saved for a fast start of this entry."""
	await Store(hass, LAST_DATA_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.last_data").async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
	"""Unload a config entry."""
	_LOGGER.debug("Unloading Family Link integration")

	# Unload platforms
	unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

	if unload_ok:
		# Remove coordinator from hass data
		coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)

		# Clean up coordinator resources
		if coordinator is not None:
			await coordinator.async_cleanup()

		# Unregister services if this was the last entry
		if not hass.data.get(DOMAIN):
			hass.services.async_remove(DOMAIN, SERVICE_BLOCK_DEVICE_FOR_SCHOOL)
			hass.services.async_remove(DOMAIN, SERVICE_UNBLOCK_ALL_APPS)
			hass.services.async_remove(DOMAIN, SERVICE_BLOCK_APP)
			hass.services.async_remove(DOMAIN, SERVICE_UNBLOCK_APP)
			hass.services.async_remove(DOMAIN, SERVICE_SET_APP_DAILY_LIMIT)
			hass.services.async_remove(DOMAIN, SERVICE_ADD_TIME_BONUS)
			hass.services.async_remove(DOMAIN, SERVICE_RESET_BONUS)
			hass.services.async_remove(DOMAIN, SERVICE_ENABLE_BEDTIME)
			hass.services.async_remove(DOMAIN, SERVICE_DISABLE_BEDTIME)
			hass.services.async_remove(DOMAIN, SERVICE_ENABLE_SCHOOL_TIME)
			hass.services.async_remove(DOMAIN, SERVICE_DISABLE_SCHOOL_TIME)
			hass.services.async_remove(DOMAIN, SERVICE_ENABLE_DAILY_LIMIT)
			hass.services.async_remove(DOMAIN, SERVICE_DISABLE_DAILY_LIMIT)
			hass.services.async_remove(DOMAIN, SERVICE_SET_DAILY_LIMIT)
			hass.services.async_remove(DOMAIN, SERVICE_SET_BEDTIME)
			hass.services.async_remove(DOMAIN, SERVICE_SET_SCHOOL_TIME)
			hass.services.async_remove(DOMAIN, SERVICE_SET_DOWNTIME_UNLIMITED_APPS)
			hass.services.async_remove(DOMAIN, SERVICE_REFRESH_LOCATION)
			hass.services.async_remove(DOMAIN, SERVICE_RING_DEVICE)
			hass.services.async_remove(DOMAIN, SERVICE_SET_UPDATE_INTERVAL)
			async_remove_app_pause_services(hass)
			async_remove_website_services(hass)
			_LOGGER.debug("Family Link services unregistered")

	return unload_ok


async def async_remove_config_entry_device(
	hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
	"""Let the user delete a device Google no longer lists, e.g. a reset phone.

	A child's hub or a device still in the latest data would come back on the
	next refresh, so those stay. Without data there is nothing to judge by.
	"""
	coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
	data = getattr(coordinator, "data", None)
	if not data:
		return False
	listed = set()
	for child in data.get("children_data", []):
		listed.add(child.get("child_id"))
		for device in child.get("devices", []):
			listed.add(f"{child.get('child_id')}_{device.get('id')}")
	return not any(domain == DOMAIN and identifier in listed for domain, identifier in device_entry.identifiers)
