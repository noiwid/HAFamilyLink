"""Select platform for Google Family Link integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .client.api import FamilyLinkClient
from .const import DOMAIN, LOGGER_NAME
from .permissions import async_check_entity_action
from .coordinator import FamilyLinkDataUpdateCoordinator
from .devices import account_model, ensure_child_device

_LOGGER = logging.getLogger(LOGGER_NAME)

# Restriction levels of the trustedcontacts endpoint. 0 is what an account
# returns before the setting has ever been touched (captured live 2026-08-26)
# and behaves like 1, so both map to "Anyone".
OPTION_ANYONE = "Anyone"
OPTION_CONTACTS_ONLY = "Only contacts I add"
OPTION_CONTACTS_AND_GROUPS = "Contacts I add & limited groups"

OPTION_TO_LEVEL = {
    OPTION_ANYONE: 1,
    OPTION_CONTACTS_ONLY: 3,
    OPTION_CONTACTS_AND_GROUPS: 4,
}
LEVEL_TO_OPTION = {0: OPTION_ANYONE, **{level: option for option, level in OPTION_TO_LEVEL.items()}}

# Chrome web filter modes, as the app names them ("Google Chrome and Web" > "Filters"), issue #211
WEB_FILTER_OPTIONS = {
    "Only approved sites": FamilyLinkClient.WEBSITE_FILTER_APPROVED_ONLY,
    "Try to block explicit sites": FamilyLinkClient.WEBSITE_FILTER_FILTERED,
}
WEB_FILTER_LEVEL_TO_OPTION = {level: option for option, level in WEB_FILTER_OPTIONS.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Family Link select platform."""
    coordinator: FamilyLinkDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    if not coordinator.data or "children_data" not in coordinator.data:
        _LOGGER.error("No children data in coordinator after first refresh")
        return

    for child_data in coordinator.data.get("children_data", []):
        ensure_child_device(hass, coordinator, entry.entry_id, child_data["child_id"], child_data["child_name"])

    entities: list[SelectEntity] = []
    for child_data in coordinator.data.get("children_data", []):
        entities.append(
            FamilyLinkContactRestrictionSelect(coordinator, child_data["child_id"], child_data["child_name"])
        )
        entities.append(FamilyLinkWebFilterSelect(coordinator, child_data["child_id"], child_data["child_name"]))
        for kind in ("approval", "apps_rating"):
            entities.append(FamilyLinkPlaySettingSelect(coordinator, child_data["child_id"], child_data["child_name"], kind))
    async_add_entities(entities)


class FamilyLinkWebFilterSelect(CoordinatorEntity, SelectEntity):
    """The child's Chrome web filter mode: only approved sites, or every site with Google's filter (#211).

    Reads the filter level the coordinator fetched with the site lists, so it
    shares their refresh interval and cache; selecting an option writes it and
    reads the lists back at once.
    """

    _attr_options = list(WEB_FILTER_OPTIONS)
    _attr_icon = "mdi:web-check"

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)
        self._child_id = child_id
        self._child_name = child_name
        self._attr_has_entity_name = True
        self._attr_translation_key = "web_filter"
        self.entity_id = "select." + slugify(f"{child_name} Web Filter")
        self._attr_unique_id = f"{DOMAIN}_{child_id}_web_filter"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this child."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._child_id)},
            name=f"{self._child_name} (Family Link)",
            manufacturer="Google",
            model=account_model(self.coordinator.hass),
        )

    def _websites(self) -> dict[str, Any] | None:
        if not self.coordinator.data or "children_data" not in self.coordinator.data:
            return None
        for child_data in self.coordinator.data["children_data"]:
            if child_data["child_id"] == self._child_id:
                return child_data.get("websites")
        return None

    @property
    def available(self) -> bool:
        """Available once the site lists have been read."""
        return self.coordinator.last_update_success and self._websites() is not None

    @property
    def current_option(self) -> str | None:
        """The option matching the filter level last read (None for a mode not known here)."""
        websites = self._websites() or {}
        level = FamilyLinkClient.website_filter_level(websites.get("filter_level"))
        return WEB_FILTER_LEVEL_TO_OPTION.get(level) if level else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the child ids so services can target this child, and Google's own name of the mode."""
        websites = self._websites() or {}
        return {
            "child_id": self._child_id,
            "child_name": self._child_name,
            "filter_level": websites.get("filter_level"),
        }

    async def async_select_option(self, option: str) -> None:
        """Change the web filter mode."""
        await async_check_entity_action(self)
        level = WEB_FILTER_OPTIONS[option]
        try:
            lists = await self.coordinator.client.async_set_website_filter_level(self._child_id, level)
        except Exception as err:
            # Told to the caller (UI, automation trace), not only logged
            raise HomeAssistantError(f"Failed to set the web filter to '{option}' for {self._child_name}: {err}") from err
        self.coordinator.store_websites(self._child_id, lists)
        _LOGGER.info(f"Set the web filter to '{option}' for {self._child_name}")
        await self.coordinator.async_request_refresh()


class FamilyLinkContactRestrictionSelect(CoordinatorEntity, SelectEntity):
    """Who can call and text the child (Family Link "Allowed calls and texts").

    The level is fetched by the coordinator with the other per-child data, so
    this entity only reads coordinator.data like the rest of the platform and
    benefits from its cache fallback and session-expiry handling.
    """

    _attr_options = list(OPTION_TO_LEVEL)
    _attr_icon = "mdi:phone-lock"

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)
        self._child_id = child_id
        self._child_name = child_name
        self._attr_has_entity_name = True
        self._attr_translation_key = "allowed_calls_texts"
        self.entity_id = "select." + slugify(f"{child_name} Allowed Calls & Texts")
        self._attr_unique_id = f"{DOMAIN}_{child_id}_allowed_calls_texts"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this child."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._child_id)},
            name=f"{self._child_name} (Family Link)",
            manufacturer="Google",
            model=account_model(self.coordinator.hass),
        )

    def _get_child_data(self) -> dict[str, Any] | None:
        """Get coordinator data for this child."""
        if not self.coordinator.data or "children_data" not in self.coordinator.data:
            return None
        for child_data in self.coordinator.data["children_data"]:
            if child_data["child_id"] == self._child_id:
                return child_data
        return None

    @property
    def current_option(self) -> str | None:
        """Return the option matching the level last read by the coordinator."""
        child_data = self._get_child_data()
        if not child_data:
            return None
        level = child_data.get("contact_restriction")
        if level is None:
            return None
        option = LEVEL_TO_OPTION.get(level)
        if option is None:
            _LOGGER.debug(
                f"Unknown contact restriction level {level} for {self._child_name}"
            )
        return option

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the child ids so services can target this child."""
        attributes: dict[str, Any] = {
            "child_id": self._child_id,
            "child_name": self._child_name,
        }
        child_data = self._get_child_data()
        if child_data:
            attributes["restriction_level"] = child_data.get("contact_restriction")
        return attributes

    async def async_select_option(self, option: str) -> None:
        """Change who can call and text the child."""
        await async_check_entity_action(self)
        level = OPTION_TO_LEVEL[option]
        success = await self.coordinator.client.async_set_contact_restriction(
            level, account_id=self._child_id
        )
        if not success:
            raise HomeAssistantError(f"Failed to set allowed calls and texts to '{option}' for {self._child_name}")
        _LOGGER.info(f"Set allowed calls and texts to '{option}' for {self._child_name}")
        await self.coordinator.async_request_refresh()


class FamilyLinkPlaySettingSelect(CoordinatorEntity, SelectEntity):
    """A Google Play setting of the child, writable (#239).

    ``kind`` "approval": the purchase and download approval mode, under the
    names of the read-only sensor. "apps_rating": the highest apps & games
    rating allowed, as Google labels it for the account's region ("PEGI 16"),
    so its options are the ones Google listed at the last reading.
    """

    def __init__(
        self,
        coordinator: FamilyLinkDataUpdateCoordinator,
        child_id: str,
        child_name: str,
        kind: str,
    ) -> None:
        """Initialize the select; ``kind`` is "approval" or "apps_rating"."""
        super().__init__(coordinator)
        self._child_id = child_id
        self._child_name = child_name
        self._kind = kind
        if kind == "approval":
            self._attr_has_entity_name = True
            self._attr_translation_key = "play_purchase_approvals"
            self.entity_id = "select." + slugify(f"{child_name} Play Purchase Approvals")
            self._attr_icon = "mdi:cart-check"
        else:
            self._attr_has_entity_name = True
            self._attr_translation_key = "play_apps_rating"
            self.entity_id = "select." + slugify(f"{child_name} Play Apps & Games Rating")
            self._attr_icon = "mdi:google-play"
        # "_setting": the read-only sensors already use familylink_<child>_play_<kind>
        self._attr_unique_id = f"{DOMAIN}_{child_id}_play_{kind}_setting"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this child."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._child_id)},
            name=f"{self._child_name} (Family Link)",
            manufacturer="Google",
            model=account_model(self.coordinator.hass),
        )

    def _settings(self) -> dict[str, Any] | None:
        for child_data in (self.coordinator.data or {}).get("children_data", []):
            if child_data["child_id"] == self._child_id:
                return child_data.get("play_settings")
        return None

    def _choice(self) -> dict[str, Any] | None:
        return (self._settings() or {}).get(self._kind)

    @property
    def available(self) -> bool:
        """Available once Google returned this setting."""
        return self.coordinator.last_update_success and self._choice() is not None

    @property
    def options(self) -> list[str]:
        """The approval modes, or the ratings Google offers this child."""
        if self._kind == "approval":
            return list(FamilyLinkClient.PLAY_APPROVAL_NAMES.values())
        return [label for label in ((self._choice() or {}).get("options") or {}).values() if label]

    @property
    def current_option(self) -> str | None:
        """The mode's name or the rating's label; None for a value not known here."""
        choice = self._choice()
        if not choice:
            return None
        if self._kind == "approval":
            return FamilyLinkClient.PLAY_APPROVAL_NAMES.get(choice["value"])
        return choice.get("label")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The child ids, and Google's own value."""
        return {
            "child_id": self._child_id,
            "child_name": self._child_name,
            "value": (self._choice() or {}).get("value"),
        }

    async def async_select_option(self, option: str) -> None:
        """Write the setting to Google, keep the value Google confirmed."""
        await async_check_entity_action(self)
        settings, choice = self._settings() or {}, self._choice() or {}
        if self._kind == "approval":
            values = {name: value for value, name in FamilyLinkClient.PLAY_APPROVAL_NAMES.items()}
        else:
            values = {label: value for value, label in (choice.get("options") or {}).items()}
        if option not in values:
            raise HomeAssistantError(f"Unknown Google Play option '{option}' for {self._child_name}")
        try:
            confirmed = await self.coordinator.client.async_set_play_setting(
                self._child_id, self._kind, values[option], settings.get("apps_category")
            )
        except Exception as err:  # noqa: BLE001 - shown to the user as the reason of the refusal
            raise HomeAssistantError(f"Failed to set the Google Play setting to '{option}' for {self._child_name}: {err}") from err
        self.coordinator.store_play_setting(self._child_id, self._kind, confirmed)
        _LOGGER.info(f"Set the Google Play {self._kind} of {self._child_name} to '{option}'")
        self.coordinator.async_update_listeners()
