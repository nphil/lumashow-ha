"""Chores that come by themselves: the rules of the *Chores* entry, and the list they keep.

The entry has one subentry per chore: an entity and a condition of it. While the condition holds for its time, the list has an item for the chore;
when it holds no longer, the item is ticked (and whoever ticks it first, it comes back only after the condition has ended and begun anew). The list
also takes items made by hand or by an automation. Ticked items leave after a week. What is kept over a restart is written only when it changes.
"""

from __future__ import annotations

import datetime as dt
import functools
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The entry that keeps the chores (a display's entry has no kind).
CONF_KIND: Final = "kind"
KIND_CHORES: Final = "chores"
UNIQUE_ID: Final = "chores"
OPT_DISPLAYS: Final = "displays"  # the entries of the displays the list is shared with
SUBENTRY_CHORE: Final = "chore"

# A chore's data.
CONF_ENTITY: Final = "entity_id"
CONF_WHEN: Final = "when"  # one of WHEN
CONF_NUMBER: Final = "number"
CONF_STATES: Final = "states"
CONF_MINUTES: Final = "minutes"
CONF_WORDS: Final = "words"  # what the item's description says (a suggestion's; else it is made from the entity and the condition)
WHEN: Final = ("on", "off", "above", "below", "is")

# A number ends its condition only past this part of the limit, so that it does not flicker.
MARGIN: Final = 0.05
# Minutes a condition must hold, by kind of entity, when the person says none.
DEFAULT_MINUTES: Final = {"on": 0, "number": 10, "enum": 0}
DONE_FOR: Final = dt.timedelta(days=7)
TIDY_EVERY: Final = dt.timedelta(hours=1)


@dataclass(frozen=True)
class Suggestion:
    """A ready-made chore for a device's entity, found by the platform that made the entity and its translation key (or unique id)."""

    platform: str
    domain: str
    key: str
    name: str
    words: str
    when: str
    number: float | None = None
    minutes: int = 0


SUGGESTIONS: Final = (
    Suggestion("poobots", "binary_sensor", "waste_drawer_full", "Empty the waste drawer", "Waste drawer full", "on"),
    Suggestion("poobots", "sensor", "litter_level", "Refill the litter", "Litter low", "below", number=60, minutes=60),
    Suggestion("poobots", "binary_sensor", "hopper_empty", "Fill the litter hopper", "Litter hopper empty", "on"),
    Suggestion("poobots", "binary_sensor", "laser_dirty", "Clean the lasers", "Lasers dirty", "on", minutes=60),
)


@dataclass(frozen=True)
class Found:
    """A suggestion with the entity it is for."""

    name: str
    data: dict[str, Any]


def is_chores(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_KIND) == KIND_CHORES


@callback
def chores_entry(hass: HomeAssistant) -> ConfigEntry | None:
    return next((entry for entry in hass.config_entries.async_entries(DOMAIN) if is_chores(entry)), None)


@callback
def chores_list_of(hass: HomeAssistant, display_entry_id: str) -> str | None:
    """The chores list's entity id when the display's entry shares it, else ``None``."""
    entry = chores_entry(hass)
    if entry is None or entry.disabled_by or display_entry_id not in (entry.options.get(OPT_DISPLAYS) or ()):
        return None
    return er.async_get(hass).async_get_entity_id("todo", DOMAIN, entry.entry_id)


@callback
def suggestions(hass: HomeAssistant, entry: ConfigEntry) -> list[Found]:
    """The ready-made chores there are devices for, without those whose entity already has a chore."""
    registry = er.async_get(hass)
    taken = {sub.data.get(CONF_ENTITY) for sub in entry.subentries.values()}
    matches: list[tuple[Suggestion, er.RegistryEntry]] = []
    for suggestion in SUGGESTIONS:
        matches.extend(
            (suggestion, found)
            for found in registry.entities.values()
            if found.platform == suggestion.platform
            and found.domain == suggestion.domain
            and found.disabled_by is None
            and (found.translation_key == suggestion.key or str(found.unique_id).endswith(f"_{suggestion.key}"))
        )
    devices = dr.async_get(hass)
    robots = {found.device_id for _, found in matches}
    out = []
    for suggestion, found in matches:
        if found.entity_id in taken:
            continue
        name = suggestion.name
        if len(robots) > 1 and found.device_id and (device := devices.async_get(found.device_id)):
            name = f"{name} ({device.name_by_user or device.name})"
        data: dict[str, Any] = {
            CONF_ENTITY: found.entity_id,
            CONF_WHEN: suggestion.when,
            CONF_MINUTES: suggestion.minutes,
            CONF_WORDS: suggestion.words,
        }
        if suggestion.number is not None:
            data[CONF_NUMBER] = suggestion.number
        out.append(Found(name, data))
    return out


def number_of(text: str) -> float | None:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


@callback
def kind_of(hass: HomeAssistant, entity_id: str) -> str:
    """``on``, ``number`` or ``enum``: what conditions fit an entity, and so what a chore begins with."""
    domain = entity_id.partition(".")[0]
    if domain in ("binary_sensor", "input_boolean", "switch"):
        return "on"
    if domain in ("number", "input_number", "counter"):
        return "number"
    state = hass.states.get(entity_id)
    attrs = state.attributes if state else {}
    registered = er.async_get(hass).async_get(entity_id)
    capabilities = (registered.capabilities or {}) if registered else {}
    if domain in ("select", "input_select") or "options" in attrs or "options" in capabilities or attrs.get("device_class") == "enum":
        return "enum"
    if "state_class" in capabilities or "state_class" in attrs or "unit_of_measurement" in attrs:
        return "number"
    return "number" if state and number_of(state.state) is not None else "enum"


def judge(rule: Mapping[str, Any], state: str) -> tuple[bool, bool]:
    """``(holds, ended)`` for a state that is known. Between the two (a number within the margin, a text that is no number) both are false."""
    when = rule[CONF_WHEN]
    if when in ("on", "off"):
        holds = state == (STATE_ON if when == "on" else STATE_OFF)
        return holds, not holds
    if when == "is":
        holds = state in rule.get(CONF_STATES, ())
        return holds, not holds
    value = number_of(state)
    if value is None:
        return False, False
    limit = float(rule[CONF_NUMBER])
    margin = abs(limit) * MARGIN
    if when == "below":
        return value < limit, value >= limit + margin
    return value > limit, value <= limit - margin


def words_of(rule: Mapping[str, Any], state: State) -> str:
    """What an item says of its condition ("Waste drawer full")."""
    if words := rule.get(CONF_WORDS):
        return words
    name = state.name
    when = rule[CONF_WHEN]
    if when in ("on", "off"):
        return f"{name} is {when}"
    if when == "is":
        return f"{name} is {state.state}"
    unit = state.attributes.get("unit_of_measurement") or ""
    return f"{name} is {when} {float(rule[CONF_NUMBER]):g}{' ' if unit and unit != '%' else ''}{unit}"


class ChoreBook:
    """The items of the chores list, and where each chore's condition stands. The only writer of both."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        # Items in the list's order: uid, summary, status, description, due (date, ISO), completed (instant, ISO), rule (a chore made it).
        self.items: list[dict[str, Any]] = []
        # By subentry id: since (instant the condition has held from), made (this run's item was made), rule and title as judged last.
        self.runs: dict[str, dict[str, Any]] = {}
        self.listener: Callable[[], None] | None = None
        self._dirty = False
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._watching: CALLBACK_TYPE | None = None

    async def async_start(self) -> None:
        kept = await self.store.async_load() or {}
        self.items = list(kept.get("items", []))
        self.runs = dict(kept.get("runs", {}))
        self._unsubs.append(async_track_time_interval(self.hass, self._tidy_due, TIDY_EVERY, cancel_on_shutdown=True))
        self._unsubs.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed))
        self._tidy()
        self.rules_changed()

    async def async_stop(self) -> None:
        for unsub in (*self._unsubs, *self._timers.values(), self._watching):
            if unsub:
                unsub()
        self._unsubs.clear()
        self._timers.clear()
        self._watching = None
        if self._dirty:
            await self.store.async_save(self._stored())
            self._dirty = False

    def _stored(self) -> dict[str, Any]:
        return {"items": self.items, "runs": self.runs}

    def _changed(self) -> None:
        self._dirty = True
        self.store.async_delay_save(self._stored, 1)
        if self.listener:
            self.listener()

    # -- the chores --------------------------------------------------------------------------------------------------------------------

    @property
    def rules(self) -> Mapping[str, Any]:
        return {sid: sub for sid, sub in self.entry.subentries.items() if sub.subentry_type == SUBENTRY_CHORE}

    @callback
    def rules_changed(self) -> None:
        """A chore was added, changed or removed (or the book opened): the items and timers follow, and each condition is judged."""
        rules = self.rules
        changed = False
        for gone in [sid for sid in self.runs if sid not in rules]:
            del self.runs[gone]
            changed = True
        kept = [item for item in self.items if not item.get("rule") or item["uid"] in rules]
        changed = changed or len(kept) != len(self.items)
        self.items = kept
        for sid, sub in rules.items():
            run = self.runs.get(sid)
            data = dict(sub.data)
            if run is None:
                self.runs[sid] = {"since": None, "made": False, "rule": data, "title": sub.title}
                changed = True
                continue
            item = self.item(sid)
            if run["rule"] != data:
                # Another condition: the run begins again. An item that is open stays, and ends when the new condition ends.
                run.update(since=None, made=bool(item and item["status"] == "needs_action"), rule=data)
                self._cancel(sid)
                changed = True
            if run["title"] != sub.title:
                run["title"] = sub.title
                if item:
                    item["summary"] = sub.title
                changed = True
        if self._watching:
            self._watching()
            self._watching = None
        entities = sorted({sub.data[CONF_ENTITY] for sub in rules.values()})
        if entities:
            self._watching = async_track_state_change_event(self.hass, entities, self._state_changed)
        if changed:
            self._changed()
        for sid in rules:
            self._judge(sid)

    @callback
    def _registry_changed(self, event: Event) -> None:
        """A chore's entity was renamed: the chore follows it."""
        if event.data["action"] != "update" or not (old := event.data.get("old_entity_id")):
            return
        for sub in list(self.rules.values()):
            if sub.data[CONF_ENTITY] == old:
                self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, CONF_ENTITY: event.data["entity_id"]})

    @callback
    def _state_changed(self, event: Event) -> None:
        for sid, sub in self.rules.items():
            if sub.data[CONF_ENTITY] == event.data["entity_id"]:
                self._judge(sid)

    def _cancel(self, sid: str) -> None:
        if cancel := self._timers.pop(sid, None):
            cancel()

    @callback
    def _timer(self, sid: str, _now: dt.datetime) -> None:
        self._timers.pop(sid, None)
        self._judge(sid)

    @callback
    def _judge(self, sid: str) -> None:
        sub = self.entry.subentries.get(sid)
        if sub is None:
            return
        rule = sub.data
        state = self.hass.states.get(rule[CONF_ENTITY])
        # Not there, unavailable or unknown: nothing is known, so nothing changes.
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        holds, ended = judge(rule, state.state)
        run = self.runs[sid]
        now = dt_util.utcnow()
        if ended:
            self._cancel(sid)
            if run["since"] is None and not run["made"]:
                return
            run.update(since=None, made=False)
            if (item := self.item(sid)) and item["status"] == "needs_action":
                self._set_status(item, "completed")
            self._changed()
            return
        if not holds:
            return
        if run["since"] is None:
            run["since"] = now.isoformat()
            self._changed()
        if run["made"]:
            return
        since = dt_util.parse_datetime(run["since"], raise_on_error=True)
        due = since + dt.timedelta(minutes=rule.get(CONF_MINUTES, 0))
        if now < due:
            self._cancel(sid)
            self._timers[sid] = async_track_point_in_utc_time(self.hass, functools.partial(self._timer, sid), due)
            return
        self._cancel(sid)
        run["made"] = True
        self._make(sid, sub.title, f"{words_of(rule, state)} since {dt_util.as_local(since):%H:%M}")
        self._changed()

    def _make(self, sid: str, title: str, description: str) -> None:
        item = self.item(sid)
        if item is None:
            item = {"uid": sid, "rule": True}
            self.items.append(item)
        item.update(summary=title, status="needs_action", description=description, due=dt_util.now().date().isoformat(), completed=None)

    # -- the items ----------------------------------------------------------------------------------------------------------------------

    def item(self, uid: str) -> dict[str, Any] | None:
        return next((item for item in self.items if item["uid"] == uid), None)

    def _set_status(self, item: dict[str, Any], status: str) -> None:
        if item["status"] != status:
            item["status"] = status
            item["completed"] = dt_util.utcnow().isoformat() if status == "completed" else None

    @callback
    def add(self, uid: str, summary: str, status: str, description: str | None, due: str | None) -> None:
        item = {"uid": uid, "summary": summary, "status": "needs_action", "description": description, "due": due, "completed": None}
        self._set_status(item, status)
        self.items.append(item)
        self._changed()

    @callback
    def update(self, uid: str, summary: str, status: str, description: str | None, due: str | None) -> bool:
        if (item := self.item(uid)) is None:
            return False
        item.update(summary=summary, description=description, due=due)
        self._set_status(item, status)
        self._changed()
        return True

    @callback
    def delete(self, uids: list[str]) -> None:
        kept = [item for item in self.items if item["uid"] not in uids]
        if len(kept) != len(self.items):
            self.items = kept
            self._changed()

    @callback
    def _tidy(self) -> None:
        """Ticked items leave the list after a week."""
        oldest = dt_util.utcnow() - DONE_FOR
        kept = [
            item
            for item in self.items
            if item["status"] != "completed" or not item["completed"] or dt_util.parse_datetime(item["completed"], raise_on_error=True) > oldest
        ]
        if len(kept) != len(self.items):
            self.items = kept
            self._changed()

    @callback
    def _tidy_due(self, _now: dt.datetime) -> None:
        self._tidy()
