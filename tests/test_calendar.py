"""Module ``calendar``: the events of the calendars the person ticked, cut to what the device draws, sent in parts when the session begins, when a
calendar changes (not too often) and when the device asks. Real Local Calendars and a fake hub; the clock of a watch is a number the test moves."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lumashow.calendar import (
    MAX_CALENDARS,
    MAX_EVENTS,
    MIN_GAP,
    MIN_REFRESH,
    NOTE,
    PART_BYTES,
    CalendarModule,
    event_of,
    events_of,
    parts_of,
    shared,
)
from custom_components.lumashow.const import DOMAIN, OPT_CALENDARS
from custom_components.lumashow.protocol import MAX_MESSAGE

from .conftest import MAC, PAIRING_KEY, entry_data, setup
from .fake_show import FakeShow

FAMILY = "calendar.family"


class FakeHub:
    def __init__(self, hass: HomeAssistant, calendars: list[str] | None = None) -> None:
        self.hass = hass
        self.name = "Living Room TV"
        self.entry = MockConfigEntry(
            domain="lumashow", data={}, options={OPT_CALENDARS: calendars if calendars is not None else [FAMILY]}, entry_id="entry-tv"
        )
        self.entry.add_to_hass(hass)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    @property
    def options(self) -> Any:
        return self.entry.options

    async def async_send_module(self, module: str, kind: str, fields: Any) -> bool:
        assert module == "calendar"
        self.sent.append((kind, dict(fields)))
        return True

    def spawn_module_call(self, call: Any, name: str) -> None:
        self.hass.async_create_task(call())

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [f for k, f in self.sent if k == kind]


def local_calendar(hass: HomeAssistant, name: str, key: str) -> MockConfigEntry:
    Path(hass.config.path(".storage")).mkdir(parents=True, exist_ok=True)
    config = MockConfigEntry(domain="local_calendar", data={"calendar_name": name, "storage_key": key})
    config.add_to_hass(hass)
    return config


@pytest.fixture
async def family(hass: HomeAssistant, enable_custom_integrations: None) -> AsyncGenerator[Any]:
    """The person's Local Calendar "Family" (its file is kept in a folder of this test and removed after it)."""
    config = local_calendar(hass, "Family", "family")
    assert await hass.config_entries.async_setup(config.entry_id)
    await hass.async_block_till_done()
    entity = hass.data[DATA_COMPONENT].get_entity(FAMILY)
    assert entity is not None
    yield entity
    await hass.async_add_executor_job(lambda: Path(hass.config.path(".storage/local_calendar.family.ics")).unlink(missing_ok=True))


@pytest.fixture
async def module(hass: HomeAssistant) -> AsyncGenerator[CalendarModule]:
    module = CalendarModule(hass)
    yield module
    for key in list(module._watches):
        module._watches.pop(key).stop()


def soon(days: float, hours: float = 10) -> dt.datetime:
    """A moment on a day this far from today, inside the window the calendar is read in."""
    return (dt_now() + dt.timedelta(days=days)).replace(hour=int(hours), minute=0, second=0, microsecond=0)


def dt_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def add(calendar: Any, title: str, start: dt.datetime, hours: float = 1, **more: Any) -> None:
    await calendar.async_create_event(summary=title, dtstart=start, dtend=start + dt.timedelta(hours=hours), **more)


# -- what is sent of an event -------------------------------------------------------------------------------------------------------


def test_an_event_is_cut_to_what_the_device_draws_and_a_cancelled_or_timeless_one_is_dropped() -> None:
    recorded = json.loads((Path(__file__).parent / "fixtures" / "calendar_snapshot.json").read_text())
    # The same file is the LumaTV helper's fixture of what this module sends (helper/app/tests/fixtures/ha_calendar_snapshot.json).
    assert events_of(recorded["raw"]) == recorded["snapshot"]
    ids = [e["id"] for e in recorded["snapshot"]]
    assert len(set(ids)) == len(ids), "two occurrences of one series are two events"
    assert event_of({"start": "2026-12-05T10:00:00", "end": "2026-12-05T11:00:00", "summary": "floating"}) is None, (
        "a time with no zone is not a moment"
    )


def test_a_long_note_is_cut_and_the_oldest_events_go_first_when_there_are_too_many() -> None:
    note = event_of({"start": "2026-12-05", "end": "2026-12-06", "summary": "x", "description": "n" * 900, "uid": "u"})
    assert note is not None and len(note[1]["note"]) == NOTE
    many = [
        {"start": f"2026-01-01T{h % 24:02d}:00:00+00:00", "end": "2026-01-02T00:00:00+00:00", "summary": str(n), "uid": f"u{n}"}
        for n, h in enumerate(range(MAX_EVENTS + 5))
    ]
    many += [{"start": "2027-01-01", "end": "2027-01-02", "summary": "last", "uid": "z"}]
    kept = events_of(many)
    assert len(kept) == MAX_EVENTS and kept[-1]["title"] == "last"


def test_a_big_calendar_goes_in_parts_that_each_fit_a_message_and_keep_the_order() -> None:
    events = [
        {"id": f"u{n}|2026-12-01", "title": "T" * 200, "start": "2026-12-01", "end": "2026-12-02", "all_day": True, "note": "n" * 500}
        for n in range(300)
    ]
    parts = parts_of(events)
    assert len(parts) > 1 and [e for part in parts for e in part] == events
    for part in parts:
        assert len(json.dumps({"events": part}, ensure_ascii=False).encode()) <= PART_BYTES + 200 < MAX_MESSAGE
    assert parts_of([]) == [[]]


def test_only_calendar_entities_the_person_ticked_are_shared_never_the_alarms_one_and_at_most_a_few() -> None:
    ticked = ["calendar.family", "calendar.lumashow_alarms", "sensor.x", "calendar.family", 5, *[f"calendar.c{n}" for n in range(12)]]
    got = shared({OPT_CALENDARS: ticked})
    assert got[0] == "calendar.family" and "calendar.lumashow_alarms" not in got and "sensor.x" not in got
    assert len(got) == MAX_CALENDARS and len(set(got)) == len(got)
    assert shared({}) == [] and shared({OPT_CALENDARS: "calendar.family"}) == []


def test_the_module_is_offered_only_when_the_person_ticked_a_calendar(hass: HomeAssistant) -> None:
    assert CalendarModule(hass).offers(FakeHub(hass, [])) is False  # type: ignore[arg-type]
    assert CalendarModule(hass).offers(FakeHub(hass)) is True  # type: ignore[arg-type]


# -- a session ----------------------------------------------------------------------------------------------------------------------


async def test_a_session_sends_the_ticked_calendars_list_and_its_events_in_the_window(
    hass: HomeAssistant, family: Any, module: CalendarModule
) -> None:
    await add(family, "Dentist", soon(2), location="12 Oak St", description="Bring the forms.")
    await add(family, "Old", soon(-60))
    await add(family, "Far away", soon(500))
    await add(family, "Piano", soon(1, 18), rrule="FREQ=WEEKLY;COUNT=3")
    hub = FakeHub(hass)
    await module.async_session(hub, True)  # type: ignore[arg-type]
    assert hub.of("list") == [{"calendars": [{"id": FAMILY, "name": "Family"}]}]
    snap = hub.of("snapshot")[0]
    assert snap["calendar"] == FAMILY and snap["available"] is True and snap["part"] == 0 and snap["more"] is False and snap["name"] == "Family"
    assert [e["title"] for e in snap["events"]] == ["Piano", "Dentist", "Piano", "Piano"], "the series is one event a day it falls on, in order"
    dentist = snap["events"][1]
    assert (dentist["place"], dentist["note"], dentist["all_day"]) == ("12 Oak St", "Bring the forms.", False)
    assert abs(snap["to"] - snap["from"] - 435 * 86400) <= 3600 and len(hub.of("snapshot")) == 1


async def test_a_calendar_that_is_not_there_says_so_and_a_session_with_nothing_ticked_says_nothing(
    hass: HomeAssistant, module: CalendarModule
) -> None:
    hub = FakeHub(hass, ["calendar.gone"])
    await module.async_session(hub, True)  # type: ignore[arg-type]
    gone = hub.of("snapshot")[0]
    assert gone["available"] is False and "events" not in gone and gone["calendar"] == "calendar.gone"
    quiet = FakeHub(hass, [])
    await module.async_session(quiet, True)  # type: ignore[arg-type]
    assert quiet.sent == []


async def test_a_change_is_sent_once_the_gap_is_over_with_the_last_state_and_the_same_events_are_not_sent_again(
    hass: HomeAssistant, family: Any, module: CalendarModule
) -> None:
    hub = FakeHub(hass)
    await module.async_session(hub, True)  # type: ignore[arg-type]
    watch = module._watches["entry-tv"]
    now = [1000.0]
    watch.clock = lambda: now[0]
    watch._sent[FAMILY] = (watch._sent[FAMILY][0], now[0])
    before = len(hub.of("snapshot"))
    await add(family, "Gym", soon(1))
    await hass.async_block_till_done()
    assert len(hub.of("snapshot")) == before, "a change inside the gap waits"
    assert FAMILY in watch._held and FAMILY in watch._later
    await add(family, "Swim", soon(2))
    await watch._take(FAMILY, [e.as_dict() for e in await family.async_get_events(hass, *watch._window())])  # Home Assistant's own push is debounced
    now[0] += MIN_GAP
    await watch._flush(FAMILY)
    sent = hub.of("snapshot")
    assert len(sent) == before + 1 and [e["title"] for e in sent[-1]["events"]] == ["Gym", "Swim"], "the last change is the one sent"
    now[0] += MIN_GAP
    await watch._take(FAMILY, [e.as_dict() for e in await family.async_get_events(hass, *watch._window())])
    assert len(hub.of("snapshot")) == before + 1, "events the device already has are not sent again"


async def test_the_device_can_ask_again_but_not_every_moment(hass: HomeAssistant, family: Any, module: CalendarModule) -> None:
    await add(family, "Gym", soon(1))
    hub = FakeHub(hass)
    await module.async_session(hub, True)  # type: ignore[arg-type]
    watch = module._watches["entry-tv"]
    now = [5000.0]
    watch.clock = lambda: now[0]
    watch._sent[FAMILY] = (watch._sent[FAMILY][0], now[0])
    await module.async_message(hub, "refresh", {"calendar": FAMILY})  # type: ignore[arg-type]
    assert len(hub.of("snapshot")) == 1 and FAMILY in watch._later, "asked too soon: it waits"
    now[0] += MIN_REFRESH
    await module.async_message(hub, "refresh", {})  # type: ignore[arg-type]
    assert len(hub.of("snapshot")) == 2 and hub.of("snapshot")[1]["events"] == hub.of("snapshot")[0]["events"], (
        "the same events again, because it asked"
    )


async def test_a_refresh_inside_the_gap_is_answered_when_it_is_over_even_if_nothing_changed(
    hass: HomeAssistant, family: Any, module: CalendarModule
) -> None:
    await add(family, "Gym", soon(1))
    hub = FakeHub(hass)
    await module.async_session(hub, True)  # type: ignore[arg-type]
    watch = module._watches["entry-tv"]
    now = [5000.0]
    watch.clock = lambda: now[0]
    watch._sent[FAMILY] = (watch._sent[FAMILY][0], now[0])
    await module.async_message(hub, "refresh", {"calendar": FAMILY})  # type: ignore[arg-type]
    assert len(hub.of("snapshot")) == 1
    now[0] += MIN_REFRESH
    await watch._flush(FAMILY)
    assert len(hub.of("snapshot")) == 2 and hub.of("snapshot")[1]["events"] == hub.of("snapshot")[0]["events"]


async def test_a_session_that_ends_stops_listening(hass: HomeAssistant, family: Any, module: CalendarModule) -> None:
    hub = FakeHub(hass)
    await module.async_session(hub, True)  # type: ignore[arg-type]
    watch = module._watches["entry-tv"]
    assert FAMILY in watch._unsub and watch._timer is not None
    await module.async_session(hub, False)  # type: ignore[arg-type]
    assert watch._unsub == {} and watch._timer is None and module._watches == {}
    assert family._event_listeners in (None, [])


# -- through the real hub -----------------------------------------------------------------------------------------------------------


async def test_the_module_is_offered_only_with_a_ticked_calendar_and_a_device_gets_its_events_and_can_ask_again(
    hass: HomeAssistant, family: Any, socket_enabled: None
) -> None:
    await add(family, "Dentist", soon(2))
    fake = FakeShow(PAIRING_KEY, modules={"states": 1, "actions": 1, "cameras": 1, "notify": 1, "calendar": 1})
    await fake.start()
    config = MockConfigEntry(domain=DOMAIN, title="Living Room TV", unique_id=MAC, data=entry_data(fake.port), options={OPT_CALENDARS: [FAMILY]})
    config.add_to_hass(hass)
    try:
        await setup(hass, config)
        session = await fake.wait_session()
        assert (await session.wait_kind("core", "hello"))["modules"]["calendar"] == 1
        assert (await session.wait_kind("calendar", "list"))["calendars"] == [{"id": FAMILY, "name": "Family"}]
        first = await session.wait_kind("calendar", "snapshot")
        assert [e["title"] for e in first["events"]] == ["Dentist"]
        await session.send({"m": "calendar", "t": "list"})
        await session.wait(lambda m: m["m"] == "calendar" and m["t"] == "list" and len(session.kinds("calendar", "list")) >= 2)
    finally:
        await fake.stop()


async def test_a_device_with_no_ticked_calendar_is_not_offered_the_module(hass: HomeAssistant, family: Any, socket_enabled: None) -> None:
    fake = FakeShow(PAIRING_KEY, modules={"states": 1, "actions": 1, "cameras": 1, "notify": 1, "calendar": 1})
    await fake.start()
    config = MockConfigEntry(domain=DOMAIN, title="Living Room TV", unique_id=MAC, data=entry_data(fake.port), options={})
    config.add_to_hass(hass)
    try:
        await setup(hass, config)
        session = await fake.wait_session()
        assert "calendar" not in (await session.wait_kind("core", "hello"))["modules"]
    finally:
        await fake.stop()
