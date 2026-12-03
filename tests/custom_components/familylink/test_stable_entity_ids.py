"""The translated names of #271 keep the entity ids of before, on a new install too."""

from __future__ import annotations

from unittest.mock import MagicMock

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.familylink.button import FamilyLinkTimeBonusButton
from custom_components.familylink.const import DOMAIN
from custom_components.familylink.number import FamilyLinkDailyLimitNumber
from custom_components.familylink.sensor import (
    FamilyLinkDeviceDailyScreenTimeSensor,
    FamilyLinkScreenTimeSensor,
    FamilyLinkTopAppSensor,
)
from custom_components.familylink.switch import FamilyLinkStrictModeSwitch
from custom_components.familylink.time import BOUND_START, FamilyLinkSchoolTimeTime


def _coordinator() -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = {"children_data": []}
    coordinator.child_device_ids = {}
    return coordinator


def test_the_ids_are_the_ones_of_before_the_translated_names() -> None:
    c = _coordinator()
    cases = {
        FamilyLinkScreenTimeSensor(c, "total", "c1", "Alex"): "sensor.alex_daily_screen_time",
        FamilyLinkDeviceDailyScreenTimeSensor(c, "c1", "Alex", "d1", "Pixel 7"): "sensor.pixel_7_daily_screen_time",
        FamilyLinkTimeBonusButton(c, {"id": "d1", "name": "Pixel 7"}, "c1", "Alex", 15): "button.pixel_7_15min",
        FamilyLinkTopAppSensor(c, 1, "c1", "Alex"): "sensor.alex_top_app_1",
        FamilyLinkDailyLimitNumber(c, "c1", "Alex", 1): "number.alex_family_link_monday_limit",
        FamilyLinkSchoolTimeTime(c, "c1", "Alex", 3, BOUND_START): "time.alex_family_link_wednesday_school_time_start",
        FamilyLinkStrictModeSwitch(c, "c1", "Alex"): "switch.alex_family_link_strict_mode",
    }
    for entity, entity_id in cases.items():
        assert entity.entity_id == entity_id


async def test_a_new_install_in_another_language_gets_the_old_id(hass) -> None:
    hass.config.language = "fr"
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    platform.config_entry = entry

    await platform.async_add_entities([
        FamilyLinkScreenTimeSensor(_coordinator(), "total", "c1", "Alex"),
        FamilyLinkDeviceDailyScreenTimeSensor(_coordinator(), "c1", "Alex", "d1", "Pixel 7"),
    ])

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_c1_screen_time_total") == "sensor.alex_daily_screen_time"
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_c1_d1_daily_screen_time") == "sensor.pixel_7_daily_screen_time"


async def test_a_registered_entity_keeps_its_id(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", DOMAIN, f"{DOMAIN}_c1_d1_daily_screen_time", suggested_object_id="renamed_by_me")
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    platform.config_entry = entry

    entity = FamilyLinkDeviceDailyScreenTimeSensor(_coordinator(), "c1", "Alex", "d1", "Pixel 7")
    await platform.async_add_entities([entity])

    assert entity.entity_id == "sensor.renamed_by_me"
