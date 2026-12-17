"""Chrome site lists: patterns, the client's parsing of responses, the site services and sensors.

The response shapes below are real websites:listRestrictions /
websites:updateRestrictions answers.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockUser

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from custom_components.familylink.client.api import FamilyLinkClient
from custom_components.familylink.const import DOMAIN, WEBSITES_REFRESH
from custom_components.familylink.coordinator import FamilyLinkDataUpdateCoordinator
from custom_components.familylink.exceptions import NetworkError, SessionExpiredError
from custom_components.familylink.sensor import FamilyLinkWebsitesSensor
from custom_components.familylink.website_services import MAX_LIST_BYTES, UPDATE_BATCH, async_setup_website_services
from custom_components.familylink.websites import approval_overlaps, domain_patterns, normalize_site, parse_site_list

CHILD = "child-1"
LIST_URL = "https://lists.example.org/gaps.txt"

LIST_RESPONSE = {
    "filterLevel": "safeSites",
    "explicitWebsiteExceptions": [
        {"pattern": "*.example.*", "exceptionType": "block", "iconUrl": "https://encrypted-tbn2.gstatic.com/x"},
        {"pattern": "https://example.org/path?q=1", "exceptionType": "block"},
        {"pattern": "*.wikipedia.*", "exceptionType": "allow"},
    ],
}
UPDATE_RESPONSE = {
    "filterLevel": "safeSites",
    "explicitWebsiteExceptions": [{"pattern": "*.example.*", "exceptionType": "block"}],
    "filteredExceptions": [
        {
            "exception": {"pattern": "example.net", "exceptionType": "block"},
            "coveredByException": {"pattern": "*.example.*", "exceptionType": "block"},
        }
    ],
}


# --- web filter mode (#211) ---------------------------------------------------


def _filter_client(status: int = 200, read: dict | None = None) -> tuple[FamilyLinkClient, MagicMock]:
    client = FamilyLinkClient.__new__(FamilyLinkClient)
    client.is_authenticated = MagicMock(return_value=True)
    client._get_cookie_header = MagicMock(return_value="SID=x")
    session = MagicMock()

    class _Resp:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def text(self):
            return "[]"

    session.post = MagicMock(return_value=_Resp(status))
    client._get_session = AsyncMock(return_value=session)
    client.async_get_website_restrictions = AsyncMock(return_value=read or {"filter_level": "blockByDefault", "approved": [], "blocked": []})
    return client, session


async def test_filter_level_posts_the_setting_action_and_reads_back() -> None:
    client, session = _filter_client()

    lists = await client.async_set_website_filter_level("123", FamilyLinkClient.WEBSITE_FILTER_APPROVED_ONLY)

    url = session.post.call_args.args[0]
    body = json.loads(session.post.call_args.kwargs["data"])
    assert url.endswith("/kidsmanagement/v1/people/settingResources:performAction")
    assert body == [None, [[1, ["124", None, ["123"]], "2"]], [[1, 3, 4, 5, 6], 1]]
    assert session.post.call_args.kwargs["headers"]["Content-Type"] == "application/json+protobuf"
    assert lists["filter_level"] == "blockByDefault"
    client.async_get_website_restrictions.assert_awaited_once_with("123")


async def test_filter_level_filtered_sends_three() -> None:
    client, session = _filter_client(read={"filter_level": "safeSites", "approved": [], "blocked": []})

    await client.async_set_website_filter_level("123", FamilyLinkClient.WEBSITE_FILTER_FILTERED)

    assert json.loads(session.post.call_args.kwargs["data"])[1][0][2] == "3"


async def test_filter_level_refuses_an_unknown_level_before_any_request() -> None:
    client, session = _filter_client()

    with pytest.raises(ValueError):
        await client.async_set_website_filter_level("123", "everything")
    session.post.assert_not_called()


async def test_filter_level_refusal_is_an_error() -> None:
    client, _ = _filter_client(status=400)

    with pytest.raises(NetworkError):
        await client.async_set_website_filter_level("123", FamilyLinkClient.WEBSITE_FILTER_FILTERED)


@pytest.mark.parametrize(("read", "level"), [("safeSites", "filtered"), ("blockByDefault", "approved_only"), ("something", None), (None, None)])
def test_filter_level_read_names(read, level) -> None:
    assert FamilyLinkClient.website_filter_level(read) == level


# --- patterns -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("www.Example.com", "www.example.com"),
        ("  example.com/ ", "example.com"),
        ("*.example.com", "*.example.com"),
        ("*.example.*", "*.example.*"),
        ("https://example.com", "example.com"),
        ("https://example.org/path?q=1", "https://example.org/path?q=1"),
    ],
)
def test_normalize_site_accepts_the_documented_forms(value, expected) -> None:
    assert normalize_site(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "ex*ample.com", "*example.com", "example", "a" * 64 + ".com", "ftp://example.com/x", "exa mple.com", "*.*"],
)
def test_normalize_site_rejects_what_google_would_store_blindly(value) -> None:
    with pytest.raises(ValueError):
        normalize_site(value)


def test_domain_patterns_cover_the_domain_and_its_subdomains() -> None:
    assert domain_patterns("Example.com") == ["*.example.com", "example.com"]
    assert domain_patterns("*.example.*") == ["*.example.*"]


def test_parse_site_list_reads_comments_hosts_lines_and_skips_junk() -> None:
    text = "# header\nexample.com\n0.0.0.0 tracker.example.net  # hosts style\nexample.com\nnot a domain!\n\n"
    assert parse_site_list(text) == ["example.com", "tracker.example.net"]


# --- client parsing -----------------------------------------------------------


def test_parse_site_list_leaves_out_what_a_third_party_list_may_not_ask_for() -> None:
    ignored: list[str] = []
    text = "\n".join(
        [
            "ok.example",
            "*.google.*",
            "*.co.uk",
            "co.uk",
            "com.au",
            "https://example.org/path",
            "192.0.2.1",
            "0.0.0.0",
            "0.0.0.0 hosts.example",
            "ok.example",
            "localhost",
        ]
    )

    assert parse_site_list(text, ignored) == ["ok.example", "hosts.example"]
    assert ignored == ["*.google.*", "*.co.uk", "co.uk", "com.au", "https://example.org/path", "192.0.2.1", "0.0.0.0", "localhost"]


def test_client_reads_the_lists_and_lowercase_types() -> None:
    lists = FamilyLinkClient._website_lists(LIST_RESPONSE)

    assert lists == {
        "filter_level": "safeSites",
        "approved": ["*.wikipedia.*"],
        "blocked": ["*.example.*", "https://example.org/path?q=1"],
    }


def test_client_reads_an_empty_list() -> None:
    assert FamilyLinkClient._website_lists({"filterLevel": "safeSites"}) == {
        "filter_level": "safeSites",
        "approved": [],
        "blocked": [],
    }


async def test_client_update_reports_covered_entries_without_listing_them() -> None:
    client = object.__new__(FamilyLinkClient)
    client._website_request = AsyncMock(return_value=UPDATE_RESPONSE)

    result = await client.async_update_website_restrictions(CHILD, insert=[("example.net", "BLOCK")])

    method, child, suffix, body = client._website_request.await_args.args
    assert (method, child, suffix) == ("POST", CHILD, "websites:updateRestrictions")
    assert body["insertedWebsiteExceptions"] == [{"pattern": "example.net", "exceptionType": "BLOCK"}]
    assert result["blocked"] == ["*.example.*"]
    assert result["covered"] == {"example.net": "*.example.*"}


# --- services ---------------------------------------------------------------------


@pytest.fixture
async def site_services(hass):
    client = SimpleNamespace(
        async_get_website_restrictions=AsyncMock(
            return_value={"filter_level": "safeSites", "approved": ["*.wikipedia.*"], "blocked": ["manual.example"]}
        ),
        async_update_website_restrictions=AsyncMock(
            return_value={"filter_level": "safeSites", "approved": [], "blocked": [], "covered": {}}
        ),
    )
    coordinator = SimpleNamespace(client=client, store_websites=MagicMock(), async_request_refresh=AsyncMock())
    await async_setup_website_services(hass, coordinator)
    return coordinator


async def _call(hass, service, data):
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)


async def test_get_sites_returns_the_lists(hass, site_services) -> None:
    result = await _call(hass, "get_sites", {"child_id": CHILD})

    assert result["blocked"] == ["manual.example"]
    assert result["approved"] == ["*.wikipedia.*"]
    assert result["from_list"] == []
    assert result["from_list_by_url"] == {}


async def test_get_sites_marks_what_a_list_sync_added_and_is_still_blocked(hass, site_services) -> None:
    await Store(hass, 1, f"{DOMAIN}.site_sync").async_save(
        {CHILD: {LIST_URL: ["*.listed.example", "*.gone.example"]}, "other-child": {LIST_URL: ["*.x.example"]}}
    )
    site_services.client.async_get_website_restrictions.return_value = {
        "filter_level": "safeSites", "approved": [], "blocked": ["manual.example", "*.listed.example"],
    }

    result = await _call(hass, "get_sites", {"child_id": CHILD})

    assert result["from_list"] == ["*.listed.example"]
    assert result["from_list_by_url"] == {LIST_URL: ["*.listed.example"]}


async def test_block_and_allow_send_normalised_patterns(hass, site_services) -> None:
    update = site_services.client.async_update_website_restrictions

    await _call(hass, "block_site", {"child_id": CHILD, "sites": ["WWW.Example.com", "https://example.com"]})
    await _call(hass, "allow_site", {"child_id": CHILD, "sites": ["*.wikipedia.*"]})

    assert update.await_args_list[0].kwargs["insert"] == [("www.example.com", "BLOCK"), ("example.com", "BLOCK")]
    assert update.await_args_list[1].kwargs["insert"] == [("*.wikipedia.*", "ALLOW")]
    assert site_services.store_websites.call_count == 2


async def test_an_invalid_site_raises_before_any_write(hass, site_services) -> None:
    with pytest.raises(ServiceValidationError, match="Wildcards"):
        await _call(hass, "block_site", {"child_id": CHILD, "sites": ["ex*ample.com"]})

    site_services.client.async_update_website_restrictions.assert_not_called()


async def test_a_site_service_needs_a_child(hass, site_services) -> None:
    with pytest.raises(ServiceValidationError, match="No child given"):
        await _call(hass, "block_site", {"sites": ["example.com"]})


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("get_sites", {}),
        ("remove_site", {"sites": ["example.com"]}),
        ("sync_site_list", {"url": LIST_URL, "stop": True}),
    ],
)
async def test_a_failed_read_gives_the_same_error_everywhere(hass, site_services, service, data) -> None:
    site_services.client.async_get_website_restrictions.side_effect = RuntimeError("HTTP 503")

    with pytest.raises(HomeAssistantError, match="Reading the site lists failed: HTTP 503"):
        await _call(hass, service, {"child_id": CHILD, **data})


async def test_remove_site_removes_manual_entries_with_their_type(hass, site_services) -> None:
    result = await _call(hass, "remove_site", {"child_id": CHILD, "sites": ["manual.example", "*.wikipedia.*", "other.example"]})

    remove = site_services.client.async_update_website_restrictions.await_args.kwargs["remove"]
    assert remove == [("manual.example", "BLOCK"), ("*.wikipedia.*", "ALLOW")]
    assert result["not_listed"] == ["other.example"]


async def test_sync_adds_new_domains_and_removes_only_what_it_pushed(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions

    # First sync: a and b are new; the manual entry and the approved site are left alone
    aioclient_mock.get(LIST_URL, text="# list\na.example\nb.example\nwikipedia.org\n")
    lists.return_value = {"filter_level": "safeSites", "approved": ["*.wikipedia.org"], "blocked": ["manual.example"]}
    first = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    inserted = [p for p, _ in update.await_args.kwargs["insert"]]
    # wikipedia.org is skipped whole: blocking it would beat the approved *.wikipedia.org
    assert inserted == ["*.a.example", "a.example", "*.b.example", "b.example"]
    assert update.await_args.kwargs["remove"] == []
    assert first["skipped_approved"] == ["wikipedia.org"]

    # Second sync: b dropped from the list; it is removed, the manual entry is not
    aioclient_mock.clear_requests()
    aioclient_mock.get(LIST_URL, text="a.example\nwikipedia.org\n")
    lists.return_value = {
        "filter_level": "safeSites",
        "approved": ["*.wikipedia.org"],
        "blocked": ["manual.example", "*.a.example", "a.example", "*.b.example", "b.example"],
    }
    second = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert update.await_args.kwargs["insert"] == []
    assert sorted(p for p, _ in update.await_args.kwargs["remove"]) == ["*.b.example", "b.example"]
    assert second["removed"] == ["*.b.example", "b.example"]
    assert second["removed_count"] == 2


@pytest.mark.parametrize(
    ("pattern", "domain", "overlaps"),
    [
        # The site, or a subdomain of the listed domain
        ("example.com", "example.com", True),
        ("www.example.com", "example.com", True),
        ("www.example.com", "other.com", False),
        ("example.com", "ads.example.com", False),
        # Subdomain wildcard, inside or around the listed domain
        ("*.example.com", "example.com", True),
        ("*.example.com", "ads.example.com", True),
        ("*.www.example.com", "example.com", True),
        ("*.example.com", "example.org", False),
        # Any-suffix wildcard
        ("*.example.*", "example.com", True),
        ("*.example.*", "www.example.co.uk", True),
        ("*.www.example.*", "example.org", True),
        ("*.example.*", "notexample.com", False),
        ("*.example.*", "example-ads.com", False),
        # A web address counts for its host
        ("https://www.example.com/page", "example.com", True),
        ("https://www.example.com/page", "other.com", False),
        # Stored verbatim: a port, a trailing dot, a broken address
        ("example.com:8080", "example.com", True),
        ("www.example.com.", "example.com", True),
        ("http://[", "example.com", False),
        ("*", "example.com", False),
    ],
)
def test_approval_overlaps(pattern, domain, overlaps) -> None:
    assert approval_overlaps(pattern, domain) is overlaps


async def test_sync_leaves_alone_a_domain_approved_in_another_form(hass, site_services, aioclient_mock) -> None:
    """www.example.com or *.example.* approved: example.com is not blocked (issue #195 follow-up)."""
    aioclient_mock.get(LIST_URL, text="example.com\nexample.org\nads.example\n")
    site_services.client.async_get_website_restrictions.return_value = {
        "filter_level": "safeSites", "approved": ["www.example.com", "*.example.*"], "blocked": [],
    }

    result = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    inserted = [p for p, _ in site_services.client.async_update_website_restrictions.await_args.kwargs["insert"]]
    assert inserted == ["*.ads.example", "ads.example"]
    assert result["skipped_approved"] == ["example.com", "example.org"]


async def test_sync_refuses_a_list_over_the_cap(hass, site_services, aioclient_mock) -> None:
    aioclient_mock.get(LIST_URL, text="\n".join(f"d{i}.example" for i in range(5)))

    with pytest.raises(HomeAssistantError, match="more than max_domains"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "max_domains": 3})

    site_services.client.async_update_website_restrictions.assert_not_called()


async def test_sync_stop_removes_what_the_list_added_and_forgets_it(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions
    aioclient_mock.get(LIST_URL, text="a.example\n")
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": ["manual.example"]}
    await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": ["manual.example", "*.a.example", "a.example"]}
    stopped = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "stop": True})

    assert sorted(p for p, _ in update.await_args.kwargs["remove"]) == ["*.a.example", "a.example"]
    assert stopped["removed_count"] == 2
    # Forgotten: a second stop has nothing to remove and makes no call
    calls = update.await_count
    again = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "stop": True})
    assert again["removed_count"] == 0
    assert update.await_count == calls


_SAFE = {"filter_level": "safeSites", "approved": [], "blocked": [], "covered": {}}


def _list_of(count: int) -> str:
    return "\n".join(f"d{i}.example" for i in range(count))


async def test_sync_only_takes_an_https_url(hass, site_services) -> None:
    with pytest.raises(vol.Invalid, match="https"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": "http://lists.example.org/gaps.txt"})

    site_services.client.async_get_website_restrictions.assert_not_called()


async def test_sync_refuses_a_download_over_the_size_cap(hass, site_services, aioclient_mock) -> None:
    aioclient_mock.get(LIST_URL, text="a.example\n" * (MAX_LIST_BYTES // 10 + 1))

    with pytest.raises(HomeAssistantError, match="larger than"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    site_services.client.async_update_website_restrictions.assert_not_called()


async def test_sync_refuses_a_download_that_declares_a_size_over_the_cap(hass, site_services, aioclient_mock) -> None:
    aioclient_mock.get(LIST_URL, text="a.example\n", headers={"Content-Length": str(MAX_LIST_BYTES + 1)})

    with pytest.raises(HomeAssistantError, match="larger than"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    site_services.client.async_update_website_restrictions.assert_not_called()


@pytest.mark.parametrize(
    "body",
    ["", "# nothing here\n", "<html><body>Sign in to the network</body></html>", "*.google.*\n*.co.uk\n"],
)
async def test_sync_refuses_an_answer_with_no_usable_domains_and_keeps_what_it_added(
    hass, site_services, aioclient_mock, body
) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions
    aioclient_mock.get(LIST_URL, text="a.example\nb.example\n")
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": []}
    await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})
    lists.return_value = {
        "filter_level": "safeSites",
        "approved": [],
        "blocked": ["*.a.example", "a.example", "*.b.example", "b.example"],
    }
    calls = update.await_count

    aioclient_mock.clear_requests()
    aioclient_mock.get(LIST_URL, text=body)
    with pytest.raises(HomeAssistantError, match="no usable domains"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert update.await_count == calls


async def test_sync_refuses_to_drop_most_of_what_it_added_and_stop_is_the_way_out(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions
    domains = _list_of(100).splitlines()
    aioclient_mock.get(LIST_URL, text="\n".join(domains))
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": []}
    await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})
    pushed = [p for p, _ in update.await_args.kwargs["insert"]]
    assert len(pushed) == 200
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": pushed}
    calls = update.await_count

    # A list cut down to 10 domains would take back 180 of the 200 entries
    aioclient_mock.clear_requests()
    aioclient_mock.get(LIST_URL, text="\n".join(domains[:10]))
    with pytest.raises(HomeAssistantError, match="cut short"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})
    assert update.await_count == calls

    stopped = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "stop": True})
    assert stopped["removed_count"] == 200


async def test_sync_sends_at_most_the_tested_batch_per_call(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    # 1,300 domains are 2,600 patterns: a call of 2,500 and a call of 100
    aioclient_mock.get(LIST_URL, text=_list_of(1300))

    result = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert [len(call.kwargs["insert"]) for call in update.await_args_list] == [UPDATE_BATCH, 100]
    assert result["added_count"] == 2600


async def test_a_batch_failing_part_way_leaves_no_added_entry_untracked(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions
    update.side_effect = [_SAFE, HomeAssistantError("boom")]
    aioclient_mock.get(LIST_URL, text=_list_of(1300))
    with pytest.raises(HomeAssistantError, match="boom"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})
    first_call = [p for p, _ in update.await_args_list[0].kwargs["insert"]]

    update.side_effect = None
    update.return_value = _SAFE
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": first_call}
    stopped = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "stop": True})

    assert stopped["removed_count"] == UPDATE_BATCH


async def test_sync_reports_the_entries_it_ignored(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    aioclient_mock.get(LIST_URL, text="ok.example\n*.google.*\n192.0.2.1\n")

    result = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert [p for p, _ in update.await_args.kwargs["insert"]] == ["*.ok.example", "ok.example"]
    assert result["ignored_count"] == 2
    assert result["ignored"] == ["*.google.*", "192.0.2.1"]


async def _call_as(hass, user, service, data):
    context = Context(user_id=user.id)
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True, context=context)


@pytest.mark.parametrize("stop", [False, True])
async def test_sync_is_for_administrators_whatever_entity_is_passed(hass, site_services, aioclient_mock, stop) -> None:
    entity = "sensor.kid_screen_time"
    # The service guard only accepts entities registered by this integration
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, "kid_screen_time", suggested_object_id="kid_screen_time")
    hass.states.async_set(entity, "1", {"device_id": "device-phone", "child_id": CHILD})
    aioclient_mock.get(LIST_URL, text="a.example\n")
    controller = MockUser().add_to_hass(hass)
    controller.mock_policy({"entities": {"entity_ids": {entity: True}}})
    data = {"entity_id": entity, "url": LIST_URL, "stop": stop}

    with pytest.raises(Unauthorized):
        await _call_as(hass, controller, "sync_site_list", data)
    site_services.client.async_get_website_restrictions.assert_not_called()

    # The same user may still edit the child's lists through the entity, and an administrator may sync
    await _call_as(hass, controller, "block_site", {"entity_id": entity, "sites": ["a.example"]})
    admin = MockUser(is_owner=True).add_to_hass(hass)
    result = await _call_as(hass, admin, "sync_site_list", data)
    assert result["child_id"] == CHILD


async def test_sync_does_not_follow_a_redirect(hass, site_services, aioclient_mock) -> None:
    aioclient_mock.get(LIST_URL, status=302, headers={"Location": "http://internal.example/gaps.txt"})

    with pytest.raises(HomeAssistantError, match="redirects"):
        await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert aioclient_mock.call_count == 1
    site_services.client.async_update_website_restrictions.assert_not_called()


async def test_sync_reads_a_list_that_starts_with_a_byte_order_mark(hass, site_services, aioclient_mock) -> None:
    aioclient_mock.get(LIST_URL, text="\ufeffa.example\nb.example\n")

    result = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})

    assert result["domains"] == 2
    assert result["ignored_count"] == 0


async def test_sync_stop_sends_at_most_the_tested_batch_per_call(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions
    lists = site_services.client.async_get_website_restrictions
    # 1,300 domains are 2,600 patterns, all added by the list
    aioclient_mock.get(LIST_URL, text=_list_of(1300))
    await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL})
    patterns = [p for domain in _list_of(1300).split("\n") for p in (f"*.{domain}", domain)]
    lists.return_value = {"filter_level": "safeSites", "approved": [], "blocked": patterns}
    update.reset_mock()

    stopped = await _call(hass, "sync_site_list", {"child_id": CHILD, "url": LIST_URL, "stop": True})

    assert [len(call.kwargs["remove"]) for call in update.await_args_list] == [UPDATE_BATCH, 100]
    assert stopped["removed_count"] == 2600


async def test_two_syncs_at_once_keep_both_records(hass, site_services, aioclient_mock) -> None:
    update = site_services.client.async_update_website_restrictions

    async def slow_update(*args, **kwargs):
        await asyncio.sleep(0)
        return {"filter_level": "safeSites", "approved": [], "blocked": [], "covered": {}}

    update.side_effect = slow_update
    aioclient_mock.get(LIST_URL, text="a.example\n")

    await asyncio.gather(
        _call(hass, "sync_site_list", {"child_id": "child-1", "url": LIST_URL}),
        _call(hass, "sync_site_list", {"child_id": "child-2", "url": LIST_URL}),
    )

    saved = await Store(hass, 1, f"{DOMAIN}.site_sync").async_load()
    assert sorted(saved) == ["child-1", "child-2"]
    assert saved["child-1"][LIST_URL] == ["*.a.example", "a.example"]
    assert saved["child-2"][LIST_URL] == ["*.a.example", "a.example"]


# --- sensors ------------------------------------------------------------------


def _sensor_coordinator(websites) -> SimpleNamespace:
    return SimpleNamespace(
        data={"children_data": [{"child_id": CHILD, "websites": websites}]},
        child_device_ids={},
        last_update_success=True,
    )


def test_sensors_show_count_sorted_sites_and_filter_level() -> None:
    coordinator = _sensor_coordinator(
        {"filter_level": "safeSites", "approved": ["*.wikipedia.*"], "blocked": ["b.example", "*.a.example"]}
    )
    blocked = FamilyLinkWebsitesSensor(coordinator, CHILD, "Alex", "blocked")
    approved = FamilyLinkWebsitesSensor(coordinator, CHILD, "Alex", "approved")

    assert blocked.unique_id == f"{DOMAIN}_{CHILD}_blocked_sites"
    # The display name now comes from translations/<lang>.json, so the test checks the key.
    assert blocked.translation_key == "websites_blocked"
    assert blocked.has_entity_name
    assert blocked.available
    assert blocked.native_value == 2
    assert blocked.extra_state_attributes == {
        "child_id": CHILD,
        "child_name": "Alex",
        "filter_level": "safeSites",
        "count": 2,
        "sites": ["*.a.example", "b.example"],
    }
    assert approved.native_value == 1
    assert approved.extra_state_attributes["sites"] == ["*.wikipedia.*"]


def test_sensors_are_unavailable_until_the_lists_are_read() -> None:
    sensor = FamilyLinkWebsitesSensor(_sensor_coordinator(None), CHILD, "Alex", "blocked")
    assert not sensor.available
    assert sensor.native_value is None

    other_child = FamilyLinkWebsitesSensor(_sensor_coordinator({"blocked": []}), "child-2", "Sam", "blocked")
    assert not other_child.available


def test_an_empty_list_counts_zero() -> None:
    sensor = FamilyLinkWebsitesSensor(_sensor_coordinator({"filter_level": "safeSites"}), CHILD, "Alex", "approved")
    assert sensor.available
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes["sites"] == []


def test_a_long_list_is_truncated_in_the_attributes_but_counted_in_full() -> None:
    sites = [f"*.site-{i:04d}.example" for i in range(2000)]
    sensor = FamilyLinkWebsitesSensor(_sensor_coordinator({"blocked": sites}), CHILD, "Alex", "blocked")

    attrs = sensor.extra_state_attributes
    assert sensor.native_value == 2000
    assert attrs["count"] == 2000
    assert attrs["truncated"] is True
    assert 0 < len(attrs["sites"]) < 2000
    assert attrs["sites"] == sorted(sites)[: len(attrs["sites"])]


# --- coordinator --------------------------------------------------------------


def _websites_coordinator(read) -> FamilyLinkDataUpdateCoordinator:
    coordinator = FamilyLinkDataUpdateCoordinator.__new__(FamilyLinkDataUpdateCoordinator)
    coordinator._websites = {}
    coordinator._websites_warned = set()
    coordinator.client = SimpleNamespace(async_get_website_restrictions=AsyncMock(side_effect=read))
    return coordinator


async def test_coordinator_reads_the_lists_at_most_every_refresh_interval(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("custom_components.familylink.coordinator.time", SimpleNamespace(monotonic=lambda: clock[0]))
    lists = {"filter_level": "safeSites", "approved": [], "blocked": ["a.example"]}
    coordinator = _websites_coordinator([lists, {**lists, "blocked": ["b.example"]}])

    assert await coordinator._async_child_websites(CHILD, "Alex") == lists
    clock[0] += WEBSITES_REFRESH - 1
    assert await coordinator._async_child_websites(CHILD, "Alex") == lists
    assert coordinator.client.async_get_website_restrictions.await_count == 1

    clock[0] += 2
    assert (await coordinator._async_child_websites(CHILD, "Alex"))["blocked"] == ["b.example"]
    assert coordinator.client.async_get_website_restrictions.await_count == 2


async def test_coordinator_keeps_the_last_lists_when_a_read_fails(monkeypatch, caplog) -> None:
    clock = [1000.0]
    monkeypatch.setattr("custom_components.familylink.coordinator.time", SimpleNamespace(monotonic=lambda: clock[0]))
    lists = {"filter_level": "safeSites", "approved": [], "blocked": ["a.example"]}
    read = [HomeAssistantError("HTTP 503"), lists, HomeAssistantError("HTTP 503"), HomeAssistantError("HTTP 503")]
    coordinator = _websites_coordinator(read)

    # No lists yet: the sensors stay unavailable, and the failed read is not
    # retried on the next refresh (an account without Chrome fails for good)
    with caplog.at_level(logging.DEBUG):
        assert await coordinator._async_child_websites(CHILD, "Alex") is None
        assert await coordinator._async_child_websites(CHILD, "Alex") is None
    assert coordinator.client.async_get_website_restrictions.await_count == 1
    assert caplog.text.count("Failed to fetch website restrictions") == 1

    clock[0] += WEBSITES_REFRESH + 1
    assert await coordinator._async_child_websites(CHILD, "Alex") == lists

    # A later failure keeps the last lists and is one warning again (the read
    # had worked in between), then debug
    clock[0] += WEBSITES_REFRESH + 1
    with caplog.at_level(logging.DEBUG):
        assert await coordinator._async_child_websites(CHILD, "Alex") == lists
    assert caplog.text.count("Failed to fetch website restrictions") == 2
    assert caplog.records[-1].levelno == logging.WARNING
    clock[0] += WEBSITES_REFRESH + 1
    with caplog.at_level(logging.DEBUG):
        assert await coordinator._async_child_websites(CHILD, "Alex") == lists
    assert caplog.text.count("Failed to fetch website restrictions") == 3
    assert caplog.records[-1].levelno == logging.DEBUG
    assert "again" in caplog.records[-1].getMessage()


async def test_coordinator_passes_on_an_expired_session() -> None:
    coordinator = _websites_coordinator([SessionExpiredError("expired")])
    with pytest.raises(SessionExpiredError):
        await coordinator._async_child_websites(CHILD, "Alex")


def test_a_change_made_from_home_assistant_updates_the_sensors_without_a_read() -> None:
    coordinator = _websites_coordinator([])
    coordinator.store_websites(CHILD, {"filter_level": "safeSites", "approved": [], "blocked": ["a.example"], "covered": {}})
    assert coordinator._websites[CHILD][1] == {"filter_level": "safeSites", "approved": [], "blocked": ["a.example"]}
    coordinator.client.async_get_website_restrictions.assert_not_awaited()
