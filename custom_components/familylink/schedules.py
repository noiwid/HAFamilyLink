"""Schedule parsing helpers for Google Family Link responses.

The timeLimit response is a positional JSON array with no field names, so the
shapes below are the contract. Confirmed against a live account:

  bedtime      ["CAEQAQ",   1, 2, [2, 0], [7, 0], ts, ts, rule_id]
  school time  ["CAMQASIk…", 1, 2, [8, 0], [15, 0], ts, ts, rule_id]
  daily limit  ["CAEQAQ",   1, 2, 480, ts, ts]

Bedtime and school-time rows share ONE list and are told apart by the slot id;
the daily-limit rows live in a separate block and reuse the bedtime ids, so
they are told apart by carrying minutes instead of an [h, m] window.

Slot ids are base64 protobuf: field 1 is the rule type (1 = bedtime,
3 = school time, which also embeds a UUID), field 2 is the day. The type is
encoded in bits that don't shift with the day, so the "CAEQ"/"CAMQ" prefix is a
stable proxy for it (see client/api.py for the decode used on the write path,
where picking the wrong rule's id would corrupt the schedule).
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .const import LOGGER_NAME

_LOGGER = logging.getLogger(LOGGER_NAME)

DAY_NAMES = {
	1: "Monday",
	2: "Tuesday",
	3: "Wednesday",
	4: "Thursday",
	5: "Friday",
	6: "Saturday",
	7: "Sunday",
}

# Weekly slot ids per ISO weekday. These are a FALLBACK only: the ids are
# account-specific, so the write path resolves them from the live schedule and
# uses these when that lookup fails (issue #135).
DAY_CODES = {
	1: "CAEQAQ",
	2: "CAEQAg",
	3: "CAEQAw",
	4: "CAEQBA",
	5: "CAEQBQ",
	6: "CAEQBg",
	7: "CAEQBw",
}

BEDTIME_CODE_PREFIX = "CAEQ"
SCHOOL_TIME_CODE_PREFIX = "CAMQ"

# stateFlag on a schedule row: 2 = enabled, 1 = disabled.
STATE_FLAG_ENABLED = 2


def _is_int(value: Any) -> bool:
	"""Return true for plain integers, excluding booleans.

	`isinstance(True, int)` is True in Python, which would let a stray bool
	pass as day 1.
	"""
	return type(value) is int


def _is_time_pair(value: Any) -> bool:
	"""Return true for [hour, minute] pairs."""
	return (
		isinstance(value, list)
		and len(value) == 2
		and _is_int(value[0])
		and _is_int(value[1])
		and 0 <= value[0] <= 23
		and 0 <= value[1] <= 59
	)


def format_time_pair(value: list[int]) -> str:
	"""Format a [hour, minute] pair as HH:MM."""
	return f"{value[0]:02d}:{value[1]:02d}"


def parse_time_string(value: str) -> list[int]:
	"""Parse HH:MM into a Family Link [hour, minute] pair."""
	if not isinstance(value, str):
		raise ValueError("Time must be a string in HH:MM format")

	parts = value.split(":")
	if len(parts) != 2:
		raise ValueError(f"Invalid time: {value}. Expected HH:MM")

	try:
		pair = [int(parts[0]), int(parts[1])]
	except ValueError as err:
		raise ValueError(f"Invalid time: {value}. Expected HH:MM") from err

	if not _is_time_pair(pair):
		raise ValueError(f"Invalid time: {value}. Expected HH:MM in 24-hour time")

	return pair


def bedtime_start_from_ha(value: str) -> str:
	"""A bedtime start of 00:00 written from HA becomes 23:59 the same day.

	Google's slot of day N starts on day N: 00:00 on Saturday covers the night
	of Friday to Saturday, while a parent setting "Saturday, midnight" means
	the night of Saturday to Sunday. Only for what HA writes: hours already at
	Google, and strict mode putting them back, are sent as they are.
	"""
	try:
		if parse_time_string(value) != [0, 0]:
			return value
	except ValueError:
		return value  # left to async_set_bedtime, which rejects it
	_LOGGER.info("bedtime start 00:00 written as 23:59 (midnight, end of the day)")
	return "23:59"


def day_code_for(day: int) -> str:
	"""Return the fallback Family Link day code for an ISO weekday."""
	if not _is_int(day) or day not in DAY_CODES:
		raise ValueError(f"Invalid day: {day}. Must be 1-7 (Monday-Sunday)")
	return DAY_CODES[day]


def get_time_zone(value: str | None) -> ZoneInfo | None:
	"""Return a ZoneInfo for an IANA timezone name, or None if unusable."""
	if not isinstance(value, str):
		return None

	name = value.strip()
	if not name:
		return None

	try:
		return ZoneInfo(name)
	except ZoneInfoNotFoundError:
		return None


WINDOW_BEDTIME = "bedtime"
WINDOW_SCHOOL_TIME = "schooltime"


def classify_window_row(
	row: Any,
	bedtime_rule_id: str | None = None,
	schooltime_rule_id: str | None = None,
) -> str | None:
	"""Tell which rule a timeLimit / appliedTimeLimits window row belongs to.

	Returns WINDOW_BEDTIME, WINDOW_SCHOOL_TIME or None.

	The policy id at index 7 is the authoritative evidence: it is the id of the
	rule the slot is attached to, and it matches the revision ids. The key
	prefix comes second because it only encodes the slot *format*: accounts on
	Google's newer downtime model store bedtime slots with a `CAMQ...` key (the
	school time shape, with an embedded slot UUID) while still attaching them to
	the bedtime policy (issue #151). On those accounts a prefix-only reader
	counts every bedtime slot as school time.
	"""
	if not (isinstance(row, list) and len(row) >= 5 and isinstance(row[0], str)):
		return None

	policy_id = row[7] if len(row) > 7 and isinstance(row[7], str) else None
	if policy_id:
		if bedtime_rule_id and policy_id == bedtime_rule_id:
			return WINDOW_BEDTIME
		if schooltime_rule_id and policy_id == schooltime_rule_id:
			return WINDOW_SCHOOL_TIME

	if row[0].startswith(BEDTIME_CODE_PREFIX):
		return WINDOW_BEDTIME
	if row[0].startswith(SCHOOL_TIME_CODE_PREFIX):
		return WINDOW_SCHOOL_TIME
	return None


def parse_window_schedule_items(
	items: Any,
	window_type: str,
	bedtime_rule_id: str | None = None,
	schooltime_rule_id: str | None = None,
) -> list[dict[str, Any]]:
	"""Parse bedtime or school time rows from a timeLimit schedule list.

	Both kinds share one list; `window_type` (WINDOW_BEDTIME or
	WINDOW_SCHOOL_TIME) selects which, using classify_window_row: policy id
	first, key prefix second. Rows that don't match the expected shape are
	skipped rather than raising, because a Google-side change should degrade
	one slot rather than the whole fetch.
	"""
	schedules: list[dict[str, Any]] = []

	if not isinstance(items, list):
		return schedules

	for item in items:
		if not (isinstance(item, list) and len(item) >= 5):
			continue

		code = item[0]
		day = item[1]
		state_flag = item[2]
		start = item[3]
		end = item[4]

		if not (
			isinstance(code, str)
			and classify_window_row(item, bedtime_rule_id, schooltime_rule_id) == window_type
			and _is_int(day)
			and day in DAY_NAMES
			and _is_int(state_flag)
			and _is_time_pair(start)
			and _is_time_pair(end)
		):
			continue

		schedules.append({
			"day": day,
			"day_name": DAY_NAMES[day],
			"enabled": state_flag == STATE_FLAG_ENABLED,
			"start": start,
			"end": end,
			"state_flag": state_flag,
			# The row's own id: a school day with a break has several rows on
			# the same day, and a write must name the one it changes (#190)
			"slot_id": code,
		})

	return sorted(schedules, key=lambda slot: slot["day"])


def _walk_lists(value: Any):
	"""Yield every nested list in a response fragment."""
	if not isinstance(value, list):
		return

	yield value
	for item in value:
		if isinstance(item, list):
			yield from _walk_lists(item)


def parse_daily_limit_schedule(config: Any) -> list[dict[str, Any]]:
	"""Parse daily limit rows from the timeLimit daily limit config block.

	These rows reuse the bedtime slot ids but carry minutes where a window row
	has an [h, m] pair, so requiring an int here is what keeps the two apart.
	Later rows win for a given day.
	"""
	schedules_by_day: dict[int, dict[str, Any]] = {}

	for item in _walk_lists(config):
		if len(item) < 4:
			continue

		code = item[0]
		day = item[1]
		state_flag = item[2]
		minutes = item[3]

		# Recognised by shape, not by the CAEQ prefix: accounts with their own
		# slot ids (issue #157) key these rows differently.
		if not (
			isinstance(code, str)
			and code
			and _is_int(day)
			and day in DAY_NAMES
			and _is_int(state_flag)
			and state_flag in (1, 2)
			and _is_int(minutes)
			and minutes >= 0
		):
			continue

		schedules_by_day[day] = {
			"code": code,
			"day": day,
			"day_name": DAY_NAMES[day],
			# A 0-minute limit is reported as disabled: Google keeps the row
			# with stateFlag=2 but no allowance.
			"enabled": state_flag == STATE_FLAG_ENABLED and minutes > 0,
			"minutes": minutes,
			"state_flag": state_flag,
		}

	return [schedules_by_day[day] for day in sorted(schedules_by_day)]

CODE_DAYS = {code: day for day, code in DAY_CODES.items()}


def parse_daily_limit_overrides(data: Any) -> dict[int, dict[str, tuple[int, int]]]:
	"""Per-weekday daily-limit overrides of the timeLimit response.

	Google stores the quota set for a weekday from the app as a type-8
	override row, ``[uuid, createdMs, 8, device_token, ..., [2, minutes,
	"CAEQxx"]]``, kept next to the recurring weekly rows (issue #157 capture).
	Returns ``{day: {device_id: (minutes, created_ms)}}`` with the most recent
	row per day and device.
	"""
	# Slot id -> weekday: the static codes, completed by the live ids of the
	# weekly rows (accounts with their own slot ids, issue #157).
	code_days = dict(CODE_DAYS)
	for row in parse_daily_limit_schedule(data[1] if isinstance(data, list) and len(data) > 1 else data):
		if isinstance(row.get("code"), str) and _is_int(row.get("day")):
			code_days[row["code"]] = row["day"]
	result: dict[int, dict[str, tuple[int, int]]] = {}
	for item in _walk_lists(data):
		if len(item) < 5 or item[2] != 8 or not isinstance(item[3], str) or not item[3]:
			continue
		device_id = item[3]
		# The [2, minutes, "CAEQxx"] payload sits at [11] in the request and
		# after the extra columns of a stored row: take the last such list.
		payload = next(
			(p for p in reversed(item[4:]) if isinstance(p, list) and len(p) >= 3 and _is_int(p[1]) and isinstance(p[2], str) and p[2] in code_days),
			None,
		)
		if payload is None:
			continue
		minutes, code = payload[1], payload[2]
		try:
			created = int(item[1])
		except (TypeError, ValueError):
			created = 0
		day = code_days[code]
		previous = result.setdefault(day, {}).get(device_id)
		if previous is None or created >= previous[1]:
			result[day][device_id] = (int(minutes), created)
	return result


def daily_limit_override_ids(data: Any) -> list[str]:
	"""Uuid of every stored per-device quota override (type 8) of the timeLimit response."""
	return [
		item[0]
		for item in _walk_lists(data)
		if len(item) >= 5 and item[2] == 8 and isinstance(item[0], str) and item[0] and isinstance(item[3], str) and item[3]
	]


def latest_daily_limit_override(
	overrides: dict[int, dict[str, tuple[int, int]]],
) -> tuple[int, int, int] | None:
	"""The most recent type-8 override across days and devices: (day, minutes, created_ms)."""
	latest: tuple[int, int, int] | None = None
	for day, per_device in overrides.items():
		for _device_id, (minutes, created) in per_device.items():
			if latest is None or created >= latest[2]:
				latest = (day, minutes, created)
	return latest


def daily_limit_week(
	weekly: list[dict[str, Any]],
	overrides: dict[int, dict[str, tuple[int, int]]],
	today: int | None = None,
) -> list[dict[str, Any]]:
	"""The seven weekday quotas as the Family Link app shows them.

	The app's "weekly limits" screen reads and writes the weekly rows of
	``data[1]``; they are the value of each weekday. A type-8 override only
	changes the quota Google applies today, and only while it is the most
	recent override posted (a later override for another day supersedes it and
	is itself ignored, live capture 2026-09-03). So the effective minutes are
	the weekly value, except for ``today`` when the latest override carries
	today's code.
	"""
	by_day = {row["day"]: row for row in weekly if isinstance(row, dict) and _is_int(row.get("day"))}
	latest = latest_daily_limit_override(overrides)
	week: list[dict[str, Any]] = []
	for day in range(1, 8):
		row = by_day.get(day) or {}
		weekly_minutes = row.get("minutes")
		override = None
		for _device_id, (minutes, created) in (overrides.get(day) or {}).items():
			if override is None or created >= override[1]:
				override = (minutes, created)
		override_minutes = override[0] if override else None
		applied_override = (
			today is not None and day == today and latest is not None and latest[0] == day
		)
		effective = override_minutes if applied_override and override_minutes is not None else weekly_minutes
		week.append({
			"day": day,
			"day_name": DAY_NAMES[day],
			"weekly_minutes": weekly_minutes,
			"override_minutes": override_minutes,
			"applied_override": bool(applied_override and override_minutes is not None),
			"effective_minutes": effective,
			"source": "override" if applied_override and override_minutes is not None else ("weekly" if weekly_minutes is not None else None),
			"enabled": row.get("enabled"),
		})
	return week


def find_daily_limit_slot_id(data: Any, day: int) -> str | None:
	"""Return the live daily-limit slot id for an ISO weekday (issue #157).

	The daily-limit rows of the timeLimit response reuse a weekly slot id,
	and that id is not the static ``CAEQxx`` value on every account: posting
	an unknown id to ``timeLimitOverrides:batchCreate`` returns HTTP 200 but
	the override stays inert. A daily-limit row is recognised by its shape,
	``[slot_id, day, state_flag, minutes, ...]``: window rows carry an
	``[hour, minute]`` pair at index 3 and revision rows a timestamp list, so
	requiring plain integer minutes keeps this lookup specific.

	The daily-limit block is ``data[1]`` when the response has the documented
	layout; it is searched first, the whole response only as a fallback.
	As in ``parse_daily_limit_schedule``, a later row wins for the same day.
	"""
	if not _is_int(day) or day not in DAY_NAMES:
		return None

	def _search(fragment: Any) -> str | None:
		found: str | None = None
		for item in _walk_lists(fragment):
			if len(item) < 4:
				continue
			code, row_day, state_flag, minutes = item[0], item[1], item[2], item[3]
			if (
				isinstance(code, str)
				and code
				and _is_int(row_day)
				and row_day == day
				and _is_int(state_flag)
				and state_flag in (1, 2)
				and _is_int(minutes)
				and minutes >= 0
			):
				found = code
		return found

	if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
		found = _search(data[1])
		if found:
			return found
	return _search(data)


# Downtime settings: the last element of the unwrapped timeLimit response is a
# list of [flag, setting] pairs, e.g. [[1, 1], [0, 2]]. Setting 1 is "Allow
# apps with unlimited time during downtime" (flag 1 = allowed, 0 = blocked).
# Other settings in that list are not identified and are left alone.
DOWNTIME_SETTING_UNLIMITED_APPS = 1


def parse_downtime_unlimited_apps(data: Any) -> bool | None:
	"""Whether the apps with unlimited time stay usable during downtime.

	Read from the [flag, setting] pairs at the end of the unwrapped timeLimit
	response. Returns None when the list or the pair is missing or malformed,
	so the state is reported unknown rather than guessed.
	"""
	if not isinstance(data, list) or not data or not isinstance(data[-1], list):
		return None
	for pair in data[-1]:
		if (
			isinstance(pair, list)
			and len(pair) >= 2
			and _is_int(pair[0])
			and _is_int(pair[1])
			and pair[1] == DOWNTIME_SETTING_UNLIMITED_APPS
		):
			return pair[0] == 1 if pair[0] in (0, 1) else None
	return None


def morning_window_from_yesterday(
	window: dict[str, Any], schedule: list[dict[str, Any]] | None, now: datetime
) -> tuple[dict[str, Any], bool] | None:
	"""The morning part of an overnight window, read on yesterday's weekly row.

	Before its end, an overnight window still running belongs to last night,
	so to yesterday's row. Accounts on the older downtime model only list
	today's row, and its end time was used: wrong whenever the two days end
	at different times (#229: Saturday 21:00-11:00, Sunday 20:00-17:00 read
	as locked until 17:00 on Sunday). Returns the window and whether it runs
	now, or None when the weekly schedule is unknown (the reading is kept).
	"""
	if not schedule:
		return None
	yesterday = now - timedelta(days=1)
	row = next(
		(slot for slot in schedule if slot.get("day") == yesterday.isoweekday() and slot.get("enabled")),
		None,
	)
	if row:
		(start_h, start_m), (end_h, end_m) = row["start"], row["end"]
		if (end_h, end_m) < (start_h, start_m):
			end = now.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
			if now < end:
				start = yesterday.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
				return {"start_ms": int(start.timestamp() * 1000), "end_ms": int(end.timestamp() * 1000)}, True
	# Last night is over (or there was none): the window is tonight's. One day
	# later on the wall clock, not 86 400 s, for the days the clock changes
	def _next_day_ms(ms: int) -> int:
		moment = datetime.fromtimestamp(ms / 1000, tz=now.tzinfo) + timedelta(days=1)
		return int(moment.timestamp() * 1000)

	return {"start_ms": _next_day_ms(window["start_ms"]), "end_ms": _next_day_ms(window["end_ms"])}, False


def describe_time_at(target: datetime, now: datetime, *, polish: bool = False) -> str:
	"""Fixed wording of a moment: "at 22:00" today, "tomorrow 07:00", "Mon 22:00" later.

	A countdown changed the next-restriction state every minute and filled the
	recorder (#230); this one only changes when the next restriction does.
	"""
	target = target.astimezone(now.tzinfo) if now.tzinfo else target
	days = (target.date() - now.date()).days
	clock = target.strftime("%H:%M")
	# midnight tonight reads as "at 00:00", not as tomorrow
	if days <= 0 or (days == 1 and clock == "00:00"):
		return f"{'o' if polish else 'at'} {clock}"
	if days == 1:
		return f"{'jutro o' if polish else 'tomorrow'} {clock}"
	weekdays = (
		("pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "niedz.")
		if polish
		else ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
	)
	return f"{weekdays[target.weekday()]} {'o ' if polish else ''}{clock}"


def next_scheduled_window(
	now: datetime,
	bedtime_schedule: list[dict[str, Any]] | None,
	school_time_schedule: list[dict[str, Any]] | None,
	bedtime_enabled: bool | None = None,
	school_time_enabled: bool | None = None,
	days_ahead: int = 7,
) -> tuple[str, datetime, datetime] | None:
	"""Earliest window of the weekly schedules starting after today.

	Today's windows are covered by the per-device data of appliedTimeLimits
	(which already merges the daily overrides); this helper only looks from
	tomorrow on, so the next-restriction sensor can announce tomorrow's
	bedtime once today's windows are over instead of "No restrictions".

	A schedule is skipped when its weekly policy is off (`False`); `None`
	means unknown and is treated as on. Rows are the dicts produced by
	parse_window_schedule_items (day, enabled, start [h, m], end [h, m]).
	Returns (WINDOW_BEDTIME | WINDOW_SCHOOL_TIME, start, end) or None.
	"""
	candidates: list[tuple[datetime, datetime, str]] = []
	sources = (
		(WINDOW_BEDTIME, bedtime_schedule, bedtime_enabled),
		(WINDOW_SCHOOL_TIME, school_time_schedule, school_time_enabled),
	)
	for offset in range(1, days_ahead + 1):
		day_dt = now + timedelta(days=offset)
		weekday = day_dt.isoweekday()
		for window_type, schedule, policy_enabled in sources:
			if policy_enabled is False or not isinstance(schedule, list):
				continue
			for slot in schedule:
				if not isinstance(slot, dict) or slot.get("day") != weekday or not slot.get("enabled"):
					continue
				start, end = slot.get("start"), slot.get("end")
				if not (_is_time_pair(start) and _is_time_pair(end)):
					continue
				start_dt = day_dt.replace(hour=start[0], minute=start[1], second=0, microsecond=0)
				end_dt = day_dt.replace(hour=end[0], minute=end[1], second=0, microsecond=0)
				if end_dt <= start_dt:
					end_dt += timedelta(days=1)
				candidates.append((start_dt, end_dt, window_type))
		if candidates:
			break

	if not candidates:
		return None
	start_dt, end_dt, window_type = min(candidates, key=lambda c: c[0])
	return window_type, start_dt, end_dt
