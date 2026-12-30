"""Constants for the Google Family Link integration."""
from __future__ import annotations

from typing import Final

# Integration constants
DOMAIN: Final = "familylink"
INTEGRATION_NAME: Final = "Google Family Link"

# Configuration
CONF_UPDATE_INTERVAL: Final = "update_interval"
CONF_TIMEOUT: Final = "timeout"
CONF_AUTH_URL: Final = "auth_url"  # URL for Docker standalone mode
CONF_API_KEY: Final = "api_key"  # Cookie API credential, stored separately
CONF_AUTH_SOURCE: Final = "_auth_source"  # Internal endpoint ownership marker
CONF_CLEAR_API_KEY: Final = "clear_api_key"  # Reconfigure-only credential removal
CONF_ENABLE_LOCATION_TRACKING: Final = "enable_location_tracking"
CONF_STRICT_MODE: Final = "strict_mode"
CONF_STRICT_MODE_RULES: Final = "strict_mode_rules"
# A device lock from Home Assistant keeps the "always allowed" apps reachable
# from the lock screen (Google override code 7) instead of a plain lock (code 1)
CONF_LOCK_KEEPS_ALLOWED_APPS: Final = "lock_keeps_allowed_apps"
# Home Assistant user ids allowed to control Family Link by hand (empty: everyone, issue #224)
CONF_ALLOWED_USERS: Final = "allowed_users"

AUTH_SOURCE_MANAGED: Final = "managed"
AUTH_SOURCE_MANUAL: Final = "manual"

# --- Device capabilities -----------------------------------------------------
# Names as they appear in appsandusage deviceInfo[].capabilityInfo.capabilities,
# already stored per device as device["capabilities"] by the coordinator. They
# are the authoritative statement of what a device can do: a phone/tablet lists
# the full screen-time set, while a Google TV / Chromecast lists only app and
# account management and advertises none of the time-limit features (#173).
CAP_ON_DEMAND_LOCK: Final = "capabilityOnDemandLockDevice"
CAP_RING: Final = "capabilityRing"
CAP_UNLOCK_FOR: Final = "capabilityUnlockFor"
CAP_UNLOCK_UNTIL_DEADLINE: Final = "capabilityTimeLimitUnlockUntilLockDeadline"
CAP_BEDTIME: Final = "capabilityBedtime"
CAP_SCHOOL_TIME: Final = "capabilitySchoolTimeMode"
CAP_LOCK_WITH_DEADLINE: Final = "capabilityLockWithDeadline"
CAP_APP_ACTIVITY: Final = "capabilityAppActivity"
CAP_BATTERY_REPORTING: Final = "capabilityBatteryReporting"

# A device enforces screen-time rules (daily limit, bedtime, remaining time,
# next restriction) only if it advertises one of these.
CAPS_TIME_LIMIT: Final = (CAP_BEDTIME, CAP_LOCK_WITH_DEADLINE)
# Bonus / unlock time overrides depend on one of these.
CAPS_BONUS: Final = (CAP_UNLOCK_FOR, CAP_UNLOCK_UNTIL_DEADLINE)

# Default values
DEFAULT_UPDATE_INTERVAL: Final = 60  # seconds
# Chrome site lists (websites:listRestrictions) change rarely: re-read every 15 min
WEBSITES_REFRESH: Final = 900  # seconds
# Device settings (ListRestrictionsByGroups) older than this are not shown: an
# old "not allowed" would hide a setting opened since
DEVICE_RESTRICTIONS_MAX_AGE: Final = 3600  # seconds
# Google's rule codes -> the settings of the device page in the Family Link app.
# A rule can hold several codes, comma-separated; one without a code has a number.
DEVICE_RESTRICTION_CODES: Final = {
	5: "date_time",
	"DISALLOW_ADD_USER": "users",
	"DISALLOW_INSTALL_UNKNOWN_SOURCES": "unknown_sources",
	"DISALLOW_DEBUGGING_FEATURES": "developer_options",
}
MIN_UPDATE_INTERVAL: Final = 30  # seconds
MAX_UPDATE_INTERVAL: Final = 3600  # seconds
DEFAULT_TIMEOUT: Final = 30  # seconds
DEFAULT_COOKIE_FILE: Final = "familylink_cookies.json"
# Children fetched at the same time in a refresh (each sends its reads together)
MAX_PARALLEL_CHILDREN: Final = 3
# The last good data is saved at most this often (and when Home Assistant stops),
# so a start can create the entities without waiting for Google. Only what the
# entities are built from matters in it: no need to wear an SD card for the rest
LAST_DATA_SAVE_INTERVAL: Final = 21600  # seconds
# How long an action waits for the first refresh of a start before it fails
FRESH_DATA_WAIT: Final = 30  # seconds

# Family Link URLs
FAMILYLINK_BASE_URL: Final = "https://families.google.com"
FAMILYLINK_LOGIN_URL: Final = "https://accounts.google.com/signin"

# Browser settings
BROWSER_TIMEOUT: Final = 60000  # milliseconds
BROWSER_NAVIGATION_TIMEOUT: Final = 30000  # milliseconds

# Session management
SESSION_REFRESH_INTERVAL: Final = 86400  # 24 hours in seconds
COOKIE_EXPIRY_BUFFER: Final = 3600  # 1 hour buffer before expiry

# Device control
DEVICE_LOCK_ACTION: Final = "lock"
DEVICE_UNLOCK_ACTION: Final = "unlock"

# Remote action codes (executeRemoteAction endpoint), discovered from the
# Family Link web UI. Code 2 = ring/find the device (make it sound).
DEVICE_RING_ACTION_CODE: Final = 2

# Error codes
ERROR_AUTH_FAILED: Final = "auth_failed"
ERROR_TIMEOUT: Final = "timeout"
ERROR_NETWORK: Final = "network_error"
ERROR_INVALID_DEVICE: Final = "invalid_device"
ERROR_SESSION_EXPIRED: Final = "session_expired"

# Logging
LOGGER_NAME: Final = f"custom_components.{DOMAIN}"

# Device attributes
ATTR_DEVICE_ID: Final = "device_id"
ATTR_DEVICE_NAME: Final = "device_name"
ATTR_DEVICE_TYPE: Final = "device_type"
ATTR_LAST_SEEN: Final = "last_seen"
ATTR_LOCKED: Final = "locked"
ATTR_BATTERY_LEVEL: Final = "battery_level"

# Service names
SERVICE_REFRESH_DEVICES: Final = "refresh_devices"
# App control services
SERVICE_BLOCK_DEVICE_FOR_SCHOOL: Final = "block_device_for_school"
SERVICE_UNBLOCK_ALL_APPS: Final = "unblock_all_apps"
SERVICE_BLOCK_APP: Final = "block_app"
SERVICE_UNBLOCK_APP: Final = "unblock_app"
SERVICE_SET_APP_DAILY_LIMIT: Final = "set_app_daily_limit"

# Time management services
SERVICE_ADD_TIME_BONUS: Final = "add_time_bonus"
SERVICE_RESET_BONUS: Final = "reset_bonus"
SERVICE_ENABLE_BEDTIME: Final = "enable_bedtime"
SERVICE_DISABLE_BEDTIME: Final = "disable_bedtime"
SERVICE_ENABLE_SCHOOL_TIME: Final = "enable_school_time"
SERVICE_DISABLE_SCHOOL_TIME: Final = "disable_school_time"
SERVICE_ENABLE_DAILY_LIMIT: Final = "enable_daily_limit"
SERVICE_DISABLE_DAILY_LIMIT: Final = "disable_daily_limit"
SERVICE_SET_DAILY_LIMIT: Final = "set_daily_limit"
SERVICE_SET_BEDTIME: Final = "set_bedtime"
SERVICE_SET_SCHOOL_TIME: Final = "set_school_time"
SERVICE_SET_DOWNTIME_UNLIMITED_APPS: Final = "set_downtime_unlimited_apps"

# Location services
SERVICE_REFRESH_LOCATION: Final = "refresh_location"

# Device remote actions
SERVICE_RING_DEVICE: Final = "ring_device"

# Strict mode (Home Assistant reverts changes made from the Family Link side)
DEFAULT_STRICT_MODE: Final = False
DEFAULT_LOCK_KEEPS_ALLOWED_APPS: Final = True
STRICT_MODE_RULES: Final = ("bonus", "lock", "bedtime", "daily_limit", "school_time", "values")
# Policies are not forced on: the state in force when strict mode starts is
# the reference, so school_time is safe by default even when kept off.
DEFAULT_STRICT_MODE_RULES: Final = ("bonus", "lock", "bedtime", "daily_limit", "school_time", "values")
STRICT_MODE_BONUS_GRACE: Final = 120  # seconds added to an HA-granted bonus before strict mode may cancel it
STRICT_MODE_COOLDOWN: Final = 90  # seconds between two identical corrective actions
STRICT_MODE_MAX_ATTEMPTS: Final = 3  # same correction still needed after that many tries: given up until the state changes
STRICT_MODE_LOCK_UNTIL_HOUR: Final = 7  # a lock decided from Home Assistant still holds the next day until that hour
STRICT_MODE_SLOW_COOLDOWN: Final = 300  # seconds between two tries of a lock countering a bypass that resists: never given up
EVENT_STRICT_MODE_ACTION: Final = "familylink_strict_mode_action"

# Polling
SERVICE_SET_UPDATE_INTERVAL: Final = "set_update_interval"
