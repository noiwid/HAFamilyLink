"""Auth add-on: cookie endpoint key and login session start.

Run with the add-on's own dependencies (see the "Auth add-on" job in tests.yml),
not inside the Home Assistant harness.
"""
import asyncio
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "familylink-playwright"))

from app import config as addon_config  # noqa: E402
from app.auth.browser import BrowserAuthManager  # noqa: E402


@pytest.fixture
def standalone_app(tmp_path, monkeypatch):
    """app.main imported fresh as a standalone container without API_KEY."""
    from fastapi.testclient import TestClient

    for var in ("API_KEY", "ADDON_MODE", "SUPERVISOR_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(addon_config, "get_config", lambda: addon_config.Config(share_dir=str(tmp_path)))
    sys.modules.pop("app.main", None)
    main = importlib.import_module("app.main")
    yield main, TestClient(main.app), tmp_path
    sys.modules.pop("app.main", None)


def test_standalone_cookie_endpoint_requires_the_generated_key(standalone_app):
    main, client, share = standalone_app
    key = (share / "api_key").read_text()
    assert key and main._COOKIE_API_KEY == key

    assert client.get("/api/cookies").status_code == 403
    assert client.get("/api/cookies", headers={"X-API-Key": "wrong"}).status_code == 403
    # A non-ASCII key used to raise inside compare_digest: 500 instead of 403
    assert client.get("/api/cookies", params={"api_key": "é"}).status_code == 403
    assert client.delete("/api/cookies").status_code == 403
    # No cookies stored yet: past the key check
    assert client.get("/api/cookies", headers={"X-API-Key": key}).status_code == 404


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_generated_key_is_owner_only_from_creation(tmp_path, monkeypatch):
    """Written then chmod-ed: readable by others for a moment."""
    modes = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, **kwargs):
        if Path(path).name == "api_key":
            modes.append(mode)
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    for var in ("API_KEY", "ADDON_MODE", "SUPERVISOR_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(addon_config, "get_config", lambda: addon_config.Config(share_dir=str(tmp_path)))
    sys.modules.pop("app.main", None)
    importlib.import_module("app.main")
    sys.modules.pop("app.main", None)

    assert modes == [0o600]
    assert (tmp_path / "api_key").stat().st_mode & 0o077 == 0


def test_the_browser_manager_starts_and_stops_with_the_app(standalone_app, monkeypatch):
    """Startup and shutdown run from the lifespan (on_event is deprecated)."""
    from fastapi.testclient import TestClient

    main, _, _ = standalone_app
    manager = MagicMock()
    manager.initialize = AsyncMock()
    manager.cleanup = AsyncMock()
    monkeypatch.setattr(main, "BrowserAuthManager", MagicMock(return_value=manager))

    with TestClient(main.app):
        manager.initialize.assert_awaited_once()
        manager.cleanup.assert_not_awaited()
    manager.cleanup.assert_awaited_once()


def test_generated_key_survives_a_restart(standalone_app, monkeypatch):
    main, _, share = standalone_app
    first = main._COOKIE_API_KEY
    sys.modules.pop("app.main", None)
    assert importlib.import_module("app.main")._COOKIE_API_KEY == first


def _fake_playwright(goto):
    page = MagicMock()
    page.goto = goto
    page.close = AsyncMock()
    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    context.close = AsyncMock()
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    browser.close = AsyncMock()
    async def launch(*args, **kwargs):
        await asyncio.sleep(0.01)  # a real launch takes seconds and yields to other requests
        return browser

    playwright = MagicMock()
    playwright.chromium.launch = AsyncMock(side_effect=launch)
    return playwright


async def test_failed_navigation_does_not_block_the_next_login():
    manager = BrowserAuthManager()
    manager._playwright = _fake_playwright(AsyncMock(side_effect=TimeoutError("goto timed out")))

    with pytest.raises(TimeoutError):
        await manager.start_auth_session()
    # Before the fix the dead session stayed "authenticating": RuntimeError here
    with pytest.raises(TimeoutError):
        await manager.start_auth_session()
    assert manager._sessions == {}


async def test_parallel_starts_launch_a_single_browser():
    release = asyncio.Event()

    async def slow_goto(*args, **kwargs):
        await release.wait()

    manager = BrowserAuthManager()
    manager._playwright = _fake_playwright(slow_goto)
    manager._monitor_authentication = AsyncMock()

    first = asyncio.create_task(manager.start_auth_session())
    second = asyncio.create_task(manager.start_auth_session())
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)

    assert isinstance(results[0], str)
    assert isinstance(results[1], RuntimeError)
    assert manager._playwright.chromium.launch.await_count == 1


def test_cookies_round_trip_and_a_key_mismatch_never_deletes_the_file(tmp_path):
    """A read must not destroy a session: a stale or wrong key leaves cookies.enc in place."""
    from cryptography.fernet import Fernet

    from app.storage.file_storage import SharedStorage

    storage = SharedStorage(str(tmp_path))
    cookies = [{"name": "SAPISID", "value": "abc", "domain": ".google.com"}]
    asyncio.run(storage.save_cookies(cookies))
    assert asyncio.run(storage.load_cookies()) == cookies

    # The key on disk replaced (a backup restored while the add-on runs): read again with it
    other = SharedStorage(str(tmp_path / "other"))
    asyncio.run(other.save_cookies(cookies))
    (tmp_path / ".key").write_bytes((tmp_path / "other" / ".key").read_bytes())
    (tmp_path / "cookies.enc").write_bytes((tmp_path / "other" / "cookies.enc").read_bytes())
    assert asyncio.run(storage.load_cookies()) == cookies

    # A key that matches nothing: an error, and the file is still there
    (tmp_path / ".key").write_bytes(Fernet.generate_key())
    storage._encryption_key = Fernet.generate_key()
    with pytest.raises(FileNotFoundError):
        asyncio.run(storage.load_cookies())
    assert (tmp_path / "cookies.enc").exists()


def test_a_page_from_another_site_cannot_start_a_login(standalone_app):
    """No key in add-on mode: the web UI stays open on the LAN, but not to other sites."""
    _main, client, _share = standalone_app
    refused = client.post("/api/auth/start", headers={"Origin": "https://evil.example", "Host": "homeassistant.local:8099"})
    assert refused.status_code == 403
    # The add-on's own page (same host and port) gets past the check
    own = client.get("/api/auth/status/unknown", headers={"Origin": "http://testserver", "Host": "testserver"})
    assert own.status_code != 403


def test_language_follows_the_browser_that_opens_the_web_ui(standalone_app, monkeypatch):
    """#281: no Home Assistant API call; the visitor's browser gives the language."""
    main, client, _share = standalone_app
    french = {"Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8"}
    polish = {"Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8"}
    assert '<html lang="fr">' in client.get("/", headers=french).text
    assert '<html lang="en">' in client.get("/", headers={"Accept-Language": "*"}).text
    page = client.get("/", headers=polish).text
    assert '<html lang="pl">' in page
    assert "Rozpocznij logowanie" in page
    assert "<strong>Ważne.</strong>" in page

    main.browser_manager = MagicMock()
    main.browser_manager.start_auth_session = AsyncMock(return_value="s1")
    assert client.post("/api/auth/start", headers=french).status_code == 200
    main.browser_manager.start_auth_session.assert_awaited_once_with(language="fr-FR")

    # The language option wins over the browser
    monkeypatch.setattr(main.config, "language", "de-DE")
    main.browser_manager.start_auth_session.reset_mock()
    client.post("/api/auth/start", headers=french)
    main.browser_manager.start_auth_session.assert_awaited_once_with(language="de-DE")


def test_empty_language_option_means_the_browser(monkeypatch):
    for value in ("", "null", "  "):
        monkeypatch.setenv("LANGUAGE", value)
        assert addon_config.get_config().language == ""
    monkeypatch.setenv("LANGUAGE", "de_DE")
    assert addon_config.get_config().language == "de-DE"
