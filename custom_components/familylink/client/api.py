"""API client for Google Family Link integration."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..auth.addon_client import AddonCookieClient
from ..const import (
	DEFAULT_TIMEOUT,
	CONF_API_KEY,
	CONF_AUTH_SOURCE,
	CONF_AUTH_URL,
	DEVICE_LOCK_ACTION,
	DEVICE_RESTRICTION_CODES,
	DEVICE_RING_ACTION_CODE,
	DEVICE_UNLOCK_ACTION,
	LOGGER_NAME,
)
from ..exceptions import (
	AuthenticationError,
	DeviceControlError,
	NetworkError,
	SessionExpiredError,
)
from ..schedules import (
	DOWNTIME_SETTING_UNLIMITED_APPS,
	SCHOOL_TIME_SETTING_UNLIMITED_APPS,
	WINDOW_BEDTIME,
	WINDOW_SCHOOL_TIME,
	classify_window_row,
	DAY_CODES,
	daily_limit_override_ids,
	daily_limit_week,
	parse_daily_limit_overrides,
	parse_daily_limit_schedule,
	parse_unlimited_apps,
	find_daily_limit_slot_id,
	parse_time_string,
	parse_window_schedule_items,
)

_LOGGER = logging.getLogger(LOGGER_NAME)

_unreadable_logged: dict[str, float] = {}


def _warn_unreadable(key: str, message: str, raw: Any) -> None:
	"""Warn, at most every 15 minutes per key, about an answer of Google that cannot be read.

	The raw text is the only way to know what Google sent: a device that is not
	read disappears from Home Assistant, and strict mode cannot see it.
	"""
	now = time.monotonic()
	if now - _unreadable_logged.get(key, -1e9) < 900:
		return
	_unreadable_logged[key] = now
	_LOGGER.warning("%s: %s", message, str(raw)[:3000])


def _transient(err_or_status: Any) -> bool:
	"""Google's own hiccups (429, 5xx, a timeout, a dropped connection).

	They are retried at the next refresh and come in waves, so the API layer logs
	them at debug and the coordinator warns once.
	"""
	status = err_or_status if isinstance(err_or_status, int) else getattr(err_or_status, "status", None)
	return (isinstance(status, int) and (status == 429 or status >= 500)) or isinstance(
		err_or_status, (asyncio.TimeoutError, aiohttp.ClientConnectionError)
	)


def _describe(err: BaseException) -> str:
	"""The error's text, or its type when it has none (a timeout).

	Never repr(): a ClientResponseError's repr carries the request headers, Cookie included.
	"""
	return str(err) or type(err).__name__


def _http_error(message: str, status: int) -> NetworkError:
	"""A NetworkError that remembers the HTTP status, for _transient."""
	err = NetworkError(message)
	err.status = status
	return err


def _log_failure(err_or_status: Any, msg: str, *args: Any) -> None:
	_LOGGER.log(logging.DEBUG if _transient(err_or_status) else logging.ERROR, msg, *args)


def _domain_priority(domain: str) -> int:
	"""Rank of a cookie's domain, lowest first: google.com, then other domains, then regional TLDs.

	The same cookie (SAPISID) can exist for .google.com and .google.com.au; the
	SAPISIDHASH and the Cookie header must both use the .google.com one (#92).
	"""
	domain = domain.lower().lstrip(".")
	if domain == "google.com":
		return 0
	if domain.startswith("google.com.") or domain.startswith("google.co."):
		return 2
	return 1


class FamilyLinkClient:
	"""Client for interacting with Google Family Link API."""

	# Google Family Link API endpoints (reverse-engineered)
	BASE_URL = "https://kidsmanagement-pa.clients6.google.com/kidsmanagement/v1"
	# What the web app calls; the REST people/{id}/restrictions:listByGroups answers 404
	RESTRICTIONS_URL = (
		"https://kidsmanagement-pa.clients6.google.com/$rpc/"
		"google.kidsmanagement.v1.KidsManagementService/ListRestrictionsByGroups"
	)
	ORIGIN = "https://familylink.google.com"
	API_KEY = "AIzaSyAQb1gupaJhY3CXQy2xmTwJMcjmot3M2hw"

	# Maximum session age before recreating (seconds)
	# SAPISIDHASH timestamp must stay fresh for Google API authentication
	SESSION_MAX_AGE = 1800  # 30 minutes

	# LocationRefreshMode enum values for the kidsmanagement location endpoint.
	# Google changed this field to reject the string names ("REFRESH" /
	# "DO_NOT_REFRESH") and now only accepts the numeric enum values, so the
	# string form returns HTTP 400 "Invalid value at 'location_refresh_mode'".
	LOCATION_REFRESH_MODE_DO_NOT_REFRESH = "1"
	LOCATION_REFRESH_MODE_REFRESH = "2"

	# How long a fetched weekly schedule stays usable for slot-id lookups.
	# Writing a full week issues one call per day, so this collapses seven
	# fetches into one while staying short enough that an out-of-band schedule
	# change is picked up on the next write.
	_WEEKLY_SLOT_CACHE_TTL = 60  # seconds

	def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
		"""Initialize the Family Link client."""
		self.hass = hass
		self.config = config
		# Keep the endpoint and credential separate throughout the runtime.
		self.addon_client = AddonCookieClient(
			hass,
			auth_url=config.get(CONF_AUTH_URL),
			api_key=config.get(CONF_API_KEY),
			auth_source=config.get(CONF_AUTH_SOURCE),
		)
		self._session: aiohttp.ClientSession | None = None
		self._session_lock = asyncio.Lock()
		self._session_created_at: float = 0  # Track session age for SAPISIDHASH refresh
		self.request_timeout: int = DEFAULT_TIMEOUT  # seconds, the Timeout option (set by the coordinator)
		self._cookies: list[dict[str, Any]] | None = None
		self._account_id: str | None = None  # Cached supervised child ID
		# Lock and unlock override records already logged (one log line each)
		self._logged_overrides: set[str] = set()
		# account_id -> (fetched_at, raw timeLimit response) for weekly slot ids
		self._weekly_slot_cache: dict[str, tuple[float, Any]] = {}
		# A lock from Home Assistant keeps the "always allowed" apps reachable
		# from the lock screen (override code 7) unless the option says otherwise
		# (issue #175). Set by the coordinator from the config entry options.
		self.lock_keeps_allowed_apps: bool = True

	@staticmethod
	def _validate_id(value: str, name: str = "ID") -> str:
		"""Validate that an ID is safe for URL interpolation."""
		# fullmatch, not match with '$': '$' also matches before a trailing newline
		if not value or not re.fullmatch(r'[a-zA-Z0-9_\-]+', value):
			raise ValueError(f"Invalid {name}: contains disallowed characters")
		return value

	def _people_url(self, account_id: str, suffix: str) -> str:
		"""Build a /people/{account_id}/... URL with a validated account ID."""
		self._validate_id(account_id, "account_id")
		return f"{self.BASE_URL}/people/{account_id}/{suffix}"

	async def async_authenticate(self) -> None:
		"""Authenticate with Family Link."""
		# Load cookies from add-on (single round-trip; load_cookies already
		# tries API then file fallback)
		_LOGGER.debug("Loading cookies from Family Link Auth add-on")

		self._cookies = await self.addon_client.load_cookies()

		if not self._cookies:
			if getattr(self.addon_client, "last_fetch_status", None) == 403:
				raise AuthenticationError(
					"Authentication server rejected the configured cookie API key "
					"(403). Verify the separate API key setting."
				)
			raise AuthenticationError(
				"No cookies found. Please use the Family Link Auth add-on to authenticate first."
			)

		_LOGGER.info(f"Successfully loaded {len(self._cookies)} cookies from add-on")

	async def async_refresh_session(self) -> None:
		"""Refresh the authentication session."""
		# Clear current cookies and reload from add-on
		self._cookies = None

		# CRITICAL: Also clear cached cookie dict and header to force rebuild
		# Without this, the retry mechanism would reuse stale cached cookies
		if hasattr(self, '_cookie_dict'):
			del self._cookie_dict
		if hasattr(self, '_cookie_header'):
			del self._cookie_header

		if self._session:
			await self._session.close()
			self._session = None

		await self.async_authenticate()

	def is_authenticated(self) -> bool:
		"""Check if we have valid cookies."""
		return self._cookies is not None and len(self._cookies) > 0

	def _generate_sapisidhash(self, sapisid: str, origin: str) -> str:
		"""Generate SAPISIDHASH token for Google API authorization.

		Args:
			sapisid: The SAPISID cookie value
			origin: The origin URL (e.g., 'https://familylink.google.com')

		Returns:
			The SAPISIDHASH string in format: "{timestamp}_{sha1_hash}"
		"""
		timestamp = int(time.time())  # Unix timestamp in seconds
		to_hash = f"{timestamp} {sapisid} {origin}"
		sha1_hash = hashlib.sha1(to_hash.encode("utf-8")).hexdigest()
		sapisidhash = f"{timestamp}_{sha1_hash}"
		_LOGGER.debug(f"Generated SAPISIDHASH with timestamp={timestamp}, hash={sha1_hash[:16]}...")
		return sapisidhash

	def _get_cookies_dict(self) -> dict[str, str]:
		"""Get cookies as a simple dict for passing to requests.

		CookieJar doesn't work properly with cross-domain cookies from Playwright,
		so we pass cookies directly in each request instead.

		When multiple cookies have the same name from different domains,
		we prioritize .google.com over regional TLDs like .google.com.au
		"""
		if not hasattr(self, '_cookie_dict'):
			self._cookie_dict = {}
			cookie_domains = {}  # Track which domain each cookie came from

			if self._cookies:
				for cookie in self._cookies:
					cookie_name = cookie.get("name", "")
					cookie_value = cookie.get("value", "")
					cookie_domain = cookie.get("domain", "").lower().lstrip(".")

					if cookie_name and cookie_value:
						# Strip quotes from cookie values (Playwright may add them)
						cookie_value = cookie_value.strip('"')

						# Check if we already have this cookie from a different domain
						if cookie_name in self._cookie_dict:
							existing_domain = cookie_domains.get(cookie_name, "")

							# Only replace if new domain has higher priority (lower value)
							if _domain_priority(cookie_domain) < _domain_priority(existing_domain):
								_LOGGER.debug(
									f"Cookie '{cookie_name}': replacing {existing_domain} with {cookie_domain} (higher priority)"
								)
								self._cookie_dict[cookie_name] = cookie_value
								cookie_domains[cookie_name] = cookie_domain
							else:
								_LOGGER.debug(
									f"Cookie '{cookie_name}': keeping {existing_domain} over {cookie_domain}"
								)
						else:
							self._cookie_dict[cookie_name] = cookie_value
							cookie_domains[cookie_name] = cookie_domain

				_LOGGER.debug(f"Built cookie dict with {len(self._cookie_dict)} cookies: {list(self._cookie_dict.keys())}")
		return self._cookie_dict

	def _get_cookie_header(self) -> str:
		"""Build Cookie header string manually to avoid aiohttp adding quotes.

		aiohttp automatically adds quotes around cookie values containing special chars like /,
		but Google/Playwright don't use this - they send raw values without quotes.
		"""
		if not hasattr(self, '_cookie_header'):
			cookies_dict = self._get_cookies_dict()
			# Build cookie header as: "name1=value1; name2=value2; ..."
			# No quotes around values, even if they contain /
			cookie_parts = [f"{name}={value}" for name, value in cookies_dict.items()]
			self._cookie_header = "; ".join(cookie_parts)
			_LOGGER.debug(f"Built Cookie header with {len(cookies_dict)} cookies (length: {len(self._cookie_header)} chars)")
		return self._cookie_header

	async def _get_session(self) -> aiohttp.ClientSession:
		"""Get or create HTTP session with proper headers."""
		try:
			await asyncio.wait_for(self._session_lock.acquire(), timeout=60)
		except asyncio.TimeoutError:
			_LOGGER.error("Timed out waiting for session lock (60s) — possible deadlock")
			raise
		try:
			# Recreate session if SAPISIDHASH timestamp is too old
			if self._session is not None and (time.time() - self._session_created_at) > self.SESSION_MAX_AGE:
				_LOGGER.debug("Session SAPISIDHASH is stale (>%ds), recreating session", self.SESSION_MAX_AGE)
				# A write in several requests (bedtime: weekly policy, then tonight) may still
				# hold the old session: close it a little later, not under that write
				old = self._session
				asyncio.get_running_loop().call_later(120, lambda: asyncio.ensure_future(old.close()))
				self._session = None

			if self._session is None:
				# Extract SAPISID cookie for authentication
				sapisid = None
				sapisid_domain = None

				_LOGGER.debug("Creating new session with authentication")

				if self._cookies:
					_LOGGER.debug(f"Processing {len(self._cookies)} cookies for SAPISID")

					# Collect all SAPISID cookies and prioritize .google.com over regional domains
					sapisid_candidates = []

					for cookie in self._cookies:
						cookie_name = cookie.get("name", "")
						cookie_domain = cookie.get("domain", "")

						if cookie_name == "SAPISID":
							domain_lower = cookie_domain.lower().lstrip(".")
							if domain_lower.startswith("google.") or ".google." in domain_lower:
								cookie_value = cookie.get("value", "").strip('"')
								sapisid_candidates.append({
									"value": cookie_value,
									"domain": cookie_domain,
									"domain_lower": domain_lower
								})
								_LOGGER.debug(f"✓ Found SAPISID cookie with domain: {cookie_domain}")
							else:
								_LOGGER.warning(f"Found SAPISID but wrong domain: {cookie_domain} (expected google.* domain)")

					if sapisid_candidates:
						sapisid_candidates.sort(key=lambda candidate: _domain_priority(candidate["domain_lower"]))
						best_candidate = sapisid_candidates[0]
						sapisid = best_candidate["value"]
						sapisid_domain = best_candidate["domain"]

						if len(sapisid_candidates) > 1:
							_LOGGER.info(
								f"Found {len(sapisid_candidates)} SAPISID cookies, "
								f"using {sapisid_domain} (prioritized over regional domains)"
							)
						_LOGGER.debug(f"Selected SAPISID from domain: {sapisid_domain}")
						_LOGGER.debug("SAPISID cookie found")

				if not sapisid:
					_LOGGER.error("✗ SAPISID cookie not found in authentication data")
					raise AuthenticationError("SAPISID cookie not found in authentication data")

				sapisidhash = self._generate_sapisidhash(sapisid, self.ORIGIN)
				_LOGGER.debug("Generated SAPISIDHASH for session")

				headers = {
					"User-Agent": (
						"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
						"AppleWebKit/537.36 (KHTML, like Gecko) "
						"Chrome/120.0.0.0 Safari/537.36"
					),
					"Origin": self.ORIGIN,
					"Content-Type": "application/json+protobuf",
					"X-Goog-Api-Key": self.API_KEY,
					"Authorization": f"SAPISIDHASH {sapisidhash}",
				}

				_LOGGER.debug(f"Session headers: Origin={self.ORIGIN}")

				self._session = aiohttp.ClientSession(
					headers=headers,
					timeout=aiohttp.ClientTimeout(total=self.request_timeout),
				)
				self._session_created_at = time.time()
				_LOGGER.debug("✓ Session created successfully")

			return self._session
		finally:
			self._session_lock.release()

	async def async_get_family_members(self) -> dict[str, Any]:
		"""Get list of all family members.

		Returns:
			Family members data including parents and supervised children.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			url = f"{self.BASE_URL}/families/mine/members"
			_LOGGER.debug(f"Requesting: GET {url}")

			async with session.get(
				url,
				headers={
					"Content-Type": "application/json",
					"Cookie": cookie_header
				}
			) as response:
				_LOGGER.debug(f"Response status: {response.status}")

				if response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "API Error %s: %s", response.status, response_text[:500])

				response.raise_for_status()
				data = await response.json()
				_LOGGER.debug(f"✓ Fetched {len(data.get('members', []))} family members")
				return data

		except aiohttp.ClientResponseError as err:
			if err.status == 401:
				_LOGGER.error("✗ 401 Unauthorized - Session expired")
				raise SessionExpiredError("Session expired, please re-authenticate") from err
			_log_failure(err, "Failed to fetch family members: %s", err)
			raise NetworkError(f"Failed to fetch family members: {_describe(err)}") from err
		except Exception as err:
			_log_failure(err, "Unexpected error fetching family members: %s", err)
			raise NetworkError(f"Failed to fetch family members: {_describe(err)}") from err

	async def async_get_supervised_child_id(self) -> str:
		"""Get the user ID of the first supervised child.

		Returns:
			User ID of the supervised child.

		Raises:
			ValueError: If no supervised child is found.
		"""
		if self._account_id:
			return self._account_id

		members_data = await self.async_get_family_members()

		for member in members_data.get("members", []):
			supervision_info = member.get("memberSupervisionInfo")
			if supervision_info and supervision_info.get("isSupervisedMember"):
				self._account_id = member["userId"]
				_LOGGER.debug(f"Found supervised child {self._account_id}")
				return self._account_id

		raise ValueError("No supervised child found in family")

	async def async_get_all_supervised_children(self) -> list[dict[str, str]]:
		"""Get all supervised children in the family.

		Returns:
			List of dictionaries with 'id' and 'name' for each supervised child.

		Raises:
			ValueError: If no supervised children are found.
		"""
		members_data = await self.async_get_family_members()
		children = []

		for member in members_data.get("members", []):
			supervision_info = member.get("memberSupervisionInfo")
			if supervision_info and supervision_info.get("isSupervisedMember"):
				child_id = member["userId"]
				child_name = member.get("profile", {}).get("displayName", "Unknown")
				children.append({"id": child_id, "name": child_name})
				_LOGGER.debug(f"Found supervised child: {child_name} (ID: {child_id})")

		if not children:
			raise ValueError("No supervised children found in family")

		_LOGGER.info(f"Found {len(children)} supervised children")
		return children

	async def async_get_apps_and_usage(self, account_id: str | None = None) -> dict[str, Any]:
		"""Get apps, devices, and usage data for a supervised account.

		Args:
			account_id: User ID of the supervised child (optional, uses cached ID if None)

		Returns:
			Complete apps and usage data including:
			- apps: List of installed apps with supervision settings
			- deviceInfo: List of devices
			- appUsageSessions: Daily screen time data per app
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Google expects multiple capabilities as separate URL parameters
			# ?capabilities=CAPABILITY_APP_USAGE_SESSION&capabilities=CAPABILITY_SUPERVISION_CAPABILITIES
			params = [
				("capabilities", "CAPABILITY_APP_USAGE_SESSION"),
				("capabilities", "CAPABILITY_SUPERVISION_CAPABILITIES"),
			]

			url = self._people_url(account_id, "appsandusage")
			_LOGGER.debug(f"Requesting: GET {url}")

			async with session.get(
				url,
				headers={
					"Content-Type": "application/json",
					"Cookie": cookie_header
				},
				params=params
			) as response:
				_LOGGER.debug(f"Response status: {response.status}")
				if response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "API Error %s: %s", response.status, response_text)
					_log_failure(response.status, "Request URL was: %s", url)

				response.raise_for_status()
				data = await response.json()
				_LOGGER.debug(
					f"✓ Fetched usage data: {len(data.get('apps', []))} apps, "
					f"{len(data.get('deviceInfo', []))} devices, "
					f"{len(data.get('appUsageSessions', []))} usage sessions"
				)
				return data

		except aiohttp.ClientResponseError as err:
			if err.status == 401:
				_LOGGER.error("✗ 401 Unauthorized - Session expired")
				raise SessionExpiredError("Session expired, please re-authenticate") from err
			_log_failure(err, "Failed to fetch apps and usage: %s", err)
			raise NetworkError(f"Failed to fetch apps and usage: {_describe(err)}") from err
		except Exception as err:
			_log_failure(err, "Unexpected error fetching apps and usage: %s", err)
			raise NetworkError(f"Failed to fetch apps and usage: {_describe(err)}") from err

	async def async_get_daily_screen_time(
		self,
		account_id: str | None = None,
		target_date: datetime | None = None,
		data: dict[str, Any] | None = None,
	) -> dict[str, Any]:
		"""Get total screen time for a specific date.

		Args:
			account_id: User ID of the supervised child (optional)
			target_date: Date to get screen time for (defaults to today)
			data: Already-fetched apps and usage data (optional). When provided,
				avoids an extra call to the appsandusage endpoint.

		Returns:
			Dictionary with:
			- total_seconds: Total screen time in seconds
			- formatted: Formatted time string (HH:MM:SS)
			- hours: Hours component
			- minutes: Minutes component
			- seconds: Seconds component
			- app_breakdown: Per-app usage breakdown
		"""
		if target_date is None:
			target_date = dt_util.now()

		try:
			if data is None:
				data = await self.async_get_apps_and_usage(account_id)
			total_seconds = 0
			app_breakdown = {}
			device_screen_time: dict[str, dict[str, Any]] = {}
			device_app_seconds: dict[tuple[str, str], float] = {}
			unattributed_sessions = 0

			# Extract devices map: deviceId -> friendlyName/model
			device_names: dict[str, str] = {}
			for dev in data.get("deviceInfo", []):
				dev_id = dev.get("deviceId")
				disp = dev.get("displayInfo", {})
				dev_name = disp.get("friendlyName") or disp.get("model") or dev_id
				if dev_id and dev_name:
					device_names[dev_id] = dev_name

			# Extract app to deviceIds mapping as fallback
			app_device_map: dict[str, list[str]] = {}
			for app in data.get("apps", []):
				pkg = app.get("packageName")
				dids = app.get("deviceIds", [])
				if pkg and dids:
					app_device_map[pkg] = dids

			all_sessions = data.get("appUsageSessions", [])
			_LOGGER.debug(f"Found {len(all_sessions)} total app usage sessions")
			if all_sessions:
				_LOGGER.debug(f"First session example: {all_sessions[0]}")

			for session in all_sessions:
				session_date = session.get("date", {})

				# Check if this session is for the target date
				if (session_date.get("year") == target_date.year and
					session_date.get("month") == target_date.month and
					session_date.get("day") == target_date.day):

					# Extract seconds from "1809.5s" format
					usage_str = session.get("usage", "0s")
					try:
						usage_seconds = float(usage_str.rstrip("s"))
					except (ValueError, TypeError):
						_LOGGER.debug("Invalid usage format: %s", usage_str)
						usage_seconds = 0
					total_seconds += usage_seconds

					# Track per-app usage
					package_name = session.get("appId", {}).get("androidAppPackageName", "unknown")
					app_breakdown[package_name] = app_breakdown.get(package_name, 0) + usage_seconds

					# Resolve device ID
					device_id = session.get("deviceMudId")
					if not device_id and package_name in app_device_map and len(app_device_map[package_name]) == 1:
						device_id = app_device_map[package_name][0]
					if not device_id:
						device_id = "unknown"
						unattributed_sessions += 1

					# Accumulate per (package, device)
					device_app_seconds[(package_name, device_id)] = (
						device_app_seconds.get((package_name, device_id), 0) + usage_seconds
					)

					# Accumulate per device
					if device_id not in device_screen_time:
						device_screen_time[device_id] = {
							"device_id": device_id,
							"name": device_names.get(device_id, "Unknown Device" if device_id == "unknown" else device_id),
							"total_seconds": 0.0,
							"app_breakdown": {},
						}
					device_screen_time[device_id]["total_seconds"] += usage_seconds
					device_screen_time[device_id]["app_breakdown"][package_name] = (
						device_screen_time[device_id]["app_breakdown"].get(package_name, 0) + usage_seconds
					)

			# Ensure all known devices exist in device_screen_time even with 0 usage
			for dev_id, dev_name in device_names.items():
				if dev_id not in device_screen_time:
					device_screen_time[dev_id] = {
						"device_id": dev_id,
						"name": dev_name,
						"total_seconds": 0.0,
						"app_breakdown": {},
					}

			# Compute formatted times and minutes for each device
			for dev_id, dinfo in device_screen_time.items():
				d_secs = dinfo["total_seconds"]
				d_hours = int(d_secs // 3600)
				d_mins = int((d_secs % 3600) // 60)
				d_seconds = int(d_secs % 60)
				dinfo["formatted"] = f"{d_hours:02d}:{d_mins:02d}:{d_seconds:02d}"
				dinfo["minutes"] = round(d_secs / 60, 1)
				dinfo["hours"] = d_hours

			# Build sorted app_device_usage list
			app_device_usage = []
			for (package_name, device_id), seconds in sorted(
				device_app_seconds.items(), key=lambda x: x[1], reverse=True
			):
				app_device_usage.append({
					"package": package_name,
					"device_id": device_id,
					"device": device_names.get(device_id, "Unknown Device" if device_id == "unknown" else device_id),
					"seconds": seconds,
				})

			# Convert to hours, minutes, seconds
			hours = int(total_seconds // 3600)
			minutes = int((total_seconds % 3600) // 60)
			seconds = int(total_seconds % 60)

			_LOGGER.debug(
				f"Daily screen time for {target_date.date()}: {hours:02d}:{minutes:02d}:{seconds:02d} "
				f"({len(app_breakdown)} apps, {total_seconds} total seconds, {len(device_screen_time)} devices)"
			)
			if unattributed_sessions:
				# A rename of `deviceMudId` by Google would show up here as every
				# session landing on the "Unknown Device" bucket.
				_LOGGER.debug(
					"%d app usage session(s) for %s could not be attributed to a device",
					unattributed_sessions,
					target_date.date(),
				)
			if not app_breakdown:
				_LOGGER.debug(f"No app usage data found for {target_date.date()}")
			else:
				_LOGGER.debug(f"App breakdown: {app_breakdown}")

			return {
				"total_seconds": total_seconds,
				"formatted": f"{hours:02d}:{minutes:02d}:{seconds:02d}",
				"hours": hours,
				"minutes": minutes,
				"seconds": seconds,
				"app_breakdown": app_breakdown,
				"device_screen_time": device_screen_time,
				"device_names": device_names,
				"app_device_usage": app_device_usage,
				"date": target_date.date(),
			}

		except SessionExpiredError:
			raise  # Re-raise to trigger auth notification
		except Exception as err:
			_log_failure(err, "Failed to fetch daily screen time: %s", err)
			raise NetworkError(f"Failed to fetch daily screen time: {_describe(err)}") from err

	async def async_get_location(
		self,
		account_id: str | None = None,
		refresh: bool = False
	) -> dict[str, Any] | None:
		"""Get location data for a supervised child.

		Args:
			account_id: User ID of the supervised child (optional)
			refresh: If True, request fresh location from device (uses more battery)
					If False, return cached location from Google servers

		Returns:
			Dictionary with location data:
			- latitude: Latitude coordinate
			- longitude: Longitude coordinate
			- accuracy: GPS accuracy in meters
			- timestamp: Location timestamp in milliseconds
			- timestamp_iso: ISO formatted timestamp
			- place_id: ID of the saved place (if in a known location)
			- place_name: Name of the saved place (e.g., "Maison")
			- place_address: Address of the saved place
			- source_device_id: Device ID that provided the location
			Or None if location is not available
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			self._validate_id(account_id, "account_id")
			url = f"{self.BASE_URL}/families/mine/location/{account_id}"
			params = [
				(
					"locationRefreshMode",
					self.LOCATION_REFRESH_MODE_REFRESH
					if refresh
					else self.LOCATION_REFRESH_MODE_DO_NOT_REFRESH,
				),
				("supportedConsents", "SUPERVISED_LOCATION_SHARING"),
			]

			_LOGGER.debug(f"Fetching location for child {account_id} (refresh={refresh})")

			async with session.get(
				url,
				params=params,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				}
			) as response:
				if response.status == 401:
					_LOGGER.error("✗ 401 Unauthorized - Session expired fetching location")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status == 404:
					_LOGGER.warning(f"Location not available for child {account_id}")
					return None
				if response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "Failed to fetch location (HTTP %s): %s", response.status, response_text)
					if response.status == 429 or response.status >= 500:
						# Transient: the caller keeps the last position
						raise _http_error(f"Location request failed with HTTP {response.status}", response.status)
					# Lasting (sharing turned off, access refused): no position, not a frozen one
					return None

				data = await response.json()

				# Parse the protobuf-like JSON response
				# Structure: [[null, timestamp], [child_id, status, [location_data], ...]]
				if not isinstance(data, list) or len(data) < 2:
					_LOGGER.warning(f"Unexpected location response structure for child {account_id}")
					return None

				child_data = data[1] if len(data) > 1 else None
				if not isinstance(child_data, list) or len(child_data) < 3:
					_LOGGER.warning(f"No location data in response for child {account_id}")
					return None

				location_array = child_data[2] if len(child_data) > 2 else None
				# A child with no device sharing location gets no location array:
				# that's normal, not worth a warning on every poll
				if not location_array:
					_LOGGER.debug(f"No location shared for child {account_id}")
					return None
				if not isinstance(location_array, list) or len(location_array) < 2:
					_LOGGER.warning(f"Invalid location array for child {account_id}")
					return None

				# Extract coordinates [lat, lng]
				coords = location_array[0] if len(location_array) > 0 else None
				if not isinstance(coords, list) or len(coords) < 2:
					_LOGGER.warning(f"Invalid coordinates for child {account_id}")
					return None

				latitude = coords[0]
				longitude = coords[1]

				# Extract timestamp (milliseconds)
				timestamp_ms = location_array[1] if len(location_array) > 1 else None
				timestamp_ms = int(timestamp_ms) if timestamp_ms else None

				# Extract accuracy (meters)
				accuracy = location_array[2] if len(location_array) > 2 else None
				accuracy = int(accuracy) if accuracy else None

				# Extract place info if available (index 4)
				place_info = location_array[4] if len(location_array) > 4 else None
				place_id = None
				place_name = None
				place_address = None

				if isinstance(place_info, list) and len(place_info) > 2:
					place_id = place_info[0]
					place_name = place_info[1]
					place_address = place_info[2]

				# Extract source device ID (index 6)
				source_device_id = location_array[6] if len(location_array) > 6 else None

				# Extract battery info (index 8) - format: [battery_level, battery_state]
				battery_level = None
				if len(location_array) > 8 and isinstance(location_array[8], list):
					battery_info = location_array[8]
					if len(battery_info) > 0 and battery_info[0] is not None:
						try:
							battery_level = int(battery_info[0])
						except (ValueError, TypeError):
							_LOGGER.debug("Invalid battery value: %s", battery_info[0])
					# Note: battery_info[1] may contain charging state but not confirmed yet

				# Convert timestamp to ISO format
				timestamp_iso = None
				if timestamp_ms:
					try:
						timestamp_iso = dt_util.as_local(dt_util.utc_from_timestamp(timestamp_ms / 1000)).isoformat()
					except (ValueError, OSError) as e:
						_LOGGER.debug("Invalid location timestamp %s: %s", timestamp_ms, e)

				result = {
					"latitude": latitude,
					"longitude": longitude,
					"accuracy": accuracy,
					"timestamp": timestamp_ms,
					"timestamp_iso": timestamp_iso,
					"place_id": place_id,
					"place_name": place_name,
					"place_address": place_address,
					"source_device_id": source_device_id,
					"battery_level": battery_level,
				}

				# No position in the log: it ends up pasted in public issues
				_LOGGER.debug(
					f"Location for child {account_id}: accuracy={accuracy}m, "
					f"device={source_device_id}, battery={battery_level}%"
				)

				return result

		except (SessionExpiredError, NetworkError):
			raise  # Session refresh / the caller keeps the last position
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			_log_failure(err, "Failed to fetch location for child %s: %s", account_id, err)
			raise NetworkError(f"Failed to fetch location: {_describe(err)}") from err
		except Exception as err:
			# An answer that no longer parses is lasting: no position rather than a frozen one
			_LOGGER.error(f"Failed to read the location of child {account_id}: {err}")
			return None

	async def async_block_app(self, package_name: str, account_id: str | None = None) -> bool:
		"""Block a specific app.

		Args:
			package_name: Android package name (e.g., com.youtube.android)
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Format: [account_id, [[[package_name], [1]]]]
			# [1] = block flag
			payload = json.dumps([account_id, [[[package_name], [1]]]])

			async with session.post(
				self._people_url(account_id, "apps:updateRestrictions"),
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				response.raise_for_status()
				_LOGGER.info(f"Successfully blocked app: {package_name}")
				return True

		except aiohttp.ClientResponseError as err:
			if err.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate") from err
			_LOGGER.error(f"Failed to block app {package_name}: {err}")
			return False
		except Exception as err:
			_LOGGER.error(f"Unexpected error blocking app {package_name}: {err}")
			return False

	async def async_unblock_app(self, package_name: str, account_id: str | None = None) -> bool:
		"""Unblock a specific app by removing all restrictions.

		Args:
			package_name: Android package name
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Format: [account_id, [[[package_name], []]]]
			# Empty array = remove restrictions
			payload = json.dumps([account_id, [[[package_name], []]]])

			async with session.post(
				self._people_url(account_id, "apps:updateRestrictions"),
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				response.raise_for_status()
				_LOGGER.info(f"Successfully unblocked app: {package_name}")
				return True

		except aiohttp.ClientResponseError as err:
			if err.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate") from err
			_LOGGER.error(f"Failed to unblock app {package_name}: {err}")
			return False
		except Exception as err:
			_LOGGER.error(f"Unexpected error unblocking app {package_name}: {err}")
			return False

	async def async_set_app_daily_limit(
		self,
		package_name: str,
		minutes: int,
		account_id: str | None = None
	) -> bool:
		"""Set a daily time limit for a specific app.

		Args:
			package_name: Android package name (e.g., com.zhiliaoapp.musically)
			minutes: Daily limit in minutes (e.g., 60 for 1 hour). Use -1 to remove the limit entirely.
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			if minutes == -2:
				# Unlimited time: [account_id, [[[package_name], null, null, [1]]]]
				# App ignores device daily limits entirely
				payload = json.dumps([account_id, [[[package_name], None, None, [1]]]])
				_LOGGER.debug(f"Setting app to unlimited time: {package_name}")
			elif minutes >= 0:
				# Set limit: [account_id, [[[package_name], null, [minutes, 1]]]]
				# Note: minutes=0 means 0 minutes allowed (app completely blocked for today)
				payload = json.dumps([account_id, [[[package_name], None, [minutes, 1]]]])
				_LOGGER.debug(f"Setting app daily limit: {package_name} = {minutes} minutes")
			else:
				# Remove limit entirely (minutes == -1): [account_id, [[[package_name]]]]
				# This disables the per-app limit (app follows device limits)
				payload = json.dumps([account_id, [[[package_name]]]])
				_LOGGER.debug(f"Removing app daily limit: {package_name}")

			async with session.post(
				self._people_url(account_id, "apps:updateRestrictions"),
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				response.raise_for_status()
				if minutes == -2:
					_LOGGER.info(f"Successfully set app to unlimited time: {package_name}")
				elif minutes >= 0:
					_LOGGER.info(f"Successfully set app daily limit: {package_name} = {minutes} minutes")
				else:
					_LOGGER.info(f"Successfully removed app daily limit: {package_name}")
				return True

		except aiohttp.ClientResponseError as err:
			if err.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate") from err
			_LOGGER.error(f"Failed to set app daily limit for {package_name}: {err}")
			return False
		except Exception as err:
			_LOGGER.error(f"Unexpected error setting app daily limit for {package_name}: {err}")
			return False

	async def async_block_device_for_school(
		self,
		account_id: str | None = None,
		whitelist: list[str] | None = None
	) -> dict[str, Any]:
		"""Block all apps except essential ones (simulate device lock for school).

		Args:
			account_id: User ID of the supervised child (optional)
			whitelist: List of package names to keep allowed (optional)

		Returns:
			Dictionary with blocked count and list of blocked apps
		"""
		# Default essential apps whitelist
		default_whitelist = [
			"com.android.dialer",           # Phone
			"com.android.contacts",         # Contacts
			"com.android.mms",              # SMS/Messages
			"com.google.android.apps.messaging",  # Google Messages
			"com.android.settings",         # Settings
			"com.android.deskclock",        # Clock/Alarm
			"com.google.android.apps.maps", # Maps (emergency)
			"com.android.emergency",        # Emergency info
			"com.android.systemui",         # System UI
			"com.android.launcher3",        # Launcher
			"com.google.android.gms",       # Google Play Services
		]

		if whitelist:
			# Merge user whitelist with defaults
			whitelist = list(set(default_whitelist + whitelist))
		else:
			whitelist = default_whitelist

		_LOGGER.info(f"Blocking device for school mode. Whitelist: {len(whitelist)} apps")

		# Get all installed apps
		apps_data = await self.async_get_apps_and_usage(account_id)
		all_apps = apps_data.get("apps", [])

		blocked = []
		failed = []
		unblocked = []

		# Convert whitelist to a set for faster lookups
		whitelist_set = set(whitelist)

		for app in all_apps:
			package_name = app.get("packageName", "")
			is_blocked = app.get("supervisionSetting", {}).get("hidden", False)

			if package_name in whitelist_set:
				# Unblock whitelisted apps that are currently blocked
				if is_blocked:
					_LOGGER.debug(f"Unblocking whitelisted app: {package_name}")
					success = await self.async_unblock_app(package_name, account_id)
					if success:
						unblocked.append({
							"name": app.get("title", "Unknown"),
							"package": package_name
						})
					else:
						failed.append(package_name)
					await asyncio.sleep(0.1)
				else:
					_LOGGER.debug(f"Skipping whitelisted app (already allowed): {package_name}")
				continue

			# Skip if already blocked
			if is_blocked:
				_LOGGER.debug(f"App already blocked: {package_name}")
				continue

			# Block the app
			success = await self.async_block_app(package_name, account_id)
			if success:
				blocked.append({
					"name": app.get("title", "Unknown"),
					"package": package_name
				})
			else:
				failed.append(package_name)

			# Small delay to avoid rate limiting
			await asyncio.sleep(0.1)

		_LOGGER.info(
			f"School mode activated: {len(blocked)} apps blocked, {len(unblocked)} unblocked, "
			f"{len(failed)} failed, {len(whitelist)} apps whitelisted"
		)

		return {
			"blocked_count": len(blocked),
			"blocked_apps": blocked,
			"unblocked_count": len(unblocked),
			"unblocked_apps": unblocked,
			"failed_count": len(failed),
			"failed_apps": failed,
			"whitelisted_count": len(whitelist),
		}

	async def async_unblock_all_apps(self, account_id: str | None = None) -> dict[str, Any]:
		"""Unblock all apps (end school mode / unlock device).

		Args:
			account_id: User ID of the supervised child (optional)

		Returns:
			Dictionary with unblocked count and list of apps
		"""
		_LOGGER.info("Unblocking all apps (ending school mode)")

		# Get all apps
		apps_data = await self.async_get_apps_and_usage(account_id)
		all_apps = apps_data.get("apps", [])

		unblocked = []
		failed = []

		for app in all_apps:
			package_name = app.get("packageName", "")

			# Check if app is currently blocked
			if app.get("supervisionSetting", {}).get("hidden", False):
				success = await self.async_unblock_app(package_name, account_id)
				if success:
					unblocked.append({
						"name": app.get("title", "Unknown"),
						"package": package_name
					})
				else:
					failed.append(package_name)

				# Small delay to avoid rate limiting
				await asyncio.sleep(0.1)

		_LOGGER.info(
			f"All apps unblocked: {len(unblocked)} apps unblocked, {len(failed)} failed"
		)

		return {
			"unblocked_count": len(unblocked),
			"unblocked_apps": unblocked,
			"failed_count": len(failed),
			"failed_apps": failed,
		}

	async def async_control_device(self, device_id: str, action: str, child_id: str | None = None) -> bool:
		"""Control a Family Link device (lock/unlock).

		Uses the timeLimitOverrides:batchCreate endpoint discovered from browser DevTools.

		Args:
			device_id: Device ID to control
			action: "lock" or "unlock"
			child_id: Child's user ID (optional, will use first supervised child if not provided)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if action not in [DEVICE_LOCK_ACTION, DEVICE_UNLOCK_ACTION]:
			raise DeviceControlError(f"Invalid action: {action}")

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Get supervised child account ID
			if child_id is None:
				account_id = await self.async_get_supervised_child_id()
			else:
				account_id = child_id

			# Action codes: 1 = plain lock (emergency calls only), 7 = lock that
			# keeps the "always allowed" apps reachable from the lock screen (what
			# the app writes when its lock screen setting is on, issue #175; both
			# verified on a supervised tablet), 4 = unlock
			if action == DEVICE_LOCK_ACTION:
				action_code = 7 if self.lock_keeps_allowed_apps else 1
			else:
				action_code = 4

			# Payload format from browser: [null, account_id, [[null, null, action_code, device_id]], [1]]
			payload = json.dumps([
				None,
				account_id,
				[
					[None, None, action_code, device_id]
				],
				[1]
			])

			url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
			_LOGGER.debug(f"Requesting device {action}: POST {url}")
			_LOGGER.debug(f"Payload: {payload}")

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				_LOGGER.debug(f"Response status: {response.status}")

				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					response_text = await response.text()
					_LOGGER.error(f"Device control failed {response.status}: {response_text}")
					return False

				response_data = await response.json()
				_LOGGER.debug(f"Device control response: {response_data}")
				_LOGGER.info(f"Successfully {action}ed device {device_id}")
				return True

		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error("Failed to control device %s: %s", device_id, err)
			raise DeviceControlError(f"Failed to control device: {_describe(err)}") from err

	async def async_ring_device(self, device_id: str, child_id: str | None = None) -> bool:
		"""Ring a Family Link device (make it sound to help locate it).

		Uses the devices/{device_id}:executeRemoteAction endpoint with action
		code 2 (ring), discovered from the Family Link web UI.

		Args:
			device_id: Device ID to ring
			child_id: Child's user ID (optional, defaults to first supervised child)

		Returns:
			True if the ring command was accepted, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		self._validate_id(device_id, "device_id")

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Get supervised child account ID
			if child_id is None:
				account_id = await self.async_get_supervised_child_id()
			else:
				account_id = child_id

			# Payload format from the web UI:
			# [null, account_id, device_id, [<action_code>, null, device_id, 0]]
			payload = json.dumps([
				None,
				account_id,
				device_id,
				[DEVICE_RING_ACTION_CODE, None, device_id, 0],
			])

			url = self._people_url(account_id, f"devices/{device_id}:executeRemoteAction")
			_LOGGER.debug(f"Requesting device ring: POST {url}")
			_LOGGER.debug(f"Payload: {payload}")

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				_LOGGER.debug(f"Response status: {response.status}")

				if response.status != 200:
					response_text = await response.text()
					_LOGGER.error(f"Device ring failed {response.status}: {response_text}")
					return False

				response_data = await response.json()
				_LOGGER.debug(f"Device ring response: {response_data}")
				_LOGGER.info(f"Successfully rang device {device_id}")
				return True

		except Exception as err:
			_LOGGER.error("Failed to ring device %s: %s", device_id, err)
			raise DeviceControlError(f"Failed to ring device: {_describe(err)}") from err

	# Policy ids observed at item[7] of every window row (timeLimit and
	# appliedTimeLimits alike). They match the revision ids returned by
	# async_get_time_limit; kept as constants so classification still works
	# when the revisions could not be read.
	_BEDTIME_POLICY_ID = "487088e7-38b4-4f18-a5fb-4aab64ba9d2f"
	_SCHOOLTIME_POLICY_ID = "579e5e01-8dfd-42f3-be6b-d77984842202"

	# Window type codes used by the typed section of appliedTimeLimits and by
	# the timeLimit revisions: 1 = bedtime, 2 = school time.
	_WINDOW_TYPE_NAMES = {1: "bedtime", 2: "schooltime"}

	@classmethod
	def _collect_typed_windows(cls, device_data: Any) -> dict[str, str]:
		"""Read the typed window section of an appliedTimeLimits device block.

		Captured live (2026-08-25): each device block ends with a list of
		triples ``[window_row, 4, type]`` where ``type`` is 1 for bedtime and
		2 for school time, the same codes as the timeLimit revisions:

		  [[["CAEQAg", 2, 2, [3,0], [8,0], ..., policyId], 4, 1],
		   [["CAMQAiIk...", 2, 2, [8,0], [15,0], ..., policyId], 4, 2]]

		This is Google's own typing of the rows, independent of the key
		format, so it is the first evidence the classifier uses. Returns a
		mapping ``row_key -> "bedtime" | "schooltime"``; empty if the section
		is absent.
		"""
		found: dict[str, str] = {}

		def _walk(value: Any, depth: int) -> None:
			if depth > 6 or not isinstance(value, list):
				return
			if (
				len(value) == 3
				and isinstance(value[0], list)
				and len(value[0]) >= 5
				and isinstance(value[0][0], str)
				and type(value[2]) is int
				and value[2] in cls._WINDOW_TYPE_NAMES
			):
				found[value[0][0]] = cls._WINDOW_TYPE_NAMES[value[2]]
				return
			for child in value:
				_walk(child, depth + 1)

		_walk(device_data, 0)
		return found

	@classmethod
	def _classify_applied_window(
		cls,
		item: list,
		bedtime_rule_id: str | None = None,
		schooltime_rule_id: str | None = None,
		typed_windows: dict[str, str] | None = None,
	) -> tuple[str, str]:
		"""Tell a bedtime window row from a school time one (issue #151).

		Row shape: [key, day, stateFlag, [startH, startM], [endH, endM],
		createdMs, updatedMs, policyId]. Returns (window_type, reason) where
		window_type is "bedtime", "schooltime" or "unknown".

		Order of evidence:
		1. The typed section of the device block (see
		   _collect_typed_windows): Google states the type of each row.
		2. Policy id at [7], compared with the timeLimit revision ids and the
		   known constants: the rule the slot belongs to.
		3. Key prefix: CAEQ* = bedtime, CAMQ* = school time. Kept after the
		   policy id because the prefix only encodes the slot's rule type,
		   which need not match the policy the slot is attached to.
		4. Hours: a window that crosses midnight or starts in the evening is
		   bedtime, anything else school time. Heuristic, logged as such.
		"""
		key = item[0] if item and isinstance(item[0], str) else ""
		if typed_windows and key in typed_windows:
			return typed_windows[key], "typed section"

		policy_id = item[7] if len(item) > 7 and isinstance(item[7], str) else None
		if policy_id:
			bedtime_ids = {cls._BEDTIME_POLICY_ID, bedtime_rule_id} - {None}
			schooltime_ids = {cls._SCHOOLTIME_POLICY_ID, schooltime_rule_id} - {None}
			if policy_id in bedtime_ids:
				return "bedtime", f"policy id {policy_id}"
			if policy_id in schooltime_ids:
				return "schooltime", f"policy id {policy_id}"

		if key.startswith("CAEQ"):
			return "bedtime", "CAEQ prefix"
		if key.startswith("CAMQ"):
			return "schooltime", "CAMQ prefix"

		start = item[3] if len(item) > 3 else None
		end = item[4] if len(item) > 4 else None

		def _hm(value):
			if (
				isinstance(value, list) and len(value) == 2
				and type(value[0]) is int and type(value[1]) is int
			):
				return (value[0], value[1])
			return None

		start_hm = _hm(start)
		end_hm = _hm(end)
		if start_hm and end_hm:
			crosses_midnight = end_hm < start_hm
			reason = f"hours heuristic (start={start}, end={end}, unmatched policy id {policy_id})"
			if crosses_midnight or start_hm[0] >= 18:
				return "bedtime", reason
			return "schooltime", reason

		return "unknown", f"no usable evidence (key={key!r}, policy id {policy_id})"

	async def async_get_applied_time_limits(
		self,
		account_id: str | None = None,
		bedtime_rule_id: str | None = None,
		schooltime_rule_id: str | None = None,
	) -> dict[str, Any]:
		"""Get applied time limits for all devices (time remaining, windows, etc.).

		Args:
			account_id: User ID of the supervised child (optional)
			bedtime_rule_id: Bedtime policy id from the timeLimit revisions, used
				to classify UUID-keyed windows (issue #151). Optional.
			schooltime_rule_id: Same for school time. Optional.

		Returns:
			Dictionary with:
			- device_lock_states: Dict mapping device_id to locked state
			- devices: Dict mapping device_id to device time limit data:
				- total_allowed_minutes: Total allowed today
				- used_minutes: Time used today
				- remaining_minutes: Time remaining
				- daily_limit_enabled: Boolean
				- daily_limit_minutes: Configured daily limit
				- bedtime_window: {start_ms, end_ms} or None
				- schooltime_window: {start_ms, end_ms} or None
				- bedtime_active: Boolean
				- schooltime_active: Boolean
			- bedtime_enabled_today: True if any device has an enabled bedtime
				rule for the current weekday (combines weekly + daily overrides;
				used by the bedtime switch for issue #114).
			- schooltime_enabled_today: same for school time.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			url = self._people_url(account_id, "appliedTimeLimits")
			params = [("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME")]

			_LOGGER.debug(f"Fetching applied time limits from {url}")

			async with session.get(
				url,
				params=params,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				}
			) as response:
				if response.status == 401:
					response_text = await response.text()
					_LOGGER.error(f"✗ 401 Unauthorized - Session expired fetching applied time limits")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "Failed to fetch applied time limits %s: %s", response.status, response_text)
					raise _http_error(f"Failed to fetch applied time limits: HTTP {response.status}", response.status)

				data = await response.json()
				_LOGGER.debug(f"Applied time limits response (first 500 chars): {str(data)[:500]}")

				device_lock_states = {}
				devices = {}
				# Today-effective flags computed from the per-device rule entries.
				# Used by the switches to reflect the actual locked/unlocked state on
				# the child device for today (issue #114) — combines weekly policy
				# with any daily override that's been applied. See doc note in
				# GOOGLE_FAMILY_LINK_API_ANALYSIS.md ("appliedTimeLimits effective
				# state for today").
				bedtime_enabled_today = False
				schooltime_enabled_today = False

				if not (len(data) > 1 and isinstance(data[1], list) and data[1]):
					_warn_unreadable(f"{account_id}:none", "Applied time limits list no device", data)
				if len(data) > 1 and isinstance(data[1], list):
					for device_data in data[1]:
						if not isinstance(device_data, list) or len(device_data) < 25:
							_warn_unreadable(f"{account_id}:short", "Applied time limits: device row skipped, too short", device_data)
							continue

						# Extract device ID: the override names its device, the row
						# does too. An override that names none must not drop the
						# device: it then vanished from Home Assistant, lock and
						# bedtime with it, and strict mode saw nothing (2026-11-17)
						device_id = None
						if device_data[0] and isinstance(device_data[0], list) and len(device_data[0]) > 3:
							device_id = device_data[0][3]
						if not (isinstance(device_id, str) and device_id) and len(device_data) > 25:
							device_id = device_data[25]

						if not (isinstance(device_id, str) and device_id):
							_warn_unreadable(f"{account_id}:noid", "Applied time limits: device row skipped, no device id", device_data)
							continue

						# Parse lock state
						has_lock_override = device_data[0] is not None and isinstance(device_data[0], list)
						lock_override = None
						if has_lock_override and len(device_data[0]) > 2:
							action_code = device_data[0][2]
							# 1 = manual lock, 7 = manual lock that keeps the "apps without
							# time limit" reachable from the lock screen (written by the app
							# when that lock screen setting is on, issue #175), 4 = manual
							# unlock (a bypass of the active restriction until the next
							# scheduled event; the app's "Unlock" during bedtime writes 3);
							# kept for strict mode and the switch attribute
							is_locked = action_code in (1, 7)
							if action_code in (1, 3, 4, 7):
								lock_override = action_code
								# The record as Google sends it, once per override: which
								# account its [8] names is checked against who clicked
								override_id = device_data[0][0]
								if isinstance(override_id, str) and override_id not in self._logged_overrides:
									self._logged_overrides.add(override_id)
									_LOGGER.info(
										f"Lock override {action_code} on device {device_id}: "
										f"{json.dumps(device_data[0][:12], default=str)[:400]}"
									)
						else:
							is_locked = False
						device_lock_states[device_id] = is_locked

						# Initialize device data
						device_info = {
							"total_allowed_minutes": 0,
							"used_minutes": 0,
							"remaining_minutes": 0,
							# None until today's row is read: read as "off" when the row
							# was missing, strict mode switched a limit that was on
							# back on every 97 s for three hours (2026-11-08)
							"daily_limit_enabled": None,
							"daily_limit_minutes": 0,
							"bedtime_window": None,
							"schooltime_window": None,
							"bedtime_active": False,
							"schooltime_active": False,
							"bonus_minutes": 0,
							"bonus_granted_minutes": 0,
							"bonus_override_id": None,
							"lock_override": lock_override,
							# Id of an unlock override (3 or 4): strict mode deletes it,
							# the device then falls back under Google's schedule
							"lock_override_id": (
								device_data[0][0]
								if lock_override in (3, 4) and isinstance(device_data[0][0], str)
								else None
							),
							# Account that created the device's override (lock, unlock
							# or bonus): strict mode names it, to tell a parent's click
							# from a way around (2026-11-09, locks lifted at school)
							"override_by": (
								device_data[0][8]
								if has_lock_override and len(device_data[0]) > 8 and isinstance(device_data[0][8], str)
								else None
							),
						}
						# A device block can carry two daily-limit rows for today: the
						# effective one near the front (index < 10) and a recurring or
						# historical copy further down. Without a priority the later
						# copy overwrote a fresh override with the base value (#157).
						daily_limit_row_priority = -1

						# Parse bonus override (device_data[0] if it exists).
						# Two wire shapes exist (issue #141):
						#   type 10 (Android):  duration in seconds at [13][0][0]
						#   type 6 (ChromeOS):  duration in milliseconds at [10][0]
						if device_data[0] and isinstance(device_data[0], list) and len(device_data[0]) > 10:
							override_type = device_data[0][2] if len(device_data[0]) > 2 else None
							if override_type in (6, 10):
								override_id = device_data[0][0]
								override_device_id = device_data[0][3]
								bonus_seconds = None

								if (override_type == 10 and len(device_data[0]) > 13 and
									isinstance(device_data[0][13], list) and
									len(device_data[0][13]) > 0 and
									isinstance(device_data[0][13][0], list) and
									len(device_data[0][13][0]) > 0):
									value = device_data[0][13][0][0]
									if isinstance(value, str) and value.isdigit():
										bonus_seconds = int(value)
								elif (override_type == 6 and
									isinstance(device_data[0][10], list) and
									len(device_data[0][10]) > 0):
									value = device_data[0][10][0]
									if isinstance(value, str) and value.isdigit():
										bonus_seconds = int(value) // 1000

								if bonus_seconds is not None:
									device_info["bonus_override_id"] = override_id
									device_info["bonus_granted_minutes"] = bonus_seconds // 60
									# Google ends a bonus at its creation time plus its duration (#255):
									# count the time left down from the override's own timestamp, so the
									# sensors fall between two changes instead of staying at the granted
									# amount until the override disappears
									remaining_seconds = bonus_seconds
									created = device_data[0][1]
									if isinstance(created, str) and created.isdigit():
										remaining_seconds = bonus_seconds - (time.time() * 1000 - int(created)) / 1000
									device_info["bonus_minutes"] = max(0, -(-int(remaining_seconds) // 60))
									_LOGGER.debug(
										f"Device {override_device_id}: Found bonus override - "
										f"id={override_id}, type={override_type}, "
										f"duration={bonus_seconds // 60}min ({bonus_seconds}s)"
									)
								else:
									# Unknown duration encoding: still expose the
									# override id so cancel and verification work.
									device_info["bonus_override_id"] = override_id
									_LOGGER.debug(
										f"Device {override_device_id}: bonus override "
										f"{override_id} (type={override_type}) with "
										f"unparsed duration"
									)


						# Parse time data from positions 19-20
						# Position 19: appears to contain remaining time when bonus is active
						# Position 20: used time on daily_limit (ms string)
						if len(device_data) > 20:
							# Log position 19 for debugging
							if isinstance(device_data[19], str) and device_data[19].isdigit():
								pos19_ms = int(device_data[19])
								pos19_mins = pos19_ms // 60000
								_LOGGER.debug(
									f"Device {device_id}: Position 19 contains {pos19_mins} minutes ({pos19_ms} ms) "
									f"- override_id={device_info.get('bonus_override_id')}"
								)

							# Parse used time from position 20
							if isinstance(device_data[20], str) and device_data[20].isdigit():
								used_ms = int(device_data[20])
								device_info["used_minutes"] = used_ms // 60000
								_LOGGER.debug(f"Device {device_id}: Used time = {device_info['used_minutes']} minutes ({used_ms} ms)")

						# Parse windows and CAEQBg/CAMQ tuples
						# Look for bedtime window (indices vary, usually around 3-10)
						# Look for schooltime window
						# Look for CAEQBg (daily limit) tuple
						# Format: ["CAEQBg", day, stateFlag, minutes_or_hours, ...]
						_LOGGER.debug(f"Device {device_id}: device_data has {len(device_data)} elements")
						_LOGGER.debug(f"Device {device_id}: First 10 elements (types): {[type(x).__name__ for x in device_data[:10]]}")

						# Get current day of week (1=Monday, 7=Sunday)
						current_day = dt_util.now().isoweekday()
						_LOGGER.debug(f"Device {device_id}: Current day of week: {current_day}")

						# Google's own typing of the window rows (issue #151).
						typed_windows = self._collect_typed_windows(device_data)
						_LOGGER.debug(f"Device {device_id}: typed window section: {typed_windows}")

						for idx, item in enumerate(device_data):
							if isinstance(item, list) and len(item) >= 4:
								_LOGGER.debug(f"Device {device_id}: item[{idx}] is list with {len(item)} elements, first element: {item[0]}")
								if isinstance(item[0], str):
									first_elem = item[0]
									is_caeq = first_elem.startswith("CAEQ")
									is_camq = first_elem.startswith("CAMQ")
									is_known_prefix = is_caeq or is_camq
									is_uuid = len(first_elem) == 36 and first_elem.count('-') == 4

									if is_uuid:
										_LOGGER.debug(
											f"Device {device_id}: UUID-format identifier detected at index {idx}: "
											f"{first_elem} (tuple length={len(item)})"
										)

									if is_known_prefix or is_uuid:
										if len(item) == 6:
											# Daily limit: ["CAEQ*"/UUID, day, stateFlag, minutes, createdMs, updatedMs]
											day = item[1] if len(item) > 1 else None
											state_flag = item[2] if len(item) > 2 else None
											minutes = item[3] if len(item) > 3 else None

											_LOGGER.debug(
												f"Device {device_id}: Found daily limit at index {idx}: "
												f"id={first_elem}, day={day}, state_flag={state_flag}, minutes={minutes}"
											)

											# Daily limit is ACTIVE only if:
											# 1. It's for the CURRENT day
											# 2. Index < 10 (active section, not config/historical)
											# 3. state_flag == 2 (enabled)
											if isinstance(day, int) and isinstance(state_flag, int) and isinstance(minutes, int):
												if day == current_day:
													is_active_position = (idx < 10)
													is_enabled_flag = (state_flag == 2)
													daily_enabled = is_active_position and is_enabled_flag
													row_priority = 2 if is_active_position else 1

													if row_priority >= daily_limit_row_priority:
														daily_limit_row_priority = row_priority
														device_info["daily_limit_enabled"] = daily_enabled
														device_info["daily_limit_minutes"] = minutes

													_LOGGER.debug(
														f"Device {device_id}: CURRENT DAY ({day}) daily_limit - "
														f"index={idx}, position_active={is_active_position}, "
														f"state_flag={state_flag}, enabled_flag={is_enabled_flag}, "
														f"FINAL enabled={daily_enabled}, minutes={minutes}"
													)
										elif len(item) == 8:
											# Time window (8 elements): bedtime or school time.
											# Classified by the key prefix (CAEQ/CAMQ) or, for
											# UUID-keyed rows, by the policy id at item[7] and
											# as a last resort by the hours (issue #151). The
											# previous "first UUID row seen = bedtime" rule
											# swapped the two windows whenever Google listed
											# the school time row first.
											day = item[1] if len(item) > 1 else None
											state_flag = item[2] if len(item) > 2 else None
											start_time = item[3] if len(item) > 3 else None
											end_time = item[4] if len(item) > 4 else None

											window_type, classify_reason = self._classify_applied_window(
												item, bedtime_rule_id, schooltime_rule_id, typed_windows
											)
											parse_as_bedtime = window_type == "bedtime"
											parse_as_schooltime = window_type == "schooltime"

											_LOGGER.debug(
												f"Device {device_id}: {first_elem} is {window_type} window (8 elements, by {classify_reason}) - "
												f"day={day}, state_flag={state_flag}, start={start_time}, end={end_time}"
											)

											# A window row is keyed by the day its occurrence STARTS. Today's
											# row is the usual case. Accounts on Google's newer downtime model
											# list, in the morning, yesterday's row for the bedtime that is
											# still running (e.g. Wednesday 19:30-08:30 at 06:54 Thursday) and
											# not today's, so a today-only filter reported no bedtime at all
											# while the device was locked (issue #155, rc2 report). Yesterday's
											# row is therefore accepted too, but only while its window, which
											# must cross midnight, has not ended.
											yesterday_day = (current_day - 2) % 7 + 1
											is_today_row = day == current_day
											is_yesterday_row = day == yesterday_day
											if (isinstance(day, int) and (is_today_row or is_yesterday_row) and
												isinstance(state_flag, int) and state_flag == 2 and
												isinstance(start_time, list) and len(start_time) == 2 and
												isinstance(end_time, list) and len(end_time) == 2):

												# Convert [HH, MM] to epoch milliseconds for today
												now = dt_util.now()
												start_hour, start_min = start_time[0], start_time[1]
												end_hour, end_min = end_time[0], end_time[1]

												# Create datetime objects for start and end
												start_dt = now.replace(hour=start_hour, minute=start_min, second=0, microsecond=0)
												end_dt = now.replace(hour=end_hour, minute=end_min, second=0, microsecond=0)
												crosses_midnight = end_hour < start_hour or (end_hour == start_hour and end_min < start_min)
												morning_from_today_row = False

												if is_yesterday_row:
													# Yesterday's occurrence: relevant only if it runs past
													# midnight and is still running now.
													if not crosses_midnight or now >= end_dt:
														_LOGGER.debug(
															f"Device {device_id}: {window_type} row for yesterday (day {day}) "
															f"{start_hour:02d}:{start_min:02d}-{end_hour:02d}:{end_min:02d} is over, ignored"
														)
														continue
													start_dt -= timedelta(days=1)
													window_active = True
												elif crosses_midnight:
													# If end time is before start time, it crosses midnight (e.g., 20:55 -> 10:00)
													window_active = (now >= start_dt) or (now < end_dt)
													# Anchor both ends to the actual occurrence (issue #155):
													# in the morning the window started yesterday, otherwise
													# it ends tomorrow. Keeping both on today's date made
													# the next-restriction sensor say "ends Active now" all
													# evening, because end_ms was already in the past.
													if now < end_dt:
														start_dt -= timedelta(days=1)
														morning_from_today_row = True
													else:
														end_dt += timedelta(days=1)
												else:
													window_active = (start_dt <= now < end_dt)

												window_data = {
													"start_ms": int(start_dt.timestamp() * 1000),
													"end_ms": int(end_dt.timestamp() * 1000)
												}
												if morning_from_today_row:
													# The morning belongs to last night, i.e. to
													# yesterday's row, which this account may not list:
													# the coordinator fixes it from the weekly schedule
													# (issue #229, days with different end times).
													# Set where the morning is known: end_dt has
													# already moved to tomorrow in the evening case
													window_data["morning_from_today_row"] = True

												# Several rows can describe the same rule (today's and
												# yesterday's occurrence, or a duplicate further down the
												# block): a window that is running now must never be
												# replaced by one that is not.
												def _keep_existing(kind: str) -> bool:
													return bool(device_info.get(f"{kind}_active")) and not window_active

												if parse_as_bedtime:
													if _keep_existing("bedtime"):
														_LOGGER.debug(
															f"Device {device_id}: bedtime row for day {day} ignored, "
															f"an active bedtime window is already recorded"
														)
														continue
													device_info["bedtime_window"] = window_data
													device_info["bedtime_active"] = window_active
													# An enabled bedtime rule exists for today on this
													# device — switch must show ON regardless of weekly
													# revision (issue #114).
													if is_today_row:
														bedtime_enabled_today = True

													_LOGGER.debug(
														f"Device {device_id}: Bedtime window parsed - "
														f"start={start_hour:02d}:{start_min:02d}, end={end_hour:02d}:{end_min:02d}, "
														f"current_time={now.strftime('%H:%M')}, active={window_active}"
													)
												elif parse_as_schooltime:
													if _keep_existing("schooltime"):
														_LOGGER.debug(
															f"Device {device_id}: schooltime row for day {day} ignored, "
															f"an active school time window is already recorded"
														)
														continue
													device_info["schooltime_window"] = window_data
													device_info["schooltime_active"] = window_active
													if is_today_row:
														schooltime_enabled_today = True

													_LOGGER.debug(
														f"Device {device_id}: Schooltime window parsed - "
														f"start={start_hour:02d}:{start_min:02d}, end={end_hour:02d}:{end_min:02d}, "
														f"current_time={now.strftime('%H:%M')}, active={window_active}"
													)

							# Look for window objects (arrays with 2 epoch timestamps)
							elif isinstance(item, list) and len(item) == 2:
								if all(isinstance(x, (int, str)) for x in item):
									try:
										start_ms = int(item[0]) if isinstance(item[0], str) else item[0]
										end_ms = int(item[1]) if isinstance(item[1], str) else item[1]
										# Heuristic: if both are large epoch ms values
										if start_ms > 1000000000000 and end_ms > 1000000000000:
											# First window = bedtime, second = schooltime (heuristic)
											if device_info["bedtime_window"] is None:
												device_info["bedtime_window"] = {"start_ms": start_ms, "end_ms": end_ms}
												device_info["bedtime_active"] = True
												bedtime_enabled_today = True
												_LOGGER.debug(f"Device {device_id}: bedtime window {start_ms}-{end_ms}")
											elif device_info["schooltime_window"] is None:
												device_info["schooltime_window"] = {"start_ms": start_ms, "end_ms": end_ms}
												device_info["schooltime_active"] = True
												schooltime_enabled_today = True
												_LOGGER.debug(f"Device {device_id}: schooltime window {start_ms}-{end_ms}")
									except (ValueError, TypeError):
										pass

						# Calculate total_allowed_minutes and remaining_minutes
						# IMPORTANT: Bonus REPLACES normal time, it doesn't add to it!
						# - If bonus > 0: remaining = bonus only
						# - If bonus == 0: remaining = max(0, daily_limit - used)
						# ALSO calculate daily_limit_remaining (without bonus) for Daily Limit Reached sensor
						if device_info.get("daily_limit_enabled", False):
							daily_limit_mins = device_info.get("daily_limit_minutes", 0)
							bonus_mins = device_info.get("bonus_minutes", 0)
							used_mins = device_info.get("used_minutes", 0)

							# A quota of 0 is a quota too: the device is blocked all day
							if daily_limit_mins >= 0:
								# ALWAYS calculate daily_limit_remaining (ignoring bonus)
								# This is used by "Daily Limit Reached" binary sensor
								device_info["daily_limit_remaining"] = max(0, daily_limit_mins - used_mins)

								if bonus_mins > 0:
									# Bonus is active: bonus REPLACES normal time
									device_info["total_allowed_minutes"] = device_info.get("bonus_granted_minutes") or bonus_mins
									device_info["remaining_minutes"] = bonus_mins
									_LOGGER.debug(
										f"Device {device_id}: BONUS ACTIVE - "
										f"bonus={bonus_mins} min (from override), "
										f"daily_limit={daily_limit_mins} min, "
										f"used={used_mins} min, "
										f"daily_limit_remaining={device_info['daily_limit_remaining']} min"
									)
								else:
									# No bonus: use daily_limit - used
									device_info["total_allowed_minutes"] = daily_limit_mins
									device_info["remaining_minutes"] = max(0, daily_limit_mins - used_mins)
									_LOGGER.debug(
										f"Device {device_id}: NO BONUS - "
										f"daily_limit={daily_limit_mins}, used={used_mins}, "
										f"remaining={device_info['remaining_minutes']}"
									)

						# Log final daily_limit values for this device
						_LOGGER.debug(
							f"Device {device_id}: daily_limit_enabled={device_info.get('daily_limit_enabled', False)}, "
							f"daily_limit_minutes={device_info.get('daily_limit_minutes', 0)}"
						)

						devices[device_id] = device_info
						_LOGGER.debug(f"Device {device_id} parsed: {device_info}")

				return {
					"device_lock_states": device_lock_states,
					"devices": devices,
					# Today-effective flags (issue #114): combine weekly policy
					# with daily overrides so the HA switches show what Google
					# actually applies on the child device right now, instead of
					# only the weekly revision.
					"bedtime_enabled_today": bedtime_enabled_today,
					"schooltime_enabled_today": schooltime_enabled_today,
				}

		except SessionExpiredError:
			raise
		except Exception as err:
			_log_failure(err, "Failed to fetch applied time limits: %s", err)
			raise NetworkError(f"Failed to fetch applied time limits: {_describe(err)}") from err

	async def async_add_time_bonus(
		self,
		bonus_minutes: int,
		device_id: str,
		account_id: str | None = None
	) -> bool:
		"""Add a time bonus to a device (e.g., 30 minutes extra screen time).

		Args:
			bonus_minutes: Number of minutes to add (e.g., 30 for 30 minutes)
			device_id: Device ID (device token)
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			# The bonus override has TWO wire shapes (issue #141, confirmed by
			# capturing the official web app posting the same +30min bonus on
			# each platform):
			#   Android:  type 10, duration in SECONDS at index [13] as [["1800", 0]]
			#   ChromeOS: type 6, duration in MILLISECONDS at index [10] as ["1800000"]
			# Sending the Android shape to a ChromeOS device returns HTTP 200
			# but the bonus never takes effect in the Family Link app.
			bonus_seconds = bonus_minutes * 60
			shape = "chromeos" if self._is_chromeos_device_id(device_id) else "android"

			ok, response_text = await self._async_post_bonus_override(
				account_id, device_id, bonus_seconds, shape
			)
			if not ok:
				return False
			_LOGGER.info(
				f"Time bonus of {bonus_minutes} minutes ({shape} shape) accepted "
				f"by Google for device {device_id}, verifying it was applied"
			)
			if await self._async_verify_bonus_applied(account_id, device_id):
				return True

			if shape == "chromeos":
				# The type-6 shape comes from a single live capture; if it did
				# not take, fall back to the legacy type-10 shape so the device
				# at least unlocks (pre-fix behavior). Best-effort cleanup of
				# the inert override first, when its id can be recovered from
				# the batchCreate echo.
				created = re.search(
					r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
					response_text or "",
				)
				if created:
					await self._async_delete_time_limit_override(
						account_id, created.group(0)
					)
				_LOGGER.warning(
					f"ChromeOS-shape bonus not visible for device {device_id}, "
					f"retrying with the legacy Android shape"
				)
				ok, _ = await self._async_post_bonus_override(
					account_id, device_id, bonus_seconds, "android"
				)
				if not ok:
					return False
				await self._async_verify_bonus_applied(account_id, device_id)
			return True

		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Unexpected error adding time bonus: {err}")
			return False

	# ChromeOS device ids observed in the wild are much longer (91 chars) than
	# Android ones (44). Nothing in the appsandusage response labels the
	# platform, so id length is the discriminator until a better one is found
	# (issue #141).
	_CHROMEOS_DEVICE_ID_MIN_LEN = 60

	@classmethod
	def _is_chromeos_device_id(cls, device_id: str) -> bool:
		"""Heuristic: does this device id belong to a ChromeOS device?"""
		return len(device_id) >= cls._CHROMEOS_DEVICE_ID_MIN_LEN

	@staticmethod
	def _build_bonus_override(shape: str, device_id: str, bonus_seconds: int) -> list:
		"""Build the inner override array for a time bonus in the given wire shape."""
		if shape == "chromeos":
			return [
				None, None, 6, device_id,
				None, None, None, None, None, None,
				[str(bonus_seconds * 1000)],
			]
		return [
			None, None, 10, device_id,
			None, None, None, None, None, None, None, None, None,
			[[str(bonus_seconds), 0]],
		]

	async def _async_post_bonus_override(
		self, account_id: str, device_id: str, bonus_seconds: int, shape: str
	) -> tuple[bool, str]:
		"""POST one bonus override in the given wire shape ("android" or "chromeos").

		Returns (ok, response_body). See async_add_time_bonus for the shapes.
		"""
		session = await self._get_session()
		cookie_header = self._get_cookie_header()

		payload = json.dumps([
			None,
			account_id,
			[self._build_bonus_override(shape, device_id, bonus_seconds)],
			[1]
		])

		url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
		_LOGGER.debug(
			f"Posting {shape}-shape time bonus ({bonus_seconds}s) to device {device_id}"
		)

		async with session.post(
			url,
			headers={
				"Content-Type": "application/json+protobuf",
				"Cookie": cookie_header
			},
			data=payload
		) as response:
			response_text = await response.text()
			if response.status != 200:
				if response.status == 401:  # a write must not hide an expired session behind False
					raise SessionExpiredError("Session expired, please re-authenticate")
				_LOGGER.error(f"Failed to add time bonus {response.status}: {response_text}")
				return False, response_text

			# Google acknowledges the batchCreate with HTTP 200 even when the
			# override never takes effect on the target device (issue #141),
			# so a 200 alone is not proof of success.
			_LOGGER.debug(
				f"Time bonus batchCreate response for device {device_id}: "
				f"{response_text[:300]}"
			)
			return True, response_text

	async def _async_verify_bonus_applied(self, account_id: str, device_id: str) -> bool:
		"""Check that a just-created time bonus is visible in appliedTimeLimits (issue #141).

		Reading the bonus back is the only way to distinguish "applied" from
		"accepted but inert": Google returns HTTP 200 in both cases. The
		override needs a moment to propagate, so the applied state is polled
		twice (after 3s, then after 5 more) before concluding. Returns True
		when the override is visible (or when verification itself errored, to
		avoid acting on an unknown state), False when it is confirmed absent,
		which lets the caller fall back to the other wire shape.
		"""
		try:
			for delay in (3, 5):
				await asyncio.sleep(delay)
				applied = await self.async_get_applied_time_limits(account_id)
				device_data = (applied or {}).get("devices", {}).get(device_id, {})
				override_id = device_data.get("bonus_override_id")
				if override_id:
					_LOGGER.info(
						f"Time bonus verified for device {device_id}: override "
						f"{override_id}, {device_data.get('bonus_minutes', 0)} min "
						f"visible in applied time limits"
					)
					return True
			_LOGGER.warning(
				f"Time bonus for device {device_id} was accepted by Google "
				f"(HTTP 200) but is still not visible in applied time limits "
				f"after two checks: the device did not apply this override "
				f"shape (issue #141)"
			)
			return False
		except Exception as err:
			_LOGGER.debug(f"Could not verify time bonus application: {err}")
			return True

	async def async_cancel_time_bonus(
		self,
		override_id: str,
		account_id: str | None = None
	) -> bool:
		"""Cancel an active time bonus override.

		Args:
			override_id: The UUID of the time limit override to cancel
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# A real DELETE: Google answers 404 to a POST with $httpMethod=DELETE
			self._validate_id(override_id, "override_id")
			url = self._people_url(account_id, f"timeLimitOverride/{override_id}")
			_LOGGER.debug(f"Cancelling time bonus override {override_id} for account {account_id}")

			async with session.delete(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				}
			) as response:
				response_text = await response.text()
				if response.status != 200:
					_LOGGER.error(f"Failed to cancel time bonus {response.status}: {response_text}")
					return False

				_LOGGER.debug(
					f"Time bonus delete response for override {override_id}: "
					f"{response_text[:300]}"
				)
				_LOGGER.info(f"Successfully cancelled time bonus override {override_id}")
				return True

		except Exception as err:
			_LOGGER.error(f"Unexpected error cancelling time bonus: {err}")
			return False

	# Day-of-week → day_code used by Google's batchCreate payloads (bedtime
	# overrides, daily limit overrides). ISO weekday: 1=Monday … 7=Sunday.
	# Defined in schedules.py; aliased here so the existing self._DAY_CODES
	# call sites keep working without a second copy of the table.
	_DAY_CODES = DAY_CODES

	async def async_enable_bedtime(self, account_id: str | None = None, rule_id: str | None = None) -> bool:
		"""Enable bedtime, mirroring the Family Link web app (issue #113).

		Posts both calls the web app sends when the user toggles bedtime on
		and confirms "Apply changes to today as well?":

		1. `PUT timeLimit:update` flips the weekly revision to state 2.
		2. `POST timeLimitOverrides:batchCreate` posts a per-day override
		   (action=2) with today's weekly bedtime hours, so the change takes
		   effect on the child device for tonight without waiting for the
		   weekly slot to start fresh.

		Without step 2 the child device may not see the change until the
		next weekly slot — that's exactly what issue #113 reported.
		"""
		return await self._async_apply_bedtime_today(
			enable=True, account_id=account_id, rule_id=rule_id
		)

	async def async_disable_bedtime(self, account_id: str | None = None, rule_id: str | None = None) -> bool:
		"""Disable bedtime, mirroring the Family Link web app (issue #113).

		Posts both calls the web app sends when the user toggles bedtime
		off and confirms "Apply changes to today as well?":

		1. `PUT timeLimit:update` flips the weekly revision to state 1.
		2. `POST timeLimitOverrides:batchCreate` posts a per-day override
		   (action=1) so the bedtime slot already running tonight is
		   actually suspended on the child device.
		"""
		return await self._async_apply_bedtime_today(
			enable=False, account_id=account_id, rule_id=rule_id
		)

	async def _async_apply_bedtime_today(
		self,
		enable: bool,
		account_id: str | None = None,
		rule_id: str | None = None,
	) -> bool:
		"""Flip the weekly bedtime policy AND post a per-day override.

		This combination is what the Family Link web app sends when the user
		toggles the bedtime weekly switch and confirms "Apply changes to
		today as well?". Doing only the weekly PUT (the previous behavior)
		left the child device unaffected on days where the weekly schedule
		and tonight's actual hours diverged — issue #113.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		# Need the rule_id (always) AND today's bedtime hours (for the
		# override payload). Fetch both via one call to async_get_time_limit.
		time_limit_data = await self.async_get_time_limit(account_id)
		if not rule_id:
			rule_id = time_limit_data.get("bedtime_rule_id")
			if not rule_id:
				_LOGGER.error("Could not find bedtime rule ID for this account")
				return False

		# Pick the weekly bedtime slot matching today; fall back to a sane
		# default (21:30 → 07:00) if the user has no slot configured for
		# today — that way the override at least covers a reasonable window.
		now_local = dt_util.now()
		weekday = now_local.isoweekday()
		day_code = self._DAY_CODES.get(weekday)
		if not day_code:
			_LOGGER.error("Unexpected weekday %s — cannot build bedtime override", weekday)
			return False

		bedtime_schedule = time_limit_data.get("bedtime_schedule") or []
		_LOGGER.debug(
			"Bedtime schedule has %d entries (looking for weekday %d): %s",
			len(bedtime_schedule), weekday, bedtime_schedule,
		)

		start, end = [21, 30], [7, 0]
		for slot in bedtime_schedule:
			if slot.get("day") == weekday:
				slot_start = slot.get("start")
				slot_end = slot.get("end")
				if isinstance(slot_start, list) and len(slot_start) == 2:
					start = slot_start
				if isinstance(slot_end, list) and len(slot_end) == 2:
					end = slot_end
				_LOGGER.debug("Using schedule slot for weekday %d: %s-%s", weekday, start, end)
				break
		else:
			_LOGGER.warning(
				"No bedtime schedule found for weekday %d, using default %s-%s",
				weekday, start, end,
			)

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Step 1: flip the weekly policy. The web app sends this even
			# when the user only wants "tonight" because the dialog choice
			# also persists the weekly state.
			weekly_state = 2 if enable else 1
			weekly_payload = json.dumps([
				None,
				account_id,
				[[None, None, None, None], None, None, None, [None, [[rule_id, weekly_state]]]],
				None,
				[1],
			])
			weekly_url = self._people_url(account_id, "timeLimit:update")
			async with session.put(
				weekly_url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
				data=weekly_payload,
				params={"$httpMethod": "PUT"},
			) as response:
				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					response_text = await response.text()
					_LOGGER.error(
						"Failed to update weekly bedtime policy (HTTP %s): %s",
						response.status, response_text,
					)
					return False

			# Step 2: post the per-day override. Bedtime overrides reference
			# the day via the weekly slot id (NOT a [weekday, uuid] tuple like
			# schooltime, see GOOGLE_FAMILY_LINK_API_ANALYSIS.md): CAEQxx on
			# most accounts, account-specific on others (issue #288).
			day_code = await self._async_get_weekly_bedtime_slot_id(
				account_id, weekday, session, cookie_header,
			) or day_code
			action = 2 if enable else 1
			override_payload = json.dumps([
				None,
				account_id,
				[[
					None, None,
					9,
					None, None, None, None, None, None, None, None, None,
					[action, start, end, day_code],
				]],
				[1],
			])
			override_url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
			_LOGGER.debug(
				"Applying bedtime override action=%s window=%s-%s day_code=%s rule=%s",
				action, start, end, day_code, rule_id,
			)
			async with session.post(
				override_url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
				data=override_payload,
			) as response:
				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					response_text = await response.text()
					_LOGGER.error(
						"Bedtime weekly policy was updated but the daily override failed "
						"(HTTP %s): %s — tonight may not reflect the change",
						response.status, response_text,
					)
					return False

			_LOGGER.info(
				"Successfully %s bedtime for account %s (weekly + tonight %02d:%02d-%02d:%02d)",
				"enabled" if enable else "disabled",
				account_id, start[0], start[1], end[0], end[1],
			)
			return True

		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error("Unexpected error applying bedtime override: %s", err)
			return False

	async def async_enable_school_time(self, account_id: str | None = None, rule_id: str | None = None) -> bool:
		"""Enable school time for the rest of the current day (issue #111).

		Creates a daily override (action=2) covering now → 23:59 for today's
		weekday, scoped to the school time rule. This is the same mechanism the
		official Family Link web app uses when the "Today" toggle is checked,
		and is what actually locks the child device immediately. The weekly
		policy is left untouched.
		"""
		return await self._async_apply_school_time_today(
			enable=True, account_id=account_id, rule_id=rule_id
		)

	async def async_disable_school_time(self, account_id: str | None = None, rule_id: str | None = None) -> bool:
		"""Disable school time for the rest of the current day (issue #111).

		Removes any existing schooltime override for today, then creates a
		daily override (action=1) covering now → 23:59. This matches the
		behavior of unchecking the "Today" toggle in the official web app and
		guarantees that an active school time slot is actually suspended on
		the child device.
		"""
		return await self._async_apply_school_time_today(
			enable=False, account_id=account_id, rule_id=rule_id
		)

	async def async_restore_school_time(self, account_id: str | None = None, rule_id: str | None = None) -> bool:
		"""Put school time back to the weekly schedule (strict mode).

		Switches the weekly policy on and deletes today's school time
		overrides, so today follows the weekly schedule again: its window if
		the day has one, nothing on a day without school time. Unlike
		async_enable_school_time, it posts no "now -> 23:59" override, which
		reverting a switch-off on a Saturday turned into school time until
		midnight, and on a school day stretched the window to 23:59.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		if not account_id:
			account_id = await self.async_get_supervised_child_id()
		if not rule_id:
			time_limit_data = await self.async_get_time_limit(account_id)
			rule_id = time_limit_data.get("schooltime_rule_id")
			if not rule_id:
				_LOGGER.error("Could not find school time rule ID for this account")
				return False
		if not await self._async_set_weekly_policy(account_id, rule_id, True):
			return False
		weekday = dt_util.now().isoweekday()
		ok = True
		for override_uuid in await self._async_list_schooltime_overrides_today(account_id, rule_id, weekday):
			ok = await self._async_delete_time_limit_override(account_id, override_uuid) and ok
		return ok

	async def _async_set_weekly_policy(self, account_id: str, rule_id: str, enable: bool) -> bool:
		"""Flip the weekly state of a bedtime / school time policy (timeLimit:update).

		This is the switch shown in the Family Link app. A daily override alone
		changes today only and leaves that switch as it was.
		"""
		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			payload = json.dumps([
				None,
				account_id,
				[[None, None, None, None], None, None, None, [None, [[rule_id, 2 if enable else 1]]]],
				None,
				[1],
			])
			async with session.put(
				self._people_url(account_id, "timeLimit:update"),
				headers={"Content-Type": "application/json+protobuf", "Cookie": cookie_header},
				data=payload,
				params={"$httpMethod": "PUT"},
			) as response:
				if response.status != 200:
					_LOGGER.error(
						"Failed to update weekly policy %s to %s (HTTP %s): %s",
						rule_id, enable, response.status, await response.text(),
					)
					return False
			_LOGGER.info(f"Weekly policy {rule_id} set to {'ON' if enable else 'OFF'}")
			return True
		except Exception as err:
			_LOGGER.error(f"Error updating weekly policy {rule_id}: {err}")
			return False

	async def async_set_weekly_daily_limit(
		self, day: int, daily_minutes: int, account_id: str | None = None, limit_on: bool = True
	) -> bool:
		"""Set the weekly screen time quota of one weekday (the app's "weekly schedule" screen).

		The request carries the daily limit switch with the row: pass
		``limit_on=False`` to write the row and leave the limit switched off
		(checked live 2026-11-09: Google stores the row, the switch stays off).

		Captured on the web app (2026-09-03): PUT timeLimit:update with
		``[null, childId, [null, [[2, null, null, [[slot, minutes]]]]], null, [1]]``.
		The daily-limit block sits at index 1 of the timeLimit object, only the
		modified day is sent and Google merges it into the weekly rows of
		``data[1]``. The slot is the day's weekly slot id (issue #157 accounts
		have their own). This changes the recurring quota; the minutes applied
		today still follow today's override while one is in force.
		"""
		if not (isinstance(day, int) and 1 <= day <= 7):
			_LOGGER.error(f"Invalid weekday {day}: expected 1 (Monday) to 7 (Sunday)")
			return False
		if not (isinstance(daily_minutes, int) and 0 <= daily_minutes <= 1440):
			_LOGGER.error(f"Invalid daily limit {daily_minutes}: expected 0 to 1440 minutes")
			return False
		if not account_id:
			account_id = await self.async_get_supervised_child_id()
		account_id = self._validate_id(account_id, "account_id")
		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			slot = await self._async_get_daily_limit_slot_id(account_id, day, session, cookie_header)
			if slot is None:
				slot = self._DAY_CODES[day]
				_LOGGER.warning(
					f"Could not resolve the live daily-limit slot for account {account_id}, "
					f"day {day}; falling back to {slot}"
				)
			payload = json.dumps([
				None,
				account_id,
				[None, [[2 if limit_on else 1, None, None, [[slot, int(daily_minutes)]]]]],
				None,
				[1],
			])
			async with session.put(
				self._people_url(account_id, "timeLimit:update"),
				headers={"Content-Type": "application/json+protobuf", "Cookie": cookie_header},
				data=payload,
				params={"$httpMethod": "PUT"},
			) as response:
				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					_LOGGER.error(
						"Failed to set the weekly daily limit for day %s to %s min (HTTP %s): %s",
						day, daily_minutes, response.status, await response.text(),
					)
					return False
			_LOGGER.info(f"Weekly daily limit for day {day} set to {daily_minutes} min (slot {slot})")
			self._weekly_slot_cache.pop(account_id, None)
			return True
		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Error setting the weekly daily limit for day {day}: {err}")
			return False

	async def async_set_downtime_unlimited_apps(self, allow: bool, account_id: str | None = None) -> bool:
		"""Allow or block the apps with unlimited time during downtime."""
		return await self._async_set_unlimited_apps(
			DOWNTIME_SETTING_UNLIMITED_APPS, "downtime", allow, account_id
		)

	async def async_set_school_time_unlimited_apps(self, allow: bool, account_id: str | None = None) -> bool:
		"""Allow or block the apps with unlimited time during school time (#298)."""
		return await self._async_set_unlimited_apps(
			SCHOOL_TIME_SETTING_UNLIMITED_APPS, "school time", allow, account_id
		)

	async def _async_set_unlimited_apps(
		self, setting: int, period: str, allow: bool, account_id: str | None
	) -> bool:
		"""Write one "Allow apps with unlimited time during ..." setting.

		It belongs to the child, so it applies to every device
		of that child. PUT timeLimit:update with
		``[null, childId, [null, null, null, null, [null, null, [[flag, setting]]]], null, [1]]``,
		flag 1 = allowed, 0 = blocked. The pair is the one read back from the
		last element of the timeLimit response (parse_unlimited_apps);
		only this setting's pair is sent.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			payload = json.dumps([
				None,
				account_id,
				[None, None, None, None, [None, None, [[1 if allow else 0, setting]]]],
				None,
				[1],
			])
			async with session.put(
				self._people_url(account_id, "timeLimit:update"),
				headers={"Content-Type": "application/json+protobuf", "Cookie": cookie_header},
				data=payload,
				params={"$httpMethod": "PUT"},
			) as response:
				if response.status != 200:
					_LOGGER.error(
						"Failed to set unlimited apps during %s to %s (HTTP %s): %s",
						period, "allowed" if allow else "blocked", response.status, await response.text(),
					)
					return False
			_LOGGER.info(f"Unlimited apps during {period} {'allowed' if allow else 'blocked'} for account {account_id}")
			return True
		except Exception as err:
			_LOGGER.error(f"Error setting unlimited apps during {period}: {err}")
			return False

	async def _async_apply_school_time_today(
		self,
		enable: bool,
		account_id: str | None = None,
		rule_id: str | None = None,
	) -> bool:
		"""Apply a school time daily override covering now → 23:59.

		Implements the override mechanism reverse-engineered from the official
		Family Link web app (issue #111). The previous implementation only
		toggled the weekly policy via `timeLimit:update`, which has no effect
		on days that lack a weekly slot or when toggling outside a slot — the
		web app always layers a daily override on top, and so do we now.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		if not rule_id:
			time_limit_data = await self.async_get_time_limit(account_id)
			rule_id = time_limit_data.get("schooltime_rule_id")
			if not rule_id:
				_LOGGER.error("Could not find school time rule ID for this account")
				return False

		# Google uses ISO weekday numbering (1=Monday … 7=Sunday) in the user's
		# local time, since Family Link schedules are per-day.
		# Flip the weekly policy first, as the app does for bedtime: the daily
		# override below only covers today, the weekly switch is what the app
		# shows and what applies from tomorrow on.
		await self._async_set_weekly_policy(account_id, rule_id, enable)

		now_local = dt_util.now()
		weekday = now_local.isoweekday()
		start = [now_local.hour, now_local.minute]
		# 23:59 is what the web app uses when extending to end of day; this
		# avoids midnight-rollover ambiguity.
		end = [23, 59]

		try:
			# When turning OFF, first remove any existing schooltime override
			# for today so we don't stack conflicting overrides on the same day.
			if not enable:
				overrides = await self._async_list_schooltime_overrides_today(
					account_id, rule_id, weekday
				)
				for override_uuid in overrides:
					await self._async_delete_time_limit_override(account_id, override_uuid)

			action = 2 if enable else 1
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Payload reverse-engineered from the web app capture. The "9" at
			# index 2 is the override type code for schooltime; the trailing
			# [weekday, rule_uuid] distinguishes schooltime overrides from
			# bedtime ones (which use a CAEQxx code string).
			payload = json.dumps([
				None,
				account_id,
				[[
					None, None,
					9,
					None, None, None, None, None, None, None, None, None,
					[action, start, end, None, [weekday, rule_id]],
				]],
				[1],
			])

			url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
			_LOGGER.debug(
				"Applying school time override action=%s window=%s-%s weekday=%s rule=%s",
				action, start, end, weekday, rule_id,
			)

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
				data=payload,
			) as response:
				if response.status != 200:
					response_text = await response.text()
					_LOGGER.error(
						"Failed to create school time override (HTTP %s): %s",
						response.status, response_text,
					)
					return False

				_LOGGER.info(
					"Successfully %s school time today for account %s (window %02d:%02d-23:59)",
					"enabled" if enable else "disabled",
					account_id, start[0], start[1],
				)
				return True

		except Exception as err:
			_LOGGER.error("Unexpected error applying school time override: %s", err)
			return False

	@staticmethod
	def _parse_schooltime_overrides(
		data: Any, rule_id: str, weekday: int, since_ms: int | None = None
	) -> list[tuple[str, int, int]]:
		"""Extract today's schooltime overrides from an unwrapped timeLimit payload.

		Returns a list of ``(uuid, timestamp_ms, action)`` tuples for every
		type-9 override that references ``rule_id`` on ``weekday``
		(action 2 = school time ON, 1 = OFF).

		``data`` is the already-unwrapped ``response_data[1]`` of a
		``people/{id}/timeLimit`` response. Override entries look like:
		  [uuid, ts, 9, "", "", null, null, null, account_id, null, null, null,
		   [action, [start_h, m], [end_h, m], null, [weekday, rule_uuid]]]

		Unlike bedtime overrides, which are keyed by an opaque ``CAEQxx`` day
		code (see `_DAY_CODES`), school time overrides carry an explicit
		``[weekday, rule_uuid]`` reference at ``payload[4]``. That difference is
		why the bedtime reader (which filters on ``startswith("CAEQ")``) can
		never match a school time override, and why issue #113's today-effective
		fix had to be duplicated here rather than reused as-is (issue #140).
		"""
		matches: list[tuple[str, int, int]] = []
		if not isinstance(data, list):
			return matches

		for element in data:
			if not isinstance(element, list):
				continue
			for item in element:
				if not isinstance(item, list) or len(item) < 13:
					continue
				if not isinstance(item[0], str):
					continue
				if item[2] != 9:
					continue
				payload = item[12]
				if not isinstance(payload, list) or len(payload) < 5:
					continue
				rule_ref = payload[4]
				if not isinstance(rule_ref, list) or len(rule_ref) < 2:
					continue
				if rule_ref[0] != weekday or rule_ref[1] != rule_id:
					continue
				action = payload[0]
				if action not in (1, 2):
					continue
				# Override timestamp at item[1] (epoch ms as a string).
				try:
					ts = int(item[1])
				except (TypeError, ValueError):
					ts = -1
				# An override covers the day it was posted on only; the list
				# keeps those of the previous weeks, keyed by the same weekday.
				if since_ms is not None and ts < since_ms:
					continue
				matches.append((item[0], ts, action))

		return matches

	@staticmethod
	def _parse_bonus_overrides(data: Any, device_id: str, since_ms: int) -> list[tuple[str, int]]:
		"""Extract the bonus overrides of ``device_id`` created at or after ``since_ms``.

		Bonuses stack on Google's side: every +15/+30/+60 posts its own
		override (type 10 on Android, 6 on ChromeOS, see issue #141) and the
		applied limits only report the most recent one, so a reset that
		cancels that single id leaves the others running (discussion #142).
		Returns ``(uuid, created_ms)`` tuples, most recent first.
		"""
		matches: list[tuple[str, int]] = []
		if not isinstance(data, list):
			return matches
		for element in data:
			if not isinstance(element, list):
				continue
			for item in element:
				if not (isinstance(item, list) and len(item) >= 4 and isinstance(item[0], str)):
					continue
				if item[2] not in (6, 10) or item[3] != device_id:
					continue
				try:
					created = int(item[1])
				except (TypeError, ValueError):
					continue
				if created >= since_ms:
					matches.append((item[0], created))
		matches.sort(key=lambda m: m[1], reverse=True)
		return matches

	async def async_cancel_all_time_bonuses(self, device_id: str, account_id: str | None = None) -> int:
		"""Cancel every bonus posted today on a device; returns how many were cancelled.

		Reads the timeLimit override block, which keeps every override of the
		day, and deletes each bonus override of the device one by one. A
		failed read returns 0 so the caller can fall back to the single id the
		applied limits report.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		if not account_id:
			account_id = await self.async_get_supervised_child_id()
		self._validate_id(device_id, "device_id")
		data = await self._async_fetch_time_limit_data(account_id)
		if data is None:
			return 0
		since_ms = int(dt_util.start_of_local_day().timestamp() * 1000)
		cancelled = 0
		for override_id, _created in self._parse_bonus_overrides(data, device_id, since_ms):
			if await self._async_delete_time_limit_override(account_id, override_id):
				cancelled += 1
		if cancelled:
			_LOGGER.info(f"Cancelled {cancelled} time bonus override(s) of the day for device {device_id}")
		return cancelled

	async def _async_fetch_time_limit_data(self, account_id: str) -> Any | None:
		"""Fetch and unwrap the raw timeLimit payload, or None on failure."""
		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			url = self._people_url(account_id, "timeLimit")
			params = [
				("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME"),
				("timeLimitKey.type", "SUPERVISED_DEVICES"),
			]

			async with session.get(
				url,
				params=params,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
			) as response:
				if response.status != 200:
					_LOGGER.warning(
						"Could not fetch time limit overrides (HTTP %s)",
						response.status,
					)
					return None
				response_data = await response.json()
		except Exception as err:
			_LOGGER.warning("Failed to fetch time limit overrides: %s", err)
			return None

		# Unwrap the response: [[metadata], [real_data]] -> real_data
		if not isinstance(response_data, list) or len(response_data) < 2:
			return None
		return response_data[1]

	async def _async_list_schooltime_overrides_today(
		self, account_id: str, rule_id: str, weekday: int
	) -> list[str]:
		"""Return UUIDs of existing schooltime overrides for today.

		Reads the time limit endpoint and extracts override entries whose
		payload references the schooltime rule and the current weekday. Used
		before posting a new override to avoid stacking.
		"""
		data = await self._async_fetch_time_limit_data(account_id)
		if data is None:
			_LOGGER.warning(
				"Skipping school time override cleanup: could not read existing "
				"overrides; a stale override may keep arbitrating today"
			)
			return []

		matches = [
			uuid for uuid, _ts, _action
			in self._parse_schooltime_overrides(data, rule_id, weekday)
		]

		if matches:
			_LOGGER.debug(
				"Found %d existing schooltime override(s) for weekday=%s: %s",
				len(matches), weekday, matches,
			)
		return matches

	async def _async_delete_time_limit_override(self, account_id: str, override_uuid: str) -> bool:
		"""Delete a single timeLimitOverride by UUID."""
		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			self._validate_id(override_uuid, "override_uuid")
			url = self._people_url(account_id, f"timeLimitOverride/{override_uuid}")
			async with session.delete(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
			) as response:
				if response.status != 200:
					response_text = await response.text()
					_LOGGER.warning(
						"Failed to delete override %s (HTTP %s): %s",
						override_uuid, response.status, response_text,
					)
					return False
				_LOGGER.debug("Deleted school time override %s", override_uuid)
				return True
		except Exception as err:
			_LOGGER.warning("Error deleting override %s: %s", override_uuid, err)
			return False

	async def async_enable_daily_limit(self, account_id: str | None = None) -> bool:
		"""Enable daily time limit for a child.

		Args:
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Payload format: [null, account_id, [null, [[2, null, null, null]]], null, [1]]
			# Status 2 = enabled
			payload = json.dumps([
				None,
				account_id,
				[None, [[2, None, None, None]]],
				None,
				[1]
			])

			url = self._people_url(account_id, "timeLimit:update")
			_LOGGER.debug(f"Enabling daily limit for account {account_id}")

			async with session.put(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload,
				params={"$httpMethod": "PUT"}
			) as response:
				if response.status != 200:
					response_text = await response.text()
					_LOGGER.error(f"Failed to enable daily limit {response.status}: {response_text}")
					return False

				_LOGGER.info(f"Successfully enabled daily limit for account {account_id}")
				return True

		except Exception as err:
			_LOGGER.error(f"Unexpected error enabling daily limit: {err}")
			return False

	async def async_is_daily_limit_off(self, account_id: str) -> bool:
		"""True when Google says the daily limit is switched off; False when on or unreadable.

		Read live: a quota written from HA must not switch the limit back on,
		and the coordinator data can be one poll behind the app.
		"""
		data = await self._async_fetch_time_limit_data(account_id)
		try:
			return data[1][0][0] == 1
		except (TypeError, IndexError):
			return False

	async def async_disable_daily_limit(self, account_id: str | None = None) -> bool:
		"""Disable daily time limit for a child.

		Args:
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Payload format: [null, account_id, [null, [[1, null, null, null]]], null, [1]]
			# Status 1 = disabled
			payload = json.dumps([
				None,
				account_id,
				[None, [[1, None, None, None]]],
				None,
				[1]
			])

			url = self._people_url(account_id, "timeLimit:update")
			_LOGGER.debug(f"Disabling daily limit for account {account_id}")

			async with session.put(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload,
				params={"$httpMethod": "PUT"}
			) as response:
				if response.status != 200:
					response_text = await response.text()
					_LOGGER.error(f"Failed to disable daily limit {response.status}: {response_text}")
					return False

			_LOGGER.info(f"Successfully disabled daily limit for account {account_id}")
			# Google keeps enforcing a quota override with the limit switched
			# off: the device stays blocked once that quota is used
			await self._async_clear_daily_limit_overrides(account_id)
			return True

		except Exception as err:
			_LOGGER.error(f"Unexpected error disabling daily limit: {err}")
			return False

	async def _async_clear_daily_limit_overrides(self, account_id: str) -> None:
		"""Delete every per-device quota override (type 8) of the child.

		All of them, not only today's: Google applies the most recent one on
		its weekday, so an older row would be the most recent again once
		today's are gone.
		"""
		data = await self._async_fetch_time_limit_data(account_id)
		if data is None:
			_LOGGER.warning(
				f"Daily limit switched off for account {account_id} but its quota overrides "
				"could not be read: a quota set for today may still apply until midnight"
			)
			return
		override_ids = daily_limit_override_ids(data)
		deleted = 0
		for override_uuid in override_ids:
			if await self._async_delete_time_limit_override(account_id, override_uuid):
				deleted += 1
		if deleted < len(override_ids):
			_LOGGER.warning(
				f"Daily limit switched off for account {account_id} but {len(override_ids) - deleted} "
				"quota override(s) could not be deleted: a quota set for today may still apply"
			)
		elif deleted:
			_LOGGER.info(f"Deleted {deleted} quota override(s) left behind the daily limit of account {account_id}")

	async def async_set_daily_limit(
		self,
		daily_minutes: int,
		device_id: str,
		account_id: str | None = None,
		day: int | None = None,
	) -> bool:
		"""Set daily time limit duration for a device.

		Args:
			daily_minutes: Number of minutes allowed per day (e.g., 120 for 2 hours)
			device_id: Device ID (device token)
			account_id: User ID of the supervised child (optional)

		Returns:
			True if successful, False otherwise
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Weekday (1=Monday, 7=Sunday). Google only applies the most recent
			# type-8 override, and only when it carries today's code: an override
			# posted for another weekday is inert AND cancels today's (live capture
			# 2026-09-03). The app's weekly screen writes the weekly rows instead
			# (form not captured yet), so another day is refused here rather than
			# silently breaking today's quota.
			current_day = dt_util.now().isoweekday()
			if isinstance(day, int) and day != current_day:
				_LOGGER.error(
					f"Cannot set the daily limit for weekday {day}: Google only applies a quota "
					"override for the current day. Change other weekdays in the Family Link app for now."
				)
				return False
			# The override references today's weekly slot. That slot id is the
			# static CAEQxx code on most accounts but not on all of them: with an
			# unknown id Google still answers HTTP 200 and the override stays
			# inert (issue #157, same class of failure as the bedtime slots in
			# #135). Resolve the live id first.
			day_code = await self._async_get_daily_limit_slot_id(
				account_id, current_day, session, cookie_header
			)
			if day_code is None:
				day_code = self._DAY_CODES[current_day]
				_LOGGER.warning(
					f"Could not resolve the live daily-limit slot for account "
					f"{account_id}, day {current_day}; falling back to {day_code}"
				)

			# Payload format: [null, account_id, [[null, null, 8, device_token, null, null, null, null, null, null, null, [2, daily_minutes, day_code]]], [1]]
			payload = json.dumps([
				None,
				account_id,
				[[None, None, 8, device_id, None, None, None, None, None, None, None, [2, daily_minutes, day_code]]],
				[1]
			])

			url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
			_LOGGER.debug(f"Setting daily limit to {daily_minutes} minutes for device {device_id} (day={current_day}, code={day_code})")

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				response_text = await response.text()
				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					_LOGGER.error(f"Failed to set daily limit {response.status}: {response_text}")
					return False

				# Google also returns HTTP 200 for overrides it silently
				# ignores, so the response body only goes to the debug log
				# and the effective value is read back below.
				_LOGGER.debug(
					f"Daily-limit batchCreate response for device {device_id}: "
					f"{response_text[:500]}"
				)

			if await self._async_verify_daily_limit_applied(account_id, device_id, daily_minutes):
				_LOGGER.info(
					f"Successfully set daily limit to {daily_minutes} minutes for "
					f"device {device_id} (slot={day_code})"
				)
				return True

			_LOGGER.error(
				f"Google accepted the daily-limit request for device {device_id} "
				f"but did not apply {daily_minutes} minutes (slot={day_code})"
			)
			return False

		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Unexpected error setting daily limit: {err}")
			return False

	async def _async_verify_daily_limit_applied(
		self, account_id: str, device_id: str, expected_minutes: int
	) -> bool:
		"""Check that a just-created daily limit is visible in appliedTimeLimits (issue #157).

		Same approach as the time bonus verification (#141): batchCreate
		answers HTTP 200 whether or not the override takes effect, so the
		applied value is polled twice (after 3s, then after 5 more). Returns
		True when the expected minutes are visible, or when the verification
		itself errored (an unknown state must not be reported as a failure),
		False when the value is confirmed unchanged.
		"""
		observed: list[Any] = []
		try:
			listed = False
			for delay in (3, 5):
				await asyncio.sleep(delay)
				applied = await self.async_get_applied_time_limits(account_id)
				devices = (applied or {}).get("devices", {})
				listed = listed or device_id in devices
				actual = devices.get(device_id, {}).get("daily_limit_minutes")
				observed.append(actual)
				if actual == expected_minutes:
					_LOGGER.info(
						f"Daily limit verified for device {device_id}: {actual} minutes "
						f"visible in applied time limits"
					)
					return True
			if not listed:
				# A device Google does not list in its applied time limits takes
				# no override yet: seen live for a tablet supervised minutes
				# earlier, which was listed (and took the same write) about 30
				# minutes later
				_LOGGER.warning(
					f"Daily limit for device {device_id} not applied: Google lists no "
					f"time limits for this device. A newly supervised device is only "
					f"listed after a while (about 30 minutes seen); a device that "
					f"takes no time limits, such as a Google TV, is never listed"
				)
				return False
			_LOGGER.warning(
				f"Daily limit for device {device_id} is still not {expected_minutes} "
				f"minutes after two checks (observed={observed}): Google accepted "
				f"the override but did not apply it (issue #157)"
			)
			return False
		except Exception as err:
			_LOGGER.debug(f"Could not verify daily limit application: {err}")
			return True

	# Slot-id protobuf field 1 ("rule type"): 1 = bedtime, 3 = school time.
	_SLOT_TYPE_BEDTIME = 1

	@staticmethod
	def _slot_id_rule_type(slot_id: str) -> int | None:
		"""Decode the rule type from a base64 protobuf slot id.

		Ids look like "CAEQAQ" (bedtime) or "CAMQASIk..." (school time, with an
		embedded UUID). Both decode to {field1: <rule type>, field2: <day>, ...};
		field 1 is what tells the two apart. Returns None if the id doesn't
		decode to the expected shape.
		"""
		try:
			raw = base64.urlsafe_b64decode(slot_id + "=" * (-len(slot_id) % 4))
		except Exception:
			return None
		# Expect field 1, varint (tag byte 0x08) as the first field.
		if len(raw) < 2 or raw[0] != 0x08:
			return None
		return raw[1]

	@classmethod
	def _find_revision_rule_id(cls, data: Any, type_flag: int, depth: int = 0) -> str | None:
		"""Find the policy id of the revision with `type_flag` (1 bedtime, 2 school).

		Revisions are 4-element rows [uuid, type_flag, state_flag, [sec, nanos]]
		somewhere in the timeLimit payload (wrapped or not); walk the tree.
		"""
		if depth > 6 or not isinstance(data, list):
			return None
		if (
			len(data) == 4
			and isinstance(data[0], str)
			and type(data[1]) is int and data[1] == type_flag
			and type(data[2]) is int
			and isinstance(data[3], list)
		):
			return data[0]
		for item in data:
			found = cls._find_revision_rule_id(item, type_flag, depth + 1)
			if found:
				return found
		return None

	@classmethod
	def _is_bedtime_slot_row(
		cls, row: Any, day: int, bedtime_rule_id: str | None = None
	) -> bool:
		"""Return true for a weekly BEDTIME row of `day`.

		The same response carries three row kinds, and an id-prefix or
		first-match test cannot separate them:

		  bedtime      ["CAEQAQ", 1, 2, [2,0], [7,0], ...]    type 1, window
		  school time  ["CAMQASIk…", 1, 2, [8,0], [15,0], …]  type 3, SAME shape
		  daily limit  ["CAEQAQ", 1, 2, 480, ...]             same id, minutes

		Bedtime and school-time rows live in one list. A row is bedtime when
		its policy id at [7] is the bedtime revision id (accounts on the newer
		downtime model key bedtime slots CAMQ*, issue #151) or, failing that,
		when its id decodes to the bedtime rule type; the daily-limit row
		reuses the bedtime id, so the [h, m] window shape is what excludes it.
		Some accounts key their slots with a plain UUID instead of a CA* id
		(issue #183): such a row is taken on its policy id alone, since a UUID
		decodes to nothing, and rejected without one.
		"""
		if not (isinstance(row, list) and len(row) >= 5):
			return False
		if not (isinstance(row[0], str) and row[0]):
			return False
		# `type(...) is int` excludes bool, which would otherwise let True match day 1.
		if not (type(row[1]) is int and row[1] == day):
			return False
		policy_id = row[7] if len(row) > 7 and isinstance(row[7], str) else None
		attached_to_bedtime = bool(bedtime_rule_id) and policy_id == bedtime_rule_id
		if not attached_to_bedtime and not (
			row[0].startswith("CA") and cls._slot_id_rule_type(row[0]) == cls._SLOT_TYPE_BEDTIME
		):
			return False

		def _is_hm(value: Any) -> bool:
			return (
				isinstance(value, list)
				and len(value) == 2
				and type(value[0]) is int
				and type(value[1]) is int
				and 0 <= value[0] <= 23
				and 0 <= value[1] <= 59
			)

		return _is_hm(row[3]) and _is_hm(row[4])

	@classmethod
	def _find_weekly_bedtime_slot_id(cls, data: Any, day: int) -> str | None:
		"""Find the live weekly bedtime slot id for `day`.

		Ids are account-specific, so the static _DAY_CODES 400 on accounts whose
		bedtime slots don't happen to match them (issue #135). Resolving the id
		from the live schedule covers every account.

		Both id families coexist in one account's response (bedtime and school
		time share a list), so a plain "first CA* id for this day" match is
		order-dependent and can hand a school-time id to a bedtime write. We walk
		the tree but accept only rows that decode to the bedtime rule type AND
		carry a time window — immune to row ordering and to the nesting shifting
		between API versions. Returns None when nothing matches so the caller
		falls back to the static codes.
		"""
		bedtime_rule_id = cls._find_revision_rule_id(data, 1)

		def _walk(value: Any) -> str | None:
			if isinstance(value, list):
				if cls._is_bedtime_slot_row(value, day, bedtime_rule_id):
					return value[0]
				for item in value:
					found = _walk(item)
					if found:
						return found
			elif isinstance(value, dict):
				for item in value.values():
					found = _walk(item)
					if found:
						return found
			return None

		return _walk(data)

	async def _async_get_weekly_schedule_data(
		self,
		account_id: str,
		session: aiohttp.ClientSession,
		cookie_header: str,
	) -> Any | None:
		"""Fetch and briefly cache the live timeLimit response.

		Shared by the bedtime slot lookup and the daily-limit slot lookup
		(#157). The response is cached briefly because writing a full week
		issues one call per day; without the cache that would be seven extra
		fetches per sync. Best-effort: returns None on any failure so the
		callers can fall back to the static day codes.
		"""
		now = time.time()
		cached = self._weekly_slot_cache.get(account_id)
		if cached and now - cached[0] < self._WEEKLY_SLOT_CACHE_TTL:
			return cached[1]

		try:
			get_url = self._people_url(account_id, "timeLimit")
			params = [
				("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME"),
				("timeLimitKey.type", "SUPERVISED_DEVICES"),
			]
			async with session.get(
				get_url,
				params=params,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
			) as response:
				if response.status != 200:
					_LOGGER.warning(
						"Could not fetch weekly bedtime slots (HTTP %s); "
						"falling back to static day codes",
						response.status,
					)
					return None
				data = await response.json()
		except Exception as err:
			_LOGGER.warning(
				"Weekly bedtime slot lookup failed (%s); "
				"falling back to static day codes",
				err,
			)
			return None

		self._weekly_slot_cache[account_id] = (now, data)
		return data

	async def _async_get_weekly_bedtime_slot_id(
		self,
		account_id: str,
		day: int,
		session: aiohttp.ClientSession,
		cookie_header: str,
	) -> str | None:
		"""Resolve the live weekly bedtime slot id for `day` (None on failure)."""
		data = await self._async_get_weekly_schedule_data(account_id, session, cookie_header)
		return self._find_weekly_bedtime_slot_id(data, day) if data is not None else None

	async def _async_get_daily_limit_slot_id(
		self,
		account_id: str,
		day: int,
		session: aiohttp.ClientSession,
		cookie_header: str,
	) -> str | None:
		"""Resolve the account-specific daily-limit slot id for `day` (issue #157)."""
		data = await self._async_get_weekly_schedule_data(account_id, session, cookie_header)
		return find_daily_limit_slot_id(data, day) if data is not None else None

	async def async_set_bedtime(
		self,
		start_time: str,
		end_time: str,
		day: int | None = None,
		account_id: str | None = None,
		scope: str = "weekly",
	) -> bool:
		"""Set bedtime (downtime) hours for a given day.

		Args:
			start_time: Bedtime start time in HH:MM format (e.g., "20:45")
			end_time: Bedtime end time in HH:MM format (e.g., "07:30")
			day: Day of week (1=Monday, 7=Sunday). Defaults to today if not specified.
			account_id: User ID of the supervised child (optional)
			scope: "weekly" (default) edits the RECURRING weekly schedule slot for
				`day` — this is what the Family Link web app's "Programmation de la
				semaine" does and what users expect from "set bedtime" (issue #129).
				"today" posts a one-off per-day override ("Ce soir seulement") that
				does NOT change the recurring schedule.

		Returns:
			True if successful, False otherwise

		Notes:
			The two scopes hit different Google endpoints:
			  - weekly -> PUT people/{id}/timeLimit:update
			    body [None, id, [[None,None,None,[["CAEQxx",[sh,sm],[eh,em]]]],
			          None,None,None,[]], None, [1]]
			    Only the modified day is sent; Google MERGES it into the existing
			    weekly schedule (other days are untouched), confirmed on-device.
			  - today  -> POST people/{id}/timeLimitOverrides:batchCreate
			    a type-9 override [.,.,9,...,[2,[sh,sm],[eh,em],"CAEQxx"]].
			See GOOGLE_FAMILY_LINK_API_ANALYSIS.md.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		scope = (scope or "weekly").lower()
		if scope not in ("weekly", "today"):
			_LOGGER.error("Invalid bedtime scope %r (expected 'weekly' or 'today')", scope)
			return False

		try:
			# Parse start and end times. parse_time_string also range-checks the
			# hours/minutes, which the old inline int() split did not: "99:99"
			# used to reach Google and be rejected there.
			start_hour, start_min = parse_time_string(start_time)
			end_hour, end_min = parse_time_string(end_time)

			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			# Use provided day or default to today
			if day is None:
				day = dt_util.now().isoweekday()

			if day not in self._DAY_CODES:
				raise ValueError(f"Invalid day: {day}. Must be 1-7 (Monday-Sunday)")

			# Slot ids are account-specific (CAEQ*, CAM* or UUID): prefer the id
			# resolved from the live schedule, for today's override too (Google
			# accepts the static code there without applying it, issue #288), and
			# fall back to the static code only when the lookup fails (issue #135).
			day_code = await self._async_get_weekly_bedtime_slot_id(
				account_id, day, session, cookie_header,
			) or self._DAY_CODES[day]

			if scope == "weekly":
				# Edit the recurring weekly schedule slot for this day. Sending a
				# single day merges into the existing schedule server-side (other
				# days keep their hours). This is the payload the web app sends
				# when a day is edited in "Programmation de la semaine".
				payload = json.dumps([
					None,
					account_id,
					[
						[None, None, None, [[day_code, [start_hour, start_min], [end_hour, end_min]]]],
						None, None, None, [],
					],
					None,
					[1],
				])
				url = self._people_url(account_id, "timeLimit:update")
				_LOGGER.debug(
					"Setting WEEKLY bedtime %s-%s for day=%s (code=%s)",
					start_time, end_time, day, day_code,
				)
				# POST with $httpMethod=PUT can return 404 for weekly bedtime.
				async with session.put(
					url,
					headers={
						"Content-Type": "application/json+protobuf",
						"Cookie": cookie_header,
					},
					data=payload,
					allow_redirects=False,
				) as response:
					if response.status != 200:
						if response.status == 401:  # a write must not hide an expired session behind False
							raise SessionExpiredError("Session expired, please re-authenticate")
						response_text = await response.text()
						_LOGGER.error(
							"Failed to set weekly bedtime (HTTP %s): %s",
							response.status, response_text,
						)
						return False
					_LOGGER.info(
						"Successfully set weekly bedtime %s-%s for day %s",
						start_time, end_time, day,
					)
					return True

			# scope == "today": one-off per-day override ("Ce soir seulement").
			# Type 9 = bedtime override, action 2 = enabled.
			payload = json.dumps([
				None,
				account_id,
				[[None, None, 9, None, None, None, None, None, None, None, None, None, [2, [start_hour, start_min], [end_hour, end_min], day_code]]],
				[1]
			])
			url = self._people_url(account_id, "timeLimitOverrides:batchCreate")
			_LOGGER.debug(f"Setting TODAY-only bedtime {start_time}-{end_time} for day={day} (code={day_code})")

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				},
				data=payload
			) as response:
				if response.status != 200:
					if response.status == 401:  # a write must not hide an expired session behind False
						raise SessionExpiredError("Session expired, please re-authenticate")
					response_text = await response.text()
					_LOGGER.error(f"Failed to set bedtime {response.status}: {response_text}")
					return False

				_LOGGER.info(f"Successfully set today-only bedtime {start_time}-{end_time} for day {day}")
				return True

		except ValueError as err:
			_LOGGER.error(f"Invalid time format: {err}")
			return False
		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Unexpected error setting bedtime: {err}")
			return False

	# ------------------------------------------------------------------
	# School time start / finish (weekly schedule and today-only override)
	# ------------------------------------------------------------------

	_SLOT_TYPE_SCHOOL_TIME = 3

	@classmethod
	def _is_school_time_slot_row(
		cls,
		row: Any,
		day: int,
		bedtime_rule_id: str | None = None,
		schooltime_rule_id: str | None = None,
	) -> bool:
		"""Return true for a weekly SCHOOL TIME window row of `day`.

		Mirror of _is_bedtime_slot_row. School time rows look like
		["CAMQASIk...", day, state, [h, m], [h, m], ts, ts, rule_id]. The policy
		id at [7] is authoritative; accounts on the newer downtime model also
		key BEDTIME rows CAMQ* (issue #151), so a row attached to the bedtime
		policy is never treated as school time, whatever its key decodes to.
		A UUID-keyed row (issue #183) is taken on its policy id alone.
		"""
		if not (isinstance(row, list) and len(row) >= 5):
			return False
		if not (isinstance(row[0], str) and row[0]):
			return False
		if not (type(row[1]) is int and row[1] == day):
			return False
		policy_id = row[7] if len(row) > 7 and isinstance(row[7], str) else None
		if policy_id and bedtime_rule_id and policy_id == bedtime_rule_id:
			return False
		attached_to_school = bool(schooltime_rule_id) and policy_id == schooltime_rule_id
		if not attached_to_school and not (
			row[0].startswith("CA") and cls._slot_id_rule_type(row[0]) == cls._SLOT_TYPE_SCHOOL_TIME
		):
			return False

		def _is_hm(value: Any) -> bool:
			return (
				isinstance(value, list)
				and len(value) == 2
				and type(value[0]) is int
				and type(value[1]) is int
				and 0 <= value[0] <= 23
				and 0 <= value[1] <= 59
			)

		return _is_hm(row[3]) and _is_hm(row[4])

	@classmethod
	def _find_weekly_school_time_row(cls, data: Any, day: int, slot_id: str | None = None) -> list | None:
		"""Find the live weekly school time row for `day` (None if the day has none).

		A day with a break has several rows (#190): `slot_id` names the one
		wanted; without it the first row met is returned.
		"""
		bedtime_rule_id = cls._find_revision_rule_id(data, 1)
		schooltime_rule_id = cls._find_revision_rule_id(data, 2)

		def _walk(value: Any) -> list | None:
			if isinstance(value, list):
				if cls._is_school_time_slot_row(value, day, bedtime_rule_id, schooltime_rule_id) and (
					slot_id is None or value[0] == slot_id
				):
					return value
				for item in value:
					found = _walk(item)
					if found:
						return found
			elif isinstance(value, dict):
				for item in value.values():
					found = _walk(item)
					if found:
						return found
			return None

		return _walk(data)

	@classmethod
	def _find_weekly_school_time_rows(cls, data: Any, day: int) -> list[list]:
		"""Every live weekly school time row of `day`, earliest start first.

		A day with a break has several rows (#190); a day without school time
		has none.
		"""
		bedtime_rule_id = cls._find_revision_rule_id(data, 1)
		schooltime_rule_id = cls._find_revision_rule_id(data, 2)
		rows: list[list] = []

		def _walk(value: Any) -> None:
			if isinstance(value, list):
				if cls._is_school_time_slot_row(value, day, bedtime_rule_id, schooltime_rule_id):
					rows.append(value)
					return
				for item in value:
					_walk(item)
			elif isinstance(value, dict):
				for item in value.values():
					_walk(item)

		_walk(data)
		return sorted(rows, key=lambda row: (row[3][0], row[3][1]))

	async def _async_put_weekly_school_time_slot(
		self,
		session: aiohttp.ClientSession,
		cookie_header: str,
		account_id: str,
		slot_id: str,
		start: list[int],
		end: list[int],
	) -> bool:
		"""Rewrite one weekly school time slot (timeLimit:update), the call the app uses."""
		return await self._async_put_weekly_school_time_slots(
			session, cookie_header, account_id, updated=[(slot_id, start, end)]
		)

	async def _async_put_weekly_school_time_slots(
		self,
		session: aiohttp.ClientSession,
		cookie_header: str,
		account_id: str,
		*,
		updated: list[tuple[str, list[int], list[int]]],
		created: list[tuple[int, list[int], list[int], str]] = (),
		deleted: list[str] = (),
	) -> bool:
		"""Rewrite, create and delete weekly school time slots in one timeLimit:update.

		The school time block sits at [2][0]: index [1] lists the slots to
		create (`[None, weekday, 2, start, end, None, None, rule_id]`, Google
		assigns the id), index [3] the slots to rewrite (`[slot_id, start,
		end]`) and index [5] the ids to delete. The web app adds a break as
		one rewrite plus one creation, and removes one as one rewrite plus one
		deletion (captured 2026-10-27); Google answers 400 to two rewrites in
		one call, so callers keep to those shapes. A plain rewrite keeps the
		four-element block it always sent.
		"""
		update_rows = [[slot_id, start, end] for slot_id, start, end in updated]
		if created or deleted:
			block = [
				None,
				[[None, day, 2, start, end, None, None, rule_id] for day, start, end, rule_id in created] or None,
				None,
				update_rows or None,
				None,
				list(deleted) or None,
			]
		else:
			block = [None, None, None, update_rows]
		payload = json.dumps([None, account_id, [block, None, None, None, []], None, [1]])
		async with session.put(
			self._people_url(account_id, "timeLimit:update"),
			headers={
				"Content-Type": "application/json+protobuf",
				"Cookie": cookie_header,
			},
			data=payload,
		) as response:
			if response.status != 200:
				_LOGGER.error(
					"Failed to write weekly school time slots (rewrite %s, create %s, delete %s) (HTTP %s): %s",
					[row[0] for row in update_rows], len(created), list(deleted),
					response.status, await response.text(),
				)
				return False
		return True

	async def async_set_school_time_day_enabled(
		self,
		enabled: bool,
		day: int | None = None,
		account_id: str | None = None,
	) -> bool:
		"""Switch the weekly school time of `day` on or off, keeping its hours.

		The app's weekly editor unchecks a day by setting the state of each
		of its slots (`[[slot_id, 1]]` at index [2] of the school time block,
		2 = on, 1 = off; captured 2026-10-27), the slot stays with its hours.
		One timeLimit:update per slot of the day, in the captured shape.

		Returns:
			True when Google took the change, False otherwise.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		if day is None:
			day = dt_util.now().isoweekday()
		if not (type(day) is int and 1 <= day <= 7):
			_LOGGER.error(f"Invalid day {day}: expected 1 (Monday) to 7 (Sunday)")
			return False

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			self._weekly_slot_cache.pop(account_id, None)
			data = await self._async_get_weekly_schedule_data(account_id, session, cookie_header)
			rows = self._find_weekly_school_time_rows(data, day) if data is not None else []
			if not rows:
				_LOGGER.error(
					f"No weekly school time slot found for day {day}. Create a school time "
					f"window for that day once in the Family Link app, then it can be "
					f"switched from Home Assistant."
				)
				return False
			state = 2 if enabled else 1
			try:
				for row in rows:
					_LOGGER.debug(
						"Setting WEEKLY school time slot %s of day=%s to state %s (was %s)",
						row[0], day, state, row[2],
					)
					payload = json.dumps([
						None,
						account_id,
						[[None, None, [[row[0], state]], None, None, None], None, None, None, []],
						None,
						[1],
					])
					async with session.put(
						self._people_url(account_id, "timeLimit:update"),
						headers={
							"Content-Type": "application/json+protobuf",
							"Cookie": cookie_header,
						},
						data=payload,
					) as response:
						if response.status != 200:
							_LOGGER.error(
								"Failed to switch weekly school time slot %s of day %s %s (HTTP %s): %s",
								row[0], day, "on" if enabled else "off",
								response.status, await response.text(),
							)
							return False
			finally:
				self._weekly_slot_cache.pop(account_id, None)
			_LOGGER.info(
				f"Successfully switched weekly school time of day {day} {'on' if enabled else 'off'}"
			)
			return True
		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Error switching school time of day {day}: {err}")
			return False

	async def async_set_school_time_windows(
		self,
		windows: list[tuple[str, str]],
		day: int | None = None,
		account_id: str | None = None,
	) -> bool:
		"""Set every weekly school time window of `day` at once (a school day with a break).

		Google stores a school day with a break as several slots on the same
		day (#190). `windows` lists the day's windows in order; the day's slots
		are rewritten with the window at their rank, earliest slot first. Two
		windows on a one-slot day add a slot (a break appears), one window on
		a two-slot day removes the second (the break goes away). Google keeps
		a day to two slots at most (a third one is refused with 400) and a day
		always keeps one slot, so the list holds one or two windows and a day
		without any slot cannot be given one (a day switched off in the app
		keeps its slot, disabled). Every write is one timeLimit:update in a
		shape the app sends: a change in the number of slots is one call with
		the new row or the removed id and the kept slot rewritten alongside
		(a lone creation or deletion is refused, and so is a rewrite that
		overlaps a slot still to be removed); a plain change of hours is one
		rewrite per slot.

		Returns:
			True when Google took every window, False otherwise (a write that
			failed part-way leaves the earlier slots changed).
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		parsed: list[tuple[list[int], list[int]]] = []
		for start_time, end_time in windows:
			try:
				start = list(parse_time_string(start_time))
				end = list(parse_time_string(end_time))
			except ValueError as err:
				_LOGGER.error(f"Invalid school time window: {err}")
				return False
			if end <= start:
				_LOGGER.error(
					f"Invalid school time window {start_time}-{end_time}: the end must be after the start"
				)
				return False
			if parsed and start <= parsed[-1][1]:
				_LOGGER.error(
					f"Invalid school time windows: {start_time}-{end_time} must start after the previous "
					f"window ends (windows go in order and do not overlap)"
				)
				return False
			parsed.append((start, end))
		if not parsed:
			_LOGGER.error("No school time window given")
			return False
		if len(parsed) > 2:
			_LOGGER.error(
				f"{len(parsed)} school time windows given for day {day}: Family Link allows "
				f"one break per day, so at most two windows"
			)
			return False

		if day is None:
			day = dt_util.now().isoweekday()
		if not (type(day) is int and 1 <= day <= 7):
			_LOGGER.error(f"Invalid day {day}: expected 1 (Monday) to 7 (Sunday)")
			return False

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			self._weekly_slot_cache.pop(account_id, None)
			data = await self._async_get_weekly_schedule_data(account_id, session, cookie_header)
			rows = self._find_weekly_school_time_rows(data, day) if data is not None else []
			if not rows:
				_LOGGER.error(
					f"No weekly school time slot found for day {day}. Create a school time "
					f"window for that day once in the Family Link app, then it can be "
					f"changed from Home Assistant."
				)
				return False
			kept = min(len(rows), len(parsed))
			updated = [(row[0], start, end) for row, (start, end) in zip(rows, parsed)]
			deleted = [row[0] for row in rows[kept:]]
			created: list[tuple[int, list[int], list[int], str]] = []
			if len(parsed) > kept:
				rule_id = self._find_revision_rule_id(data, 2) if data is not None else None
				if not rule_id:
					rule_id = (await self.async_get_time_limit(account_id)).get("schooltime_rule_id")
				if not rule_id:
					_LOGGER.error(
						f"Cannot add a school time window to day {day}: the school time rule id "
						f"of this account was not found"
					)
					return False
				created = [(day, start, end, rule_id) for start, end in parsed[kept:]]
			_LOGGER.debug(
				"Setting WEEKLY school time windows for day=%s: rewrite %s, create %s, delete %s (had %s)",
				day, [(s, e) for _, s, e in updated], [(s, e) for _, s, e, _ in created], deleted,
				[(row[0], row[3], row[4]) for row in rows],
			)
			try:
				# The app rewrites the kept slot in the same call that adds or
				# removes its neighbour, and Google refuses the call without it
				# (and refuses a rewrite that overlaps a slot still to be
				# removed), so the first kept slot travels with each change and
				# the other kept slots are rewritten on their own afterwards.
				anchor = updated[:1]
				for row in created:
					if not await self._async_put_weekly_school_time_slots(
						session, cookie_header, account_id, updated=anchor, created=[row]
					):
						return False
				for slot_id in deleted:
					if not await self._async_put_weekly_school_time_slots(
						session, cookie_header, account_id, updated=anchor, deleted=[slot_id]
					):
						return False
				rest = updated if not (created or deleted) else updated[1:]
				for slot_id, start, end in rest:
					if not await self._async_put_weekly_school_time_slot(
						session, cookie_header, account_id, slot_id, start, end
					):
						return False
			finally:
				self._weekly_slot_cache.pop(account_id, None)
			_LOGGER.info(
				f"Successfully set {len(parsed)} weekly school time window(s) for day {day}: "
				+ ", ".join(f"{s}-{e}" for s, e in windows)
			)
			return True
		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Error setting school time windows for day {day}: {err}")
			return False

	async def async_set_school_time(
		self,
		start_time: str,
		end_time: str,
		day: int | None = None,
		account_id: str | None = None,
		scope: str = "weekly",
		slot_id: str | None = None,
	) -> bool:
		"""Set the school time window (start and finish) for a given day.

		Args:
			start_time: School time start, HH:MM (e.g. "08:00")
			end_time: School time end, HH:MM (e.g. "13:15"); must be after start
			day: ISO weekday (1=Monday ... 7=Sunday). Defaults to today.
			account_id: Supervised child's user id (optional)
			scope: "weekly" (default) edits the recurring weekly school time slot
				of `day`, the same call the bedtime weekly editor uses, pointed at
				the school time slot id. The day must already have a school time
				slot in Family Link (Google does not create one from this call).
				"today" posts a one-off school time override for today only with
				the given window, leaving the weekly schedule untouched; `day`
				must then be today (or omitted).

		Returns:
			True if Google accepted the change, False otherwise.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if not account_id:
			account_id = await self.async_get_supervised_child_id()

		scope = (scope or "weekly").lower()
		if scope not in ("weekly", "today"):
			_LOGGER.error("Invalid school time scope %r (expected 'weekly' or 'today')", scope)
			return False

		try:
			start_hour, start_min = parse_time_string(start_time)
			end_hour, end_min = parse_time_string(end_time)
		except ValueError as err:
			_LOGGER.error(f"Invalid school time: {err}")
			return False
		if (end_hour, end_min) <= (start_hour, start_min):
			_LOGGER.error(
				f"Invalid school time {start_time}-{end_time}: the end must be after the start "
				f"(school time cannot run past midnight)"
			)
			return False

		today = dt_util.now().isoweekday()
		if day is None:
			day = today
		if not (type(day) is int and 1 <= day <= 7):
			_LOGGER.error(f"Invalid day {day}: expected 1 (Monday) to 7 (Sunday)")
			return False

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			# Always work from a fresh read: slot ids and rule ids are account
			# specific and a stale cache could point the write at the wrong row.
			self._weekly_slot_cache.pop(account_id, None)
			data = await self._async_get_weekly_schedule_data(account_id, session, cookie_header)

			if scope == "weekly":
				row = self._find_weekly_school_time_row(data, day, slot_id) if data is not None else None
				if row is None:
					_LOGGER.error(
						f"No weekly school time slot found for day {day}. Create a school time "
						f"window for that day once in the Family Link app, then it can be "
						f"changed from Home Assistant."
					)
					return False
				slot_id = row[0]
				_LOGGER.debug(
					"Setting WEEKLY school time %s-%s for day=%s (slot=%s, was %s-%s)",
					start_time, end_time, day, slot_id, row[3], row[4],
				)
				if not await self._async_put_weekly_school_time_slot(
					session, cookie_header, account_id, slot_id, [start_hour, start_min], [end_hour, end_min]
				):
					return False
				self._weekly_slot_cache.pop(account_id, None)
				_LOGGER.info(f"Successfully set weekly school time {start_time}-{end_time} for day {day}")
				return True

			# scope == "today": one-off override with an explicit window.
			if day != today:
				_LOGGER.error(
					f"scope 'today' only applies to today (day {today}); got day {day}. "
					f"Use scope 'weekly' to change another day."
				)
				return False
			rule_id = self._find_revision_rule_id(data, 2) if data is not None else None
			if not rule_id:
				time_limit_data = await self.async_get_time_limit(account_id)
				rule_id = time_limit_data.get("schooltime_rule_id")
			if not rule_id:
				_LOGGER.error("Could not find the school time rule id for this account")
				return False

			# Overrides accumulate on Google's side; clear today's school time
			# overrides first so the new window is the only one arbitrating.
			for override_uuid in await self._async_list_schooltime_overrides_today(account_id, rule_id, today):
				await self._async_delete_time_limit_override(account_id, override_uuid)

			payload = json.dumps([
				None,
				account_id,
				[[
					None, None,
					9,
					None, None, None, None, None, None, None, None, None,
					[2, [start_hour, start_min], [end_hour, end_min], None, [today, rule_id]],
				]],
				[1],
			])
			_LOGGER.debug(
				"Setting TODAY school time %s-%s (weekday=%s, rule=%s)",
				start_time, end_time, today, rule_id,
			)
			async with session.post(
				self._people_url(account_id, "timeLimitOverrides:batchCreate"),
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
				data=payload,
			) as response:
				if response.status != 200:
					_LOGGER.error(
						"Failed to set today's school time (HTTP %s): %s",
						response.status, await response.text(),
					)
					return False
			_LOGGER.info(f"Successfully set today-only school time {start_time}-{end_time}")
			return True

		except Exception as err:
			_LOGGER.error(f"Unexpected error setting school time: {err}")
			return False

	async def async_get_time_limit(self, account_id: str | None = None) -> dict[str, Any]:
		"""Get time limit rules and schedules (bedtime/schooltime).

		Args:
			account_id: User ID of the supervised child (optional)

		Returns:
			Dictionary with:
			- bedtime_enabled: Boolean
			- school_time_enabled: Boolean
			- bedtime_schedule: List of {day, start, end} dicts
			- school_time_schedule: List of {day, start, end} dicts
			- downtime_unlimited_apps: Boolean, None when not reported
			- school_time_unlimited_apps: Boolean, None when not reported
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()

			url = self._people_url(account_id, "timeLimit")
			params = [
				("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME"),
				("timeLimitKey.type", "SUPERVISED_DEVICES")
			]

			_LOGGER.debug(f"Fetching time limit rules from {url}")

			async with session.get(
				url,
				params=params,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header
				}
			) as response:
				if response.status == 401:
					_LOGGER.error(f"✗ 401 Unauthorized - Session expired fetching time limit rules")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status == 403:
					_LOGGER.error(
						"Permission denied fetching time limit rules (HTTP 403). "
						"Try re-authenticating via the Family Link Auth add-on."
					)
				elif response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "Failed to fetch time limit rules (HTTP %s): %s", response.status, response_text)
				if response.status != 200:
					# Raise rather than return "everything off, no schedule": a
					# default result looked like a real answer, the coordinator
					# never fell back to its cache, and strict mode read it as
					# bedtime switched off and seven bedtime slots missing (a
					# single 503 on 2026-09-26 triggered nine corrections)
					raise _http_error(f"Failed to fetch time limit rules: HTTP {response.status}", response.status)

				response_data = await response.json()
				_LOGGER.debug(f"Time limit rules response: {response_data}")

				# Unwrap the response: [[metadata], [real_data]] -> [real_data]
				if not isinstance(response_data, list) or len(response_data) < 2:
					_LOGGER.error(f"Unexpected response structure: {response_data}")
					raise NetworkError("Failed to fetch time limit rules: unexpected response structure")

				data = response_data[1]  # Extract the real data array (index 1)
				_LOGGER.debug(f"Unwrapped data from response_data[1], type: {type(data)}, len: {len(data) if isinstance(data, list) else 'N/A'}")

				# Parse bedtime and schooltime schedules
				bedtime_schedule = []
				school_time_schedule = []

				# The response structure after unwrapping is:
				# data = [bedtime_config, daily_limit_config, history, None, [1], [current_states]]
				# Index 0: bedtime schedules
				# Index 1: daily limit + school time schedules
				# Index -1 (5): current states (revisions for bedtime/schooltime)

				# Bedtime and school time schedules are extracted AFTER the
				# revisions below, because the rows are classified by the policy
				# id they carry, which the revisions provide (issue #151).

				# Parse revisions to get ON/OFF state and rule IDs
				# Revisions are in the last element of data, containing items with format:
				# ["uuid", type_flag, state_flag, [timestamp, nanos]]
				# type_flag: 1=bedtime, 2=schooltime
				# state_flag: 2=ON, 1=OFF
				# NOTE: Revisions have EXACTLY 4 elements (schedules have 7+)
				bedtime_enabled = False
				school_time_enabled = False
				bedtime_rule_id = None
				schooltime_rule_id = None

				# Look for revisions in the last element of data
				revisions_found = False
				if isinstance(data, list) and len(data) > 0:
					_LOGGER.debug(f"[REVISION DEBUG] Data array has {len(data)} elements")
					# Search backwards from the end to find revision list
					for idx in range(len(data) - 1, -1, -1):
						element = data[idx]
						_LOGGER.debug(f"[REVISION DEBUG] Checking data[{idx}], type={type(element)}, is_list={isinstance(element, list)}")
						if not isinstance(element, list):
							continue

						_LOGGER.debug(f"[REVISION DEBUG] data[{idx}] is a list with {len(element)} items")

						# Filter to only revision items (exactly 4 elements with timestamp list at end)
						# This excludes schedule items which have 7+ elements
						revision_candidates = [
							item for item in element
							if isinstance(item, list) and len(item) == 4 and isinstance(item[3], list)
						]

						_LOGGER.debug(f"[REVISION DEBUG] Found {len(revision_candidates)} candidates at index {idx}")
						if len(revision_candidates) > 0:
							_LOGGER.debug(f"[REVISION DEBUG] Candidates: {revision_candidates}")

						# Check if these look like valid revisions
						if len(revision_candidates) > 0:
							valid_revisions = [
								item for item in revision_candidates
								if (isinstance(item[0], str) and len(item[0]) > 30 and  # UUID
								    isinstance(item[1], int) and item[1] in [1, 2] and  # type_flag
								    isinstance(item[2], int) and item[2] in [1, 2])  # state_flag
							]

							_LOGGER.debug(f"[REVISION DEBUG] {len(valid_revisions)} valid revisions after validation")
							if len(valid_revisions) > 0:
								_LOGGER.debug(f"Found {len(valid_revisions)} revision entries at index {idx}")
								for revision in valid_revisions:
									rule_id = revision[0]
									type_flag = revision[1]
									state_flag = revision[2]

									if type_flag == 1:  # downtime/bedtime
										bedtime_enabled = (state_flag == 2)
										bedtime_rule_id = rule_id
										_LOGGER.debug(f"Found bedtime revision: rule_id={rule_id}, type={type_flag}, state={state_flag}, enabled={bedtime_enabled}")
										revisions_found = True
									elif type_flag == 2:  # schooltime
										school_time_enabled = (state_flag == 2)
										schooltime_rule_id = rule_id
										_LOGGER.debug(f"Found schooltime revision: rule_id={rule_id}, type={type_flag}, state={state_flag}, enabled={school_time_enabled}")
										revisions_found = True
								break

				if not revisions_found:
					_LOGGER.debug("No revision data found in response")

				# Extract bedtime AND school time schedules.
				#
				# Both live in the SAME flat list at data[0][1]. The real (live,
				# un-anonymized) response confirms data[0] is:
				#   [stateFlag, [ <flat list of schedule items> ], ts, ts, 1]
				# so data[0][0] is the INTEGER stateFlag (2=ON/1=OFF), NOT a
				# nested list (issue #113).
				#
				# Rows are told apart by the policy id at [7], matched against
				# the revision ids just parsed, and only then by the key prefix
				# (CAEQ* = bedtime, CAMQ* = school time). Accounts on Google's
				# newer downtime model key their bedtime slots CAMQ* while still
				# attaching them to the bedtime policy, so a prefix-only split
				# counted every bedtime slot as school time and left the bedtime
				# schedule empty (issue #151).
				#
				# data[1] is the daily-limit-MINUTES config, it does NOT contain
				# window rows. Row shapes live in schedules.py.
				# Weekly daily-limit quotas (data[1]) merged with the per-weekday
				# overrides of the override block, as the app's weekly screen shows.
				weekly_limits = parse_daily_limit_schedule(data[1]) if isinstance(data, list) and len(data) > 1 else []
				daily_limit_week_rows = daily_limit_week(
					weekly_limits, parse_daily_limit_overrides(data), dt_util.now().isoweekday()
				)
				# The app's "Daily limit" switch: state flag heading the block,
				# 2 = on, 1 = off (what timeLimit:update writes). Today's per-device
				# row keeps an override's "on" after the switch is turned off, so
				# reading the rows showed the limit back on (2026-11-09)
				daily_limit_block = data[1][0] if (
					isinstance(data, list) and len(data) > 1 and isinstance(data[1], list)
					and data[1] and isinstance(data[1][0], list) and data[1][0]
				) else None
				daily_limit_enabled = (
					daily_limit_block[0] == 2
					if daily_limit_block and daily_limit_block[0] in (1, 2) and type(daily_limit_block[0]) is int
					else None
				)

				schedule_bedtime_id = bedtime_rule_id or self._BEDTIME_POLICY_ID
				schedule_schooltime_id = schooltime_rule_id or self._SCHOOLTIME_POLICY_ID
				if isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
					bedtime_config = data[0]
					# schedules are the flat list at index 1
					if len(bedtime_config) > 1:
						bedtime_schedule = parse_window_schedule_items(
							bedtime_config[1], WINDOW_BEDTIME,
							schedule_bedtime_id, schedule_schooltime_id,
						)
						school_time_schedule = parse_window_schedule_items(
							bedtime_config[1], WINDOW_SCHOOL_TIME,
							schedule_bedtime_id, schedule_schooltime_id,
						)

				# Today-effective bedtime state (issue #113).
				#
				# The weekly revision above is NOT what's applied on the child
				# device when a "Only today" override has been posted. The web app
				# pairs every weekly toggle with a per-day type-9 override, and that
				# override is what actually arbitrates today. It lives in this same
				# timeLimit response as an item whose [2] == 9 and whose payload is
				# [action, [startH,startM], [endH,endM], "CAEQxx"] (action 2=ON,
				# 1=OFF; the trailing CAEQ* string is the day_code). This is exactly
				# the structure we POST in async_set_bedtime / the bedtime override
				# helpers — here we read it back so the switch reflects Google's
				# applied state instead of the weekly-only revision.
				#
				# Default to the weekly value; override only when an override for
				# TODAY's day_code is present.
				#
				# IMPORTANT: Google does NOT replace overrides keyed by day_code —
				# it APPENDS. The response can therefore carry several type-9
				# overrides for the same day with conflicting actions, in no
				# particular order (verified live: same CAEQBQ day with action 2,
				# 1, 1, 2 at increasing timestamps). The effective one is the
				# MOST RECENT, identified by the override's own timestamp at
				# item[1] (epoch ms string) — NOT the last in iteration order.
				# Picking by list position silently read a stale override and
				# made the switch ignore a fresh "Only today" toggle.
				bedtime_enabled_today = bedtime_enabled
				today_day_code = self._DAY_CODES.get(dt_util.now().isoweekday())
				# Google keeps the overrides of earlier weeks under the same day:
				# only one posted today speaks for today (as for school time, #231)
				since_ms = int(dt_util.start_of_local_day().timestamp() * 1000)
				if today_day_code and isinstance(data, list):
					# The account's own slot id names the day too (issue #288)
					today_codes = {
						today_day_code,
						self._find_weekly_bedtime_slot_id(data, dt_util.now().isoweekday()),
					}
					latest_ts = -1
					latest_action = None
					for element in data:
						if not isinstance(element, list):
							continue
						for item in element:
							# Bedtime override: [uuid, ts, 9, ..., [action,[h,m],[h,m],code]]
							if not (isinstance(item, list) and len(item) > 2 and item[2] == 9):
								continue
							override_payload = next(
								(
									p for p in item
									if isinstance(p, list) and len(p) == 4
									and isinstance(p[3], str) and p[3] in today_codes
								),
								None,
							)
							if override_payload is None:
								continue
							action = override_payload[0]
							if action not in (1, 2):
								continue
							# Override timestamp at item[1] (epoch ms as string).
							try:
								ts = int(item[1]) if len(item) > 1 else -1
							except (TypeError, ValueError):
								ts = -1
							if ts >= since_ms and ts >= latest_ts:
								latest_ts = ts
								latest_action = action
					# Accounts on the newer downtime model reference the bedtime
					# rule the way school time does, [weekday, rule_uuid], instead
					# of a CAEQxx day code (issue #151). Merge those overrides in;
					# the most recent one wins, whatever its shape.
					if bedtime_rule_id:
						for _uuid, ts, action in self._parse_schooltime_overrides(
							data, bedtime_rule_id, dt_util.now().isoweekday(), since_ms=since_ms
						):
							if ts >= latest_ts:
								latest_ts = ts
								latest_action = action
					if latest_action is not None:
						bedtime_enabled_today = (latest_action == 2)
						_LOGGER.debug(
							f"Most recent bedtime override for today (day_code="
							f"{today_day_code}, ts={latest_ts}): action={latest_action} "
							f"-> bedtime_enabled_today={bedtime_enabled_today} "
							f"(weekly was {bedtime_enabled})"
						)

				# Today-effective SCHOOL TIME state (issue #140).
				#
				# Same mechanism as bedtime above, but school time overrides are
				# shaped differently: they carry an explicit [weekday, rule_uuid]
				# reference instead of a CAEQxx day code, so the bedtime loop
				# above can never match them. Without this, turning school time
				# off in HA posted a valid action=1 override that was never read
				# back, and the switch kept deriving its state from the weekly
				# window in appliedTimeLimits and sprang back to ON on the next
				# refresh.
				#
				# Overrides ACCUMULATE (Google appends rather than replaces), so
				# the effective one is the most recent by timestamp, exactly as
				# for bedtime.
				school_time_enabled_today = school_time_enabled
				# Today's explicit override (True on, False off), None when none
				school_time_today_override = None
				if schooltime_rule_id:
					now_local = dt_util.now()
					weekday = now_local.isoweekday()
					midnight_ms = int(now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
					overrides = self._parse_schooltime_overrides(
						data, schooltime_rule_id, weekday, since_ms=midnight_ms
					)
					if overrides:
						_uuid, latest_ts, latest_action = max(
							overrides, key=lambda o: o[1]
						)
						school_time_enabled_today = (latest_action == 2)
						school_time_today_override = school_time_enabled_today
						_LOGGER.debug(
							f"Most recent school time override for today "
							f"(weekday={weekday}, ts={latest_ts}): "
							f"action={latest_action} -> "
							f"school_time_enabled_today={school_time_enabled_today} "
							f"(weekly was {school_time_enabled})"
						)

				_LOGGER.debug(
					f"Time limit rules: bedtime_enabled={bedtime_enabled} (rule_id={bedtime_rule_id}, {len(bedtime_schedule)} schedules), "
					f"bedtime_enabled_today={bedtime_enabled_today}, "
					f"school_time_enabled={school_time_enabled} (rule_id={schooltime_rule_id}, {len(school_time_schedule)} schedules), "
					f"school_time_enabled_today={school_time_enabled_today}"
				)

				return {
					"bedtime_enabled": bedtime_enabled,
					"school_time_enabled": school_time_enabled,
					# Effective state for today, after applying the per-day type-9
					# override if one exists for today (issue #113). Falls back to
					# the weekly value when no override is posted for today.
					"bedtime_enabled_today": bedtime_enabled_today,
					# Same, for school time (issue #140).
					"school_time_enabled_today": school_time_enabled_today,
					# Today's explicit school time override, None when none was
					# posted today (strict mode tells a "today only" change from
					# a day without school time with it)
					"school_time_today_override": school_time_today_override,
					"bedtime_schedule": bedtime_schedule,
					"school_time_schedule": school_time_schedule,
					"daily_limit_week": daily_limit_week_rows,
					"daily_limit_enabled": daily_limit_enabled,
					"bedtime_rule_id": bedtime_rule_id,
					"schooltime_rule_id": schooltime_rule_id,
					# "Allow apps with unlimited time during downtime / school time" (per child)
					"downtime_unlimited_apps": parse_unlimited_apps(data, DOWNTIME_SETTING_UNLIMITED_APPS),
					"school_time_unlimited_apps": parse_unlimited_apps(data, SCHOOL_TIME_SETTING_UNLIMITED_APPS),
				}

		except SessionExpiredError:
			raise
		except Exception as err:
			_log_failure(err, "Failed to fetch time limit rules: %s", err)
			raise NetworkError(f"Failed to fetch time limit rules: {_describe(err)}") from err

	async def async_cleanup(self) -> None:
		"""Clean up client resources."""
		if self._session:
			try:
				await self._session.close()
			except Exception as e:
				_LOGGER.debug(f"Error closing session during cleanup: {e}")
			self._session = None
		# Clear cached cookie data
		if hasattr(self, '_cookie_dict'):
			del self._cookie_dict
		if hasattr(self, '_cookie_header'):
			del self._cookie_header

	async def async_get_contact_restriction(self, account_id: str | None = None) -> int | None:
		"""Read who can call and text the child (Family Link "Allowed calls and texts").

		GET /people/{id}/trustedcontacts returns (captured live 2026-08-26):
		  [[null, "<ts>"], <contacts or null>, <level>, "<country>", "<n>"]
		The level at index [2] is 0 when the setting has never been touched
		(behaves like 1), 1 = anyone, 3 = only contacts I add, 4 = contacts I
		add and limited groups. Returns None when the level cannot be read.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			url = self._people_url(account_id, "trustedcontacts")

			async with session.get(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
			) as response:
				if response.status == 401:
					_LOGGER.error("✗ 401 Unauthorized - Session expired fetching contact restriction")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status != 200:
					response_text = await response.text()
					_log_failure(response.status, "Failed to fetch contact restriction %s: %s", response.status, response_text)
					raise _http_error(f"Failed to fetch contact restriction: HTTP {response.status}", response.status)

				data = await response.json()
				_LOGGER.debug(f"Contact restriction response: {data}")

				if isinstance(data, list) and len(data) > 2 and type(data[2]) is int:
					return data[2]
				_LOGGER.warning(f"Unexpected trustedcontacts response shape: {str(data)[:200]}")
				return None

		except (SessionExpiredError, NetworkError):
			raise
		except Exception as err:
			_log_failure(err, "Error fetching contact restriction: %s", err)
			raise NetworkError(f"Error fetching contact restriction: {_describe(err)}") from err

	@staticmethod
	def _parse_device_batteries(data: Any) -> dict[str, int]:
		"""Return {device_id: battery percent} from a /people/{id}/devices response.

		Captured live 2026-11-05: [<meta>, [<device>, ...], null, null, <n>], where
		<device>[0] is the device id and <device>[22] is [<percent>, <state>].
		A device without a usable reading is left out.
		"""
		batteries: dict[str, int] = {}
		devices = data[1] if isinstance(data, list) and len(data) > 1 else None
		for device in devices if isinstance(devices, list) else []:
			if not (isinstance(device, list) and len(device) > 22 and isinstance(device[0], str)):
				continue
			battery = device[22]
			level = battery[0] if isinstance(battery, list) and battery else None
			if type(level) is int and 0 <= level <= 100:
				batteries[device[0]] = level
		return batteries

	async def async_get_device_batteries(self, account_id: str | None = None) -> dict[str, int]:
		"""Read the battery level of each of the child's devices."""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			async with session.get(
				self._people_url(account_id, "devices"),
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": self._get_cookie_header(),
				},
			) as response:
				if response.status == 401:
					_LOGGER.error("✗ 401 Unauthorized - Session expired fetching device batteries")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status != 200:
					raise _http_error(f"Failed to fetch device batteries: HTTP {response.status}", response.status)
				return self._parse_device_batteries(await response.json())

		except (SessionExpiredError, NetworkError):
			raise
		except Exception as err:
			raise NetworkError(f"Error fetching device batteries: {_describe(err)}") from err

	@staticmethod
	def _redact_strings(data: Any) -> Any:
		"""``data`` with every string but the rule codes replaced by its length, safe to paste in an issue."""
		if isinstance(data, dict):
			return {key: FamilyLinkClient._redact_strings(value) for key, value in data.items()}
		if isinstance(data, list):
			return [FamilyLinkClient._redact_strings(value) for value in data]
		if isinstance(data, str) and not re.fullmatch(r"[A-Z]+(?:[_,][A-Z]+)+", data):
			return f"<str {len(data)}>"
		return data

	@staticmethod
	def _parse_device_restrictions(data: Any) -> dict[str, dict[str, int | None]]:
		"""Return {device_id: {setting: 1 allowed, 0 not}} from a ListRestrictionsByGroups answer.

		Captured live 2026-12-29: [[null, ts], [[2, null, [rule, ...], null, null, [device id]], ...]],
		a rule being [[null x4, [code or null, number], 2, null, null, device id], texts, [state, ...], key].
		A state that is not a plain number is None, never a guess.
		"""
		found: dict[str, dict[str, int | None]] = {}
		groups = data[1] if isinstance(data, list) and len(data) > 1 else None
		for group in groups if isinstance(groups, list) else []:
			rules = group[2] if isinstance(group, list) and len(group) > 2 else None
			for rule in rules if isinstance(rules, list) else []:
				try:
					(code, number), device_id = rule[0][4], rule[0][8]
				except (IndexError, KeyError, TypeError, ValueError):
					continue
				if not isinstance(device_id, str):
					continue
				try:
					state = rule[2][0]
				except (IndexError, KeyError, TypeError):
					state = None
				for key in code.split(",") if isinstance(code, str) else [number]:
					if isinstance(key, (str, int)) and key in DEVICE_RESTRICTION_CODES:
						found.setdefault(device_id, {})[DEVICE_RESTRICTION_CODES[key]] = state if type(state) is int else None
		return found

	async def async_get_device_restrictions(self, account_id: str) -> dict[str, dict[str, int | None]]:
		"""Read what the child may change on each device (date & time, users...)."""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		self._validate_id(account_id, "account_id")

		try:
			session = await self._get_session()
			async with session.post(
				self.RESTRICTIONS_URL,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": self._get_cookie_header(),
				},
				data=json.dumps([None, account_id, None, None, None, None, [[2]]]),
			) as response:
				if response.status == 401:
					_LOGGER.error("✗ 401 Unauthorized - Session expired fetching device restrictions")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status != 200:
					raise _http_error(f"Failed to fetch device restrictions: HTTP {response.status}", response.status)
				data = await response.json()
				if _LOGGER.isEnabledFor(logging.DEBUG):
					_LOGGER.debug("Device restrictions answer (redacted): %s", json.dumps(self._redact_strings(data)))
				return self._parse_device_restrictions(data)

		except (SessionExpiredError, NetworkError):
			raise
		except Exception as err:
			raise NetworkError(f"Error fetching device restrictions: {_describe(err)}") from err

	async def async_set_contact_restriction(
		self, restriction_level: int, account_id: str | None = None
	) -> bool:
		"""Set who can call and text the child.

		POST /people/{id}/trustedcontacts:update with
		[null, childId, null, null, level]; level 1 = anyone, 3 = only contacts
		I add, 4 = contacts I add and limited groups. Returns True on HTTP 200.
		"""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")

		if account_id is None:
			account_id = await self.async_get_supervised_child_id()

		try:
			session = await self._get_session()
			cookie_header = self._get_cookie_header()
			url = self._people_url(account_id, "trustedcontacts:update")
			payload = json.dumps([None, account_id, None, None, restriction_level])

			_LOGGER.debug(f"Setting contact restriction level to {restriction_level} for {account_id}")

			async with session.post(
				url,
				headers={
					"Content-Type": "application/json+protobuf",
					"Cookie": cookie_header,
				},
				data=payload,
			) as response:
				if response.status == 401:
					_LOGGER.error("✗ 401 Unauthorized - Session expired setting contact restriction")
					raise SessionExpiredError("Session expired, please re-authenticate")
				if response.status != 200:
					response_text = await response.text()
					_LOGGER.error(
						f"Failed to set contact restriction (HTTP {response.status}): {response_text}"
					)
					return False

				_LOGGER.info(f"Set contact restriction to {restriction_level} for {account_id}")
				return True

		except SessionExpiredError:
			raise
		except Exception as err:
			_LOGGER.error(f"Unexpected error setting contact restriction: {err}")
			return False

	# Website restrictions ("Google Chrome and Web" in the Family Link app),
	# confirmed live 2026-10-10 as named JSON:
	#   GET  people/{id}/websites:listRestrictions ->
	#        {"filterLevel": "safeSites", "explicitWebsiteExceptions": [
	#          {"pattern": "www.example.com", "exceptionType": "block", "iconUrl": ...}]}
	#        (the list is omitted when empty)
	#   POST people/{id}/websites:updateRestrictions with
	#        {"insertedWebsiteExceptions": [{"pattern", "exceptionType": "BLOCK"}],
	#         "removedWebsiteExceptions": [...]} -> the resulting list, plus
	#        "removedExceptions" and "filteredExceptions" ([{"exception": {...},
	#        "coveredByException": {...}}] for entries already covered).
	# Patterns are stored verbatim and not validated by Google; a pattern is
	# either allowed or blocked (inserting the other type replaces it).
	WEBSITE_ALLOW = "ALLOW"
	WEBSITE_BLOCK = "BLOCK"

	# The Chrome web filter mode ("Google Chrome and Web" > "Filters"), issue
	# #211. The app switches it with one POST to settingResources:performAction
	# (no personId in the path, the child is in the body); setting resource
	# "124" is the Chrome web filter, the trailing [[1, 3, 4, 5, 6], 1] block is
	# constant and is the third field, not a second action. Values as the app sends them: "2" = only approved sites (the
	# allow list), "3" = all sites with Google's explicit-content filter.
	# websites:listRestrictions reads the mode back under its own names
	# (WEBSITE_FILTER_READ_NAMES: "blockByDefault" and "safeSites", live 2026-10-27).
	WEBSITE_FILTER_RESOURCE = "124"
	WEBSITE_FILTER_APPROVED_ONLY = "approved_only"
	WEBSITE_FILTER_FILTERED = "filtered"
	WEBSITE_FILTER_VALUES = {WEBSITE_FILTER_APPROVED_ONLY: "2", WEBSITE_FILTER_FILTERED: "3"}
	WEBSITE_FILTER_READ_NAMES = {"safeSites": WEBSITE_FILTER_FILTERED, "blockByDefault": WEBSITE_FILTER_APPROVED_ONLY}

	@classmethod
	def website_filter_level(cls, read_name: Any) -> str | None:
		"""The service-level name of a filterLevel read from Google (None if unknown)."""
		return cls.WEBSITE_FILTER_READ_NAMES.get(read_name) if isinstance(read_name, str) else None

	@staticmethod
	def _website_lists(data: Any) -> dict[str, Any]:
		"""{"filter_level", "approved", "blocked"} from a list or update response."""
		lists: dict[str, Any] = {"filter_level": None, "approved": [], "blocked": []}
		if not isinstance(data, dict):
			return lists
		lists["filter_level"] = data.get("filterLevel")
		for item in data.get("explicitWebsiteExceptions") or []:
			if not isinstance(item, dict) or not isinstance(item.get("pattern"), str):
				continue
			kind = str(item.get("exceptionType", "")).lower()
			if kind == "allow":
				lists["approved"].append(item["pattern"])
			elif kind == "block":
				lists["blocked"].append(item["pattern"])
		return lists

	async def _website_request(self, method: str, account_id: str, suffix: str, body: dict | None = None) -> Any:
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		session = await self._get_session()
		url = self._people_url(account_id, suffix)
		async with session.request(
			method,
			url,
			headers={"Content-Type": "application/json", "Cookie": self._get_cookie_header()},
			data=json.dumps(body) if body is not None else None,
		) as response:
			if response.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate")
			text = await response.text()
			if response.status != 200:
				_LOGGER.error(f"Website restrictions {suffix} failed {response.status}: {text[:300]}")
				raise _http_error(f"Website restrictions {suffix} failed: HTTP {response.status}", response.status)
		try:
			return json.loads(text) if text.strip() else {}
		except ValueError as err:
			raise NetworkError(f"Unexpected website restrictions response: {text[:200]}") from err

	async def async_get_website_restrictions(self, account_id: str) -> dict[str, Any]:
		"""The child's Chrome filter level and approved / blocked sites."""
		data = await self._website_request("GET", account_id, "websites:listRestrictions")
		return self._website_lists(data)

	async def async_set_website_filter_level(self, account_id: str, level: str) -> dict[str, Any]:
		"""Switch the child's Chrome web filter mode (issue #211), then read the lists back.

		``level`` is WEBSITE_FILTER_APPROVED_ONLY or WEBSITE_FILTER_FILTERED.
		Returns the lists as async_get_website_restrictions does, read after
		the change so ``filter_level`` is what Google now holds.
		"""
		if level not in self.WEBSITE_FILTER_VALUES:
			raise ValueError(f"Unknown web filter level {level!r}")
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		self._validate_id(account_id, "account_id")
		session = await self._get_session()
		# [unused, action_data (repeated: [1, resource_id, value]), constant block].
		# The body in #211 had one more pair of brackets; Google read the
		# constant block as a second action and answered 400 (live 2026-10-27).
		payload = json.dumps([
			None,
			[[1, [self.WEBSITE_FILTER_RESOURCE, None, [account_id]], self.WEBSITE_FILTER_VALUES[level]]],
			[[1, 3, 4, 5, 6], 1],
		])
		async with session.post(
			f"{self.BASE_URL}/people/settingResources:performAction",
			headers={"Content-Type": "application/json+protobuf", "Cookie": self._get_cookie_header()},
			data=payload,
		) as response:
			if response.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate")
			text = await response.text()
			if response.status != 200:
				_LOGGER.error(f"Web filter level change to {level} failed {response.status}: {text[:300]}")
				raise _http_error(f"Web filter level change failed: HTTP {response.status}", response.status)
		lists = await self.async_get_website_restrictions(account_id)
		_LOGGER.info(f"Web filter level set to {level} for {account_id} (Google reads {lists.get('filter_level')!r})")
		return lists

	# Google Play settings ("Controls" > "Google Play"), issue #239, read with
	# POST settingResources: the body of :performAction without the value,
	# [None, [[resource, subkey, [child]], ...], constant block], several
	# resources per call. The answer is [[row, ...]], row[0] being the resource
	# key; a radio group has row[4] = [selected value, [option, ...]] and an
	# option is [value, ..., texts at index 7]. An unknown resource or subkey
	# answers [] (live 2026-11-11).
	# "7" is the purchase and download approval mode. "13" is the highest
	# rating allowed in a content category, and its subkey is the category's
	# label in the language of the request ("Apps & games", "Applications et
	# jeux"), so it is read from the Google Play page ("2"), where the
	# categories are the "11" rows, apps and games first. English is asked for,
	# so the rating labels ("PEGI 16", "Allow all") do not follow a language
	# Google picks.
	PLAY_PAGE_RESOURCE = "2"
	PLAY_CATEGORY_RESOURCE = "11"
	PLAY_APPROVAL_RESOURCE = "7"
	PLAY_RATING_RESOURCE = "13"
	PLAY_APPROVAL_NAMES = {"4": "all_content", "3": "paid_content", "2": "in_app_purchases", "1": "never"}
	# Written with POST settingResources:performAction, [None, [[1, [resource,
	# subkey, [child]], value]], constant block], as the web filter is; the
	# answer carries the radio group again with the new value selected (#239,
	# captured 2026-11-12). The rating is addressed under the category label it
	# was read with, in the language of the request.
	PLAY_SETTING_RESOURCES = {"approval": PLAY_APPROVAL_RESOURCE, "apps_rating": PLAY_RATING_RESOURCE}

	@staticmethod
	def _setting_rows(data: Any, resource: str) -> list[list]:
		"""The rows of a settingResources answer whose key is ``resource``."""
		rows = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else []
		return [
			row for row in rows
			if isinstance(row, list) and row and isinstance(row[0], list) and row[0] and row[0][0] == resource
		]

	@classmethod
	def _setting_choice(cls, data: Any, resource: str) -> dict[str, Any] | None:
		"""{"value", "label", "options": {value: label}} of a radio group, None if Google did not return one."""
		for row in cls._setting_rows(data, resource):
			try:
				selected, options = row[4]
			except (IndexError, TypeError, ValueError):
				continue
			if not isinstance(selected, str):
				continue
			labels: dict[str, Any] = {}
			for option in options if isinstance(options, list) else []:
				try:
					labels[option[0]] = option[7][5][0][0]
				except (IndexError, TypeError):
					pass  # a label that moved must not hide the value
			return {"value": selected, "label": labels.get(selected), "options": labels}
		return None

	async def _async_setting_resources(self, account_id: str, resources: list[tuple[str, str | None]]) -> Any:
		"""Read (resource, subkey) setting resources of a child in one call."""
		self._validate_id(account_id, "account_id")
		return await self._async_setting_post(
			"settingResources", [None, [[resource, subkey, [account_id]] for resource, subkey in resources], [[1, 3, 4, 5, 6], 1]]
		)

	async def _async_setting_post(self, path: str, body: list) -> Any:
		"""POST a settingResources read or action, in English (the labels and subkeys follow the request)."""
		if not self.is_authenticated():
			raise AuthenticationError("Not authenticated")
		session = await self._get_session()
		payload = json.dumps(body)
		async with session.post(
			f"{self.BASE_URL}/people/{path}",
			headers={
				"Content-Type": "application/json+protobuf",
				"Accept-Language": "en",
				"Cookie": self._get_cookie_header(),
			},
			data=payload,
		) as response:
			if response.status == 401:
				raise SessionExpiredError("Session expired, please re-authenticate")
			text = await response.text()
			if response.status != 200:
				raise _http_error(f"{path} failed: HTTP {response.status}", response.status)
		try:
			return json.loads(text)
		except ValueError as err:
			raise NetworkError("Unexpected setting resources response") from err

	async def async_get_play_settings(self, account_id: str) -> dict[str, Any]:
		"""The child's Google Play purchase approval mode and apps & games rating (issue #239).

		{"approval": choice, "apps_rating": choice}, a choice being what
		_setting_choice returns, None when Google did not return the setting.
		"""
		data = await self._async_setting_resources(
			account_id, [(self.PLAY_PAGE_RESOURCE, None), (self.PLAY_APPROVAL_RESOURCE, None)]
		)
		rating = None
		categories = self._setting_rows(data, self.PLAY_CATEGORY_RESOURCE)
		subkey = categories[0][0][1] if categories and len(categories[0][0]) > 1 else None
		if isinstance(subkey, str):
			rating = self._setting_choice(
				await self._async_setting_resources(account_id, [(self.PLAY_RATING_RESOURCE, subkey)]),
				self.PLAY_RATING_RESOURCE,
			)
		return {
			"approval": self._setting_choice(data, self.PLAY_APPROVAL_RESOURCE),
			"apps_rating": rating,
			"apps_category": subkey if isinstance(subkey, str) else None,  # where the rating is written
		}

	async def async_set_play_setting(self, account_id: str, kind: str, value: str, category: str | None = None) -> dict[str, Any]:
		"""Change a Google Play setting of the child (#239) and return the choice Google answers with.

		``kind`` "approval" (``value`` a key of PLAY_APPROVAL_NAMES) or
		"apps_rating" (``value`` one of the rating's option values, ``category``
		the apps_category read with it). Raises NetworkError when Google's answer
		does not show ``value`` selected.
		"""
		resource = self.PLAY_SETTING_RESOURCES[kind]
		if kind == "apps_rating" and not category:
			raise ValueError("The apps & games rating is written under its category label: read the settings first")
		self._validate_id(account_id, "account_id")
		data = await self._async_setting_post(
			"settingResources:performAction",
			[None, [[1, [resource, category if kind == "apps_rating" else None, [account_id]], value]], [[1, 3, 4, 5, 6], 1]],
		)
		choice = self._setting_choice(data, resource)
		if not choice or choice["value"] != value:
			_LOGGER.error(f"Google Play {kind} change to {value} not confirmed for {account_id}: {json.dumps(data)[:300]}")
			raise NetworkError(f"Google did not confirm the Google Play {kind} change")
		_LOGGER.info(f"Google Play {kind} set to {value} ({choice.get('label')}) for {account_id}")
		return choice

	async def async_update_website_restrictions(
		self,
		account_id: str,
		insert: list[tuple[str, str]] | None = None,
		remove: list[tuple[str, str]] | None = None,
	) -> dict[str, Any]:
		"""Add and/or remove website exceptions in one call.

		``insert`` / ``remove`` are (pattern, WEBSITE_ALLOW | WEBSITE_BLOCK)
		pairs; one call can carry 2,500 entries. Returns the resulting lists
		plus ``covered``: {pattern: covering pattern} for inserts Google
		skipped because an existing entry already covers them.
		"""
		body = {
			"insertedWebsiteExceptions": [{"pattern": p, "exceptionType": t} for p, t in insert or []],
			"removedWebsiteExceptions": [{"pattern": p, "exceptionType": t} for p, t in remove or []],
		}
		data = await self._website_request("POST", account_id, "websites:updateRestrictions", body)
		result = self._website_lists(data)
		result["covered"] = {
			item["exception"]["pattern"]: (item.get("coveredByException") or {}).get("pattern")
			for item in (data.get("filteredExceptions") or [] if isinstance(data, dict) else [])
			if isinstance(item, dict) and isinstance(item.get("exception"), dict) and item["exception"].get("pattern")
		}
		_LOGGER.info(
			f"Website restrictions updated for {account_id}: added {len(body['insertedWebsiteExceptions'])}, "
			f"removed {len(body['removedWebsiteExceptions'])}, {len(result['covered'])} already covered"
		)
		return result
