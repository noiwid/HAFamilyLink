
# Google Family Link – API Analysis (consolidated)

> **Goal**: document observed endpoints, useful capabilities, **exact response structure** (particularly `timeLimit` & `appliedTimeLimits`), and provide a **robust parsing guide** + test scenarios.
> **Context**: deductions confirmed from real captures (logs/dumps) and the Family Link interface. This document targets _client_ exploitation (reading), not complete reverse engineering of the proprietary protocol.

---

## ⚠️ Warning
- The API is **not public** and may change without notice.
- Formats are **proto/JSON-like** with many **positional** arrays (index-sensitive).
- The examples below are **reliable** within the observed scope, but remain subject to evolution on Google's side.

---

## 🔐 Authentication & required headers (observed)

- `Authorization: SAPISIDHASH <hash>`
- `X-Goog-AuthUser: 0`
- `X-Goog-Api-Key: <key>`
- `Content-Type: application/json+protobuf` (or `application/json protobuf` depending on tool)
- `x-goog-ext-223261916-bin: ...`
- `x-goog-ext-202964622-bin: ...`
- `x-goog-ext-198889211-bin: ...`

> These `x-goog-ext-*` vary by session / browser. Keep as-is on client side, without logging in clear text.

---

## 🧭 Endpoints (read)

| Capability / Domain | Endpoint | Query / Notes |
|---|---|---|
| **Family members** | `/kidsmanagement/v1/families/mine/members` | Returns list of family members with `userId`, `profile.displayName`, `memberSupervisionInfo.isSupervisedMember`. |
| **Restrictions** (device policies) | `POST /$rpc/google.kidsmanagement.v1.KidsManagementService/ListRestrictionsByGroups` with body `[null, "{childId}", null, null, null, null, [[2]]]` | One group per device, `group[2]` = its rules. `rule[0][4]` = `[code or null, number]` (`DISALLOW_ADD_USER,DISALLOW_REMOVE_USER`, `DISALLOW_INSTALL_UNKNOWN_SOURCES`, `DISALLOW_DEBUGGING_FEATURES`; no code: 5 = edit date and time, 6 = change default apps), `rule[0][8]` = device id, `rule[2][0]` = the switch, 1 = allowed. Captured 2026-12-29; the REST `restrictions:listByGroups` answers 404. |
| **Chrome web filter mode (write)** | `POST /kidsmanagement/v1/people/settingResources:performAction` with body `[null, [[1, ["124", null, ["{childId}"]], "{mode}"]], [[1, 3, 4, 5, 6], 1]]` | No personId in the path, the child is in the body. Field 2 is the repeated action list (`[1, resource_id, value]` each), field 3 the constant block; one more pair of brackets (as first reported in #211) makes Google read the constant block as a second action and answer 400. Setting resource `"124"` = the Chrome web filter (constant); `"2"` = only approved sites, `"3"` = all sites with Google's explicit-content filter; the trailing `[[1,3,4,5,6],1]` block is constant. Captured by @Me-xx on the web app (issue #211), confirmed live 2026-10-27. Read back through `websites:listRestrictions`: `filterLevel` is `blockByDefault` for "2" and `safeSites` for "3". |
| **Global settings (settings menu)** | `/kidsmanagement/v1/people/settingResources` | List of settings "sections" (Play, YouTube, Chrome/Web, Search, Communication, Assistant, Gemini, App limits, Location, Devices). |
| **One setting (read)** | `POST /kidsmanagement/v1/people/settingResources` with body `[null, [["{resource}", {subkey or null}, ["{childId}"]], ...], [[1, 3, 4, 5, 6], 1]]` | The body of `:performAction` without the value; several resources per call. Answer `[[row, ...]]`, `row[0]` being the resource key. A radio group has `row[4] = [selected value, [option, ...]]`, an option being `[value, null, [1, key, value], ..., texts]` with its label at `option[7][5][0][0]`. An unknown resource or subkey answers `[]` with HTTP 200. Google Play (issue #239, reported by @avercoutere, confirmed live 2026-11-11): `"2"` = the Google Play page, whose `"11"` rows are the content categories (apps & games, movies, TV, books, in that order); `"7"` = purchase and download approvals (`"4"` all content, `"3"` paid content only, `"2"` in-app purchases only, `"1"` never); `"13"` with the category label as subkey = highest rating allowed (apps & games in a PEGI region: `"1"` to `"5"` = PEGI 3, 7, 12, 16, 18, `"0"` = allow all). **The subkey is the category label in the language of the request, not of the account**: `"Apps & games"` with no `Accept-Language` or `en`, `"Applications et jeux"` under `fr`, and the wrong one answers `[]`; so the integration asks for `en` and takes the subkey from the `"11"` row. `"124"` (the Chrome web filter) reads the same way. |
| **Location – activation screen** | `/kidsmanagement/v1/people/{childId}/location/settings` *(via settingResources path)* | Information text + explanations per device. |
| **Family member photos** | `/kidsmanagement/v1/families/mine/familyMembersPhotos` | `pageSize`, `supportedPhotoOrigins=...` (GOOGLE_PROFILE, FAMILY_MEMBERS_PHOTO, etc.). |
| **Notifications** | `/kidsmanagement/v1/people/me/notificationElements?clientCapabilities=CAPABILITY_TIMEZONE&userTimeZone=Europe/Paris` | Events (e.g. _New app installed_). |
| **Apps & usage** | `/kidsmanagement/v1/people/{childId}/appsandusage?capabilities=CAPABILITY_APP_USAGE_SESSION&capabilities=CAPABILITY_SUPERVISION_CAPABILITIES` | List of apps (package, name, icon, devices) + **appUsageSessions** with daily screen time per app. |
| **Location** | `/kidsmanagement/v1/families/mine/location/{childId}?locationRefreshMode=...&supportedConsents=SUPERVISED_LOCATION_SHARING` | Child's GPS location + **battery level** of source device. |
| **TimeLimit (scheduling)** | `/kidsmanagement/v1/people/{childId}/timeLimit?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME&timeLimitKey.type=SUPERVISED_DEVICES` | **Scheduling** Bedtime & Schooltime + **global switches** (ON/OFF) via "revisions". |
| **AppliedTimeLimits (applied state)** | `/kidsmanagement/v1/people/{childId}/appliedTimeLimits?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME` | **Daily state per device**: daily limits, active windows, allowed/consumed aggregates, **bonus overrides**. |
| **Devices** | `/kidsmanagement/v1/people/{childId}/devices` | `[<meta>, [<device>, ...], null, null, <n>]`. `<device>[0]` = device id, `<device>[22]` = `[<battery percent>, <state>]` (state not confirmed, same pair as the location battery). Read for the per-device battery sensors |
| **Trusted contacts (communication restrictions)** | `/kidsmanagement/v1/people/{childId}/trustedcontacts` | Returns the current allowed-calls-and-texts restriction level. |

> Other endpoints exist without being exhaustive here (capability list not public). This doc covers those necessary for reading **bedtime/schooltime/daily-limit** & app usage/notifications/photos.

---

## 🔧 Endpoints (write/control)

| Capability / Domain | Method | Endpoint | Payload Format | Notes |
|---|---|---|---|---|
| **Block/Unblock app** | POST | `/kidsmanagement/v1/people/{childId}/apps:updateRestrictions` | `[childId, [[[packageName], [1]]]]` for block<br>`[childId, [[[packageName], []]]]` for unblock | `[1]` = block, `[]` = unblock |
| **Set per-app time limit** | POST | `/kidsmanagement/v1/people/{childId}/apps:updateRestrictions` | `[childId, [[[packageName], null, [minutes, 1]]]]` for set<br>`[childId, [[[packageName]]]]` to disable limit<br>`[childId, [[[packageName], null, null, [1]]]]` for unlimited time | `minutes` = daily limit (0 = blocked), disable = follows device limits, unlimited = ignores device limits |
| **Device lock/unlock** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, action_code, deviceId]], [1]]` | `action_code`: 1=LOCK, 4=UNLOCK |
| **Add time bonus** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 10, deviceId, null, null, null, null, null, null, null, null, null, [[bonus_seconds, 0]]]], [1]]` | Type 10 = time bonus. Bonus **replaces** normal time (doesn't add). |
| **Set daily limit duration** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 8, deviceId, null, null, null, null, null, null, null, [2, minutes, day_code]]], [1]]` | Type 8 = set today's daily limit. **`day_code` MUST be the current day's**: Google applies only the most recent type-8 row, and only when its code is today's. Verified live 2026-09-03: an override posted for Saturday on a Thursday is ignored AND cancels the Thursday override posted before it (applied limit falls back to the weekly row). The rows stay in the `timeLimit` override block as `[uuid, createdMs, 8, deviceId, "", null, null, null, parentId, null, null, [2, minutes, day_code]]`. The app's "weekly limits" screen does NOT use this: it rewrites the weekly rows of `data[1]` (`[code, day, stateFlag, minutes, createdMs, updatedMs]`, `updatedMs` moves), presumably through `timeLimit:update`; that write has not been captured yet |
| **Set bedtime — TODAY only** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [2, [startH, startM], [endH, endM], day_code]]], [1]]` | Type 9 = per-day bedtime **override** ("tonight only"). Format: `[status, [startHour, startMin], [endHour, endMin], day_code]`. Status 2=enabled. ⚠️ This does **NOT** change the recurring weekly schedule (next row) — it is the "Ce soir seulement" exception only. `set_bedtime` uses this when `scope=today` (issue #129). |
| **Set daily limit, WEEKLY quota of a weekday** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, [[2, null, null, [[slot_id, minutes]]]]], null, [1]]` | Captured on the web app 2026-09-03 ("Programmation de la semaine" of the daily limit): the daily-limit block sits at index `[2][1]`, `[[stateFlag, null, null, [[slot_id, minutes]]]]`, only the modified day is sent and Google merges it into the weekly rows of `data[1]` (`updatedMs` moves). `slot_id` is the day's weekly slot (`CAEQxx` on most accounts, account-specific on some, #157). Response = the full timeLimit object. Does not touch today's applied quota while a type-8 override for today is in force |
| **Set bedtime, WEEKLY schedule** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update` | `[null, childId, [[null, null, null, [[day_code, [startH, startM], [endH, endM]]]], null, null, null, []], null, [1]]` | Edits the recurring **weekly** schedule ("Programmation de la semaine" / "Weekly schedule"). The slot list at `[2][0][3]` contains one entry with the account-specific slot ID, start and end times. **Only the modified day is sent — Google MERGES it into the existing schedule** (other days untouched), confirmed on-device. `set_bedtime` uses this by default (`scope=weekly`, issue #129). The browser capture included `?$httpMethod=PUT`. The client sends a direct PUT because POST with that override can return HTTP 404. |
| **Apply school time today** (recommended, issue #111) | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [action, [startH, startM], [endH, endM], null, [weekday, "579e5e01-...rule_uuid"]]]], [1]]` | Type 9 + schooltime rule reference at `[4]` (weekday 1-7, rule UUID). **action: 2=enable, 1=disable**. This is what the web app sends when the "Today" toggle is changed; it is the only call that actually locks/unlocks the device for the current day. Toggling the weekly policy alone (next row) is not enough — see issue #111. |
| **Cancel time bonus / Remove school time override** | DELETE | `/kidsmanagement/v1/people/{childId}/timeLimitOverride/{overrideId}` | No body | A real `DELETE`: since December 2026 the `POST` with `$httpMethod=DELETE` (or `PUT`) answers an HTML 404, account by account (#288). The web app calls this before creating an opposite-action school time override (so you don't end up with stacked overrides on the same day). |
| **Apply bedtime today** (recommended, issue #113) | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [action, [startH, startM], [endH, endM], "CAEQxx"]]], [1]]` | Type 9 + id of the weekday's weekly bedtime slot at `[3]` (CAEQAQ=Mon … CAEQBw=Sun on most accounts; another id on some, where the static code gets a 200 and is ignored, #288). **action: 2=enable, 1=disable**. Mirrors the "Ce soir seulement" / Tonight-only dialog in the web app. The bedtime override uses the day_code string instead of school time's `[weekday, rule_uuid]` tuple. |
| **Toggle bedtime weekly policy** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, null], null, null, null, [null, [["487088e7-38b4-4f18-a5fb-4aab64ba9d2f", state]]]], null, [1]]` | UUID `487088e7-...` = bedtime policy.<br>state: 2=ON, 1=OFF. ⚠️ **Like school time, this only flips the weekly switch.** The bedtime slot already running tonight is not cancelled. The web app pairs this PUT with **Apply bedtime today** (above) when the user confirms "Apply changes to today as well?". |
| **Toggle school time weekly policy** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, null], null, null, null, [null, [["579e5e01-8dfd-42f3-be6b-d77984842202", state]]]], null, [1]]` | UUID `579e5e01-...` = school time policy.<br>state: 2=ON, 1=OFF. ⚠️ **This only flips the weekly switch — it does NOT apply a change to the current day.** If today has no weekly slot, nothing happens on the child device. To actually lock/unlock today, use **Apply school time today** (above). |
| **Add a break to a school day** (split one slot in two) | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, [[null, weekday, 2, [startH, startM], [endH, endM], null, null, school_rule_uuid]], null, [[existing_slot_id, [startH, startM], [endH, endM]]], null, null], null, null, null, []], null, [1]]` | Captured on the web app 2026-10-27 (weekly school time editor, Wednesday 08:00-15:00 cut into 08:00-12:00 + 13:00-15:00). Same block as the single-slot edit, `[2][0]`: index `[1]` = **new slots** (no id, `[null, iso_weekday, 2, start, end, null, null, rule_uuid]`, the rule uuid is the school time policy id), index `[3]` = **updated slots** (`[slot_id, start, end]`), both in one call. Response = full timeLimit; the new row comes back with its own `CAMQ…` id (embedded UUID) and both rows carry the same `updatedMs`. The editor sends nothing until the user leaves the screen. Live 2026-10-27: Google keeps a day to **two slots** (a third creation answers 400 "Request contains an invalid argument"), and refuses a creation or a deletion sent **without** the restated neighbouring slot at `[3]`; several rewrites in one call are refused too (one call per slot). A day switched off in the app keeps its slot with state 1 at `[2]`; the call that switches a day on or off has not been captured. |
| **Switch a day's school time off or on** (the day's checkbox in the weekly editor) | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, [[slot_id, state]], null, null, null], null, null, null, []], null, [1]]` | Captured 2026-10-27: index `[2]` of the school time block lists `[slot_id, state]` pairs, **1 = off, 2 = on**; the slot keeps its hours and its row (state at `[2]` of the row changes). The app pairs it with the slot rewritten at `[3]` when the hours changed in the same edit; alone it is accepted. |
| **Remove a break** (merge two slots back) | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, [[kept_slot_id, [startH, startM], [endH, endM]]], null, [removed_slot_id]], null, null, null, []], null, [1]]` | Captured 2026-10-27 right after the row above: the kept slot is re-extended through `[3]` and the other slot id is listed in index `[5]` = **deleted slot ids**. Response = full timeLimit with the day back to one row. |
| **Enable/Disable daily limit** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, [[state, null, null, null]]], null, [1]]` | state: 2=ON, 1=OFF |
| **Allow apps with unlimited time during downtime** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, null, null, null, [null, null, [[flag, 1]]]], null, [1]]` | flag: 1=allowed, 0=blocked (the apps with unlimited time are blocked during downtime too). Per child, every device. Setting 1 of the downtime settings read back at the end of `timeLimit` (1.4); only that pair is sent |
| **Read contact restriction** | GET | `/kidsmanagement/v1/people/{childId}/trustedcontacts` | No body | Response (captured live 2026-08-26): `[[null, "<ts>"], <contacts or null>, <level>, "<country>", "<n>"]`. Level at index `[2]`; `0` on an account where the setting was never touched (behaves like `1`). |
| **Set contact restriction** | POST | `/kidsmanagement/v1/people/{childId}/trustedcontacts:update` | `[null, childId, null, null, restriction_level]` | Observed levels: `1` = Anyone, `3` = Only contacts I add, `4` = Contacts I add & limited groups. |

### Policy UUIDs (hardcoded)
- **Bedtime (Downtime)**: `487088e7-38b4-4f18-a5fb-4aab64ba9d2f`
- **School time (Evening limit)**: `579e5e01-8dfd-42f3-be6b-d77984842202`

### timeLimitOverrides:batchCreate action codes
- **1**: LOCK device / DISABLE school time today (when used with type 9 + schooltime rule)
- **4**: UNLOCK device
- **7**: LOCK device with the "always allowed" apps reachable from the lock screen. Reported in issue #175 and **verified live on 2026-09-25** on a supervised Android tablet: posting `[null, childId, [[null, null, 7, deviceId]], [1]]` returns the same record shape as a code 1 lock (`[uuid, createdMs, 7, deviceId, null, null, null, null, parentId]`), the device shows "Time for a break" with an **"Available apps"** button (plus "Ask for more time"); the same lock posted with code 1 shows no "Available apps" button. The Family Link app writes 7 when its lock screen setting "apps without time limit" is on, 1 otherwise. Since 2.2.1 the integration writes 7 by default (option `lock_keeps_allowed_apps`) and reads 1 and 7 as locked
- **8**: SET daily limit duration (per device)
- **9**: SET bedtime / school time schedule (per child)
- **10**: ADD time bonus (per device, Android)
- **6**: ADD time bonus (per device, **ChromeOS**) - same endpoint, different shape: duration in **milliseconds** at index `[10]` as `["<ms>"]`, and the inner array stops there (11 elements instead of 14). Captured live in issue #141: the same +30min bonus posted by the official web app is `[..., 6, deviceId, null*6, ["1800000"]]` on a Chromebook and `[..., 10, deviceId, null*9, [["1800", 0]]]` on an Android phone. Sending the Android shape to a ChromeOS device returns HTTP 200 but never takes effect (the device may unlock, yet the app shows no bonus and no countdown). No field in `appsandusage` labels the platform; the only observable discriminator is the device id length (44 chars on Android, ~91 on ChromeOS), which the client uses as a heuristic.

### Bedtime daily override pattern (issue #113)

Bedtime suffers from the same desync problem school time had (#111): toggling the weekly switch alone does not always reach the child device, because the weekly slot already in progress can carry forward unchanged. The web app addresses this by always pairing the weekly PUT with a per-day override, just like school time but with a different reference encoding.

**Difference vs. school time.** The override payload references the day with the opaque `CAEQxx` day_code (Monday=`CAEQAQ`, …, Sunday=`CAEQBw`), NOT a `[weekday_int, rule_uuid]` tuple. The type code is still `9`.

**Toggle bedtime ON (web app):**
1. `PUT /people/{childId}/timeLimit:update?$httpMethod=PUT` with `[null, childId, [[null,null,null,null], null,null,null, [null, [["487088e7-…bedtime_uuid", 2]]]], null, [1]]`
2. `POST /people/{childId}/timeLimitOverrides:batchCreate` with `[null, childId, [[null,null,9, null,null,null,null,null,null,null,null,null, [2, [start_h,start_m], [end_h,end_m], "CAEQxx"]]], [1]]`

Where `[start_h, …]` and `[end_h, …]` are today's weekly bedtime hours.

**Toggle bedtime OFF (web app):** same as above but weekly state=1 and override action=1.

**Single-day toggle ("Ce soir seulement" / Tonight only dialog):** only step 2 is sent; the weekly PUT is skipped. Picking action 1 or 2 controls whether tonight is suspended or active without changing the weekly policy.

**No DELETE step (write side).** When *writing*, the client posts a new override for the day without deleting the previous one. The web app behaves the same.

**⚠️ Overrides ACCUMULATE — they are not replaced (verified live 2026-06-19).** Contrary to the earlier assumption that the server keeps only the latest override per day_code, the `GET .../timeLimit` response returns **all** historical type-9 overrides, **including several with the same day_code and conflicting actions, in non-chronological list order**. Live example for one day (`CAEQBQ`): action 2, 1, 1, 2 at increasing `item[1]` timestamps. The effective one is the **most recent by `item[1]` (epoch-ms string)** — selecting by list position reads a stale override and makes the switch ignore a fresh "Only today" toggle (the actual #113 regression found on-device).

**Reading the override back (today-effective state).** The same per-day override is echoed in the `GET .../timeLimit` response, so the bedtime switch's "is it on today?" must be read from there — **not** from the weekly revisions, which only describe the weekly policy. In the response (unwrapped `response_data[1]`), the override list lives near the end as items shaped:
```
[override_uuid, ts, 9, '', '', None,None,None, profile_id, None,None,None, [action, [startH,startM], [endH,endM], "CAEQxx"]]
```
- `item[2] == 9` marks a bedtime override; the trailing 4-element list is the payload.
- `payload = [action, [h,m], [h,m], day_code]` — `action` 2=ON / 1=OFF, `day_code` the `CAEQxx` string.
- Resolution rule: start from the weekly revision state, then **among all overrides for today's day_code, the one with the largest `item[1]` timestamp wins** (overrides accumulate — see warning above). An "Only today" OFF override therefore correctly shows the switch OFF even though no enabled window is present, which the `appliedTimeLimits` window-scan heuristic could not detect (issue #113). `async_get_time_limit` parses this and returns `bedtime_enabled_today`; the coordinator prefers it over the `appliedTimeLimits`-derived value.

### School time daily override pattern (issue #111)

**Problem.** Calling `timeLimit:update` to flip the school time weekly switch (`579e5e01-…` ↔ state 1/2) only changes the weekly policy. If the current weekday has no slot in the weekly schedule, the child device sees no change. The official Family Link web app gets around this by creating a **daily override** on top of the weekly policy whenever the user toggles "Today".

**Enable school time now (until 23:59):**
1. `POST /people/{childId}/timeLimitOverrides:batchCreate` with body:
   ```
   [null, childId,
     [[null, null, 9, null, null, null, null, null, null, null, null, null,
       [2, [now_h, now_m], [23, 59], null, [iso_weekday, "579e5e01-…rule_uuid"]]]],
     [1]]
   ```
   `action=2` enables, `iso_weekday` is 1=Monday … 7=Sunday in the child's local time.

**Disable school time now (until 23:59):**
1. (Optional cleanup) `GET /people/{childId}/timeLimit?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME&timeLimitKey.type=SUPERVISED_DEVICES`, scan the override list (entries with type code `9` at index `[2]` and a `[weekday, rule_uuid]` reference at `payload[4]`), and for any matching today's weekday + schooltime rule, send `DELETE /people/{childId}/timeLimitOverride/{uuid}`.
2. Then `POST /people/{childId}/timeLimitOverrides:batchCreate` with the same body as above but `action=1`.

This DELETE → CREATE pattern mirrors what the web app emits when unchecking the "Today" toggle and avoids leaving stacked, conflicting overrides on the same day.
**Reading the school time override back (today-effective state), issue #140.** Exactly as for bedtime above, the daily override is echoed in the `GET .../timeLimit` response and is the only reliable source for "is school time on today?". The shape differs in one decisive way:

```
[override_uuid, ts, 9, '', '', None,None,None, profile_id, None,None,None,
 [action, [startH,startM], [endH,endM], null, [iso_weekday, rule_uuid]]]
```

- Both bedtime and school time overrides use `item[2] == 9`. What tells them apart is the **payload shape**: bedtime ends with a `CAEQxx` **day-code string** at `payload[3]` (4 elements), school time carries a `[iso_weekday, rule_uuid]` **list** at `payload[4]` (5 elements).
- Consequence: a reader that filters on `payload[3].startswith("CAEQ")`, as the bedtime resolver does, can **never** match a school time override. This is why the #113 today-effective fix did not extend to school time and had to be implemented separately (`_parse_schooltime_overrides`).
- Resolution rule is identical: among all overrides matching today's `iso_weekday` **and** the school time `rule_uuid`, the one with the largest `item[1]` timestamp wins. `async_get_time_limit` returns this as `school_time_enabled_today`, and the coordinator prefers it over the `appliedTimeLimits`-derived value.

> **`appliedTimeLimits` answers a different question.** Its window scan sets `schooltime_enabled_today` as soon as a school time window exists for today in the weekly policy. That means *"a school time window is **scheduled** today"*, **not** *"school time is enabled"*. On its own it therefore springs back to ON after a "today only" OFF override, and appears to "turn itself on" at the window's start hour. The integration keeps it under the separate name `school_time_scheduled_today` (exposed as a switch attribute) precisely to keep the two questions apart.


### Day Codes (CAEQ* - for daily limit)
The `day_code` is the id of the weekday's row in the weekly daily-limit block (`timeLimit` `data[1]`). It is the static `CAEQxx` value on every account captured so far, but bedtime slots proved ids can be account-specific (#135, #157), so the client resolves it from the live row first (`schedules.find_daily_limit_slot_id`) and falls back to this table.

The same id is used by two different writes, with different semantics (verified live 2026-09-03):

- **Today's override** (`timeLimitOverrides:batchCreate`, type 8): Google applies only the **most recent** type-8 row, and only when its code is **today's**. A type-8 row posted for another weekday is inert AND supersedes today's row, so the applied quota falls back to the weekly value. Never post a type-8 row for another day.
- **Weekly quota** (`timeLimit:update`, daily-limit block): rewrites the weekday's row in `data[1]`, which is what the app's "weekly limits" screen shows and writes. It does not change today's applied quota while a type-8 row for today is in force.

| Day | Code | ISO weekday |
|---|---|---|
| Monday | `CAEQAQ` | 1 |
| Tuesday | `CAEQAg` | 2 |
| Wednesday | `CAEQAw` | 3 |
| Thursday | `CAEQBA` | 4 |
| Friday | `CAEQBQ` | 5 |
| Saturday | `CAEQBg` | 6 |
| Sunday | `CAEQBw` | 7 |

> ⚠️ **Important**: If you send a day code that doesn't match the current day, the API will create an override for that day instead of the current day, resulting in **no visible change** to the daily limit. Always compute the day code dynamically based on the current date.

---

## 🧱 Data models — observed keys

### 1) `timeLimit` — **Scheduling** (theoretical)
- Contains **time slots** for each day + **revisions** indicating the **global ON/OFF** state of Bedtime & Schooltime.
- **Response structure**: Wrapped format `[[metadata], [real_data]]`
  - Real data is at index `[1]` of the response (call it `data`)
  - `data[0]` = **scheduling block**: `[stateFlag, [<flat list of schedule tuples>], createdMs, updatedMs, 1]`
    - ⚠️ `data[0][0]` is the **integer** global stateFlag (`2`=ON / `1`=OFF), **not** a nested list — do **not** guard on `isinstance(data[0][0], list)`.
    - `data[0][1]` is **one flat list** holding **both** Bedtime (`CAEQ*`) **and** School time (`CAMQ*`) window tuples, intermixed. Split them by the code prefix, not by position.
  - `data[1]` = **daily-limit (minutes) config**: `[[stateFlag, [6,0], [<weekly rows>], createdMs, updatedMs]]`. Each weekly row is `[slot_id, day, stateFlag, minutes, createdMs, updatedMs]` and carries **minutes**, **not** `CAMQ*` time windows — school time windows are **not** here (a previous implementation read `data[1][0][2]` for school time and always found nothing). These rows are the values of the app's "weekly limits" screen and of the `number.<child>_<weekday>_limit` entities; `updatedMs` moves when the app or `timeLimit:update` rewrites a day.
  - Near the end: Revisions (exactly 4 elements: `[policyId, type_flag, state_flag, [sec, nanos]]`), found by searching backwards from the last element
  - Last element (`data[-1]`) on current responses: downtime settings, `[[flag, setting], ...]` (1.4)
- Two families of window tuples, both inside `data[0][1]`:
  - **Bedtime**: **`CAEQ*`** entries (per day)
  - **Schooltime**: **`CAMQ*`** entries (per day)

#### 1.1. `CAEQ*` tuples (Bedtime / Downtime)
```
["CAEQAQ"|"CAEQAg"|..., day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `day`: 1..7 (Monday..Sunday)
- `stateFlag`: **2 = ON**, **1 = OFF** (for this day)
- `start/end`: local hours (24h)
- `policyId`: internal identifier (e.g. `487088e7-...`) — useful for cross-referencing with "revisions"

#### 1.2. `CAMQ*` tuples (Schooltime)
```
["CAMQAS..."|..., day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- Same semantics as `CAEQ*`, for the **Schooltime** domain.

#### 1.3. "Revisions" block (global ON/OFF states)
At the end of response, a block of tuples indicates the global state of switches:
```
[ policyId, type, state, [sec, nanos] ]
```
- `type`: **1 = Bedtime**, **2 = Schooltime**
- `state`: **2 = ON**, **1 = OFF**
- `policyId`: corresponds to the `policyId` seen in `CAEQ*/CAMQ*` tuples

> The **very first integer** of the 1st large block **often** reflects the global Bedtime state (`2` when ON, `1` when OFF). Don't rely on it alone: use **revisions** as the source of truth.

#### 1.4. Downtime settings (last element)
The last element of `data` is a list of `[flag, setting]` pairs, e.g. `[[1, 1], [0, 2]]`, after the revisions:
```
[..., [<revisions>], null, [[1, 1], [0, 2]]]
```
- Setting **1** = "Allow apps with unlimited time during downtime": flag **1 = allowed**, **0 = blocked**. Per child, applies to every device. Verified on a live account 2026-10-17 by toggling it in the Family Link app and reading `timeLimit` back.
- Setting **2** = the same choice for school time, same flags. Reported in #298, written both ways and read back on a live account 2026-12-29 (setting 1 unchanged). An account that never set it lists no pair 2.
- Locate the pair by its setting number, not by position, and treat a missing or malformed list as unknown.

---

### 2) `appliedTimeLimits` — **Applied state today (per device)**
- Each **device** appears in a **block**. Inside, we find:
  - **Daily limit (minutes)** as a **`CAEQBg`** tuple with a **minutes value**.
  - **Bedtime** (window) via **`CAEQBg`** tuple but **with hours `[start],[end]`** (yes, same root key, different content).
  - **Schooltime** via a **`CAMQ*`** tuple (e.g. `CAMQBi...`) with **hours** and `stateFlag`.
  - **Lock state & Bonus override** at position `[0]` of each device block
  - **Used time** at position `[20]` (milliseconds as string)
  - **Aggregates** "allowed / consumed" for the day (often two close integers, sometimes `0` if OFF).

#### 2.1. Daily limit (per device & per day)
```
["CAEQBg", day, stateFlag, minutes, createdEpochMs, updatedEpochMs]
```
- `stateFlag`: **2 = ON**, **1 = OFF**
- `minutes`: daily quota (e.g. `120` for 2h)
- **ON** if `stateFlag == 2` **AND** `minutes > 0`

#### 2.2. Bedtime (applied window this day, per device)
```
["CAEQBg", day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `stateFlag`: **2 = ON**, **1 = OFF**
- Hours in the tuple. Crosses midnight if `end < start`.

#### 2.3. Schooltime (applied window this day, per device)
```
["CAMQBi...", day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `stateFlag`: **2 = ON**, **1 = OFF**

#### 2.3.1. UUID-keyed window rows (issues #74, #151)
Some accounts return window rows keyed by a per-slot UUID instead of a `CAEQ*`/`CAMQ*` code, for bedtime and school time alike:
```
["8bc2de13-ee37-4005-8799-8187439db320", day, stateFlag, [21,30], [8,0], createdEpochMs, updatedEpochMs, policyId]
```
The key carries no type information, and the two rows appear in **no guaranteed order**. Classifying by list position ("first row = bedtime") swapped the two windows whenever the school time row came first (#151).

#### 2.3.2. Typed window section (captured live 2026-08-25)
Each device block ends with a list of triples that restates today's window rows **with their type**:
```
[[["CAEQAg", 2, 2, [3,0], [8,0], createdMs, updatedMs, policyId], 4, 1],
 [["CAMQAiIk...", 2, 2, [8,0], [15,0], createdMs, updatedMs, policyId], 4, 2]]
```
- last element: **1 = bedtime, 2 = school time** (same codes as the `timeLimit` revisions)
- middle element: `4`, meaning not established
- first element: the same row as the flat one earlier in the block (same key), so the key is enough to join them

The parser classifies each window row in this order: typed section by key, then `policyId` at `[7]` matched against the revision ids and the known constants (`487088e7-...` = bedtime, `579e5e01-...` = school time), then the `CAEQ`/`CAMQ` prefix, and only as a last resort the hours (a window crossing midnight or starting at 18:00 or later is treated as bedtime). The prefix sits below the policy id on purpose: it encodes the slot's rule type, not the policy the slot belongs to.

#### 2.3.3. Accounts on the newer downtime model (issue #151, confirmed by debug log 2026-08-26)
On these accounts:
- policy ids are **account-specific** (`a501...` bedtime, `a120...` school time in the report), not the constants above; always prefer the ids from the `timeLimit` revisions
- **bedtime slots are keyed `CAMQ...`** (school time slot format, embedded slot UUID) but carry the **bedtime** policy id at `[7]`; there can be several per day
- school time slots may be keyed by a **bare UUID**
- the same shapes appear in `timeLimit` (`data[0][1]`), so its rows are classified the same way (policy id first, prefix second); a prefix-only split reports "bedtime 0 schedules, school 14 schedules"
- bedtime "today" overrides keep the bedtime shape, `[action, [h,m], [h,m], slot_id]`, with the id of the account's own bedtime slot of that day in place of the fixed day code. Seen in the raw answer published in #151: four overrides written by the official app on a `CAMQ...` account read `[2, [12,30], [8,30], "CAMQA..."]`. The write side (`enable_bedtime` / `disable_bedtime` / `set_bedtime scope=today`) posts the same shape; it is replayed in the tests for a `CAMQ...` id and for a bare UUID, and not yet confirmed live on a bare UUID account (#288)
- an override in the school time shape, `[action, [h,m], [h,m], null, [weekday, rule_uuid]]`, that names the bedtime policy is still read as a bedtime override; none was seen on a real account

#### 2.4. Lock state & Bonus override (position [0] of device block)
Position `[0]` of each device block contains either:
- **Lock state**: `[null, null, action_code, device_id]`
  - `action_code`: **1 = LOCKED**, **4 = UNLOCKED**
- **Bonus override**: `[override_id, timestamp, 10, device_id, ..., [[bonus_seconds]]]`
  - Type **10** indicates time bonus (Android); type **6** is the ChromeOS variant with milliseconds at `[10]` as `["<ms>"]` (issue #141)
  - Bonus seconds at position `[0][13][0][0]` (string format: e.g., `"1800"` for 30 minutes)
  - **IMPORTANT**: Bonus **replaces** normal daily limit time (doesn't add to it)
  - When bonus active: `remaining_time = bonus_minutes` (ignoring daily_limit - used_time)
  - `override_id` is a UUID used to cancel the bonus via DELETE endpoint

#### 2.5. Used time (position [20])
- Position `[20]` contains used time in **milliseconds** as a **string**
- Example: `"3600000"` = 60 minutes = 1 hour
- Convert: `used_minutes = int(device_data[20]) // 60000`

#### 2.6. Daily limit activation rules
Daily limit is considered **active** if ALL conditions are met:
1. Tuple day matches **current day of week** (1=Monday, 7=Sunday)
2. Tuple appears at **index < 10** (active position, not historical config)
3. `stateFlag == 2` (enabled)

> **Note**: `appliedTimeLimits` may summarize several **policies** but doesn't guarantee a perfect "flatten". Rely on the **current day** and present tuples for **ON/OFF detection**.

---

## 🧭 Indexing (critical positions)

### Time window tuples (bedtime/schooltime)
```
[ key, day(1), stateFlag(2), start(3), end(4), createdMs(5), updatedMs(6), policyId(7) ]
```
- `stateFlag ∈ {1,2}`
- `start/end`: 2-tuples `[hh,mm]`

### Daily limit (minutes)
```
[ "CAEQBg", day(1), stateFlag(2), minutes(3), createdMs(4), updatedMs(5) ]
```

### Revisions (timeLimit, end of response)
```
[ policyId(0), type(1), state(2), [sec(3).0, nanos(3).1] ]
```

> In some dumps, additional fields precede/follow (null, zeros, timestamps) — **never index absolutely** on the entire line, but **locate the root key** (`"CAEQ..."`/`"CAMQ..."`) then parse **relatively**.

---

## ✅ Scenario matrix (verified)

| Scenario | Bedtime (global) | Schooltime (global) | Daily limit |
|---|---:|---:|---:|
| 1. Bedtime ON, School ON, Daily ON | `timeLimit: revisions → type=1, state=2` | `revisions → type=2, state=2` | `appliedTimeLimits: ["CAEQBg", d, 2, minutes>0]` |
| 2. Bedtime OFF, School ON, Daily ON | `revisions → type=1, state=1` | `revisions → type=2, state=2` | same (ON) |
| 3. Bedtime OFF, School OFF, Daily ON | `revisions → type=1, state=1` | `revisions → type=2, state=1` | same (ON) |
| 4. Daily OFF (per device) | (as previous) | (as previous) | `appliedTimeLimits: ["CAEQBg", d, 1, minutes]` **or** day aggregates at `0` |

> **Note**: the **scheduling** (the `CAEQ*/CAMQ*` tuples in `timeLimit`) remains **present** even if the **global switch** is OFF. It's the **global state** (revisions) that arbitrates application.

---

## 🧪 Parsing — Recommended algorithm (pseudo-code)

```python
def parse_time_limit(payload):
	# 1) Extract Bedtime (CAEQ*) and Schooltime (CAMQ*) scheduling
	bedtime = extract_schedules(payload, key_prefix="CAEQ")
	school  = extract_schedules(payload, key_prefix="CAMQ")

	# 2) Read global ON/OFF state via revisions (source of truth)
	globals = extract_revisions(payload)  # { bedtime: on/off, school: on/off }

	return {
		"bedtime_schedules": bedtime,   # [{day,start,end,policyId,stateFlag}]
		"schooltime_schedules": school, # same
		"global": globals               # {"bedtime": True/False, "schooltime": True/False}
	}

def parse_applied_time_limits(payload, today_day):
	devices = []
	for dev in iterate_devices(payload):
		daily = find_tuple(dev, key="CAEQBg", day=today_day, form="minutes")
		bed   = find_tuple(dev, key="CAEQBg", day=today_day, form="window")
		school= find_tuple(dev, key_prefix="CAMQ", day=today_day, form="window")

		devices.append({
			"device_id": extract_device_id(dev),
			"daily_limit_on": daily and daily.stateFlag == 2 and daily.minutes > 0,
			"daily_limit_minutes": daily.minutes if daily else 0,
			"bedtime_on": bed and bed.stateFlag == 2,
			"bedtime_window": bed and (bed.start, bed.end),
			"schooltime_on": school and school.stateFlag == 2,
			"schooltime_window": school and (school.start, school.end),
			"allowed_used_ms": extract_aggregates(dev)  # optional
		})
	return devices
```

**Interpretation rules**:
- `stateFlag == 2` → **ON**, `1` → **OFF** (valid for all tuple families).
- `minutes > 0` required to consider the **daily limit** active.
- **Hours** are local (Europe/Paris if user context; beware of DST).
- Windows `start > end` **cross midnight** (e.g. 20:30 → 07:30).

---

## 🧩 Aggregated fields (appliedTimeLimits)
In each device block, two integers (often contiguous) represent the **allowed/consumed** for the day (ms). They can be `0` if the limit is **OFF** even if a minute value exists in the tuple.

---

## 👨‍👩‍👧‍👦 Family Members (`families/mine/members`)

Returns the list of all family members (parents and supervised children).

### Response structure
```json
{
  "members": [
    {
      "userId": "123456789",
      "profile": {
        "displayName": "Child Name",
        "photoUrl": "https://..."
      },
      "memberSupervisionInfo": {
        "isSupervisedMember": true
      }
    }
  ]
}
```

### Key fields
- `userId`: Unique identifier for the family member (used as `childId` in other endpoints)
- `profile.displayName`: Display name
- `memberSupervisionInfo.isSupervisedMember`: Boolean indicating if this is a supervised child

---

## 📍 Location (`families/mine/location/{childId}`)

Returns the GPS location of a supervised child, along with battery information.

### Query parameters
- `locationRefreshMode`: `REFRESH` (forces fresh location, uses battery) or `DO_NOT_REFRESH` (cached)
- `supportedConsents`: `SUPERVISED_LOCATION_SHARING`

### Response structure (protobuf-like array)
```
[
    [null, "timestamp_ms"],                    // Metadata
    [
        "childId",                              // [0] Child account ID
        1,                                      // [1] Status
        [                                       // [2] Location data array
            [latitude, longitude],              // [0] Coordinates
            "timestamp_ms",                     // [1] Location timestamp
            "accuracy_meters",                  // [2] GPS accuracy
            "unknown",                          // [3] Unknown (e.g., "300000")
            null,                               // [4] null or place info
            "address_string",                   // [5] Full address
            "source_device_id",                 // [6] Device ID providing location
            null,                               // [7] null
            [battery_level, battery_state]      // [8] Battery info
        ],
        null,
        1
    ]
]
```

### Battery info (index [8])
- Position `[0]`: Battery level percentage (integer, e.g., `42`)
- Position `[1]`: Battery state (integer, suspected: `1`=not charging, `2`=charging — **not confirmed**)

### Key fields
| Index | Field | Type | Description |
|-------|-------|------|-------------|
| `[2][0]` | coordinates | `[lat, lng]` | GPS coordinates |
| `[2][1]` | timestamp | string | Milliseconds since epoch |
| `[2][2]` | accuracy | string | GPS accuracy in meters |
| `[2][5]` | address | string | Full address (may be null) |
| `[2][6]` | source_device_id | string | Device providing location |
| `[2][8][0]` | battery_level | int | Battery percentage (0-100) |
| `[2][8][1]` | battery_state | int | Charging state (unconfirmed) |

### Important notes
- Battery data corresponds to the **device selected for location tracking** in Family Link app
- In Family Link app, users can choose which device provides location ("Change device" screen) or let Family Link choose automatically
- Battery level is **not available per-device** — only for the location source device

---

## 🧷 Apps & Usage (`appsandusage`)

### Response structure
The endpoint returns three main sections:
1. **`apps`**: List of installed applications
2. **`deviceInfo`**: List of supervised devices
3. **`appUsageSessions`**: Daily screen time per app

### Apps list
- **App list** (package, label, icon, devices). Example item:
```
[ packageName, appName, iconUrl, [], installedEpochMs, null, 0, 1, null, null, deviceCount, [deviceIds...], stateFlag ]
```
- `stateFlag` (at end): per-app status on supervision side (observed 1/2).
- `supervisionSetting.hidden`: Boolean indicating if app is blocked

### Device info
- Contains device metadata: `deviceId`, `displayInfo.friendlyName`, `displayInfo.model`, `displayInfo.lastActivityTimeMillis`
- `capabilityInfo.capabilities`: Array of device capabilities

### App usage sessions
Each session represents daily usage for one app:
```json
{
  "date": {
    "year": 2025,
    "month": 1,
    "day": 17
  },
  "usage": "1809.5s",
  "deviceMudId": "aannnpp...",
  "modeType": "unknownMode",
  "appId": {
    "androidAppPackageName": "com.example.app"
  }
}
```
- `usage`: Format `"XXX.Xs"` where XXX is seconds (can have decimals)
- Parse: `float(usage.replace("s", ""))` to get seconds
- Sum all sessions for a given date to get total daily screen time
- `deviceMudId`: the device the session happened on. Same value as
  `deviceInfo[].deviceId`, so sessions can be grouped per device. Verified live
  on 2026-09-22 against an account with two supervised devices (one phone, one
  tablet): present on all 601 sessions returned, no session without it. This is
  what makes per-device screen time possible (PR #174).
- `modeType`: observed as `"unknownMode"` on every session of that account.
  Meaning unknown, not used anywhere.
- Note that a session is per (app, device, day): the same app used on two
  devices yields two sessions for the same date, so summing per app requires
  merging them.

---

## ⏱️ Per-App Time Limits (`apps:updateRestrictions`)

### Endpoint
`POST /kidsmanagement/v1/people/{childId}/apps:updateRestrictions`

### Payload Format
```
[childId, [[[packageName], null, [minutes, enabled_flag]]]]
```

### Parameters
| Position | Field | Type | Description |
|----------|-------|------|-------------|
| `[0]` | childId | string | Child's user ID |
| `[1][0][0][0]` | packageName | string | Android package name |
| `[1][0][1]` | (reserved) | null | Always null for time limits |
| `[1][0][2][0]` | minutes | int | Daily limit in minutes (0-1440) |
| `[1][0][2][1]` | enabled_flag | int | 1 = enabled, 0 = disabled |

### App Restriction States

Google Family Link supports 4 distinct states for per-app restrictions:

| State | Payload | Description |
|-------|---------|-------------|
| **Blocked** | `[childId, [[[packageName], [1]]]]` | App completely unavailable |
| **App limit off** | `[childId, [[[packageName]]]]` | App follows device daily limits |
| **Set limit** | `[childId, [[[packageName], null, [minutes, 1]]]]` | App has its own time restriction |
| **Unlimited time** | `[childId, [[[packageName], null, null, [1]]]]` | App ignores device limits entirely |

### Examples

**Set 60 minutes daily limit for TikTok:**
```json
["116774149781348048793", [[["com.zhiliaoapp.musically"], null, [60, 1]]]]
```

**Set limit to 0 minutes (completely blocked for today):**
```json
["116774149781348048793", [[["com.zhiliaoapp.musically"], null, [0, 1]]]]
```

**Disable app limit (app follows device limits):**
```json
["116774149781348048793", [[["com.zhiliaoapp.musically"]]]]
```

**Set app to unlimited time (ignores device limits):**
```json
["116774149781348048793", [[["com.zhiliaoapp.musically"], null, null, [1]]]]
```

### Response
```json
[[null, "1767881631499"]]
```
Returns a transaction ID/timestamp on success.

### Notes
- This endpoint is the same as block/unblock app but with different payload structure
- Setting a limit on an app without an existing limit will create the limit
- `minutes: 0` with `enabled_flag: 1` means **0 minutes allowed** (completely blocked for today)
- To **disable** the app limit (app follows device limits), use `[childId, [[[packageName]]]]` without the time limit array
- To set **unlimited time** (app ignores device limits), use `[childId, [[[packageName], null, null, [1]]]]` — the `[1]` flag at position 3 enables unlimited mode
- The limit is **per-app, per-child** (not per-device)
- Updated limits are reflected in `sensor.<child>_apps_with_time_limits`

---

## 📣 Notifications (`notificationElements`)
- E.g. "New app installed" with **timestamp** (`["1763148569", 431000000]`) and **links** to the concerned app (`/member/{childId}/app/{package}`).
- `clientCapabilities=CAPABILITY_TIMEZONE` + `userTimeZone=Europe/Paris` recommended for local timestamps.

---

## 🖼️ Family photos (`familyMembersPhotos`)
- Response: `[ personId, null, photoUrl, origin, familyId, optionalColor ]`
- `supportedPhotoOrigins=`: `GOOGLE_PROFILE`, `FAMILY_MEMBERS_PHOTO`, `DEFAULT_SILHOUETTE`, `CHILD_DEFAULT_AVATAR`, `UNKNOWN_PHOTO_ORIGIN`.

---

## ❗ Key points & client best practices

- **Don't hardcode indexes** on the entire line: _match the root key_ (`"CAEQ..."` / `"CAMQ..."`) then interpret **relatively**.
- **Tolerance to `null`/missing fields**: provide `get()`/`try` on positions.
- **Hours**: always **normalize** `[hh,mm]` (0–23 / 0–59); handle **midnight** (`end < start`).
- **Timezones & DST**: convert epoch ms → local `datetime`; prefer timezone-aware utilities.
- **Secrets**: never log auth/key headers; mask in diagnostics.
- **Rate limiting**: bounded retries (429/5xx) + backoff + jitter; 401/403 → reauth/config.
- **Bonus time behavior**: Bonus **replaces** normal daily limit (doesn't add). Calculate: `remaining = bonus_minutes if bonus > 0 else max(0, daily_limit - used)`
- **Daily limit detection**: Only active if tuple day matches current weekday AND tuple index < 10 AND stateFlag == 2
- **timeLimit response**: Always unwrap from `response[1]` (real data), `response[0]` is metadata
- **Revisions identification**: Exactly 4 elements `[uuid, type_flag, state_flag, timestamp]`, filter by length to avoid confusion with schedules (7+ elements)
- **Policy UUIDs**: Hardcoded per policy type (bedtime, schooltime), same across all accounts
- **Device control**: Use action codes (1=LOCK, 4=UNLOCK) not boolean values
- **Set daily limit day code**: the type-8 override **must carry today's code**. Google applies only the most recent type-8 row overall, and only when its code is today's: a row posted for another weekday is inert and cancels today's (live 2026-09-03, applied limit fell from 300 back to the weekly 360 the moment a Friday row was posted on a Thursday). Another weekday's quota goes through the weekly write (`timeLimit:update`, see the endpoint table and Day Codes).
- **Set daily limit slot id comes from the live schedule** (issue #157): the code above is the id of today's row in the daily-limit block of `GET .../timeLimit` (`data[1][0][2]`, rows `[slot_id, day, stateFlag, minutes, createdMs, updatedMs]`). Every capture so far (legacy accounts, the newer downtime model of #151, and #157) shows the static `CAEQxx` there, but bedtime slots already proved ids can differ per account (#135), so the client resolves the id from the live row first (`schedules.find_daily_limit_slot_id`) and falls back to the static code. The write is then read back from `appliedTimeLimits` after 3 s and 8 s, as for time bonuses (#141), because Google answers HTTP 200 even for an inert override.
- **Daily-limit override echoed in `timeLimit`** (#157 capture): the effective daily limit set through `timeLimitOverrides:batchCreate` is stored as a type-8 row in the override block `data[2]`, shaped `[override_uuid, createdMs, 8, device_token, "", null, null, null, account_id, null, null, [2, minutes, "CAEQxx"]]`, one per day it was posted for, while `data[1]` keeps the recurring value. In `appliedTimeLimits` the device block carries both: the effective row near the front (index < 10) and the recurring copy further down; the parser must let the effective row win. The 2026-09-03 capture also shows tomorrow's weekly row in that block (`["CAEQBQ", 5, 2, 255, …]` on a Thursday).
- **Weekday quota model in the client** (`schedules.daily_limit_week`): the value of each weekday is its weekly row; today's value is the latest type-8 row when it carries today's code, the weekly row otherwise; the other type-8 rows are reported (`override_minutes`) but not applied. Writing a weekday = the weekly row; writing today = the weekly row plus today's override so the change applies at once.

---

## 🧪 Tests (recommended)
- **Fixtures** - Basic scenarios:
  1. Bedtime ON + School ON + Daily ON
  2. Bedtime OFF + School ON + Daily ON
  3. Bedtime OFF + School OFF + Daily ON
  4. Daily OFF (per device), with comparison between 2 devices
- **Fixtures** - Advanced scenarios:
  5. Device locked (action_code = 1)
  6. Device unlocked (action_code = 4)
  7. Time bonus active (type 10, with bonus_seconds)
  8. Time bonus + daily limit (verify bonus replaces, not adds)
  9. Daily limit tuple at index > 10 (should be ignored as historical)
  10. Daily limit tuple for different day (should be ignored)
- **Asserts** - Basic:
  - `daily_limit_on`, `daily_limit_minutes` correct per device/day.
  - `bedtime_on`, `schooltime_on` + windows `[start,end]`.
  - Mapping `revisions` (type=1/2 → state=2/1).
- **Asserts** - Advanced:
  - Lock state detection from position [0][2]
  - Bonus override parsing from position [0][13][0][0]
  - Used time parsing from position [20]
  - Bonus replaces behavior: `remaining = bonus` (not `daily_limit - used + bonus`)
  - Daily limit activation: only if day==current AND index<10 AND state==2
  - timeLimit unwrapping: data at response[1]
  - Revision filtering: exactly 4 elements

---

## 📝 Quick glossary
- **CAEQ***: Bedtime or Daily family (depending on payload: minutes vs window).
- **CAMQ***: Schooltime family.
- **stateFlag**: 2=ON, 1=OFF.
- **policyId**: rule identifier (link with revisions).

---

## ❓ Known gaps / Openings
- **Exhaustive capability list**: not public; document **as you use**.
- **Complete proto schema**: not available; remain defensive on parsing side.
- **Position [19] in appliedTimeLimits**: May contain bonus-related data or remaining time, needs further investigation.
- **Other override types**: Only types 1, 4, 8, 10 documented. Other types may exist.
- **Bedtime/Schooltime schedule updates**: Write endpoints for updating schedules (not just ON/OFF) not yet documented.
- **Daily limit per-device enable/disable**: Currently only global ON/OFF documented, per-device toggle may exist.
- **App blocking granularity**: Whitelist/blacklist modes not fully explored. Per-app time limits now documented (see section above).

---

*Last update: generated from analysis of concrete dumps and Family Link UI. PRs welcome if you observe variants.*
