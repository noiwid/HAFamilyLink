# Changelog

All notable changes to the Google Family Link Integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added
- **Sensors for the sensitive device settings**: whether the child may change the date & time, add or remove users, install from unknown sources or use the developer options.
- **A switch per child for the apps with unlimited time during school time** (`switch.<child>_unlimited_apps_during_school_time`), separate from the downtime one (#298, thanks to @tintintin1980 for finding the setting).
- **An icon for the auth add-on** in the Home Assistant app store (#299).

### Changed
- **The setup form names the authentication source in the language of Home Assistant** (detected server, local file, manual server), in the seven languages of the integration. Polish wording from @siwybug (#282).

### Fixed
- **Two icons that showed as an empty spot**: the screen time of a device and the device switch during a bonus used an icon that Material Design Icons does not have.

## [2.11.0] - 2026-12-19

### Added
- **Polish labels in the editor of the dashboard cards** (#282, thanks to @siwybug). The auth add-on 1.9.8 also has its sign-in page and its options in Polish.

### Changed
- **Faster start.** The entities were added with a request to refresh first, which ran a second full round of Google requests right after the one that had already filled them. Measured on a Home Assistant start: the integration is ready in 19 s instead of 30 s (17 s with the faster refresh below), and a reload of the integration takes about 2 s less.
- **Faster refresh.** A child's reads that need nothing from one another (apps and usage, rules, location, contacts, batteries, websites, Google Play) now go out together instead of one after the other. Measured: a refresh takes about 1 s instead of 2 to 2.5 s, a reload of the integration 1.2 to 1.6 s instead of about 3 s. A read still falls back to its last known value on its own, and an expired session stops the reads still running before the session is renewed.
- **A start that no longer waits for Google** (#289, thanks to @theSiegs). The data of the last good refresh is saved, at most every 6 hours and when Home Assistant stops. The next start creates the entities from it, unavailable, and reads Google in the background. Until Google has answered, nothing is shown as current, tamper protection does not act and an action waits up to 30 s, then fails. A lock state read before the stop is never shown: the device switch stays unavailable until Google is read. The gain is the time Google takes to answer: 4 s on the test installation (13.6 s instead of 17.6 s, the rest is Home Assistant setting up its own platforms), 27 s reported by the author (9 s instead of 36 s). The saved file holds no e-mail, no profile picture and no position, and is deleted with the integration. With several children, three are read at a time.
- **Auth add-on images**: each architecture is built on a runner of its own (the arm64 build crashed now and then under emulation) and Playwright is pinned to 1.65.2, the version of the published add-on. No new add-on version.
- **A lock placed from Home Assistant holds over the night** (tamper protection). It expired at midnight, which left the device unprotected until the morning; it now holds until 7:00, or until Home Assistant lifts it. An unlock still expires at midnight.
- **A lock is never given up** (tamper protection). One placed from Home Assistant and undone without Google naming an unlock was dropped after 3 tries; it is now retried every 5 minutes, like the other locks.
- **`get_sites` marks the blocked entries a list sync added** (#292, thanks to @theSiegs).
- A device Google no longer lists can be deleted from its device page (#291, thanks to @theSiegs).

### Fixed
- **Writes refused with an HTML 404 page since mid-December** (#287, thanks to @bedar89; #288). Google is retiring, account by account, the `POST` with `$httpMethod=PUT` or `DELETE` in the address. Weekly bedtime, weekly school time, the school time day switch, the end of a bonus and the removal of an unlock or school time override now use the real `PUT` and `DELETE`.
- **Today-only bedtime on accounts with their own slot ids** (#288). The override named the weekday with a fixed code that those accounts ignore; it now uses the id of the account's own bedtime slot, as the official app does on an account with `CAMQ...` slot ids (#151). Not confirmed live yet on an account with plain UUID slot ids.
- **Tamper protection: unlocks on both sides of midnight add up.** The "lock bypassed" notification counted per calendar day: an unlock at 23:50 and one at 00:10 were both countered, with no notification. The count now runs until 7:00, like a night lock.
- **Tamper protection: the per-child switch survives a crash.** Its state was only kept in Home Assistant's restore data, written every 15 minutes; it is now written when the switch is set.
- **A device whose limits Google has not answered for 15 minutes is unknown instead of usable.** Once the last values had expired, an unlocked device read usable in the middle of a bedtime. Its switch now reads unknown and can still lock it; a locked device keeps its lock.
- **Screen time by device during a Google error.** `by_device` lost the device names and the devices at 0 min for one refresh.
- **The children's names are shortened in the log** (`M***`), alone or inside a device name: logs are often pasted in public issues. Entity ids are left as they are.
- **A device Google no longer lists is shown as such.** Google drops a device that has been offline for about 30 days and refuses every command to it. Its lock switch, bonus buttons and ring button are now unavailable instead of failing, and the card says why instead of asking to choose a phone or tablet.
- **A device that appears after the start is added on its own.** A device back online after weeks, or missed because Google failed while Home Assistant was starting, needed a manual reload of the integration.
- No more warning at every refresh for a child without a location device (#290, thanks to @theSiegs).

## [2.10.1] - 2026-12-06

### Changed
- **A bedtime start of 00:00 now means midnight at the end of that day.** Google's bedtime of a day starts on that day, so 00:00 on Saturday covered the night of Friday to Saturday; a start of 00:00 set from Home Assistant (time entity, `set_bedtime` action in both scopes, card) is now saved as 23:59 the same day, so "Saturday, midnight" covers the night of Saturday to Sunday. An end of 00:00, school time and the hours already set in Family Link are unchanged.
- **The persistent notifications of the integration follow the language of Home Assistant** (en, fr, de, es, nl, pl, he): the lock bypass notification and the one asking to sign in again were English only.

### Fixed
- **The `set_bedtime` action works from the action form of Home Assistant.** The time pickers of the form send seconds (21:00:00), which the action refused; seconds are now dropped, as `set_school_time` already did.
- **Strict mode no longer lets bedtime go after 3 unlocks.** An unlock from the Family Link app during bedtime, school time or a reached daily limit is now deleted, so the device falls back under Google's schedule with no lock to lift in the morning; the device is locked only when the delete fails. Each new unlock is a new correction, and one that resists is retried every 5 minutes instead of being given up. From the 2nd unlock of the day on a device, a persistent notification names the device, the number of unlocks, and the time of the last one. It does not name who unlocked: the account Google gives was the child's for an unlock a parent made in a live test, so it stays in the log and in the `created_by` field of the event, marked as unverified. A device unlocked from Home Assistant before bedtime or school time started (an automation in the morning) is no longer left free for the rest of the day: only an unlock from Home Assistant during the restriction gives time.

## [2.10.0] - 2026-12-03

### Added
- **Entity and action names in the language of Home Assistant** (#271, thanks to @eWuPi). Entities use translation keys, so their names follow the Home Assistant language (English, French, German, Spanish, Polish, Dutch, Hebrew), with English as the fallback; the actions' fields are translated too. Entity ids stay the ones of before, on a new install too and whatever the language (`sensor.<child>_daily_screen_time`, `button.<device>_15min`); only the names shown are translated. History and statistics are unchanged, and an entity you renamed keeps your name. The tamper protection switch is named "Tamper protection" in every language.
- **A `reset_bonus` action** (#273, thanks to @theSiegs). It ends every bonus of the day on a device, like the Reset Bonus button, so an automation can take a bonus back (at bedtime, say). Same targeting as `add_time_bonus`; a device without a bonus is a no-op. Its name and fields are translated like the other actions. The button and the action share one method.

### Fixed
- **No more "Deprecated use of the Supervisor API token" repair.** The add-on lookup called the Supervisor API directly with `SUPERVISOR_TOKEN`, which Home Assistant flags and which stops working in 2027.6. It now goes through Home Assistant's own Supervisor client (`hassio.get_supervisor_client`); Home Assistant versions without that client keep the old lookup.

## [2.9.3] - 2026-11-26

### Added
- **Family Link card: extra time for today only** (#246). Opened on today, the day settings had no way to give more time for today: the daily limit field wrote the weekly quota of that weekday, for every device of the child, and it stayed the next weeks. With the daily limit on, the dialog now has "Only today, on this device", on by default: the new value is today's override of the card's device (the `familylink.set_daily_limit` action) and the weekly schedule is left alone. Switched off, the weekly quota is written as before.
- **Family Link card: the week starts on the user's first day** (#267). The week strip followed Monday to Sunday everywhere; it now starts on the first day of the week set in the user's Home Assistant profile, or on the first day of their language (Sunday in the United States, Saturday in Egypt).
- **The apps paused with `pause_app` are listed** (#256, thanks to @theSiegs). `sensor.<child>_apps_with_time_limits` gets a `paused_apps` attribute: each app paused this way, whether the pause is still intact, and the setting `resume_app` puts back. A pause right after a resume no longer saves the 1-minute pause as the setting to come back to.

### Changed
- **Family Link card: a bonus button shows that it worked.** Google takes a few seconds to confirm a bonus, and nothing moved meanwhile. The tapped button now waits (greyed, pulsing), the phone vibrates in the companion app, and a toast says "15 min bonus added", "Bonus cancelled" or the error. Tooltips no longer show on touch screens, where they stayed after a tap.

### Fixed
- **Family Link card: the week strip showed today's limit of the first device on every device's card** (#246): with different limits today, both cards read the same value. It now shows today's limit of the card's own device.
- **A read that keeps failing no longer passes for fresh.** Each read of the day (time rules, applied limits, screen time) keeps its own age: when one fails for more than 15 minutes while the others succeed, its values of the day are dropped instead of being served as current. A 401 is logged without Google's response headers.
- **Tamper protection cancelled a bonus just given from Home Assistant** when it was given while a reset was running: the end of the reset dropped the protection of the new bonus too, which then looked added from Family Link and was cancelled with a notification naming the parent. The reset now keeps a bonus granted meanwhile.
- **Family Link card: Reset could not cancel a bonus** until the reset button had been pressed once: the card took the button's "unknown" state (never pressed) for "unavailable".
- **The tamper protection switch of each child came back from a restart with the option's state**: with two children, one protected and the other not, both ended in the same state. Each child now keeps its own state while the option is unchanged; a change made in the options screen still applies to every child.
- **Locking or unlocking a device with an expired session said "Failed to lock"**: it now says the session expired.
- **A daily limit write that failed on an expired session or a network error kept the new quota as tamper protection's reference**, which then pushed it at the next refresh. The previous reference is put back, as when Google refuses the write.
- **Tamper protection could put the old bedtime hours back while Home Assistant was writing new ones** (bedtime time entities and the set_bedtime action): it now waits for the write to end.
- **After an outage, or at the first refresh of the day, a failed read could show yesterday's values as today's** (bedtime or school time on today, screen time, time used per device): these now fall back only on data read today, less than 15 minutes ago. Devices, lock states, position and batteries keep their last values as before.
- **A 503 on the family members read was logged as an error at every refresh**, its prefix written twice: it is now one warning per wave, like the other reads. Failed reads also name the error type, which tells a changed Google answer from an outage.
- **Error messages of a timeout ended on an empty colon**: they now name the timeout.

## [2.9.2] - 2026-11-19

### Fixed
- **The integration settings of the Family Link card open for any card.** A card built on entities outside the entity registry (a demo, template entities) did not open the second screen: it now opens with the default values, and saving shows why it cannot be saved. Its labels follow the card's language instead of Home Assistant's.

## [2.9.1] - 2026-11-19

### Added
- **Dutch** for the integration and the dashboard cards (#258, thanks to @mmmmmarco).
- **The integration settings in the Family Link card.** For an administrator, "Configure the integration" in the card's settings opens a dialog with the tamper protection rules, the lock that keeps the always allowed apps reachable and location tracking, worded as in Home Assistant's options screen. The server checks the administrator; the users allowed to control Family Link stay in Home Assistant's options screen. Strict mode rules and the lock option now apply without reloading the integration; location tracking still reloads it.

### Changed
- **Strict mode is now called "Tamper protection"** in the options screen and the cards, with a rewritten description. Each rule lists what it protects (bedtime, daily limit and school time: switching on and off; the weekly schedule: bedtime hours and each day's quota), and the card explains the rules: untick one to be able to change it from Family Link. The child's switch keeps its entity id (`..._strict_mode`), so automations are unchanged. In the card, the rules show only while the child's tamper protection is on.

### Fixed
- **The screen time cards' editor names the YAML `sources`.** They count in the total but had no field in the visual editor: a PC listed both as a device and as a source was counted twice with nothing on screen to show it. The editor now shows them among the other time sensors, where they can be removed; one kept keeps its name, icon and limit.
- **Strict mode puts a Home Assistant lock back on a device Google stops listing.** Google's applied limits sometimes answer without a child's devices: lock and bedtime are then no longer applied, the device switch reads "usable", and strict mode skipped its lock rule for a device without data. A phone locked from Home Assistant at 21:33 stayed free from 22:05 to the end of bedtime. Strict mode now locks such a device again when Home Assistant locked it today (three tries, then the usual warning and `last_try` event); it places or lifts no lock of its own without data. An override that names no device no longer drops the device from the reading, a device row that cannot be read is logged with what Google sent, and the device switch has a `limits_reported` attribute.
- **Google's 503 no longer flood the log.** Google answers 429 and 5xx in waves and every read is retried at the next refresh with the last data kept, but one failed read wrote up to five error lines (the response body, the URL, the failure at two levels). The API layer now logs a 429, a 5xx, a timeout or a dropped connection at debug, and the coordinator warns once per read and per child, then at debug for 15 minutes before warning again if the outage lasts. A lasting refusal (403, for instance) is still an error. This covers every read: family members, apps and usage, time limit rules, applied limits, screen time, location, contact restriction and batteries.
- **A bonus counts down.** Google ends a bonus at the time it was granted plus its duration, but the time left stayed at the granted amount (`Active Bonus`, `Screen Time Remaining`, the switch's `remaining_minutes`) until the bonus vanished, then fell to 0: at 57 minutes into a 60-minute bonus Home Assistant still read 60 while the Family Link app read 3 (#255, thanks to @Jam3s97). The time left is now counted down from the bonus's own timestamp at every refresh. `Active Bonus` has a new attribute `bonus_granted_minutes`, and `total_allowed_minutes` stays the granted amount.

---

## [2.9.0] - 2026-11-16

### Added
- **Change the Google Play settings from Home Assistant** (#239): `select.<child>_play_purchase_approvals` (`all_content`, `paid_content`, `in_app_purchases`, `never`) and `select.<child>_play_apps_games_rating` (the ratings Google offers the child, e.g. `PEGI 12`). A change counts only once Google's answer shows it; the users allowed to control Family Link apply. The read-only sensors stay.
- **A day of the history, hour by hour**: tap a bar of the daily history (screen time cards) to see that day's hourly chart in a dialog, from Home Assistant's statistics; arrows (and the left and right keys) move from day to day.
- **The bonus bar is optional on the Family Link card** (#246, thanks to @grimpy). `bonus` is `true` by default and written in the configuration of a new card; `bonus: false` hides the bar (the +15 / +30 / +60 buttons, reset and the custom duration), or switch it off in the visual editor. The extra time in progress stays visible in the header. The Microsoft Family Safety card takes the same option.
- **Name your own locks on the Family Link card**: `lock_reasons: { input_boolean.homework: homework }` shows "Locked: homework" while that entity is on and the device is locked by hand.

- **Polish** for the dashboard cards and the integration (#247, thanks to @smarthomewithme).
- **German** for the dashboard cards and the integration (#251, thanks to @phibro382), and **Spanish**.
- **`inline_app_editor: true` on the Family Link card** (#250, thanks to @smarthomewithme): inside a popup (for example Browser Mod), the application editor replaces the card content instead of opening a second dialog on top of the popup. Off by default.

### Changed
- **Auth add-on 1.9.6:** a page from another site can no longer start a login, and reading the stored session never deletes it (see the add-on changelog).
- On a phone, the apps tabs of the Family Link card show their icons and counts only (below 405 px).
- The screen time card lists only the devices used today under the total.
- The Family Link card follows the restrictions in force: with the daily limit off, no "/ limit" and no time bar; with bedtime off, no allowed hours; and no "No restrictions" line.

### Fixed
- **`resume_app` keeps a limit a parent changed during the pause** (#253, thanks to @theSiegs). It used to put the saved setting back without looking, so a limit changed in the Family Link app meanwhile (45 to 30 minutes, say) was overwritten. It now reads the app from Google first and restores only an app still at the 1-minute pause; otherwise the parent's change stays and the app is listed under `kept_current` in the response. If the read fails, it restores as before and logs a warning. Pausing an app again after a parent's change saves the parent's setting.
- **The bedtime, school time and daily limit sensors always name their child and device** (#254, thanks to @theSiegs): `child_id`, `child_name`, `device_id` and `device_name` are present even when Google sends no time data for the device.
- **A device without limit no longer shows a remaining time on the screen time card.** Family Safety reports `reason: no_limits` when its limits are switched off, and its remaining time is then the time to midnight: the PC showed "Libre, 8 h 58 reste" and its saved limit was counted in the header. Such a device now counts as unlimited. The tile icon is escaped too.
- **The screen time cards' editor shows the devices you renamed.** A device written as `{ device, name }` or `{ entity }` in the YAML showed as "[object Object]" (unknown device) in the visual editor; it now shows the device and keeps its name when you edit the list.
- **Bedtime "today" ignores the overrides of earlier weeks.** Google keeps a "tonight only" change under its weekday: one made last Monday showed the bedtime switch off all this Monday while Google applied bedtime, and strict mode read it the same way. Only an override posted today counts now, as for school time since 2.7.0.
- **Strict mode no longer turns a quota for today into the weekly quota.** `set_daily_limit` for a child without `day` changes today's quota only, but strict mode recorded it as that weekday's weekly reference and rewrote the weekly schedule at the next refresh. It is now kept per device, until midnight.
- **Strict mode protects stacked bonuses.** A second bonus given from Home Assistant shortened the protection of the first, and strict mode cancelled the parent's bonus early. Cancelling the bonus or locking the device from Home Assistant now ends the protection at once.
- **A long outage no longer shows old data as live.** On a fetch error the last good data was served with no limit: overnight, yesterday's screen time and a bedtime long over stayed on screen. It now bridges 15 minutes of errors, within the same day, and the entities then go unavailable.
- **The dashboard cards recover from a network drop.** A statistics fetch that failed (the app waking up) froze the daily history until midnight and the hourly chart for the hour; a Family Link card that could not reach Home Assistant during a restart stayed on "not found" until the page was reloaded. Both try again. The location card with location tracking off no longer asks Home Assistant for its entities at every state change.
- **A write in several steps is no longer cut half-way.** Every 30 minutes the connection to Google was closed under whatever was running: a bedtime change could update the weekly schedule and fail for tonight. The old connection is now closed two minutes later.
- **An expired Google session is reported as such on writes.** The lock switch, bonuses, bedtime, the daily limit and the bedtime hours turned it into a plain failure; they now say "Session expired, please re-authenticate".
- **Failures are no longer reported as successes.** A web filter change Google refused, and a bedtime or school time bound set while the other one is unknown, now raise an error. `unblock_all_apps` and `block_device_for_school` for all children try every child, then name the ones that failed.
- **Times carry their time zone.** The location time and the bedtime and school time window attributes used the container's time zone without saying so: on a Docker install without `TZ`, a 15:00 Paris fix read "13:00:00".
- **The Timeout option is used.** Requests to Google always timed out after 30 s whatever it said.
- **Strict mode keeps trying against a repeated bypass.** A bonus posted again after each cancel used up the three tries and won for the rest of the day; each bonus now gets tries of its own. The `familylink_strict_mode_action` event has a new `last_try` field, true when strict mode gives a correction up after it.
- **The dialogs of the Family Link card fit a phone.** On a narrow screen the stepper (limit, hours, bonus, app limit) takes its own row under the title instead of squeezing it to a few letters per line, and the height follows the visible area, not the browser bars.
- The screen time card takes the new weekday's quota after midnight on a dashboard left open, and the day dialog counts a day of 23 or 25 hours right when the clocks change.
- **The next restriction at midnight reads "at 00:00"**, not "tomorrow 00:00": a bedtime starting at midnight tonight was announced as tomorrow.
---

## [2.8.0] - 2026-11-12

### Added
- **Dashboard cards shipped with the integration.** They load on every dashboard by themselves, with a visual editor; no Marketplace card, helper or script is needed any more. Details and screenshots in [`examples/`](examples/README.md).
  - `custom:familylink-card`: one phone or tablet. Lock and unlock behind a confirmation, ring to find it, a settings dialog (strict mode, unlimited apps during bedtime, calls and texts), why it is blocked or the next restriction, bonus bar and custom bonus, daily limit / bedtime / school time tiles, the apps by tab with a dialog per app (always allowed, no limit, daily limit, paused, blocked), a Web tab (filter level, sites allowed or blocked, several at once), and the weekly limits with a dialog per weekday (quota, bedtime and school hours).
  - `custom:parental-screen-time-card` and `custom:parental-screen-time-history-card`: today's screen time of several devices together, hourly chart and daily history from the long-term statistics. The same file ships with Microsoft Family Safety, so PCs and Xbox can sit next to the phones; a limit or a lock shared by several devices counts once.
  - `custom:familylink-location-card`: the child on Home Assistant's map, with the place, the age of the fix and a refresh button.
  - Every change goes through the integration's entities and actions, so the option **Users allowed to control Family Link** applies to the cards too.

### Changed
- The example dashboard is now made of these cards (a few lines of YAML). The earlier example, its helper package and its Marketplace cards are gone; the standalone weekly limits card stays.

---

## [2.7.1] - 2026-11-12

### Fixed
- **A daily limit of 0 minutes is read as reached.** A device set to 0 showed "Locked all day" on its screen while `binary_sensor.<device>_daily_limit_reached` stayed off and the remaining time was unknown.
- **Strict mode keeps a quota set on one device to that device.** `familylink.set_daily_limit` called for a single device recorded its value as the reference of the whole child, and strict mode then gave the same quota to the child's other devices and to the weekly schedule. The quota is now kept for that device, for the day.

---

## [2.7.0] - 2026-11-12

### Added
- **Google Play settings of each child, read-only** (#239): `sensor.<child>_play_purchase_approvals` (`all_content`, `paid_content`, `in_app_purchases`, `never`) and `sensor.<child>_play_apps_games_rating` (Google's label, e.g. `PEGI 16`). Read every 15 minutes, two Google calls per child. Changing them from Home Assistant is not there yet.

### Fixed
- **A daily limit switched off no longer blocks the device.** Google keeps enforcing a "today" quota override even with the limit off, so a quota written earlier from Home Assistant blocked the phone while the app and Home Assistant both showed the limit off. Switching the limit off now removes the quota overrides of the child's devices; the weekly quotas are kept.
- **A quota written while the limit is off leaves it off.** The weekday number entities and `familylink.set_daily_limit` then only write the weekly quota and post no "today" override.
- **Strict mode puts school time back to the weekly schedule** instead of an override until 23:59. A day without school time is no longer read as school time switched off, and school time overrides of previous weeks no longer count for today (#231, thanks @mindw00rk).

### Changed
- The example dashboard no longer has the "Incoming requests" card: Family Link gives nothing to feed it.

---

## [2.6.0] - 2026-11-09

### Fixed
- **Strict mode no longer loops on the daily limit.** A correction Google accepts but does not apply was retried every 97 s all night, with a notification each time. It is now given up after 3 tries until the state changes, and tried again the next day.
- **The daily limit switch shows the app's switch.** It read today's row of each device, which keeps a quota override "on" after the limit is switched off, so the limit looked back on. A device listed without today's row is now read as unknown, not as "limit off".
- **An unlock from the Family Link app during bedtime is seen.** The app writes lock code 3, which was read as no override: the device stayed free and strict mode never countered it.
- **Strict mode keeps its lock while it puts bedtime back.** When bedtime was switched off on Google's side, the lock strict mode had placed was lifted first, leaving the device free until the next refresh.
- A quota set from Home Assistant now counts as switching the daily limit on, and a quota Google refuses puts the previous choice back.
- **The morning of an overnight bedtime is read on yesterday's row** (#229). Accounts on the older downtime model only list today's row, and its end time was used: with Saturday 21:00-11:00 and Sunday 20:00-17:00, Sunday was read as bedtime until 17:00. The weekly schedule now settles it.
- **Old entries on `http://localhost:8099` read the shared cookie file again** (#228). That address is not reachable from Core with the add-on's default network, and nothing fell back to `/share/familylink` since 2.0.0. No key is sent anywhere, only the local file is read.

### Changed
- **Strict mode only guards what is active.** A restriction switched off on Google's side is switched back on; one switched on there is left on, it is more protection, not a bypass. Strict mode no longer rewrites the quotas while you keep the daily limit off.
- **`sensor.<device>_next_restriction` names a fixed time instead of a countdown** (#230): "Bedtime at 22:00", "School time (ends at 16:30)", "Bedtime tomorrow 07:00". The countdown changed the state every minute and filled the recorder. It is now the `minutes_until` attribute, not recorded, next to `restriction_type`. **Automations that parsed the old text ("in 25min") should use `minutes_until`.**
- The `familylink_strict_mode_action` event carries `created_by`: the family member (or the account id) that created the bonus or unlock override strict mode countered.

---

## [2.5.0] - 2026-11-05

### Added
- `sensor.<device>_battery_level`: the battery of each device, without GPS tracking. It adds one Google call per child at each update (#223).

---

## [2.4.5] - 2026-11-05

### Changed
- The Marketplace now installs the `familylink.zip` of each release, so it can show a download count. **Manual install:** the files are now at the root of the zip: extract it into a new `config/custom_components/familylink/` folder.
- The documentation follows Home Assistant 2026.11: Marketplace instead of HACS, apps instead of add-ons in the menus, and no custom repository to add.

---

## [2.4.4] - 2026-11-05

### Security
- The child's position no longer appears in the log, even in debug: coordinates, place name and raw location responses are left out (logs are often pasted in public issues).

---

## [2.4.3] - 2026-11-05

### Added
- The integration ships its own icon and logo (`brand/`), so Home Assistant shows them without the brands repository.

---

## [2.4.2] - 2026-11-04

### Fixed
- **Strict mode no longer "corrects" the parent's own clicks.** Switching bedtime, school time, the daily limit or a device lock several times in a few seconds from Home Assistant could make strict mode revert one of them and send a "changed from Family Link" notification: each write takes seconds, they end out of order, and strict mode read a Google state that did not show the last click yet, or ran a correction planned before it. A target written from Home Assistant is now left alone while the write runs and for a few seconds after, and a correction is dropped when the parent decided otherwise since it was planned.
- A family member without an id is logged by its field names only, not with its name, e-mail and photo (logs are often pasted in public issues).

---

## [2.4.1] - 2026-11-03

Fixes from a full review: actions no longer guess the child, a change Google refuses is reported, strict mode and transient errors behave, and the auth add-on 1.9.5 closes its standalone cookie endpoint (#227).

### Fixed
- **A call that names no child no longer changes the first child's settings.** `add_time_bonus`, `set_daily_limit` and `ring_device` with only a `device_id`, and the bedtime, school time and daily limit actions with no child (or a template that rendered an empty `child_id`), were sent to the first supervised child, and strict mode then enforced the change on that child. The child now comes from the device; a family with several children must name the child, and a family with one child still needs no target.
- **A change Google refuses is reported as an error.** The lock switch, the bonus, cancel and ring buttons, the bedtime, school time, daily limit and downtime switches, the time, number and select entities, and the `block_app`, `unblock_app`, `set_app_daily_limit`, `add_time_bonus`, `ring_device`, `set_bedtime` and enable/disable actions only wrote a line in the log when Google refused: an automation that locked the phone showed success while the phone stayed unlocked. They now fail with an error, and a refused bonus no longer keeps strict mode from cancelling a bonus given on Google's side. **Behaviour change:** an automation now stops at the step Google refused; add `continue_on_error: true` to a step that may fail without stopping the rest.
- **Strict mode lifts its own lock after midnight.** A bypass countered before midnight left the phone locked the next morning: the day change also forgot that the lock was strict mode's to lift when bedtime ended.
- **A transient Google error no longer shows every device unlocked or clears the position.** A failed read of the applied limits now keeps the last lock state, and a server error or timeout on the location read keeps the last position instead of sending the tracker to unknown (which fired zone automations). A lasting refusal (location sharing turned off) still clears it. `refresh_location` refreshes every child even when one fails, and no longer writes the coordinates in the log.
- **Screen time statistics no longer drop at midnight.** The daily screen time sensors counted their reset to 0 as a negative change in the long-term statistics; they are now `total_increasing`.
- **`sync_site_list` leaves alone a site approved in any form.** Only an approval written exactly `example.com` or `*.example.com` kept a list from blocking example.com; an approved `www.example.com`, `*.example.*` or web address on example.com was blocked anyway, since Chrome lets a block win over an allow. Every approval that shares a site with a listed domain now skips it (follow-up to #195).
- **Reconfigure keeps an add-on entry on the add-on (#186).** An entry set up through the add-on stores no URL, so the form showed `http://localhost:8099` and submitting it turned the entry into a manual one that could not connect: "Clear API key" never worked on Home Assistant OS.

### Security
- **Auth add-on 1.9.5:** the standalone image protects `/api/cookies` with a generated key, a failed login start no longer blocks every later login, and parallel starts no longer launch a browser each (see the add-on changelog). **Standalone users:** enter the key printed in the container log in the integration's *Reconfigure*.

---

## [2.4.0] - 2026-11-03

The Family Link entities and actions can be kept to the parents' Home Assistant accounts, and the auth add-on gets two fixes (VNC password enforced, a language with an underscore no longer breaks the login).

### Added
- **Users allowed to control Family Link (#224)** - Home Assistant lets every user press any button or flip any switch, so a child with a Home Assistant account could give themselves a bonus from the Family Link entities. A new option, *Users allowed to control Family Link* (Settings > Devices & services > Google Family Link > Configure), closes that: once users are ticked, only they and the administrators can use the Family Link buttons, switches, limits, times and selects, and the `familylink.*` actions; anyone else gets an "Unauthorized" error and the attempt is logged. Automations and scripts started by Home Assistant itself are not affected. Empty (the default) keeps the previous behaviour, and changing the option needs no reload. Asked by @artgru.
- **Auth add-on 1.9.4: a language written with an underscore no longer breaks the Google login (#209)** - `language: en_EN` or `de_DE` made Google refuse the sign-in page's scripts (CORS on the Accept-Language header): the form showed but nothing on it worked. The add-on now turns the value into the form browsers expect (`en-EN`, `de-DE`) and says so in the log. Reported by @SgtSeppel.

### Security
- **Auth add-on 1.9.2: the VNC password is actually required** - Since 1.9.0 the add-on and the standalone image generated a VNC password and printed it in the log, but neither image included the tool that applies it, so the start scripts silently ran the VNC server with no authentication: anyone who could reach port 6080 opened the browser holding the parent's Google session. The tool is now installed and the scripts never start the VNC server without a password. Update the add-on (or pull the standalone image); if port 6080 was reachable by others, sign out of that Google session on other devices and log in again. Found while looking into #209.

---

## [2.3.2] - 2026-10-27

The child's Chrome web filter can be switched from Home Assistant, and a day's school time can be switched off and on again.

### Added
- **Chrome web filter mode: `set_filter_level` service and `select.<child>_web_filter` (#211)** - The "Filters" choice of "Google Chrome and Web" can be switched from Home Assistant between the approved sites only (`approved_only`, the allow list) and every site with Google's explicit-content filter (`filtered`), so an automation can open the web during school time and go back to the allow list after. The call was captured by @Me-xx on the web app; it is one POST to `settingResources:performAction` and the lists are read back at once. Asked by @Me-xx.
- **`set_school_time` switches a day's school time on or off (`enabled`)** - `enabled: false` unchecks the day in the weekly schedule as the Family Link app does, keeping its hours, `enabled: true` checks it again. The call was captured on the web app.

---

## [2.3.1] - 2026-10-27

The school time windows of a day with a break can be added and removed from Home Assistant, entries created before the `auth_source` marker work with the add-on stopped, and the add-on images are rebuilt on the Node.js security release.

### Fixed
- **Add-on stopped: entries created before the `auth_source` marker now read the shared cookie file (#214)** - An entry auto-detected before v2.2 stores the add-on's Docker hostname (`http://<slug>-familylink-playwright:8099`) like a manual server. With the add-on stopped, the Supervisor lists no running add-on, the stored URL was tried without a key and the shared `cookies.enc` was never read, so setup failed with "No cookies found" although the documentation says the add-on may stay stopped after login. That URL shape is now recognised as the add-on's own: the shared key is used and the shared file serves the cookies when the add-on does not answer. A Supervisor lookup that finds no running add-on is no longer cached for the life of the entry, which also removes the 403 seen at boot when the add-on started a few seconds after Home Assistant. Reported with the diagnosis by @sleepymaxx.
- **Add-on 1.9.1: images rebuilt on Playwright 1.64.1 with Node.js 24.22.1, Debian `nodejs`/`npm` dropped (#210)** - The add-on and standalone images carried Playwright's Node.js 24.21.0, fixed by the Node.js security release of 2026-10-21, plus an unused end-of-life Node.js 18 from Debian. Reported by @Sawtaytoes.

### Added
- **`set_school_time` takes every window of a school day with a break (`windows`)** - A day with a break is stored by Google as several windows; the start and end fields move the first and the last one, which keeps the break but cannot set its hours. `windows: ["08:00-12:00", "13:30-15:00"]` now sets both windows of the day in order (the `windows` attribute of the school time entities lists the current ones): two windows on a day that has one add the break, one window on a day that has two removes it. Family Link allows one break per day, so a third window is refused, and a day must already have school time in the app. The calls that add and remove a window were captured on the web app. Asked by Watapana.

---

## [2.3.0] - 2026-10-21

Seven pull requests, four of them contributed: the app services now need a child, apps can be paused instead of blocked, the child's Chrome site lists are read and edited from Home Assistant, and the "unlimited apps during downtime" setting has a switch and a service.

### Breaking
- **`block_app`, `unblock_app`, `set_app_daily_limit`, `block_device_for_school` and `unblock_all_apps` without a child now fail; add `all_children: true` to keep the old behaviour** (#194, thanks to @theSiegs) - A call without a child target used to change every supervised child, which an automation could do by mistake: a templated `child_id` that rendered empty, or an entity that carries no child (#73). Every child is now only targeted on an explicit `all_children: true`; a call with neither raises a clear error, and so does an entity that belongs to no Family Link child. `refresh_location` keeps applying to every child without a target.

### Added
- **`pause_app` / `resume_app` services** (#196, thanks to @theSiegs) - Pause apps for one child with a 1-minute daily limit instead of blocking them, and put back each app's earlier setting (limit, unlimited or none) afterwards. A paused app stays installed and keeps receiving: a blocked Google Messages loses the texts that arrive while it is blocked, a paused one keeps them. The earlier settings are stored and survive restarts; the two services run one at a time, and `resume_app` leaves an app blocked since the pause blocked and keeps its saved setting for later.
- **Chrome site lists: `sensor.<child>_blocked_sites` / `_approved_sites` and the `get_sites`, `block_site`, `allow_site`, `remove_site`, `sync_site_list` services** (#195, thanks to @theSiegs) - Read and edit a child's "Google Chrome and Web" approved and blocked sites, which apply to every Chrome the child is signed in to. The sensors give the count, the sites and the Chrome filter level, read every 15 minutes and right after a change made from Home Assistant. `remove_site` also removes entries added in the Family Link app. `sync_site_list` keeps the blocked list in step with a published list of domains: it removes only what that list added, skips domains you approved, and `stop: true` takes the list's entries back out. Because the list is a third party's, the service is for administrators only, takes https addresses without redirects, reads at most 1 MiB, keeps plain domains only (no wildcards, addresses, IPs or bare suffixes such as `co.uk`) and refuses an empty or cut-short list rather than unblocking what it had added. A failed read of the lists is retried after the same 15 minutes, not on every refresh, and logged once.
- **`switch.<child>_unlimited_apps_during_downtime` and `familylink.set_downtime_unlimited_apps`** (#200, thanks to @modert) - Family Link's "Allow apps with unlimited time during downtime": ON keeps the apps set to unlimited time usable during downtime, OFF blocks them too. Per child, every device. The switch stays unknown for a child where the setting was never touched, in the app or here, since Google reports nothing for it.
- **`set_bedtime` accepts an `entity_id`** like the other child services (#198, thanks to @modert) - It was the only child-targeted service with `child_id` alone, so a non-administrator, who may only target an entity, could not call it. An entity that belongs to no Family Link child is refused instead of falling back to the first child.

### Fixed
- **A daily limit sent to a device Google lists no time limits for yet says so** (#193, thanks to @theSiegs) - A newly supervised device has no applied time limits for a while (about 30 minutes seen): Google accepts the override and never applies it. The service error and the log now say the device is not listed yet and to try again later, instead of the generic "accepted but not applied" message; a device that takes no time limits (a Google TV) gets no such hint.
- **An ID ending with a newline is rejected before it reaches a URL** (#206, thanks to @theSiegs) - `_validate_id` used `re.match` with `$`, which also matches before a trailing newline.

---

## [2.2.8] - 2026-10-19

One fix: a school day with a break, reported in #190.

### Fixed
- **School time with a break reads and writes correctly** (#190) - Google stores a school day with a break as two slots on the same day, in no fixed order. The `time.<child>_<weekday>_school_time_start|end` entities kept the first row they met, so a day could show 14:00-15:00 while the next showed 08:00-13:00, and a day without school time (slots disabled) still showed hours. The start is now the earliest slot's, the end the latest slot's, the slots are listed in a `windows` attribute (`08:00-13:00, 14:00-15:00`), and a day whose slots are all disabled reads unknown. Setting the start changes the first slot and setting the end the last one, so the break survives.

---

## [2.2.7] - 2026-10-19

Four fixes: an empty members answer keeps the children, a child's daily limit skips its Google TV (contributed by @theSiegs, #192), the service guard only takes Family Link entities, and a weekly quota needs no device.

### Fixed
- **A non-administrator can no longer reach a child's settings through an entity of another integration** - The service guard added in 2.1.0 (#169, #177) let a non-administrator call a service with any `entity_id` they may control. An entity that is not a Family Link one (a light, say) names no child, and `enable_bedtime`, `disable_bedtime`, the school-time and daily-limit services then fell back to the first supervised child, so a user allowed to toggle one light could lift that child's bedtime. The guard now requires the entity to belong to this integration; administrators and automations are not affected.
- **`set_daily_limit` for another weekday no longer needs a device** - With a `child_id` and a `day` other than today, the service writes the child's weekly quota only, which is not tied to a device, yet it refused the call when the child had no device taking time limits (a Google TV only). The device check now applies only when today's override is posted.
- **The weekday daily-limit number keeps the new strict mode reference when the write was taken in part** - It put the previous reference back as soon as one device refused today's override, although the weekly quota and the other devices had taken the new value; strict mode then fought the devices that had. It now follows the same rule as `set_daily_limit`: the reference goes back only when nothing was taken.
- **An empty family members answer no longer blanks the children** - The members read can succeed and still list no supervised child (no `members` field, an empty list, members without their supervision info). The refresh carried on with zero children: every child's data was replaced with nothing, so switches fell back to their defaults (bedtime reported off, a device under bedtime or its daily limit reported usable) and the sensors went unknown or unavailable, and the cache was overwritten with that empty result, leaving a later failed read nothing to fall back on. When the last good refresh had children, such an answer now fails the refresh like a failed read (#184) and the last known data is kept. At startup, with nothing cached, an account without supervised children sets up as before.
- **A daily limit set for a child no longer fails because of the child's Google TV** (#173) - `familylink.set_daily_limit` with only a `child_id`, and today's weekday daily-limit number, post the quota as a per-device override on every device of the child, the TV included. A Google TV / Chromecast takes no time limits, so Google never applied the override there and the readback reported it as not applied: the service raised although the phone and tablet had taken the new quota, and the number put strict mode's previous reference back. Both now skip devices that advertise no time-limit capability (the same check as the entities since 2.2.6; a device without a capability list is still included). A `device_id` given explicitly is still targeted as before.

---

## [2.2.6] - 2026-10-08

Per-device entities follow what Google says each device can do, contributed by @theSiegs (#188).

### Fixed
- **A Google TV / Chromecast no longer gets a row of permanently unavailable entities and a lock switch that does nothing** (#173, #188, thanks to @theSiegs) - The integration created the full phone/tablet entity set for every supervised device, but Google only backs the time-limit entities (lock switch, ring and bonus buttons, bedtime/school-time/daily-limit sensors, screen-time remaining/next-restriction) for devices that enforce screen-time rules. A Google TV or Chromecast has no bedtime, daily limit or on-demand lock of its own — those are set and enforced on the TV itself — so on such a device every one of those entities stayed `unknown`/`unavailable` and its lock switch, ring and bonus buttons posted commands the device ignored. Each per-device entity is now created only when the device advertises the matching capability in Google's own per-device `capabilityInfo` (already fetched, previously unused); the daily-screen-time sensor, backed by app-activity reporting, is kept for any device. Existing installs have the now-unsupported entities removed from the registry on setup. When Google returns no capability list for a device (older cached data, or a response without it), every entity is created as before, so nothing is dropped on incomplete data. The device's capability list is exposed as an attribute of its daily-screen-time sensor so it is visible why an entity is or is not present.

---

## [2.2.5] - 2026-10-06

Two fixes owed to reporters: the reconfigure step on Supervisor installs, and a reset bonus button that really resets.

### Fixed
- **Reconfigure: "Clear API key" could never validate on a Supervisor install** (#186, spotted by @jeallen2) - The reconfigure step forced the manual endpoint source and validated with the key typed in the form, none when clearing, so the add-on answered 403 and the form said "invalid API key"; the only way out of a stale key was to paste the new one by hand. An add-on (managed) entry now stays managed as long as its URL is unchanged and no key is typed, and the validation reads the key the add-on shares, as the integration does at runtime. A typed key or another URL still makes the endpoint manual.
- **The reset bonus button cancels every bonus of the day** (discussion #142) - Bonuses stack on Google's side and the applied limits only report the most recent one, so cancelling that single id left the others running: four presses on +15 needed four presses on reset. The button now reads the override block, which keeps every override of the day, and cancels each bonus of the device; the single reported id remains the fallback when that block cannot be read.

---

## [2.2.4] - 2026-10-01

Two robustness corrections brought by reporters and contributors.

### Fixed
- **Weekly bedtime and school time writes failed with HTTP 400 on accounts whose slots are keyed by a UUID** (#183, thanks to @jeallen2 for the diagnosis) - The weekly slot matchers required a `CA*` protobuf id before looking at anything else, so on those accounts the day's slot was never found, the write fell back to the static day codes, and Google refused them. A row whose policy id (the revision id at index 7) is the bedtime or school time policy is now taken whatever its id looks like; the `CA*` prefix only gates the fallback that decodes the rule type from the id. A UUID row without a policy id is still not guessed at.
- **A failed family members read fails the refresh instead of returning no children** (#184, thanks to @modert) - A DNS timeout or a 5xx on that one request was logged as a warning and the refresh carried on with zero supervised children: at startup no entities were created until a manual reload, and later refreshes blanked every child's data. The refresh now keeps the last known data, or reports the entry as not ready at startup so Home Assistant retries the setup by itself.

---

## [2.2.3] - 2026-09-26

One robustness correction for strict mode, seen live the same evening.

### Fixed
- **A single failed read of the time limit rules made strict mode "correct" everything** - When Google answered an error (a 503 on 2026-09-26) to the time limit rules request, the client returned a default result, bedtime off and no schedule at all, that looked like a real answer. The coordinator never fell back to its cache, and strict mode read it as bedtime switched off, school time switched on and seven bedtime slots missing: nine corrections in 25 seconds, seven notifications, for nothing. The client now raises on such an answer, the coordinator uses its cache as designed, and strict mode skips a child whose rules or applied limits could not be read on that refresh: there is nothing to correct on that basis.

---

## [2.2.2] - 2026-09-25

One strict mode correction, seen live the same evening.

### Fixed
- **Strict mode fought a daily limit changed from Home Assistant** - Setting a weekday quota from the `number.<child>_<weekday>_limit` entity or the `set_daily_limit` action recorded the new value as the strict mode reference only once Google had confirmed it, and that confirmation takes several seconds per device. A refresh in between found the old reference, put the old quota back, the confirmation then failed, and the new value was never recorded: every attempt was undone within the same second, until strict mode happened to be in its cooldown. The value is now declared to strict mode before it is written, as a bonus already was, and put back to the previous reference only when Google took none of the writes.

---

## [2.2.1] - 2026-09-25

The device lock now keeps the always allowed apps reachable, the last piece of #175.

### Changed
- **A device lock from Home Assistant now keeps the always allowed apps reachable** (#175, thanks to @wojtulab) - The lock is written with Google's override code 7 instead of 1: the child still sees "Time for a break", but the lock screen offers an "Available apps" button to open the apps marked "always allowed" in Family Link, which is what the Family Link app itself does when its lock screen setting is on. Both codes were verified on a supervised tablet: with 1 the button is absent, with 7 it is there. A new option, *Device lock keeps the always allowed apps reachable*, on by default, brings back the plain lock (emergency calls only) when switched off. Strict mode relocks and the device switch follow the option.

---

## [2.2.0] - 2026-09-25

School time start and finish per weekday, contributed by @grifmo (#179), plus a targeting fix that came with it.

### Added
- **School time start and finish** (#179, thanks to @grifmo) - New `familylink.set_school_time` service that edits the weekly school time window of a weekday (`scope: weekly`, default), or posts a window for today only (`scope: today`) without touching the weekly schedule. New `time.<child>_<weekday>_school_time_start` / `_school_time_end` entities read the weekly school time schedule and write it back, like the bedtime ones. The weekly write reuses the `timeLimit:update` call of `set_bedtime`, pointed at the day's school time slot id (the row attached to the school time policy); the today write is the type-9 override `enable_school_time` already posts, with the chosen window instead of now → 23:59.

### Fixed
- **Services called with a child-level entity acted on the first child** - The child's bedtime, school time and daily limit switches carry no `child_id` attribute, so `enable_school_time`, `disable_school_time`, `enable_bedtime` and the other services given such an `entity_id` silently fell back to the first supervised child. The child is now taken from the Family Link device of the entity when the attribute is missing.

---

## [2.1.1] - 2026-09-24

Two device switch corrections reported, with the fix, by @wojtulab.

### Fixed
- **The device switch ignored school time** (#176, thanks to @wojtulab) - During a school time window the switch stayed ON, its icon unchanged and `restriction_reason` never said `school_time_active`, although the `school_time_active` attribute was right; only bedtime and a reached daily limit turned it OFF. School time now counts like bedtime in the state, the icon (`mdi:school`) and the reason, and in strict mode's own usability reading. A running bonus still wins, as it does for bedtime.
- **A lock that keeps the allowed apps reachable was read as unlocked** (#175, thanks to @wojtulab) - When the "apps without time limit" lock screen setting is on in the Family Link app, Google writes the device lock with override code 7 instead of 1. The integration only knew 1, so such a lock showed as unlocked, and strict mode or a relock automation replaced it within seconds with a plain lock, taking the allowed-apps button away from the child. Code 7 is now read as locked. The switch gains a `lock_override_code` attribute (1 lock, 7 lock with allowed apps, 4 unlock, empty when none) so automations can tell the two locks apart. Writing a code 7 lock from Home Assistant is not offered yet.

---

## [2.1.0] - 2026-09-22

Screen time per device, and the services now check who is calling.

### Added
- **Screen time per device** (#174, thanks to @zupis) - A new `sensor.<device>_daily_screen_time` for every supervised device, in minutes, with the per-app breakdown of that device in its attributes and `unknown` while the data is missing. The child's `sensor.<child>_daily_screen_time` gains a `by_device` attribute keyed by device id (name, minutes, seconds, formatted time); its `apps` attribute keeps its shape. Google reports every usage session with the device it happened on (`deviceMudId`), verified on an account with a phone and a tablet.

### Security

- **The `familylink.*` services now check who is calling** (#177). Home Assistant evaluates entity permissions on entity actions (switches, buttons, numbers, times) but not on domain services, so the services that take a raw `child_id` or `device_id`, or no target at all, could be called by any authenticated user, administrator or not, including a supervised child who has a Home Assistant account (#169). From now on: a call from an automation is trusted as before; an administrator can do anything; a non-administrator may call a service with an `entity_id` they are allowed to control, exactly as if they had toggled it from a dashboard; everything else is refused with an Unauthorized error and a warning in the log. If a dashboard used by a non-administrator calls a service with a raw `device_id` or `child_id`, switch it to the matching `entity_id`.

---

## [2.0.1] - 2026-09-15

Two strict mode corrections, both about corrective actions being fired when nothing needed correcting.

### Fixed
- **Strict mode: a bonus given from Home Assistant on a device locked from Home Assistant was fought at every refresh** - Posting a bonus lifts Google's lock override, so the device showed as unlocked while the lock decision of the day still stood: strict mode relocked it every 90 s, without effect while the bonus ran, one "device locked again" event each time. A bonus given from Home Assistant now suspends the relock for its duration; the lock is put back once the bonus is over.
- **Daily limit read as switched off for one refresh after a lock or unlock from Home Assistant** - During the five seconds the lock state is provisional after a lock or unlock, the refresh skipped the copy of the device's time data, so the child-level daily limit state read as off for that poll: the daily limit switch blinked off, and with strict mode on, a "daily limit switched off on Google's side" correction (and its event) fired after every lock or unlock made from Home Assistant, re-enabling a limit nobody had touched. The time data is now copied whatever the lock state.

---

## [2.0.0] - 2026-09-14

Two things change the nature of the integration: it can now impose the parent's settings on Google (strict mode), and it drives the app's weekly limits screen. Nothing changes for an existing installation until the Strict mode option is switched on. Read the **Strict mode** section of the README before enabling it: while it is on, manage Family Link from Home Assistant only, changes made in the app are undone. Cumulative release of the 2.0.0-rc1 (2026-09-07) and 2.0.0-rc2 (2026-09-11) pre-releases; the auth add-on stays at 1.9.0.

### Added
- **Weekly limits entities: the quota and the bedtime of each weekday, per child** - `number.<child>_<weekday>_limit` (seven per child) shows the weekly screen time quota of that weekday, as the weekly limits screen of the app does, and today's override when Google applies one. Setting it writes the weekly quota through the same `timeLimit:update` call as the app (captured live); today's entity also posts today's override so the change applies at once. `time.<child>_<weekday>_bedtime_start` and `_bedtime_end` (fourteen per child) read and rewrite the weekly bedtime slot of that weekday. The `set_daily_limit` action gets an optional `day` field (1 = Monday, 7 = Sunday) with the same behaviour. Verified live: a daily-limit override is only honoured by Google for the current day and, posted for another day, it cancels today's, so other weekdays never use it. With strict mode, the values rule keeps the seven weekly quotas as reference, writes back a weekday changed on the Google side and puts today's applied minutes back.
- **Strict mode: Home Assistant reverts restriction changes made from the Family Link side** - A supervised child who knows the Google interface can post a time bonus, unlock a device during bedtime or school time or with no time left, or switch bedtime and the daily limit off. Parents were reproducing the fix with a set of automations (cancel the bonus, re-lock, switch the policy back on). This is now native: with the **Strict mode** option on, the coordinator compares Google's state with the chosen rules after every refresh and reverts the difference: bonus cancelled, device lock put back to what Home Assistant decided (a Google-side unlock that bypasses an active restriction is locked again until the restriction ends), bedtime and daily limit switched back on. One `switch.<child>_strict_mode` per child pauses or resumes it (the option and the switches mirror each other: the option applies to every child at once, a switch toggle writes the option back), the rules are chosen in the options (all six by default: bonus, device lock, bedtime, daily limit, school time, and the values themselves, weekly bedtime hours and daily limit minutes; nothing is switched on by force, the state in force when strict mode starts is the reference and only Home Assistant changes it afterwards), what is changed from Home Assistant (switches, bonus buttons, actions) is the parent's decision and stays in force (policy references until Home Assistant changes them, device lock decisions for the day), remembered across restarts, each action is logged, kept in the switch attributes and fired as a `familylink_strict_mode_action` event, and an action is not repeated within 90 s. Changes Home Assistant itself just made are left alone while they propagate. Option and rule labels translated in English, French and Hebrew.
- **Strict mode option and switches mirror each other** - The Strict mode option of the integration is the state of every child's switch at each load and applies live when changed; toggling a switch writes the option back once every child agrees.
- **Entity ids of the new entities** - The weekday quota numbers, the bedtime times and the strict mode switch take their prefix from the child's device, so their ids read `number.<child>_<weekday>_limit` rather than repeating the child name. Existing entities are unchanged.

### Security
- **Authentication server credentials are no longer stored in URLs.** Manual setup now uses a separate masked API-key field; version-1 entries are migrated to a query-free URL and unique ID, runtime requests send only `X-API-Key`, and config-entry diagnostics redact the credential. The API-key field remains optional for standalone auth containers that do not set `API_KEY`; existing keys can be rotated or cleared through Reconfigure. This change raises the minimum Home Assistant version to 2024.4, when native reconfigure flows were introduced.

---

## [1.2.15] - 2026-09-07

Cumulative release of the 1.2.15 pre-releases (rc1 to rc4) and of the fixes prepared as 1.2.16. Last release of the 1.x line; the next one is 2.0.0 (strict mode and weekly limits).

### Security
- **Auth add-on 1.9.0: the browser view is no longer reachable with a known password.** The default VNC password `familylink` is gone; a random one is generated at every start when none is configured, and the web UI never carries it. See the add-on changelog and its new Security section (`familylink-playwright/DOCS.md`).

### Added
- **`set_update_interval` action (issue #156)** - An automation can now change the polling interval at runtime, for example every 10 minutes during bedtime and every minute during the day, to reduce the number of requests to Google when nothing is expected to change. The new interval applies immediately and lasts until the next reload or restart, after which the value from the integration options applies again; it is deliberately not written to the options. Requested by @beamer2k23.
- **Allowed calls and texts select entity (PR #150, by @mdo77)** - Each child gets `select.<child>_allowed_calls_texts` to choose who can call and text them: **Anyone**, **Only contacts I add** or **Contacts I add & limited groups**. The level is read from Google's `trustedcontacts` endpoint by the coordinator with the other per-child data (cache fallback and session-expiry handling included) and written back through `trustedcontacts:update`. An account where the setting was never touched reports level 0, shown as Anyone. Endpoint shape confirmed on a live capture.

### Fixed
- **Entities are created again on Home Assistant 2026.9 (issue #155, rc3 report)** - Home Assistant 2026.8 deprecated the `via_device` key of `DeviceInfo` in favour of `via_device_id`, and 2026.9 turns the deprecation report into an error when the calling frame cannot be attributed to an integration, which is the case for a `DeviceInfo` consumed by the entity platform: the first entity that created a device with `via_device` failed to be added (`Error adding entity None for domain binary_sensor`), so `binary_sensor.<device>_bedtime_active` was missing. Device entities now link to the child's hub device through `via_device_id` when the running Home Assistant supports it (2026.8 and later) and through `via_device` before that, and every platform makes sure the hub device exists before adding entities, whatever the platform load order. Reported by @lbschenkel on 2026.9.
- **Bedtime is now detected in the morning on accounts using Google's newer downtime model (issue #155, rc2 report)** - Window rows are keyed by the day their occurrence starts. In the morning, while last night's bedtime is still running, these accounts list yesterday's row (e.g. the Wednesday 19:30-08:30 row at 06:54 on Thursday) and not today's, so the today-only filter of the parser found no bedtime at all: `binary_sensor.<device>_bedtime_active` was off and the next-restriction sensor pointed at school time while the device was locked. Yesterday's row is now accepted when its window crosses midnight and has not ended yet, and a window that is running is never replaced by one that is not when several rows describe the same rule. Accounts that list today's row in the morning (the legacy model) are unchanged.
- **Bedtime and school time sensors no longer report a window as active when the policy is off (issue #155)** - With every limit switched off in Family Link, the switches were correctly off but `binary_sensor.<device>_bedtime_active` stayed on all evening and the next-restriction sensor pointed at the bedtime. `appliedTimeLimits` keeps listing the window rows, with their own state flag still set, after the bedtime or school time policy has been disabled; the per-device parser only looked at that flag. The coordinator now applies the same today-effective policy state the switches use to the device windows: when bedtime or school time is off for today, the corresponding window is dropped and the active flag is false. On accounts using the older downtime model this was masked by the classification bug fixed in v1.2.15-rc1, which filed the bedtime row under school time. Reported by @lbschenkel.
- **Next-restriction sensor no longer says "Bedtime (ends Active now)" all evening (issue #155)** - For a bedtime crossing midnight (e.g. 19:30-08:30) both ends of the window were dated today, so from 19:30 on the end was already in the past. The window is now anchored to its actual occurrence: in the evening it ends tomorrow, in the morning it started yesterday. The `bedtime_start` / `bedtime_end` attributes follow.
- **Bedtime and school time windows: classification now uses Google's own typing (issue #151, follow-up)** - v1.2.14 classified `appliedTimeLimits` window rows by their policy id, which was not enough: both reporters still saw `School time in Xh` for their bedtime. A live capture of the endpoint shows that every device block ends with a typed section, `[[window_row, 4, 1], [window_row, 4, 2]]`, where the last element is the window type (1 = bedtime, 2 = school time, the same codes as the `timeLimit` revisions). The parser now reads that section first and only then falls back to the policy id, the `CAEQ`/`CAMQ` key prefix and, last, the hours. The prefix was also demoted below the policy id, since it only encodes the slot's rule type rather than the policy the slot is attached to. The debug log prints the typed section and the evidence used for each row.
- **Bedtime schedule, weekly slot lookup and "today" override now work on accounts using Google's newer downtime model (issue #151)** - @lbschenkel's debug log showed the actual shape of the affected accounts: bedtime slots are keyed `CAMQ...` (the school time slot format, with an embedded slot UUID) while still being attached to the bedtime policy, and the policy ids are account-specific rather than the usual `487088e7...` / `579e5e01...`. Every reader that split rows by key prefix was therefore wrong on those accounts: the `timeLimit` parser reported "bedtime 0 schedules, school 14 schedules" (the 7 bedtime slots counted as school time), which emptied the bedtime schedule attribute, made `enable_bedtime` / `set_bedtime scope=today` fall back to the default 21:30-07:00 window instead of the configured one, and left `set_bedtime scope=weekly` unable to resolve the slot id. Window rows are now classified by the policy id at index `[7]`, matched against the revision ids parsed first, with the prefix as fallback only; the weekly slot resolver accepts rows attached to the bedtime revision; and a bedtime "today" override written in the `[weekday, rule_uuid]` shape (the school time shape) is honoured alongside the `CAEQxx` day-code shape, most recent wins.
- **`set_daily_limit` reported success while the sensors kept the old value (issue #157)** - On @jar87's second child the action returned success but the app, the device and the Home Assistant sensors kept showing the previous limit. The live capture showed why: Google keeps the recurring row (1380 min) in the device block of `appliedTimeLimits` next to the effective override (100 min), and the parser let the recurring copy, listed further down, overwrite the effective row. The parser now prefers the effective daily-limit row (front of the device block) over a recurring or historical copy. Two hardenings come with it, ported from the same patch: the slot id referenced by the override is read from the account's live `timeLimit` response instead of the static `CAEQxx` table (static code as fallback, sharing the cached fetch already used for bedtime slots), and the effective value is read back from `appliedTimeLimits` after 3 s and 8 s, as for time bonuses since #141, so an override that Google accepts (HTTP 200) without applying now fails the action with a clear error instead of a silent success. Diagnosis, patch and live capture by @jar87.
- **Next-restriction sensor now announces tomorrow's window instead of "No restrictions"** - Once today's bedtime and school time were over (from mid-afternoon on a typical schedule), `sensor.<device>_next_restriction` read `No restrictions` for the rest of the day, because it only looked at today's windows. It now falls back to the weekly schedule from tomorrow on, skipping policies that are switched off and days without a slot, and reads for example `Bedtime in 6h20` in the evening or `School time in 1d 16h` on a Saturday. The window used is exposed as `next_scheduled_type` / `next_scheduled_start` / `next_scheduled_end` attributes. Today's windows and the "daily limit about to be reached" warning keep precedence.
- **Daily limit and remaining time sensors no longer show stale numbers when the limit is off** - With the daily limit disabled, `sensor.<device>_daily_limit` kept showing the last value stored on the row ("1m" in the #155 report) and `sensor.<device>_screen_time_remaining` showed `0`. Both now report `unknown` in that state (the configured value stays available as the `configured_minutes` attribute of the daily limit sensor); a running bonus still shows its remaining minutes.
- **`ring_device` is now unregistered when the last config entry is unloaded** - It was the only action left behind after an unload, so it survived with a dead coordinator reference until the next restart.

---

## [1.2.14] - 2026-08-25

### Added
- **Time bonuses are now verified after creation (issue #141)** - Google acknowledges a bonus `timeLimitOverrides:batchCreate` with HTTP 200 even when the override never takes effect on the target device (reported on ChromeOS: the device unlocks but the Family Link app shows no active bonus and no countdown). The client now logs the batchCreate response body, then polls `appliedTimeLimits` (after 3s, then 5 more) to check the override is actually visible, logging a warning when it is not instead of reporting an unconditional success. Purely diagnostic: behavior is unchanged, but silent half-failures now leave a trace that makes reports like #141 diagnosable.

### Fixed
- **Bedtime and school time windows are no longer swapped on UUID-keyed accounts (issue #151)** - On accounts where Google keys the `appliedTimeLimits` window rows by a per-slot UUID instead of the usual `CAEQ`/`CAMQ` codes (the format first seen in #74), the parser classified the first window it met as bedtime and the next one as school time. Google does not guarantee that order, so when the school time row came first the two windows traded places: `binary_sensor.<device>_schooltime_active` turned on in the evening while `bedtime_active` stayed off, and the next-restriction sensor pointed at the wrong window. Rows are now classified by the policy id they carry at index `[7]`, which matches the bedtime and school time ids in the `timeLimit` revisions; only if that id is unknown does the parser fall back to the hours (a window crossing midnight or starting in the evening is bedtime). Reported by @lbschenkel, confirmed by @richard-dg (#149).
- **`set_daily_limit` now accepts a `child_id` on its own (issue #148)** - Calling the action with only `child_id` raised "device_id is required", even though the field is documented as an alternative to the entity selector. A `child_id` given without a device now applies the limit to every device of that child; the error message names both accepted targets. Reported by @richard-dg.
- **Time bonuses now work on ChromeOS devices (issue #141)** - A web-app capture provided by @digitalrealism showed that Google uses a different wire shape for ChromeOS bonuses: override type **6** with the duration in **milliseconds** at index `[10]`, where Android uses type 10 with seconds at index `[13]`. Sending the Android shape to a Chromebook returned HTTP 200 but the bonus never took effect: the device unlocked, yet the Family Link app showed no active bonus and no countdown. The client now picks the shape per device (ChromeOS device ids are ~91 characters against 44 for Android, the only observable discriminator), reads type-6 overrides back so the active-bonus sensor and the cancel button also work on Chromebooks, and falls back to the legacy shape with a warning if the new one is not applied.
- **Config flow "invalid API key" message no longer points at a file that does not exist** - The error string (all languages) told the user to look for the key in the auth container's `./data/api_key` file. Since add-on 1.7.1 no key is generated in standalone mode: the endpoint is only protected when the `API_KEY` environment variable is set explicitly, so the message now points at that variable's value.

---

## Add-on / auth container [1.8.1] - 2026-08-21

### Changed
- **Add-on installs now pull the prebuilt multi-arch image from GHCR instead of compiling locally.** `config.json` declares `image: ghcr.io/noiwid/familylink-auth` and CI tags the published image with the add-on version, so installing or updating the add-on downloads in seconds instead of building Chromium and Playwright on the Home Assistant machine. Local builds remain available as a fallback.

---

## [1.2.13] - 2026-08-21

### Fixed
- **School time switch no longer springs back ON after being turned off (issue #140).** Turning school time off in Home Assistant posted a correct `action=1` daily override, but nothing ever read it back, so the next refresh returned the switch to ON and it looked like Home Assistant and the Family Link app had drifted apart. The today-effective override resolution added for bedtime in #113 could not cover school time: both override types share `item[2] == 9`, but bedtime ends with a `CAEQxx` day-code **string** while school time carries a `[weekday, rule_uuid]` **list**, so the bedtime reader's `startswith("CAEQ")` filter structurally never matched one. `async_get_time_limit` now resolves school time overrides through a dedicated parser (most recent by timestamp wins, since Google appends rather than replaces) and returns `school_time_enabled_today`, which the coordinator prefers over the `appliedTimeLimits` value, exactly mirroring the bedtime path. Reported by @Piepke82 (#140).
- **School time no longer appears to "turn itself on" at the start of the school window (issue #140).** `appliedTimeLimits` sets its school time flag as soon as a window exists for today, which means *"a school time window is **scheduled** today"*, not *"school time is enabled"*. Used alone it flipped the switch to ON at the window's start hour regardless of any override. That value is now kept separately as `school_time_scheduled_today` and no longer decides the switch state on its own.

### Added
- **Diagnostic attributes on the school time switch (issue #140).** The switch now exposes `school_time_enabled_weekly` (the weekly policy toggle) and `school_time_scheduled_today` (whether today has a school time window at all) alongside its own today-effective state. A "today only" override legitimately makes these disagree, since the weekly toggle in the Family Link app stays ON when only today is turned off, so showing the three together makes an apparent desync self-explanatory instead of looking like a bug.

### Changed
- **Failure to read existing school time overrides is now logged as a warning.** `_async_list_schooltime_overrides_today` previously swallowed fetch failures at DEBUG level and returned an empty list, silently skipping the DELETE-before-CREATE cleanup and allowing stacked, conflicting overrides to accumulate on the same day. The fetch/unwrap step is now shared with the state reader (`_async_fetch_time_limit_data`) and logs at WARNING when it cannot read them.

---

## Add-on / auth container [1.8.0] - 2026-07-24

### Fixed
- **noVNC no longer hangs on "Connecting…" forever (issue #136).** The auth container's display stack (Xvfb + fluxbox + x11vnc + websockify) was started with all output redirected to `/dev/null` and no real liveness check, so any failure was completely silent: the container stayed "healthy" on uvicorn/8099 while noVNC never rendered. Two concrete failure modes are addressed, plus the underlying crash:
  - **Silent failures are now visible.** In the standalone container each display process logs to `/var/log/familylink/<proc>.log` instead of `/dev/null`, and its status is re-checked after launch with the last log lines dumped on failure. The add-on entrypoint (already logging to journald) gains the same Xvfb/fluxbox/x11vnc liveness checks.
  - **Stale X99 state is cleaned on start.** A non-graceful stop (e.g. `docker restart`) left `/tmp/.X11-unix/X99` and `/tmp/.X99-lock` behind, which made `Xvfb :99` silently refuse to bind on the next start and took the whole display stack down invisibly — only uvicorn came back, so the container reported healthy while VNC was dead. Both are now removed before the display server starts (and again before the x11vnc fallback).
  - **VNC password length.** x11vnc's `-passwd` (and TigerVNC's VncAuth) uses DES and silently keeps only the first 8 characters, so the 10-char default (`familylink`) never authenticated cleanly. The password is now truncated explicitly with a warning, and the web UI's auto-connect URL embeds the same 8-char value so client and server agree. The server stays localhost-only behind websockify.

### Changed
- **TigerVNC is now the default display backend, with automatic fallback to Xvfb + x11vnc (issue #136).** The primary crash (`x11vnc` 0.9.16 tearing down its own X connection the instant a VNC client connects, confirmed by @wookash via `strace`) is most likely an incompatibility between the 2019 x11vnc build and the bookworm X11 libraries. Rather than chase a compatible x11vnc, the container now prefers **TigerVNC's `Xvnc`** — an X server that speaks the RFB/VNC protocol natively, so there is no separate Xvfb and no x11vnc screen-scraper, removing the exact component that crashed. If `Xvnc` is unavailable or fails to start, the container automatically falls back to the legacy Xvfb + x11vnc stack, so no environment loses VNC. The backend can be forced with `FAMILYLINK_VNC_BACKEND=tigervnc|x11vnc`.

---

## [1.2.12] - 2026-07-16

### Fixed
- **`set_bedtime` with `scope: weekly` no longer fails with HTTP 400 on some accounts** — The weekly write sent a hardcoded slot id from `_DAY_CODES` (`CAEQAQ`…`CAEQBw`). Those ids are account-specific, so on accounts whose bedtime slots use different ids Google rejected every weekly call with `HTTP 400 [3,"Request contains an invalid argument."]` — 7 failures per full-week sync. The client now resolves the slot id from the live schedule (`people/{id}/timeLimit`) before building the payload, falling back to the static codes only when the lookup fails. Reported, diagnosed and patch-validated by @bedar89 (#135).

  A live capture corrected one detail of the original diagnosis: `CAEQ*` and `CAM*` are not two account-specific families where an account has one or the other — they **coexist in the same account, in the same list**. Decoding the protobuf, field 1 is the rule type: **1 = bedtime** (`CAEQ*`), **3 = school time** (`CAMQ*`, with an embedded UUID). A third block reuses the bedtime ids but carries minutes instead of a window — that one is the daily limit. So resolving "the first `CA*` id matching the day" is order-dependent and can put a school-time id in a bedtime payload, turning a loud 400 into a silent wrong-schedule write. A row is now accepted only when the id decodes to rule type 1 **and** the row carries an `[h, m]`–`[h, m]` window, which is immune to row ordering and to the response nesting shifting between API versions. The fetched schedule is cached per account for 60s, since writing a full week is one call per day.

### Changed
- **Schedule parsing extracted into `schedules.py`** — The positional-array parsing that breaks when Google shifts an index was the least testable code in `client/api.py` (reaching it required an authenticated client and a live account). Adapted from the split-out module in [@benkap's fork](https://github.com/benkap/HAFamilyLink). The extracted parsers are stricter than the hand-rolled loop they replace: they reject booleans where an integer day is expected (`isinstance(True, int)` is `True` in Python, so a stray bool passed as Monday), validate the window shape and hour/minute ranges, sort rows by day instead of trusting response order, and surface `enabled` / `state_flag` / `day_name` which the old loop silently dropped. Verified to return byte-identical `day`/`start`/`end` slots to the old parser on a live response, so existing entities are unaffected.

---

## [1.2.11] - 2026-07-09

### Fixed
- **GPS location tracking restored after a Google API change** — Google's `kidsmanagement` location endpoint stopped accepting the string values `"REFRESH"` / `"DO_NOT_REFRESH"` for `locationRefreshMode` and now returns `HTTP 400: Invalid value at 'location_refresh_mode' … "REFRESH"`. Because `async_get_location` returns `None` on any non-200 response, an active location refresh silently froze on the last known position with no error surfaced to the user. The client now sends the numeric enum values (`2` = REFRESH, `1` = DO_NOT_REFRESH). Verified against the live API: the string `"REFRESH"` returns HTTP 400 while `"1"`/`"2"` return HTTP 200 with a fresh fix. Thanks to @miditt (#132).
- **Removed `aiohttp` and `cryptography` from manifest requirements** — Both are already bundled with Home Assistant. Declaring them caused HA to reinstall `cryptography`/`cffi` over the core versions, producing a `cffi` / `_cffi_backend` version mismatch (`this is the 'cffi' package version 2.1.0 … we get version 2.0.0`) that broke several core components on HA 2026.7.1 (Python 3.14). Per the HA docs, custom integrations must not list requirements already included with HA. Thanks to @omad (#131).

### Added
- **Example dashboard** — Added an `examples/` folder with a ready-to-copy, Family-Link-only Lovelace dashboard (anonymised entity IDs, `sections` layout), a screenshot, and setup notes (required HACS cards + theme). Referenced from the README.

---

## [1.2.10] - 2026-07-02

### Fixed
- **`set_bedtime` now updates the recurring weekly schedule (not just a one-off override)** — The service previously posted only a per-day type-9 override (`timeLimitOverrides:batchCreate`), i.e. Family Link's "tonight only" exception. It reported success but the recurring **weekly** schedule shown in Family Link ("Weekly schedule") was never touched, so the change silently didn't stick. `set_bedtime` now defaults to editing the weekly recurring schedule for the target day via `timeLimit:update` (only the modified day is sent; Google merges it, leaving other days untouched — verified on-device). A new `scope` option preserves the old behavior: `scope: weekly` (default) edits the weekly schedule, `scope: today` posts the one-off "today only" override without changing the weekly schedule (#129).
- **Removed deprecated `TrackerEntity` import** — `device_tracker.py` imported `TrackerEntity` from `homeassistant.components.device_tracker.config_entry`, a deprecated alias scheduled for removal in HA Core 2027.6. Now imported from `homeassistant.components.device_tracker` (#130).

---

## [1.2.7-rc5] - 2026-06-09

### Added
- **Cache last known data on transient API errors (503/500/timeouts)** — Google's Family Link API (especially `appsandusage`) regularly returns transient 5xx errors, which previously dropped every sensor to `unavailable` even though the underlying data was unchanged. The coordinator now keeps the last successful fetch in memory and returns it on transient errors, with per-child fallbacks for each endpoint (apps/usage, time limit config, applied limits, screen time). `SessionExpiredError` still propagates so re-authentication is unaffected; the cache is cleared on restart. Thanks to @Naumsede for the contribution (#117).

---

## [1.2.7-rc4] - 2026-06-09

### Fixed
- **Bedtime/school time schedules are now actually parsed (0 schedules → real windows)** — The rc3 index fix (`item[3]`/`item[4]`) was correct but lived inside a loop that never ran: the parser expected `data[0][0]` to be a *list* of schedule rows, but the real Family Link `timeLimit` response has `data[0] = [stateFlag, [<flat list of schedule items>], ts, ts, 1]` — `data[0][0]` is the integer stateFlag, so the `isinstance(data[0][0], list)` guard was always False and both schedule lists came back empty. Confirmed against the live (un-anonymized) API response: every fetch logged `0 schedules` and the bedtime override always fell back to the hardcoded `21:30→07:00` default. Now reads the flat schedule list at `data[0][1]` and splits it by code prefix (`CAEQ*` = bedtime, `CAMQ*` = school time). Today's real bedtime window is now used for the override (#113).
- **School time schedule windows recovered** — The old school-time branch read `data[1][0][2]`, which holds daily-limit *minutes* (`[code, day, stateFlag, minutes, …]`), not `CAMQ` time windows — so it never matched. School time windows live in the same flat list as bedtime (`data[0][1]`) and are now parsed from there.

---

## [1.2.7-rc3] - 2026-05-26

### Fixed
- **Bedtime override now uses today's actual schedule instead of hardcoded 21:30–07:00** — The CAEQ (bedtime) and CAMQ (school time) schedule parsers read start/end from the wrong array indices, skipping the `stateFlag` at index 2. Start was read as the stateFlag integer (always failing the `isinstance(list)` check) and end was read as the actual start time. Both fell through to the hardcoded defaults `[21, 30]→[7, 0]`. Fixed to read `item[3]` (start) and `item[4]` (end), matching the documented protobuf layout (#113)

---

## [1.2.7-rc2] - 2026-05-21

### Fixed
- **Bedtime switch now actually reaches the child device** — Same fix pattern as v1.2.7 for school time, applied to bedtime (#113). `switch.<child>_bedtime` and `familylink.enable_bedtime` / `familylink.disable_bedtime` now do both calls the Family Link web app sends when the user confirms "Apply changes to today as well?": (1) flip the weekly policy via `timeLimit:update`, (2) post a per-day override via `timeLimitOverrides:batchCreate` (action=2 to enable, action=1 to disable) using today's weekly bedtime hours and the matching `CAEQxx` day_code. The previous behavior only did step 1, which left tonight's slot unchanged on the device.
- **Bedtime and school time switches now reflect the effective today state** — `is_on` for both switches now reads `bedtime_enabled_today` / `school_time_enabled_today` from `appliedTimeLimits`, which combines the weekly policy with daily overrides. Previously the switches only read the weekly revisions, so after a "today only" override the switch would snap back to its weekly value on the next coordinator refresh (~30-60s) and the user would think the toggle did nothing (#114).

### Documentation
- `GOOGLE_FAMILY_LINK_API_ANALYSIS.md` — added a "Bedtime daily override pattern" section, updated the endpoints table to flag the bedtime weekly-only toggle as misleading (same trap as school time), and added an "Apply bedtime today" entry documenting the reverse-engineered payload (uses `CAEQxx` day_code instead of school time's `[weekday, rule_uuid]` tuple).

---

## [1.2.7] - 2026-05-16

### Fixed
- **School time switch now actually locks/unlocks the child device** — Previously, `switch.<child>_school_time` and the `familylink.enable_school_time` / `familylink.disable_school_time` services only flipped the weekly policy via `timeLimit:update`. If the current weekday had no slot in the weekly schedule (e.g. weekends with a Mon-Fri schedule), nothing happened on the device. The integration now mirrors what the official Family Link web app does when toggling the "Today" switch: it posts a daily override via `timeLimitOverrides:batchCreate` (action=2 to enable, action=1 to disable) covering "now → 23:59" for today's weekday. Turning the switch off also cleans up any existing schooltime override for today to avoid stacking conflicting entries (#111)

### Documentation
- `GOOGLE_FAMILY_LINK_API_ANALYSIS.md` — added a dedicated "School time daily override pattern" section documenting the reverse-engineered `timeLimitOverrides:batchCreate` payload shape (`type=9` + `[weekday, rule_uuid]` reference) and the DELETE → CREATE sequence the web app uses

---

## [1.2.6-rc2] - 2026-05-12

### Fixed
- **Config flow now exposes "Manual URL configuration" explicitly** — Previously the manual URL form was only reachable when local auto-detection failed, which made it impossible for Docker standalone users to point the integration at a remote auth container if `/share/familylink/` happened to contain stale data from a previous add-on install (#109)
- **Standalone container no longer shows a black noVNC screen** — A welcome banner is now displayed on the Xvfb display via `xterm` so users connecting to noVNC before triggering the auth flow get clear instructions instead of an empty desktop (#108)

### Changed
- `DOCKER_STANDALONE.md` rewritten to document the actual flow (open port 8099 first, then noVNC on port 6080) and the new menu option

---

## [1.2.2] - 2025-03-16

### Fixed
- **Revert `locationRefreshMode` to string values** — v1.2.1 incorrectly changed `locationRefreshMode` from string (`"REFRESH"` / `"DO_NOT_REFRESH"`) to numeric (`1` / `0`), which broke location tracking and battery level for all users. Reverted to the original string values expected by the Google Kids Management API (#89)

---

## [1.2.1] - 2025-03-15

### Fixed
- **`refresh_location` service returning HTTP 400** — *(Reverted in v1.2.2)* Changed `locationRefreshMode` to numeric values, which turned out to be incorrect (#84)

---

## [1.2.0] - 2025-03

### Added
- **noVNC web-based browser access** — No external VNC client needed anymore! The authentication browser is now accessible directly from your web browser at `http://[HOST]:6080/vnc.html` (replaces raw VNC on port 5900)
- **Auto-detection of language and timezone** — The add-on now automatically reads your Home Assistant language and timezone settings via the Supervisor API. Manual override is still available in add-on configuration
- **Bilingual web UI (FR/EN)** — The add-on authentication interface now supports French and English, switching automatically based on your HA language setting
- **DNS configuration for Pi-hole compatibility** — Docker standalone setup now includes Google DNS (8.8.8.8) to avoid DNS resolution issues behind Pi-hole

### Changed
- VNC server (x11vnc) now restricted to localhost only — external access is exclusively via noVNC (port 6080)
- Add-on version bumped to 1.6.0
- Default language/timezone options are now empty (auto-detected from HA)

### Credits
- noVNC integration inspired by [@jnctech's fork](https://github.com/jnctech/HAFamilyLink)

---

## [1.1.1] - 2025-03

### Added
- **`refresh_location` service** — Force-refresh GPS location for a child (#78)
- **Unlimited time mode for apps** — Set `minutes: -1` in `set_app_daily_limit` to grant unlimited access (#79)

### Changed
- Updated documentation for new services

---

## [1.1.0] - 2025-02

### Fixed
- **Session locking and resource management** — Improved robustness with concurrent sessions
- **Entity creation and data display** — Fixed logic bugs in entity setup and validation
- **Null client crash prevention** — Prevent crashes from invalid data and missing keys
- **Security hardening** — Redact credentials from logs, fix auth flow and timezone handling
- **Browser compatibility** — Improved support for RPi4/ARM64 and VMs (#68, #76)
- **SAPISIDHASH staleness** — Fixed stale auth hash, button unique_id, dead code cleanup
- **Resource leaks** — Prevent leaks in browser sessions and cookie cache
- **Silent HTTP failures** — Prevent wrong data from undetected HTTP errors

### Changed
- Configurable language and timezone for auth browser (#75)
- Removed unused exception classes and service constants

---

## [1.0.0] - 2025-01 🎉

### Added
- **Per-app daily time limits** - New `set_app_daily_limit` service (#59)
  - Set daily time limits for specific apps (e.g., 60 minutes for TikTok)
  - Use `minutes: 0` to remove the limit and restore unlimited access
  - Supports targeting specific children via `entity_id` or `child_id`
  - When no child specified, applies to ALL supervised children

- **Multi-child support for app control services** (#57)
  - `block_app` and `unblock_app` now apply to ALL children when no `child_id` specified
  - Added optional `entity_id` parameter for easier child selection via UI
  - Added optional `child_id` parameter for direct targeting

- **New API method**: `async_get_all_supervised_children()` to retrieve all supervised children
- **New API method**: `async_set_app_daily_limit()` for per-app time limit control

### Changed
- App control services (`block_app`, `unblock_app`) now default to applying to all children instead of just the first one
- Improved service descriptions to clarify multi-child behavior

---

## [0.9.8] - 2025-01

### Added
- **Battery Level Sensor** - New `sensor.<child>_battery_level` entity (#54)
  - Displays battery percentage of the device providing location data
  - Dynamic icon based on battery level (full → alert)
  - Attributes: `source_device`, `last_update`
  - Also available as `battery_level` attribute on device tracker entity

### Important Limitations
- **Requires location tracking**: Battery data comes from the location API endpoint
- **One device per child**: Battery level corresponds to the device selected for location tracking in Family Link app (see "Change device" screen), not all devices
- **Charging state**: The API returns what appears to be a charging state value, but it has not been confirmed yet and is disabled until validated

---

## [0.9.7] - 2025-12

### Fixed
- **Regional Google domain cookie prioritization** - Fixed authentication for users with regional Google accounts (#48)
  - Users in Australia, UK, etc. may have SAPISID cookies from both `.google.com` and regional domains (e.g., `.google.com.au`)
  - The integration now correctly prioritizes `.google.com` cookies for SAPISIDHASH generation
  - Also applies to cookie header building, ensuring API compatibility

---

## [0.9.6] - 2025-12

### Added
- **`set_bedtime` service** - Set bedtime start/end times for a specific day (#46)
  - Parameters: `start_time`, `end_time`, `day` (optional, defaults to today), `child_id`
  - UI provides time pickers and dropdown for day selection
  - Example: Set bedtime to 20:45-07:30 for today or any specific day

### Fixed
- **Authentication loop fix** - Resolved issue where integration would continuously prompt for re-authentication (#48)
  - Root cause: Cookie cache (`_cookie_dict`, `_cookie_header`) was not invalidated on session refresh
  - The retry mechanism now properly reloads fresh cookies from the addon
- **SAPISID domain validation** - Now accepts regional Google domains (`.google.com.au`, `.google.co.uk`, etc.)
- **`set_daily_limit` now accepts 0 minutes** - Allows disabling device for the day without fully locking it (#47)
  - Useful for keeping unrestricted apps accessible while blocking screen time

---

## [0.9.5] - 2025-11

### Fixed
- **Bedtime/School Time toggle** - Now uses dynamic rule IDs instead of hardcoded UUIDs (#44)
  - Previously, enable/disable bedtime and school time failed with "invalid argument" error
  - Each Family Link account has unique rule UUIDs that are now fetched dynamically

---

## [0.9.4] - 2025-11-26

### Added
- **GPS Device Tracker** - Track child location via `device_tracker.<child>_family_link`
  - Opt-in configuration (disabled by default for privacy)
  - Shows saved places (Home, School) and full address
  - Attributes: source_device, place_name, address, location_timestamp
- Entity selector support for Family Link services (easier device selection in UI)
- HTTP API support for cookie retrieval (`/api/cookies`) - no shared volumes needed
- Auto-detection of auth source (API → file fallback)
- Manual URL configuration in config flow for Docker standalone
- **French & English translations** - Full i18n support for config flow and entities

### Changed
- Services now show entity picker dropdown instead of requiring manual device ID input

### Fixed
- **Auth notification** - `SessionExpiredError` now properly triggers persistent notification
- Auth notification sent only once (no spam every minute)
- Standalone Docker bashio errors (#28)

### Security
- Added warning: never expose port 8099 to internet (cookies returned in plain JSON)
- GPS tracking opt-in by default (each poll may notify child's device)

---

## [0.9.3] - 2025-11-24

### Fixed
- `set_daily_limit` service now uses dynamic day code based on current day
- Previously hardcoded to Saturday (CAEQBg), causing changes to not apply on other days
- Day codes: CAEQAQ (Mon) → CAEQBw (Sun)

---

## [0.9.2] - 2025-11-20

### Fixed
- Version correction (was incorrectly bumped)
- Stability improvements

---

## [0.9.0] - 2025-11-15

### Added
- `set_daily_limit` service to change daily screen time limit
- Improved API documentation

### Changed
- Better error handling for API calls

---

## [0.8.0] - 2025-01 (Release Candidate)

### Added
- Time bonus management (add/cancel bonuses)
- Enhanced per-device sensors:
  - `sensor.<device>_daily_limit` - Daily limit quota in minutes
  - `sensor.<device>_active_bonus` - Active time bonus in minutes
  - `sensor.<device>_screen_time_remaining` - Remaining screen time
- Reset Bonus button to cancel active bonuses
- +15min, +30min, +60min bonus buttons with auto-refresh

### Changed
- Daily Limit Reached sensor now returns true/false (ignores bonuses)

### Fixed
- Bedtime/school time window parsing (complete rewrite)
- Time calculations: bonus replaces normal time (doesn't add)
- Midnight-crossing support for bedtime windows

### Removed
- Redundant child-level schedule sensors:
  - `sensor.<child>_bedtime_schedule`
  - `sensor.<child>_school_time_schedule`
  - `sensor.<child>_daily_limit`

---

## [0.7.6] - 2025-01

### Added
- Parse bonus `override_id` from API response
- Reset Bonus button implementation

### Fixed
- Bonus detection false positives via `bonus_override_id` parsing
- Used time parsing (position 20 in API response)

---

## [0.7.4] - 2025-01

### Added
- Complete bedtime window parsing from API
- Complete school time window parsing from API
- Binary sensors for active detection:
  - `binary_sensor.<device>_bedtime_active`
  - `binary_sensor.<device>_school_time_active`
  - `binary_sensor.<device>_daily_limit_reached`

### Fixed
- Correct detection when device is in bedtime/school time window
- Midnight-crossing support (e.g., 20:55 → 10:00)

---

## [0.6.5] - 2024-12

### Added
- Bedtime switch (enable/disable per child)
- School Time switch (enable/disable per child)
- Daily Limit switch (enable/disable per child)
- Device lock/unlock functionality
- Screen time monitoring sensors

---

## [0.5.0] - 2024-12

### Added
- Real-time device lock state synchronization
- Lock state fetched from `appliedTimeLimits` API endpoint
- Bi-directional sync with Family Link app

---

## [0.4.x] - 2024-12

### Added
- Device lock/unlock functionality
- Switch entities per supervised device

---

## [0.3.0] - 2024-11

### Added
- App usage sensors
- Screen time sensors:
  - `sensor.<child>_daily_screen_time`
  - `sensor.<child>_screen_time_formatted`
- Top 10 apps tracking

---

## [0.2.x] - 2024-11

### Fixed
- Authentication improvements
- Cookie handling fixes

---

## [0.1.0] - 2024-10

### Added
- Initial release
- Family Link Auth add-on with Playwright
- Basic integration setup
- Cookie-based authentication
