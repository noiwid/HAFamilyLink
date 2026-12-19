# Changelog

All notable changes to the Google Family Link Auth Add-on will be documented in this file.

## [1.9.8] - 2026-12-19

### Added
- **Polish** for the sign-in page and for the add-on's options (#282, thanks to @siwybug). The page follows the language of the browser that opens it, as for French. The noVNC welcome banner stays in English.

### Changed
- Playwright is pinned to 1.65.2, the version the add-on already shipped, and each architecture is built on a runner of its own.

## [1.9.7] - 2026-12-06

### Fixed
- **No more "Not permitted API access" warning in the Supervisor log (#281).** At start, the add-on asked Home Assistant for its language through an API it was never allowed to use: the call was always refused, logged by the Supervisor, and the language fell back to `en-US`. With `language` left empty, the web UI and the sign-in browser now follow the language of the browser that opens the web UI, so a French browser gets the French page and a French Google sign-in. No Home Assistant API access is asked for. A `language` you set still wins. Reported by @patcrutzen-maker.

## [1.9.6] - 2026-11-13

### Security
- **A page from another site can no longer start a login.** In add-on mode the login endpoints need no key (the web UI stays usable on the LAN), so any web page the parent visited could start logins in the background and keep the only session slot busy; the parent's own "Start Authentication" then failed. Requests carrying another site's `Origin` are now refused.

### Fixed
- **Reading the cookies never deletes them.** When the stored session could not be decrypted (for example a backup restored while the add-on runs, which replaces the key and the file together), the cookie read deleted the file. The key is now read again from disk once, and a session that still cannot be read is left in place until the next login replaces it.

## [1.9.5] - 2026-11-03

### Security
- **The standalone image no longer hands out the Google session without a key.** Without `API_KEY`, `/api/cookies` was open to anyone who could reach port 8099, the supervised child included. A key is now generated at first start, kept in `/share/familylink/api_key` (`./data/api_key` with the compose file) and printed in the container log at every start: `docker logs familylink-auth | grep "Cookie API key"`. **Standalone users:** after the update the integration reports an invalid API key until you open its *Reconfigure* and enter that key (or set `API_KEY` yourself). Home Assistant OS add-on installs are not affected: the key there was already generated and shared.
- **The login browser no longer reaches local files.** Anyone watching a login through noVNC could type `file:///share/familylink/` in Chromium, or pick those files in a website's upload dialog, and get the stored session; a browser policy now blocks `file://` addresses and file dialogs in both images.
- **One login at a time, really.** Several "Start Authentication" requests sent together (the endpoint needs no key in add-on mode) each passed the single-session check and launched their own Chromium, enough to run a Raspberry Pi out of memory.

### Fixed
- **A failed start no longer blocks every later login.** When the Google page did not load in time at the start of a login (a DNS hiccup, a slow Pi), the dead session still counted as running and every later "Start Authentication" failed until the add-on was restarted.
- A key with non-ASCII characters is refused with 403 instead of an internal error.

## [1.9.4] - 2026-11-03

### Fixed
- **A language written with an underscore no longer breaks the Google login (#209).** With `language: en_EN` or `de_DE`, the browser sent that value in its Accept-Language header; Google's servers then refused the sign-in page's scripts and fonts (CORS), so the page showed its form but Enter, "Next" and every button did nothing. The language is now turned into the form browsers expect (`en_EN` becomes `en-EN`, `de_DE` becomes `de-DE`), and the log says so. Reported by @SgtSeppel.

## [1.9.3] - 2026-10-29

### Added
- **The log says why a Google login page does not respond.** During a login the add-on now logs, once each, the requests of the login pages that fail or are refused, their script errors and console errors (URL host and path and the error only, no page content). A sign-in page whose scripts did not load still shows the form and its plain links, but its buttons, Enter and the typed address do nothing; these lines show which Google host was blocked, for example by a DNS filter, a VPN or a proxy (#209).

## [1.9.2] - 2026-10-28

### Security
- **The VNC password is now actually required.** Since 1.9.0 the add-on generates a VNC password and prints it in the log, but the image did not include `vncpasswd` (Debian package `tigervnc-tools`), so the start script silently started TigerVNC with no authentication: anyone who could reach port 6080 opened the browser holding the parent's Google session. The tool is now installed in both images, and the scripts no longer start TigerVNC without a password: if it cannot be set, they fall back to x11vnc, which takes the password directly. Found while looking into #209. If you exposed port 6080 while running 1.9.0 or 1.9.1, sign out of the Google session used for Family Link on other devices (Google Account > Security > Your devices) and log in again through the add-on.

## [1.9.1] - 2026-10-27

### Security
- **Images rebuilt on Playwright 1.64.1, which bundles Node.js 24.22.1** (the 2026-10-21 Node.js security release: TLS hostname verification, Brotli). The browser driver is the only Node.js runtime the container uses. Reported by @Sawtaytoes (#210).
- **Debian's `nodejs` and `npm` are no longer installed.** They put an end-of-life Node.js 18 in both images without anything using it; dropping them removes it from vulnerability scans and shrinks the images.

## [1.9.0] - 2026-09-04

### Security
- **The browser view is no longer reachable with a known password.** The add-on shipped with a documented default VNC password (`familylink`), and the web UI on port 8099, which needs no authentication, even embedded it in the noVNC link: anyone on the home network, the supervised child included, could open the browser holding the parent's Google session. With no `vnc_password` configured (or that old default), a random password is now generated at every start and printed in the add-on log, which only a Home Assistant administrator can read; the web UI never carries it. Set `vnc_password` to choose your own. Same behaviour in the standalone container (`VNC_PASSWORD`).
- Port descriptions and a new **Security** section in DOCS.md: unmap port 6080 outside of a login, stop the add-on after the login, never expose the ports to the internet, use a dedicated parent account. Found while reviewing [Haulund-ATP's fork](https://github.com/Haulund-ATP/HAFamilyLink), whose wider hardening is being ported step by step.

## [1.8.1] - 2026-08-21

### Changed
- **Add-on installs now pull the prebuilt multi-arch image from GHCR instead of compiling locally.** Installing previously built the whole image (Chromium and Playwright included) on the Home Assistant machine, which took a long time on low-power hardware. The add-on now declares `image: ghcr.io/noiwid/familylink-auth`, and CI publishes that image tagged with the add-on version on every push, so the Supervisor downloads it in seconds. Local builds keep working as a fallback (`build.json` is unchanged).

## [1.8.0] - 2026-07-24

### Fixed
- **noVNC no longer hangs on "Connecting..." forever (#136).** The display stack (Xvfb, fluxbox, x11vnc, websockify) used to start with all output discarded and no liveness check, so any failure was invisible: the container looked healthy while noVNC never rendered. Each display process now logs to `/var/log/familylink/<proc>.log` (journald in add-on mode), is re-checked after launch, and dumps its last log lines on failure.
- **Stale X99 state is cleaned on start.** A non-graceful stop left `/tmp/.X11-unix/X99` and `/tmp/.X99-lock` behind, which silently prevented the display server from binding on the next start. Both are removed before startup.
- **VNC password length.** VNC authentication only uses the first 8 characters of the password. The password is now truncated explicitly with a warning, and the web UI auto-connect URL embeds the same 8-character value so client and server agree.

### Changed
- **TigerVNC is now the default display backend**, with automatic fallback to the legacy Xvfb + x11vnc stack. TigerVNC's Xvnc serves VNC natively, removing the x11vnc screen scraper that crashed the moment a client connected. Force a backend with `FAMILYLINK_VNC_BACKEND=tigervnc|x11vnc`.

## [1.7.1] - 2026-06-15

### Fixed
- **Standalone: `/api/cookies` no longer requires a key by default (#125).** The 1.7.0 always-on key broke existing Docker standalone setups: the auth container and the HA integration don't share a volume, so the auto-generated key could never reach the integration and every cookie fetch returned 403 ("cookies not available"). The endpoint is now key-protected only when it can be consumed without manual steps — i.e. when `API_KEY` is set explicitly, or when running as a Supervisor add-on (HA OS/Supervised), where the key is shared via `/share/familylink/api_key`. In standalone without `API_KEY` the endpoint stays open (pre-1.7.0 behavior) and logs a warning recommending `API_KEY`.

## [1.7.0] - 2026-06-12

### Security
- **`/api/cookies` now always requires an API key** — previously the endpoint served the parent's full Google session cookies to anyone on the LAN (including the supervised child's devices), allowing a complete Family Link bypass. A key is auto-generated on first start and persisted in `/share/familylink/api_key` (`./data/api_key` in standalone mode); the `API_KEY` environment variable can override it. The auth-flow endpoints (`/api/auth/*`) remain usable from the web UI without a key unless `API_KEY` is explicitly set.
- API key comparison now uses a constant-time check
- The noVNC link no longer embeds a custom `vnc_password` in the unauthenticated web page (only the documented default is auto-filled)

### Changed
- **HA OS / Supervised**: no action needed — the integration reads the key automatically from the shared directory
- **Docker standalone**: the HA integration URL must now include the key: `http://<host>:8099?api_key=<key>` (update the integration to its matching version first)

### Fixed
- Status polling no longer returns HTTP 500 after a completed session is cleaned up (web UI could previously stay stuck on "waiting")
- Encryption key generation no longer crashes on first start when `/share/familylink` does not exist yet
- Web UI now forwards `?api_key=` to protected endpoints, so setting `API_KEY` no longer breaks the authentication flow

## [1.6.1] - 2026-05-12

### Fixed
- **noVNC welcome banner** — Display a clear welcome message on the Xvfb desktop via `xterm` so users connecting to noVNC before starting the auth flow no longer see a black screen (#108)

### Changed
- Added `xterm` to the base Dockerfile dependencies (both add-on and standalone images)

## [1.6.0] - 2025-03

### Added
- **noVNC web-based access** — Replace external VNC client requirement with browser-based access via noVNC on port 6080
- **Auto-detection of language and timezone** — Reads HA settings via Supervisor API when add-on options are left empty
- **Bilingual web UI (FR/EN)** — New `translations.py` module with French and English support, auto-switching based on language setting
- **DNS configuration** — Added Google DNS (8.8.8.8, 8.8.4.4) to docker-compose for Pi-hole compatibility

### Changed
- x11vnc now restricted to localhost only (no external raw VNC access)
- websockify bridges localhost VNC to noVNC on port 6080
- Exposed port changed from 5900 (VNC) to 6080 (noVNC)
- Default language/timezone options changed to empty strings for auto-detection
- Web UI HTML fully templated with i18n support (no more hardcoded French strings)

### Credits
- noVNC migration inspired by [@jnctech's fork](https://github.com/jnctech/HAFamilyLink)

---

## [1.3.0] - 2025-01-25

### Added
- HTTP API endpoint for cookie retrieval (`/api/cookies`)
- Support for Docker standalone installations without shared volumes
- Automatic detection of authentication source (API, local URL, or file fallback)

### Changed
- Integration now tries HTTP API first, then falls back to file storage
- Improved config flow with manual URL input option

### Fixed
- Docker standalone users can now configure the auth server URL manually

---

## [1.0.0] - 2025-01-07

### Added
- Initial release of the add-on
- Browser-based authentication with Playwright
- FastAPI web server with user-friendly interface
- Encrypted cookie storage using Fernet (AES-128)
- Automatic session monitoring and cleanup
- Health check endpoint
- French language interface
- Comprehensive documentation
- Support for amd64 and aarch64 architectures

### Security
- Encrypted cookie storage at rest
- Restrictive file permissions (0o600)
- Isolated browser sessions
- Automatic cleanup of sensitive data

### Technical
- Based on hassio-addons/base:14.0.2
- Python 3.11 with FastAPI and Playwright
- System Chromium browser integration
- Shared storage communication with integration

---

## Future Releases

### Planned for v1.1.0
- [ ] Automatic cookie refresh
- [ ] Multi-account support
- [x] English language toggle *(done in v1.6.0)*
- [ ] Persistent notification integration
- [ ] Advanced logging options

### Planned for v1.2.0
- [ ] Custom browser user agent
- [ ] Proxy support
- [ ] Session backup/restore
- [ ] Integration status monitoring

---

[1.3.0]: https://github.com/noiwid/HAFamilyLink/releases/tag/v1.3.0
[1.0.0]: https://github.com/noiwid/HAFamilyLink/releases/tag/v1.0.0
