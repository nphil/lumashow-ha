"""The forms of the *Chores* entry: which displays get the list, and adding and changing a chore."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult, ConfigSubentryFlow, OptionsFlow, SubentryFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .chores import (
    CONF_ENTITY,
    CONF_MINUTES,
    CONF_NUMBER,
    CONF_STATES,
    CONF_WHEN,
    CONF_WORDS,
    DEFAULT_MINUTES,
    OPT_DISPLAYS,
    WHEN,
    Found,
    is_chores,
    kind_of,
    suggestions,
)
from .const import DOMAIN
from .todo_lists import shared as shared_todo_lists

AUTO = "auto"
ENTITY_DOMAINS = ["binary_sensor", "sensor", "input_boolean", "input_number", "number", "switch", "counter", "select", "input_select"]


@callback
def display_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if not is_chores(entry)]


@callback
def default_displays(hass: HomeAssistant) -> list[str]:
    """The displays that show lists (they have to-do lists ticked); when none has, all of them."""
    displays = display_entries(hass)
    showing = [entry for entry in displays if shared_todo_lists(entry.options)]
    return [entry.entry_id for entry in showing or displays]


@callback
def displays_schema(hass: HomeAssistant, chosen: list[str]) -> vol.Schema:
    options = [selector.SelectOptionDict(value=entry.entry_id, label=entry.title) for entry in display_entries(hass)]
    return vol.Schema(
        {
            vol.Optional(OPT_DISPLAYS, default=[e for e in chosen if any(o["value"] == e for o in options)]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True, mode=selector.SelectSelectorMode.LIST)
            )
        }
    )


class ChoresOptionsFlow(OptionsFlow):
    """On which displays the chores list is shown."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_displays()

    async def async_step_displays(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={OPT_DISPLAYS: user_input.get(OPT_DISPLAYS, [])})
        return self.async_show_form(step_id="displays", data_schema=displays_schema(self.hass, self.config_entry.options.get(OPT_DISPLAYS, [])))


class ChoreSubentryFlow(ConfigSubentryFlow):
    """Adds a chore (a ready-made one with one tap, or the form) or changes one."""

    _found: list[Found]

    def __getattr__(self, name: str) -> Any:
        # The menu's choices: `suggest_<n>` is the n-th ready-made chore.
        if name.startswith("async_step_suggest_"):
            return functools.partial(self._suggested, int(name.rpartition("_")[2]))
        raise AttributeError(name)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self._found = suggestions(self.hass, self._get_entry())
        if not self._found:
            return await self.async_step_own()
        options = {f"suggest_{index}": found.name for index, found in enumerate(self._found)}
        options["own"] = "Something else"
        return self.async_show_menu(step_id="user", menu_options=options)

    async def _suggested(self, index: int, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        found = self._found[index]
        return self.async_create_entry(title=found.name, data=found.data)

    async def async_step_own(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._form("own", user_input, {}, None)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        values = {"name": sub.title, **sub.data}
        return await self._form("reconfigure", user_input, values, sub.data)

    async def _form(
        self, step_id: str, user_input: dict[str, Any] | None, values: Mapping[str, Any], old: Mapping[str, Any] | None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            values = dict(user_input)
            entity_id = values[CONF_ENTITY]
            kind = kind_of(self.hass, entity_id)
            when = values.get(CONF_WHEN, AUTO)
            if when == AUTO:
                when = {"on": "on", "number": "below", "enum": "is"}[kind]
            minutes = int(values.get(CONF_MINUTES, DEFAULT_MINUTES[kind]))
            name = values["name"].strip()
            data: dict[str, Any] = {CONF_ENTITY: entity_id, CONF_WHEN: when, CONF_MINUTES: minutes}
            if not name:
                errors["name"] = "need_name"
            if when in ("on", "off") and kind != "on":
                errors[CONF_WHEN] = "not_on_off"
            elif when in ("above", "below"):
                if kind != "number":
                    errors[CONF_WHEN] = "not_a_number"
                elif CONF_NUMBER not in values:
                    errors[CONF_NUMBER] = "need_number"
                else:
                    data[CONF_NUMBER] = values[CONF_NUMBER]
            elif when == "is":
                if states := [s for s in values.get(CONF_STATES, []) if s]:
                    data[CONF_STATES] = states
                else:
                    errors[CONF_STATES] = "need_states"
            if not errors:
                return self._finish(name, data, old)
            # Shown again with what fits this entity filled in.
            values = {**values, CONF_WHEN: when, CONF_MINUTES: minutes}
        return self.async_show_form(step_id=step_id, data_schema=self._schema(values), errors=errors)

    def _finish(self, name: str, data: dict[str, Any], old: Mapping[str, Any] | None) -> SubentryFlowResult:
        if old is None:
            return self.async_create_entry(title=name, data=data)
        same = all(old.get(key) == data.get(key) for key in (CONF_ENTITY, CONF_WHEN, CONF_NUMBER, CONF_STATES))
        if same and CONF_WORDS in old:
            data[CONF_WORDS] = old[CONF_WORDS]
        return self.async_update_and_abort(self._get_entry(), self._get_reconfigure_subentry(), title=name, data=data)

    def _schema(self, values: Mapping[str, Any]) -> vol.Schema:
        state = self.hass.states.get(values.get(CONF_ENTITY, ""))
        known = list(state.attributes.get("options") or []) if state else []
        schema = vol.Schema(
            {
                vol.Required("name"): selector.TextSelector(),
                vol.Required(CONF_ENTITY): selector.EntitySelector(selector.EntitySelectorConfig(domain=ENTITY_DOMAINS)),
                vol.Optional(CONF_WHEN, default=AUTO): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=[AUTO, *WHEN], translation_key="chore_when", mode=selector.SelectSelectorMode.DROPDOWN)
                ),
                vol.Optional(CONF_NUMBER): selector.NumberSelector(selector.NumberSelectorConfig(step="any", mode=selector.NumberSelectorMode.BOX)),
                vol.Optional(CONF_STATES): selector.SelectSelector(selector.SelectSelectorConfig(options=known, multiple=True, custom_value=True)),
                vol.Optional(CONF_MINUTES): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=10080, step=1, unit_of_measurement="min", mode=selector.NumberSelectorMode.BOX)
                ),
            }
        )
        return self.add_suggested_values_to_schema(schema, values)
