"""Module ``calendar``: the events of the calendars the person shared with a device that draws a calendar (a LumaTV's Home card and page).

The person ticks the calendars in the device's options (*Calendars for the device*; nothing is shared by default); Home Assistant's own calendar
integrations (Google, iCloud, Outlook, Local Calendar) fill them. The device receives the events of those calendars and nothing else: no
calendar that was not ticked, no account, no address. It cannot write: an event is added or changed in Home Assistant.

Each calendar is read for a window (35 days back, 400 ahead) and sent as a ``snapshot`` of one or more parts when the session begins, when the
calendar changes (Home Assistant tells every subscriber when its events change; at most one send per calendar every three minutes, the last
change within it is the one sent), when the device asks (``refresh``, at most every 30 s per calendar) and every 15 minutes (the window moves
with the days, and an integration that polls a remote account can change a calendar without telling anybody). A snapshot whose events are the
ones the device already has is not sent again.

The calendar that holds the Shows' alarms (``calendar.lumashow_alarms``, module ``alarms``) is never shared as a calendar.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .alarms import CALENDAR_ENTITY as ALARMS_CALENDAR
from .const import OPT_CALENDARS
from .protocol import MAX_PART

if TYPE_CHECKING:
    from .hub import Hub

_LOGGER = logging.getLogger(__name__)

MODULE: Final = "calendar"
VERSION: Final = 1
# The window each calendar is read in, from now.
BACK: Final = dt.timedelta(days=35)
AHEAD: Final = dt.timedelta(days=400)
# Seconds between two sends of one calendar when it changes, and between two answers to the device's `refresh`.
MIN_GAP: Final = 3 * 60.0
MIN_REFRESH: Final = 30.0
EVERY: Final = 15 * 60.0
# At most this many calendars are shared with a device, and this many events are sent of one (the oldest are left out).
MAX_CALENDARS: Final = 8
MAX_EVENTS: Final = 1500
# A part of a snapshot, in bytes of JSON: a message is at most MAX_PART (32 KiB) with its envelope.
PART_BYTES: Final = MAX_PART - 2048
# Text limits: the protocol's 200 characters for a title and a place, 500 for the note (the event's description).
TITLE: Final = 200
PLACE: Final = 200
NOTE: Final = 500


def shared(options: Mapping[str, Any]) -> list[str]:
    """The calendars shared with a device, in the order the person listed them: calendar entities only, the alarms' calendar never, no repeats."""
    chosen = options.get(OPT_CALENDARS)
    out: list[str] = []
    for entity_id in chosen if isinstance(chosen, list) else []:
        if isinstance(entity_id, str) and entity_id.startswith("calendar.") and entity_id != ALARMS_CALENDAR and entity_id not in out:
            out.append(entity_id)
    return out[:MAX_CALENDARS]


def cut(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _when(text: str) -> dt.datetime | None:
    """An event's start or end as the calendar entity gave it: a date (all day) or an aware date and time."""
    try:
        if len(text) == 10:
            return dt.datetime.combine(dt.date.fromisoformat(text), dt.time.min, tzinfo=dt_util.get_default_time_zone())
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def event_of(raw: Any) -> tuple[dt.datetime, dict[str, Any]] | None:
    """One event as ``CalendarEvent.as_dict()`` gives it, cut to what the device draws; ``None`` for a cancelled one or one with no usable times."""
    if not isinstance(raw, Mapping) or raw.get("status") == "cancelled":
        return None
    start, end = raw.get("start"), raw.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    began = _when(start)
    if began is None or _when(end) is None:
        return None
    title = cut(raw.get("summary"), TITLE)
    uid = cut(raw.get("uid"), 100) or hashlib.sha1(title.encode()).hexdigest()[:12]
    event: dict[str, Any] = {"id": f"{uid}|{start}", "title": title, "start": start, "end": end, "all_day": len(start) == 10}
    if place := cut(raw.get("location"), PLACE):
        event["place"] = place
    if note := cut(raw.get("description"), NOTE):
        event["note"] = note
    return began, event


def events_of(raw: list[Any]) -> list[dict[str, Any]]:
    """The events of a calendar read, in the order they start, at most MAX_EVENTS (the oldest are dropped)."""
    found = [e for e in map(event_of, raw) if e is not None]
    found.sort(key=lambda e: e[0])
    return [event for _, event in found[-MAX_EVENTS:]]


def parts_of(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The events split into parts that each fit a message; an empty calendar is one empty part."""
    parts: list[list[dict[str, Any]]] = [[]]
    size = 0
    for event in events:
        length = len(json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode()) + 1
        if parts[-1] and size + length > PART_BYTES:
            parts.append([])
            size = 0
        parts[-1].append(event)
        size += length
    return parts


class CalendarModule:
    """The owner of module ``calendar`` (registered in ``hass.data`` for the hubs to offer and to call)."""

    version = VERSION

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._watches: dict[str, _Watch] = {}

    def offers(self, hub: Hub) -> bool:
        return bool(shared(hub.options))

    async def async_session(self, hub: Hub, up: bool) -> None:
        key = hub.entry.entry_id
        if not up:
            watch = self._watches.pop(key, None)
            if watch:
                watch.stop()
            return
        if not shared(hub.options):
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
            await watch.refresh(body.get("calendar"))
        else:
            _LOGGER.debug("%s: a message calendar.%s is not one this version knows", hub.name, kind)


class _Watch:
    """One device's calendars: what each last sent and when, and what listens for a change."""

    def __init__(self, hass: HomeAssistant, hub: Hub) -> None:
        self.hass = hass
        self.hub = hub
        self.clock = time.monotonic
        self.ids = shared(hub.options)
        self._rev = 0
        self._unsub: dict[str, CALLBACK_TYPE] = {}
        self._timer: CALLBACK_TYPE | None = None
        # What each calendar last sent: its digest (`None` while it said it was unavailable) and when.
        self._sent: dict[str, tuple[str | None, float]] = {}
        # What waits for its gap to be over (the last read), the timer that sends it, and the calendars the device asked for while they waited.
        self._held: dict[str, list[Any] | None] = {}
        self._later: dict[str, CALLBACK_TYPE] = {}
        self._asked: set[str] = set()

    def stop(self) -> None:
        for unsub in self._unsub.values():
            unsub()
        self._unsub.clear()
        for cancel in self._later.values():
            cancel()
        self._later.clear()
        self._held.clear()
        if self._timer:
            self._timer()
            self._timer = None

    async def start(self) -> None:
        await self.push_list()
        self._timer = async_track_time_interval(self.hass, self._tick, dt.timedelta(seconds=EVERY), cancel_on_shutdown=True)
        for entity_id in self.ids:
            await self._attach(entity_id)

    def name_of(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state is not None else entity_id

    async def push_list(self) -> None:
        calendars = [{"id": i, "name": self.name_of(i)} for i in self.ids]
        await self.hub.async_send_module(MODULE, "list", {"calendars": calendars})

    @staticmethod
    def _window() -> tuple[dt.datetime, dt.datetime]:
        now = dt_util.now()
        return now - BACK, now + AHEAD

    def _entity(self, entity_id: str) -> Any | None:
        component = self.hass.data.get(DATA_COMPONENT)
        return component.get_entity(entity_id) if component is not None else None

    async def _attach(self, entity_id: str, *, force: bool = False) -> None:
        """Listens to the calendar over a window that starts now, and sends what it holds."""
        if unsub := self._unsub.pop(entity_id, None):
            unsub()
        entity = self._entity(entity_id)
        if entity is None:
            await self._take(entity_id, None, force=force)
            return
        start, end = self._window()
        self._unsub[entity_id] = entity.async_subscribe_events(start, end, functools.partial(self._pushed, entity_id))
        try:
            events = await entity.async_get_events(self.hass, start, end)
        except HomeAssistantError as err:
            _LOGGER.debug("%s: the calendar %s could not be read: %s", self.hub.name, entity_id, err)
            await self._take(entity_id, None, force=force)
            return
        await self._take(entity_id, [event.as_dict() for event in events], force=force)

    @callback
    def _pushed(self, entity_id: str, events: list[Any] | None) -> None:
        """Home Assistant says the calendar changed, and gives the events of the window it was subscribed over."""
        self.hub.spawn_module_call(functools.partial(self._take, entity_id, events), "lumashow module calendar change")

    @callback
    def _tick(self, _now: dt.datetime) -> None:
        self.hub.spawn_module_call(self._reread, "lumashow module calendar refresh")

    async def _reread(self) -> None:
        for entity_id in self.ids:
            await self._attach(entity_id)

    async def refresh(self, calendar: Any) -> None:
        """The device asks for a calendar again (``None``: all of them)."""
        for entity_id in self.ids:
            if calendar is None or calendar == entity_id:
                await self._attach(entity_id, force=True)

    async def _take(self, entity_id: str, raw: list[Any] | None, *, force: bool = False) -> None:
        """What the calendar holds now (``None``: it cannot be read): sent unless the device has it, and not too soon after the last send."""
        events = None if raw is None else events_of(raw)
        digest = None if events is None else hashlib.sha1(json.dumps(events, separators=(",", ":")).encode()).hexdigest()
        if force:
            self._asked.add(entity_id)
        asked = entity_id in self._asked
        last = self._sent.get(entity_id)
        if last is not None and last[0] == digest and not asked:
            return
        self._held.pop(entity_id, None)
        if cancel := self._later.pop(entity_id, None):
            cancel()
        if last is not None:
            wait = (MIN_REFRESH if asked else MIN_GAP) - (self.clock() - last[1])
            if wait > 0:
                # The latest change is the one that is sent when the gap is over.
                self._held[entity_id] = raw
                self._later[entity_id] = async_call_later(self.hass, wait, functools.partial(self._due, entity_id))
                return
        await self._send(entity_id, events, digest)

    @callback
    def _due(self, entity_id: str, _now: Any) -> None:
        self._later.pop(entity_id, None)
        if entity_id in self._held:
            self.hub.spawn_module_call(functools.partial(self._flush, entity_id), "lumashow module calendar change")

    async def _flush(self, entity_id: str) -> None:
        if entity_id in self._held:
            await self._take(entity_id, self._held.pop(entity_id))

    async def _send(self, entity_id: str, events: list[dict[str, Any]] | None, digest: str | None) -> None:
        self._rev += 1
        window_start, window_end = self._window()
        head = {"calendar": entity_id, "rev": self._rev, "name": self.name_of(entity_id), "available": events is not None, "at": time.time()}
        if events is None:
            sent = await self.hub.async_send_module(MODULE, "snapshot", head)
        else:
            head |= {"from": int(window_start.timestamp()), "to": int(window_end.timestamp())}
            parts = parts_of(events)
            sent = True
            for index, part in enumerate(parts):
                sent = await self.hub.async_send_module(MODULE, "snapshot", {**head, "part": index, "more": index + 1 < len(parts), "events": part})
                if not sent:
                    break
        if sent:
            self._asked.discard(entity_id)
            self._sent[entity_id] = (digest, self.clock())
