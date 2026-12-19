"""The setup form says where the session comes from in the language of Home Assistant."""

from __future__ import annotations

import pytest

from custom_components.familylink.config_flow import ConfigFlow


@pytest.mark.parametrize(("language", "source", "text"), [
    ("pl", "file", "Plik lokalny (/share/familylink/)"),
    ("fr", "managed_addon", "Serveur d'authentification détecté"),
    ("it", None, "Manual authentication server"),  # a language the integration lacks: English
])
async def test_auth_source_is_translated(hass, language, source, text) -> None:
    hass.config.language = language
    flow = ConfigFlow()
    flow.hass = hass
    flow._detected_source = source

    form = await flow.async_step_configure(None)

    assert form["description_placeholders"] == {"auth_source": text}
