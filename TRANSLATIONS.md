# Translations

Entity names, service names and fields, the options screen and the Play purchase approval
states are translated in `custom_components/familylink/translations/<lang>.json`:
`en`, `de`, `es`, `fr`, `he`, `nl`, `pl`, 380 keys each. `strings.json` is the English
source used by Home Assistant's tooling: change it together with `translations/en.json`.

Entities use `has_entity_name = True` + `_attr_translation_key`, so the displayed name
follows the Home Assistant language. Home Assistant loads `en.json` as the base and
overlays the active language key by key: any other language, or a missing key, shows
English.

- **Entity ids do not follow the translation.** Each entity sets the id it had before the
  names were translated (built from its English name, e.g. `sensor.<child>_daily_screen_time`,
  `button.<device>_15min`), on a new install too and whatever the language. An entity
  already registered keeps its id. Only the displayed names change.
- **Select values stay stable.** Polish display translations for the web filter,
  allowed calls and Play apps rating use the raw values returned by Google. Keep these
  display-only aliases in `translations/pl.json`. The English source files validated
  by hassfest accept only slugs as state keys. Regional rating codes such as PEGI keep
  their original labels.
- The next-restriction sensor keeps its existing state for automations. Polish Home
  Assistant also provides a localized `restriction_description` attribute.
- Translation files are cached by Home Assistant: restart it after changing them.

## Adding or completing a language

1. Copy `translations/en.json` to `translations/<lang>.json` (the HA language code) and
   translate the values. Keep every key, and keep `{placeholders}` such as `{rank}` and
   `{minutes}` as they are. A partial file works: the missing keys show in English.
   `tools/merge_lang.py <lang> flat.json` can fill the gaps of an existing file from a flat
   `{"entity.sensor.screen_time.name": "...", ...}` map; it refuses missing or unexpected
   keys and mismatched placeholders.
2. Run `python tools/validate.py` (needs PyYAML). It checks that every `translation_key`
   used in the code exists in `strings.json`, `en.json` and `pl.json`, that the services
   match `services.yaml`, that placeholders agree, and prints the key coverage of each
   language. It exits with an error when something is missing.
3. No URL in the texts: hassfest rejects them.

## Adding a translated entity or service

- Entity: set `_attr_has_entity_name = True` and `_attr_translation_key`, and also
  `self.entity_id = "<platform>." + slugify(...)` so its id does not depend on the
  language. Add the `entity.<platform>.<key>.name` to `strings.json` and every
  `translations/*.json`.
- Service: add `services.<service>` (name, description, fields) to `strings.json` and every
  `translations/*.json`, matching `services.yaml`.
