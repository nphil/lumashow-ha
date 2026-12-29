"""Module ``todo``: the to-do lists the person shared with a device that draws lists (a wall's Family Hub).

The person ticks the lists in the device's options (*To-do lists for the device*; nothing is shared by default). The lists are Home Assistant's
own ``todo.*`` entities. The device receives the items of those lists and nothing else, and may add, change, tick and delete items as far as the
list itself can. Changes are made by Home Assistant's ``todo`` services, so Home Assistant checks them and the logbook names the device.

Each list is sent as a ``snapshot`` of one or more parts when the session begins, when the list changes (at most one send a second per list,
the last change within it is the one sent), when the device asks (``refresh``, at most every 10 s per list) and every 15 minutes. A snapshot
whose items are the ones the device already has is not sent again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import hashlib
import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

import voluptuous as vol
from homeassistant.components.todo.const import DATA_COMPONENT, TodoItemStatus, TodoListEntityFeature
from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .calendar import cut, parts_of
from .chores import KIND_CHORES, chores_list_of
from .const import CALL_TIMEOUT, DOMAIN, OPT_TODO_LISTS
from .hub import module_handlers

if TYPE_CHECKING:
    from .hub import Hub

_LOGGER = logging.getLogger(__name__)

MODULE: Final = "todo"
VERSION: Final = 1
# Seconds between two sends of one list when it changes, and between two answers to the device's `refresh`.
MIN_GAP: Final = 1.0
MIN_REFRESH: Final = 10.0
EVERY: Final = 15 * 60.0
# At most this many lists are shared with a device, and this many items are sent of one (finished ones are left out first).
MAX_LISTS: Final = 8
MAX_ITEMS: Final = 500
TEXT: Final = 200
NOTE: Final = 500

_NOT_SHARED: Final = "That list is not shared with this device."
_GONE: Final = "That item is no longer on the list."


class _Refused(Exception):
    """A change that is not made; the message is the sentence the device shows."""


def shared(options: Mapping[str, Any]) -> list[str]:
    """The to-do lists shared with a device, in the order the person listed them: ``todo`` entities only, no repeats."""
    chosen = options.get(OPT_TODO_LISTS)
    out: list[str] = []
    for entity_id in chosen if isinstance(chosen, list) else []:
        if isinstance(entity_id, str) and entity_id.startswith("todo.") and entity_id not in out:
            out.append(entity_id)
    return out[:MAX_LISTS]


def lists_of(hass: HomeAssistant, hub: Hub) -> list[str]:
    """The lists a device is given: those ticked for it, and the chores list when the *Chores* entry shares it with this device."""
    ticked = shared(hub.options)
    chores = chores_list_of(hass, hub.entry.entry_id)
    if chores is None:
        return ticked
    return [*[entity_id for entity_id in ticked if entity_id != chores][: MAX_LISTS - 1], chores]


@callback
def async_reshare(hass: HomeAssistant) -> None:
    """Reconnects the displays whose lists are not what they were offered (the chores list came, went, or was shared elsewhere)."""
    module = module_handlers(hass).get(MODULE)
    if isinstance(module, TodoModule):
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            hub = entry.runtime_data
            offered = module.offered.get(entry.entry_id)
            if offered is not None and offered != lists_of(hass, hub):
                hass.config_entries.async_schedule_reload(entry.entry_id)


def items_of(raw: list[Any]) -> list[dict[str, Any]]:
    """A list's ``TodoItem``s as the device draws them, in the list's order, at most MAX_ITEMS (finished ones are dropped first)."""
    items: list[dict[str, Any]] = []
    for todo in raw:
        if not todo.uid:
            continue
        item: dict[str, Any] = {"id": todo.uid, "text": cut(todo.summary, TEXT), "done": todo.status == TodoItemStatus.COMPLETED}
        if isinstance(todo.due, dt.datetime):
            item["due"] = dt_util.as_local(todo.due).isoformat()
        elif todo.due is not None:
            item["due"] = todo.due.isoformat()
        if note := cut(todo.description, NOTE):
            item["note"] = note
        items.append(item)
    excess = len(items) - MAX_ITEMS
    if excess > 0:
        kept = []
        for item in items:
            if excess and item["done"]:
                excess -= 1
                continue
            kept.append(item)
        items = kept[:MAX_ITEMS]
    return items


def can_of(features: int) -> list[str]:
    """What a list allows, from its entity's supported features."""
    wanted = {
        "add": TodoListEntityFeature.CREATE_TODO_ITEM,
        "edit": TodoListEntityFeature.UPDATE_TODO_ITEM,
        "delete": TodoListEntityFeature.DELETE_TODO_ITEM,
        "due": TodoListEntityFeature.SET_DUE_DATE_ON_ITEM | TodoListEntityFeature.SET_DUE_DATETIME_ON_ITEM,
    }
    return [name for name, feature in wanted.items() if features & feature]


def _new_text(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise _Refused("An item needs some text.")
    if len(text) > TEXT:
        raise _Refused(f"An item can be at most {TEXT} characters.")
    return text


def _due_field(value: Any, features: int) -> dict[str, Any]:
    """The service field for a due date (``None``: clear it), refused when the list cannot keep it."""
    date = features & TodoListEntityFeature.SET_DUE_DATE_ON_ITEM
    moment = features & TodoListEntityFeature.SET_DUE_DATETIME_ON_ITEM
    if value is None:
        if not date and not moment:
            raise _Refused("That list does not keep due dates.")
        return {"due_date" if date else "due_datetime": None}
    try:
        if isinstance(value, str) and len(value) == 10:
            if not date:
                raise _Refused("That list does not keep a due date without a time.")
            return {"due_date": dt.date.fromisoformat(value)}
        when = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        when = None
    if when is None or when.tzinfo is None:
        raise _Refused("That due date cannot be read.")
    if not moment:
        raise _Refused("That list does not keep a due time.")
    return {"due_datetime": when}


class TodoModule:
    """The owner of module ``todo`` (registered in ``hass.data`` for the hubs to offer and to call)."""

    version = VERSION

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._watches: dict[str, _Watch] = {}
        # What each device was offered at its last hello, by entry id.
        self.offered: dict[str, list[str]] = {}

    def offers(self, hub: Hub) -> bool:
        lists = self.offered[hub.entry.entry_id] = lists_of(self.hass, hub)
        return bool(lists)

    async def async_session(self, hub: Hub, up: bool) -> None:
        key = hub.entry.entry_id
        if not up:
            watch = self._watches.pop(key, None)
            if watch:
                watch.stop()
            return
        if not lists_of(self.hass, hub):
            return
        watch = self._watches[key] = _Watch(self.hass, hub)
        await watch.start()

    async def async_message(self, hub: Hub, kind: str, body: Mapping[str, Any]) -> None:
        watch = self._watches.get(hub.entry.entry_id)
        if watch is None:
            return
        if kind == "list":
            await watch.push_list()
        elif kind == "refresh":
            await watch.refresh(body.get("list"))
        elif kind == "change":
            await watch.change(body)
        else:
            _LOGGER.debug("%s: a message todo.%s is not one this version knows", hub.name, kind)


class _Watch:
    """One device's lists: what each last sent and when, and what listens for a change."""

    def __init__(self, hass: HomeAssistant, hub: Hub) -> None:
        self.hass = hass
        self.hub = hub
        self.clock = time.monotonic
        self.ids = lists_of(hass, hub)
        self._rev = 0
        self._stopped = False
        # The entity each list is subscribed to (`None`: it is not there) and how to leave it.
        self._entities: dict[str, Any] = {}
        self._unsub: dict[str, CALLBACK_TYPE] = {}
        self._timer: CALLBACK_TYPE | None = None
        self._states: CALLBACK_TYPE | None = None
        # What each list last sent: its digest (`None` while it said it was unavailable) and when.
        self._sent: dict[str, tuple[str | None, float]] = {}
        # The timer that sends a list once its gap is over, and the lists the device asked for while they waited.
        self._later: dict[str, CALLBACK_TYPE] = {}
        self._asked: set[str] = set()
        # One send at a time: the parts of two snapshots must not mix.
        self._sending = asyncio.Lock()

    def stop(self) -> None:
        self._stopped = True
        for unsub in (*self._unsub.values(), *self._later.values(), self._timer, self._states):
            if unsub:
                unsub()
        self._unsub.clear()
        self._later.clear()
        self._timer = self._states = None

    async def start(self) -> None:
        await self.push_list()
        if self._stopped:
            return
        self._timer = async_track_time_interval(self.hass, self._tick, dt.timedelta(seconds=EVERY), cancel_on_shutdown=True)
        # A list that goes away, comes back or becomes unavailable says so only through its state.
        self._states = async_track_state_change_event(self.hass, self.ids, self._state_changed)
        for entity_id in self.ids:
            await self._update(entity_id)

    def name_of(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state is not None else entity_id

    async def push_list(self) -> None:
        await self.hub.async_send_module(MODULE, "list", {"lists": [{"id": i, "name": self.name_of(i)} for i in self.ids]})

    def _entity(self, entity_id: str) -> Any | None:
        """The list's entity, listened to from now on; ``None`` while it is not there."""
        component = self.hass.data.get(DATA_COMPONENT)
        entity = component.get_entity(entity_id) if component is not None else None
        if entity is not self._entities.get(entity_id) and not self._stopped:
            if unsub := self._unsub.pop(entity_id, None):
                unsub()
            self._entities[entity_id] = entity
            if entity is not None:
                self._unsub[entity_id] = entity.async_subscribe_updates(functools.partial(self._pushed, entity_id))
        return entity

    @callback
    def _pushed(self, entity_id: str, _items: Any) -> None:
        self.hub.spawn_module_call(functools.partial(self._update, entity_id), "lumashow module todo change")

    @callback
    def _state_changed(self, event: Any) -> None:
        self._pushed(event.data["entity_id"], None)

    @callback
    def _tick(self, _now: dt.datetime) -> None:
        for entity_id in self.ids:
            self._pushed(entity_id, None)

    async def refresh(self, wanted: Any) -> None:
        """The device asks for a list again (``None``: all of them)."""
        for entity_id in self.ids:
            if wanted is None or wanted == entity_id:
                await self._update(entity_id, asked=True)

    async def _update(self, entity_id: str, *, asked: bool = False) -> None:
        """Sends what the list holds now, unless the device has it; too soon after the last send, it waits and sends what is true then."""
        async with self._sending:
            if self._stopped:
                return
            if asked:
                self._asked.add(entity_id)
            entity = self._entity(entity_id)
            raw = entity.todo_items if entity is not None and entity.available else None
            items = None if raw is None else items_of(raw)
            digest = None if items is None else hashlib.sha1(json.dumps(items, separators=(",", ":")).encode()).hexdigest()
            last = self._sent.get(entity_id)
            changed = last is None or last[0] != digest
            if not changed and entity_id not in self._asked:
                return
            if cancel := self._later.pop(entity_id, None):
                cancel()
            if last is not None:
                # A change waits only its own short gap, even while a `refresh` is waiting its longer turn (it answers that too).
                wait = (MIN_GAP if changed else MIN_REFRESH) - (self.clock() - last[1])
                if wait > 0:
                    self._later[entity_id] = async_call_later(self.hass, wait, functools.partial(self._due, entity_id))
                    return
            if await self._send(entity_id, entity, items):
                self._asked.discard(entity_id)
                self._sent[entity_id] = (digest, self.clock())

    @callback
    def _due(self, entity_id: str, _now: Any) -> None:
        self._later.pop(entity_id, None)
        self._pushed(entity_id, None)

    async def _send(self, entity_id: str, entity: Any, items: list[dict[str, Any]] | None) -> bool:
        self._rev += 1
        head = {"list": entity_id, "rev": self._rev, "name": self.name_of(entity_id), "available": items is not None, "at": time.time()}
        if entity_id == chores_list_of(self.hass, self.hub.entry.entry_id):
            head["kind"] = KIND_CHORES
        if items is None:
            return await self.hub.async_send_module(MODULE, "snapshot", head)
        head["can"] = can_of(entity.supported_features or 0)
        parts = parts_of(items)
        for index, part in enumerate(parts):
            fields = {**head, "part": index, "more": index + 1 < len(parts), "items": part}
            if not await self.hub.async_send_module(MODULE, "snapshot", fields):
                return False
        return True

    # -- changes --------------------------------------------------------------------------------------------------------------------

    async def change(self, body: Mapping[str, Any]) -> None:
        """One ``change`` of the device: checked, made by a ``todo`` service, answered once, and written in the logbook."""
        entity_id = body.get("list")
        reply: dict[str, Any] = {"op": body.get("op", 0), "ok": True}
        try:
            if entity_id not in self.ids:
                raise _Refused(_NOT_SHARED)
            await self._make(str(entity_id), body)
        except _Refused as refusal:
            reply |= {"ok": False, "error": str(refusal)}
        await self.hub.async_send_module(MODULE, "result", reply)
        if reply["ok"]:
            await self._update(str(entity_id))

    async def _make(self, entity_id: str, body: Mapping[str, Any]) -> None:
        entity = self._entity(entity_id)
        if entity is None or not entity.available or entity.todo_items is None:
            raise _Refused("That list is not available right now.")
        features = entity.supported_features or 0
        can = can_of(features)
        do = body.get("do")
        data: dict[str, Any] = {"entity_id": entity_id}
        if do == "add":
            if "add" not in can:
                raise _Refused("That list does not allow adding items.")
            text = data["item"] = _new_text(body.get("text"))
            if body.get("due") is not None:
                data |= _due_field(body["due"], features)
            service, told = "add_item", f"added “{text}” to"
        elif do in ("edit", "delete"):
            if do not in can:
                raise _Refused(f"That list does not allow {'changing' if do == 'edit' else 'deleting'} items.")
            found = next((i for i in entity.todo_items if i.uid and i.uid == body.get("id")), None)
            if found is None:
                raise _Refused(_GONE)
            data["item"] = found.uid
            text = cut(found.summary, TEXT)
            if do == "delete":
                service, told = "remove_item", f"deleted “{text}” from"
            else:
                service, told = "update_item", f"changed “{text}” on"
                if "text" in body:
                    data["rename"] = _new_text(body["text"])
                if "done" in body:
                    if not isinstance(body["done"], bool):
                        raise _Refused("That change cannot be read.")
                    data["status"] = TodoItemStatus.COMPLETED if body["done"] else TodoItemStatus.NEEDS_ACTION
                    if "text" not in body and "due" not in body:
                        told = f"{'ticked' if body['done'] else 'unticked'} “{text}” on"
                if "due" in body:
                    data |= _due_field(body["due"], features)
                if len(data) == 2:
                    raise _Refused("There is nothing to change.")
        else:
            raise _Refused("That change is not one Home Assistant knows.")

        context = Context()
        told = f"{told} {self.name_of(entity_id)}"
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call("todo", service, data, blocking=True, context=context)
        except TimeoutError as err:
            await self.hub.async_audit(entity_id, f"tried, and got no answer: {told}", context)
            raise _Refused("Home Assistant took too long to answer.") from err
        except (HomeAssistantError, vol.Invalid) as err:
            _LOGGER.warning("%s: todo.%s on %s failed: %s", self.hub.name, service, entity_id, err)
            await self.hub.async_audit(entity_id, f"tried, and failed: {told}", context)
            raise _Refused("Home Assistant could not make that change.") from err
        await self.hub.async_audit(entity_id, told, context)
