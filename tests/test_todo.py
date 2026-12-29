"""Module ``todo``: the to-do lists the person ticked, sent in parts when the session begins, when a list changes (at most once a second) and
when the device asks, and changed by the device through Home Assistant's ``todo`` services. Real Local to-do lists and a fake hub; the clock of a
watch is a number the test moves."""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntityFeature
from homeassistant.components.todo.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lumashow.const import DOMAIN, OPT_TODO_LISTS
from custom_components.lumashow.todo_lists import (
    MAX_ITEMS,
    MAX_LISTS,
    MIN_GAP,
    MIN_REFRESH,
    NOTE,
    TEXT,
    TodoModule,
    items_of,
    shared,
)

from .conftest import MAC, PAIRING_KEY, entry_data, setup
from .fake_show import FakeShow

GROCERIES = "todo.groceries"


class FakeHub:
    def __init__(self, hass: HomeAssistant, lists: list[str] | None = None) -> None:
        self.hass = hass
        self.name = "Wall"
        self.entry = MockConfigEntry(
            domain="lumashow", data={}, options={OPT_TODO_LISTS: lists if lists is not None else [GROCERIES]}, entry_id="entry-wall"
        )
        self.entry.add_to_hass(hass)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.audit: list[str] = []

    @property
    def options(self) -> Any:
        return self.entry.options

    async def async_send_module(self, module: str, kind: str, fields: Any) -> bool:
        assert module == "todo"
        self.sent.append((kind, dict(fields)))
        return True

    async def async_audit(self, entity_id: str | None, text: str, context: Any) -> None:
        self.audit.append(text)

    def spawn_module_call(self, call: Any, name: str) -> None:
        self.hass.async_create_task(call())

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [f for k, f in self.sent if k == kind]


def local_todo(hass: HomeAssistant) -> MockConfigEntry:
    Path(hass.config.path(".storage")).mkdir(parents=True, exist_ok=True)
    config = MockConfigEntry(domain="local_todo", data={"todo_list_name": "Groceries", "storage_key": "groceries"})
    config.add_to_hass(hass)
    return config


@pytest.fixture
async def groceries(hass: HomeAssistant, enable_custom_integrations: None) -> AsyncGenerator[Any]:
    """A Local to-do list "Groceries" (its file is removed after the test)."""
    config = local_todo(hass)
    assert await hass.config_entries.async_setup(config.entry_id)
    await hass.async_block_till_done()
    entity = hass.data[DATA_COMPONENT].get_entity(GROCERIES)
    assert entity is not None
    yield entity
    await hass.async_add_executor_job(lambda: Path(hass.config.path(".storage/local_todo.groceries.ics")).unlink(missing_ok=True))


@pytest.fixture
async def module(hass: HomeAssistant) -> AsyncGenerator[TodoModule]:
    module = TodoModule(hass)
    yield module
    for key in list(module._watches):
        module._watches.pop(key).stop()


class Session:
    """A started session whose clock the test moves."""

    def __init__(self, hass: HomeAssistant, module: TodoModule, hub: FakeHub) -> None:
        self.hass, self.module, self.hub = hass, module, hub
        self.now = 1000.0

    async def start(self) -> None:
        await self.module.async_session(self.hub, True)  # type: ignore[arg-type]
        self.watch = self.module._watches["entry-wall"]
        self.watch.clock = lambda: self.now
        self.watch._sent = {k: (v[0], self.now) for k, v in self.watch._sent.items()}

    async def later(self, seconds: float) -> None:
        """Time passes and what waited for its turn is sent."""
        self.now += seconds
        for entity_id in list(self.watch._later):
            self.watch._later.pop(entity_id)()
            await self.watch._update(entity_id)

    async def change(self, op: int, do: str, **fields: Any) -> dict[str, Any]:
        await self.module.async_message(self.hub, "change", {"op": op, "list": fields.pop("list", GROCERIES), "do": do, **fields})  # type: ignore[arg-type]
        await self.hass.async_block_till_done()
        result = self.hub.of("result")[-1]
        assert result["op"] == op
        return result

    def items(self) -> list[dict[str, Any]]:
        return self.hub.of("snapshot")[-1]["items"]


async def add(hass: HomeAssistant, item: str, **more: Any) -> None:
    await hass.services.async_call("todo", "add_item", {"entity_id": GROCERIES, "item": item, **more}, blocking=True)
    await hass.async_block_till_done()


def test_only_todo_lists_the_person_ticked_are_shared_at_most_a_few() -> None:
    ticked = [GROCERIES, "sensor.x", GROCERIES, 5, *[f"todo.l{n}" for n in range(12)]]
    got = shared({OPT_TODO_LISTS: ticked})
    assert got[0] == GROCERIES and "sensor.x" not in got and len(got) == MAX_LISTS == len(set(got))
    assert shared({}) == [] and shared({OPT_TODO_LISTS: GROCERIES}) == []


def test_the_module_is_offered_only_when_the_person_ticked_a_list(hass: HomeAssistant) -> None:
    assert TodoModule(hass).offers(FakeHub(hass, [])) is False  # type: ignore[arg-type]
    assert TodoModule(hass).offers(FakeHub(hass)) is True  # type: ignore[arg-type]


def test_text_and_note_are_cut_and_finished_items_are_left_out_first_when_there_are_too_many() -> None:
    long = TodoItem(uid="a", summary="t" * 300, description="n" * 900, status=TodoItemStatus.NEEDS_ACTION, due=dt.date(2026, 12, 24))
    one = items_of([long, TodoItem(summary="no uid")])
    assert len(one) == 1 and (len(one[0]["text"]), len(one[0]["note"]), one[0]["due"]) == (TEXT, NOTE, "2026-12-24")
    done, open_ = TodoItemStatus.COMPLETED, TodoItemStatus.NEEDS_ACTION
    many = [TodoItem(uid=f"d{n}", summary="x", status=done) for n in range(10)]
    many += [TodoItem(uid=f"o{n}", summary="x", status=open_) for n in range(MAX_ITEMS - 5)]
    kept = items_of(many)
    assert [i["id"] for i in kept[:6]] == ["d5", "d6", "d7", "d8", "d9", "o0"] and len(kept) == MAX_ITEMS
    assert [i["id"] for i in items_of(many + [TodoItem(uid=f"p{n}", summary="x", status=open_) for n in range(20)])][-1] == "p4"


async def test_a_session_sends_the_list_and_its_items_at_once(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    await add(hass, "milk", due_date="2026-12-24", description="two")
    hub = FakeHub(hass)
    await Session(hass, module, hub).start()
    assert hub.of("list") == [{"lists": [{"id": GROCERIES, "name": "Groceries"}]}]
    snap = hub.of("snapshot")[0]
    assert (snap["list"], snap["available"], snap["part"], snap["more"], snap["name"]) == (GROCERIES, True, 0, False, "Groceries")
    assert snap["can"] == ["add", "edit", "delete", "due"]
    item = snap["items"][0]
    assert (item["text"], item["done"], item["due"], item["note"]) == ("milk", False, "2026-12-24", "two")


async def test_a_big_list_goes_in_parts_that_keep_the_order(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    items = [TodoItem(uid=f"u{n}", summary="t" * TEXT, description="n" * NOTE, status=TodoItemStatus.NEEDS_ACTION) for n in range(120)]
    groceries._attr_todo_items = items
    groceries.__dict__.pop("todo_items", None)
    hub = FakeHub(hass)
    await Session(hass, module, hub).start()
    parts = hub.of("snapshot")
    assert len(parts) > 1 and len({p["rev"] for p in parts}) == 1
    assert [p["part"] for p in parts] == list(range(len(parts))) and [p["more"] for p in parts] == [True] * (len(parts) - 1) + [False]
    assert [i["id"] for p in parts for i in p["items"]] == [f"u{n}" for n in range(120)]


async def test_a_change_in_home_assistant_is_sent_at_most_once_a_second_with_the_last_state(
    hass: HomeAssistant, groceries: Any, module: TodoModule
) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    await add(hass, "milk")
    await add(hass, "eggs")
    assert len(hub.of("snapshot")) == 1 and GROCERIES in session.watch._later
    await session.later(MIN_GAP)
    assert len(hub.of("snapshot")) == 2 and [i["text"] for i in session.items()] == ["milk", "eggs"]
    await session.later(MIN_GAP)
    await session.watch._update(GROCERIES)
    assert len(hub.of("snapshot")) == 2, "the same items are not sent again"


async def test_the_device_adds_edits_ticks_and_deletes(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()

    async def done() -> None:
        await session.later(MIN_GAP)

    assert (await session.change(1, "add", text=" milk ", due="2026-12-24"))["ok"] is True
    await done()
    [item] = session.items()
    assert (item["text"], item["due"]) == ("milk", "2026-12-24")
    assert (await session.change(2, "edit", id=item["id"], text="oat milk", due=None))["ok"] is True
    await done()
    assert session.items() == [{"id": item["id"], "text": "oat milk", "done": False}]
    assert (await session.change(3, "edit", id=item["id"], done=True))["ok"] is True
    await done()
    assert session.items()[0]["done"] is True
    assert (await session.change(4, "delete", id=item["id"]))["ok"] is True
    await done()
    assert session.items() == []
    assert hub.audit == [
        "added “milk” to Groceries",
        "changed “milk” on Groceries",
        "ticked “oat milk” on Groceries",
        "deleted “oat milk” from Groceries",
    ]


async def test_a_change_that_cannot_be_made_is_answered_with_a_sentence(
    hass: HomeAssistant, groceries: Any, module: TodoModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    refused = [
        await session.change(1, "add", text="milk", list="todo.other"),
        await session.change(2, "add", text="   "),
        await session.change(3, "add", text="t" * (TEXT + 1)),
        await session.change(4, "edit", id="nothing", done=True),
        await session.change(5, "add", text="milk", due="soon"),
        await session.change(6, "add", text="milk", due="2026-12-24T10:00:00"),
        await session.change(7, "frobnicate"),
    ]
    assert all(r["ok"] is False and r["error"].endswith(".") for r in refused)
    assert refused[0]["error"] == "That list is not shared with this device."
    assert groceries.todo_items == [] and hub.audit == []

    monkeypatch.setattr(groceries, "_attr_supported_features", TodoListEntityFeature.UPDATE_TODO_ITEM)
    assert "does not allow adding" in (await session.change(8, "add", text="milk"))["error"]
    monkeypatch.undo()

    async def no(item: TodoItem) -> None:
        raise HomeAssistantError("the list is read only today")

    monkeypatch.setattr(groceries, "async_create_todo_item", no)
    result = await session.change(9, "add", text="milk")
    assert result == {"op": 9, "ok": False, "error": "Home Assistant could not make that change."}
    assert hub.audit == ["tried, and failed: added “milk” to Groceries"]


async def test_the_device_can_ask_again_but_not_every_moment(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    await add(hass, "milk")
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    await module.async_message(hub, "refresh", {"list": GROCERIES})  # type: ignore[arg-type]
    assert len(hub.of("snapshot")) == 1
    await session.later(MIN_REFRESH - 1)
    assert len(hub.of("snapshot")) == 1, "still too soon"
    await session.later(1)
    assert len(hub.of("snapshot")) == 2 and session.items() == hub.of("snapshot")[0]["items"], "the same items, because it asked"


async def test_a_change_does_not_wait_behind_a_refresh(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    await module.async_message(hub, "refresh", {})  # type: ignore[arg-type]
    session.now += MIN_GAP
    await add(hass, "milk")
    assert [i["text"] for i in session.items()] == ["milk"]


async def test_a_list_that_goes_away_and_comes_back_says_so_and_is_followed_again(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    [config] = hass.config_entries.async_entries("local_todo")
    session.now += MIN_GAP
    assert await hass.config_entries.async_unload(config.entry_id)
    await hass.async_block_till_done()
    gone = hub.of("snapshot")[-1]
    assert gone["available"] is False and "items" not in gone and "can" not in gone
    session.now += MIN_GAP
    assert await hass.config_entries.async_setup(config.entry_id)
    await hass.async_block_till_done()
    await session.later(MIN_GAP)
    assert hub.of("snapshot")[-1]["available"] is True
    await add(hass, "milk")
    await session.later(MIN_GAP)
    assert [i["text"] for i in session.items()] == ["milk"]


async def test_a_session_that_ends_stops_listening(hass: HomeAssistant, groceries: Any, module: TodoModule) -> None:
    hub = FakeHub(hass)
    session = Session(hass, module, hub)
    await session.start()
    await module.async_session(hub, False)  # type: ignore[arg-type]
    assert module._watches == {} and not groceries._update_listeners
    await add(hass, "milk")
    assert len(hub.of("snapshot")) == 1


# -- through the real hub -----------------------------------------------------------------------------------------------------------


async def test_a_device_with_a_ticked_list_gets_it_and_can_add_to_it(hass: HomeAssistant, groceries: Any, socket_enabled: None) -> None:
    fake = FakeShow(PAIRING_KEY, modules={"states": 1, "actions": 1, "cameras": 1, "notify": 1, "todo": 1})
    await fake.start()
    config = MockConfigEntry(domain=DOMAIN, title="Wall", unique_id=MAC, data=entry_data(fake.port), options={OPT_TODO_LISTS: [GROCERIES]})
    config.add_to_hass(hass)
    try:
        await setup(hass, config)
        session = await fake.wait_session()
        assert (await session.wait_kind("core", "hello"))["modules"]["todo"] == 1
        assert (await session.wait_kind("todo", "list"))["lists"] == [{"id": GROCERIES, "name": "Groceries"}]
        assert (await session.wait_kind("todo", "snapshot"))["items"] == []
        await session.send({"m": "todo", "t": "change", "op": 3, "list": GROCERIES, "do": "add", "text": "milk"})
        assert (await session.wait_kind("todo", "result"))["ok"] is True
        await session.wait(lambda m: m["m"] == "todo" and m["t"] == "snapshot" and [i["text"] for i in m["items"]] == ["milk"])
    finally:
        await fake.stop()


async def test_a_device_with_no_ticked_list_is_not_offered_the_module(hass: HomeAssistant, groceries: Any, socket_enabled: None) -> None:
    fake = FakeShow(PAIRING_KEY, modules={"states": 1, "actions": 1, "cameras": 1, "notify": 1, "todo": 1})
    await fake.start()
    config = MockConfigEntry(domain=DOMAIN, title="Wall", unique_id=MAC, data=entry_data(fake.port), options={})
    config.add_to_hass(hass)
    try:
        await setup(hass, config)
        session = await fake.wait_session()
        assert "todo" not in (await session.wait_kind("core", "hello"))["modules"]
    finally:
        await fake.stop()
