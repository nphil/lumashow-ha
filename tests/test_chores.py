"""Chores that come by themselves: the rules of the list, the flows that make them, and the displays that get it."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.todo.const import DATA_COMPONENT
from homeassistant.config_entries import SOURCE_USER, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lumashow.chores import CONF_KIND, DONE_FOR, KIND_CHORES, OPT_DISPLAYS, SUBENTRY_CHORE, UNIQUE_ID
from custom_components.lumashow.const import DOMAIN, OPT_TODO_LISTS

from .conftest import settle, setup
from .fake_show import FakeShow

CHORES = "todo.chores"
DRAWER = "binary_sensor.drawer"
LEVEL = "sensor.litter_level"


def chore(sid: str, entity_id: str, when: str, *, title: str | None = None, minutes: int = 0, **more: Any) -> ConfigSubentryData:
    return ConfigSubentryData(
        subentry_id=sid,
        subentry_type=SUBENTRY_CHORE,
        title=title or sid,
        unique_id=None,
        data={"entity_id": entity_id, "when": when, "minutes": minutes, **more},
    )


# Frozen time stops the event loop's own clock too: only tests without a connection to a display use it.
@pytest.fixture
async def clock(hass: HomeAssistant, freezer: Any) -> Any:
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-12-28 14:05:00+00:00")
    return freezer


def make(hass: HomeAssistant, *chores: ConfigSubentryData, displays: list[str] | None = None) -> MockConfigEntry:
    Path(hass.config.path(".storage")).mkdir(parents=True, exist_ok=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Chores",
        unique_id=UNIQUE_ID,
        data={CONF_KIND: KIND_CHORES},
        options={OPT_DISPLAYS: displays or []},
        subentries_data=chores,
    )
    entry.add_to_hass(hass)
    return entry


async def start(hass: HomeAssistant, *chores: ConfigSubentryData) -> MockConfigEntry:
    entry = make(hass, *chores)
    await setup(hass, entry)
    return entry


def items(hass: HomeAssistant) -> dict[str, Any]:
    entity = hass.data[DATA_COMPONENT].get_entity(CHORES)
    return {item.uid: item for item in entity.todo_items}


async def set_state(hass: HomeAssistant, entity_id: str, value: str, **attrs: Any) -> None:
    hass.states.async_set(entity_id, value, attrs)
    await hass.async_block_till_done()


async def pass_time(hass: HomeAssistant, clock: Any, **delta: Any) -> None:
    clock.tick(dt.timedelta(**delta))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def service(hass: HomeAssistant, name: str, **data: Any) -> None:
    await hass.services.async_call("todo", name, {"entity_id": CHORES, **data}, blocking=True)
    await hass.async_block_till_done()


async def test_a_condition_puts_its_item_on_the_list_and_ticks_it_when_it_ends(hass: HomeAssistant, clock: Any) -> None:
    await set_state(hass, DRAWER, "off", friendly_name="Waste drawer full")
    await start(hass, chore("drawer", DRAWER, "on", title="Empty the drawer"))
    assert items(hass) == {}
    await set_state(hass, DRAWER, "on", friendly_name="Waste drawer full")
    item = items(hass)["drawer"]
    assert (item.summary, item.status, item.due, item.description) == (
        "Empty the drawer",
        "needs_action",
        dt.date(2026, 12, 28),
        "Waste drawer full is on since 14:05",
    )
    assert hass.states.get(CHORES).state == "1"
    await set_state(hass, DRAWER, "off", friendly_name="Waste drawer full")
    assert items(hass)["drawer"].status == "completed"
    assert hass.states.get(CHORES).state == "0"


async def test_the_condition_must_hold_for_its_time(hass: HomeAssistant, clock: Any) -> None:
    await set_state(hass, DRAWER, "on")
    await start(hass, chore("drawer", DRAWER, "on", minutes=10))
    assert items(hass) == {}
    await pass_time(hass, clock, minutes=9)
    await set_state(hass, DRAWER, "off")
    await pass_time(hass, clock, minutes=5)
    await set_state(hass, DRAWER, "on")
    await pass_time(hass, clock, minutes=9)
    assert items(hass) == {}
    await pass_time(hass, clock, minutes=1, seconds=1)
    assert items(hass)["drawer"].status == "needs_action"


async def test_a_number_ends_only_past_its_margin(hass: HomeAssistant, clock: Any) -> None:
    await set_state(hass, LEVEL, "59", friendly_name="Litter level", unit_of_measurement="%")
    await start(hass, chore("litter", LEVEL, "below", number=60, words="Litter low"))
    assert items(hass)["litter"].description == "Litter low since 14:05"
    await set_state(hass, LEVEL, "62")
    assert items(hass)["litter"].status == "needs_action"
    await set_state(hass, LEVEL, "63")
    assert items(hass)["litter"].status == "completed"
    await set_state(hass, LEVEL, "not a number")
    await set_state(hass, LEVEL, "59")
    assert items(hass)["litter"].status == "needs_action"


async def test_above_and_states_of_an_enum(hass: HomeAssistant, clock: Any) -> None:
    await set_state(hass, "sensor.hours", "99", unit_of_measurement="h", friendly_name="Filter hours")
    await set_state(hass, "sensor.status", "ready", options=["ready", "full", "stuck"], friendly_name="Status")
    await start(hass, chore("filter", "sensor.hours", "above", number=100), chore("robot", "sensor.status", "is", states=["full", "stuck"]))
    assert items(hass) == {}
    await set_state(hass, "sensor.hours", "101", unit_of_measurement="h", friendly_name="Filter hours")
    await set_state(hass, "sensor.status", "stuck", options=["ready", "full", "stuck"], friendly_name="Status")
    assert items(hass)["filter"].description == "Filter hours is above 100 h since 14:05"
    assert items(hass)["robot"].description == "Status is stuck since 14:05"
    await set_state(hass, "sensor.hours", "96", unit_of_measurement="h")
    await set_state(hass, "sensor.status", "full", options=["ready", "full", "stuck"])
    assert items(hass)["filter"].status == "needs_action"
    assert items(hass)["robot"].status == "needs_action"
    await set_state(hass, "sensor.hours", "95", unit_of_measurement="h")
    await set_state(hass, "sensor.status", "ready")
    assert {item.status for item in items(hass).values()} == {"completed"}


async def test_a_tick_while_it_still_holds_stays_until_it_ended_and_began_anew(hass: HomeAssistant) -> None:
    await set_state(hass, DRAWER, "on")
    await start(hass, chore("drawer", DRAWER, "on"))
    await service(hass, "update_item", item="drawer", status="completed")
    await set_state(hass, DRAWER, "on", note="again")
    assert items(hass)["drawer"].status == "completed"
    await set_state(hass, DRAWER, "off")
    assert items(hass)["drawer"].status == "completed"
    await set_state(hass, DRAWER, "on")
    assert items(hass)["drawer"].status == "needs_action"


@pytest.mark.parametrize("gone", ["unavailable", "unknown"])
async def test_an_entity_that_says_nothing_changes_nothing(hass: HomeAssistant, gone: str) -> None:
    await set_state(hass, DRAWER, "on")
    await start(hass, chore("drawer", DRAWER, "on"), chore("later", DRAWER, "on", minutes=10))
    await set_state(hass, DRAWER, gone)
    assert items(hass)["drawer"].status == "needs_action"
    assert "later" not in items(hass)
    await set_state(hass, DRAWER, "on")
    assert items(hass)["drawer"].status == "needs_action"


async def test_ticked_items_leave_after_a_week_and_hand_made_ones_too(hass: HomeAssistant, clock: Any) -> None:
    await start(hass)
    await service(hass, "add_item", item="Water the plants", description="By hand", due_date="2026-12-29")
    await service(hass, "add_item", item="Stays")
    await service(hass, "update_item", item="Water the plants", status="completed")
    assert sorted((i.summary, i.status, i.description) for i in items(hass).values()) == [
        ("Stays", "needs_action", None),
        ("Water the plants", "completed", "By hand"),
    ]
    await pass_time(hass, clock, days=DONE_FOR.days - 1)
    assert len(items(hass)) == 2
    await pass_time(hass, clock, days=1, hours=1)
    assert [i.summary for i in items(hass).values()] == ["Stays"]
    await service(hass, "remove_item", item="Stays")
    assert items(hass) == {}


async def test_it_is_kept_over_a_restart_and_nothing_is_judged_before_the_entity_has_a_state(hass: HomeAssistant, clock: Any) -> None:
    await set_state(hass, DRAWER, "on")
    await set_state(hass, LEVEL, "10")
    entry = await start(hass, chore("drawer", DRAWER, "on"), chore("litter", LEVEL, "below", number=60, minutes=60))
    await service(hass, "update_item", item="drawer", status="completed")
    await pass_time(hass, clock, minutes=30)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_remove(DRAWER)
    hass.states.async_remove(LEVEL)
    await hass.async_block_till_done()
    await pass_time(hass, clock, minutes=40)
    await setup(hass, entry)
    # Without a state nothing moves: the tick stays, and the half-held condition makes no item yet.
    assert items(hass)["drawer"].status == "completed" and "litter" not in items(hass)
    await set_state(hass, DRAWER, "on")
    await set_state(hass, LEVEL, "10")
    assert items(hass)["drawer"].status == "completed"
    assert items(hass)["litter"].status == "needs_action"
    await set_state(hass, DRAWER, "off")
    await set_state(hass, DRAWER, "on")
    assert items(hass)["drawer"].status == "needs_action"


async def test_a_condition_that_ended_while_it_was_off_ticks_its_item(hass: HomeAssistant) -> None:
    await set_state(hass, DRAWER, "on")
    entry = await start(hass, chore("drawer", DRAWER, "on"))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await set_state(hass, DRAWER, "off")
    await setup(hass, entry)
    assert items(hass)["drawer"].status == "completed"


async def test_a_chore_that_is_removed_takes_its_item_and_a_renamed_one_keeps_it(hass: HomeAssistant) -> None:
    await set_state(hass, DRAWER, "on")
    entry = await start(hass, chore("drawer", DRAWER, "on"), chore("other", DRAWER, "on"))
    hass.config_entries.async_update_subentry(entry, entry.subentries["drawer"], title="Drawer please")
    await hass.async_block_till_done()
    assert items(hass)["drawer"].summary == "Drawer please"
    hass.config_entries.async_remove_subentry(entry, "other")
    await hass.async_block_till_done()
    assert list(items(hass)) == ["drawer"]


async def test_a_chore_follows_an_entity_that_is_renamed(hass: HomeAssistant) -> None:
    registry = er.async_get(hass)
    registry.async_get_or_create("binary_sensor", "test", "drawer", suggested_object_id="drawer")
    await set_state(hass, DRAWER, "off")
    entry = await start(hass, chore("drawer", DRAWER, "on"))
    registry.async_update_entity(DRAWER, new_entity_id="binary_sensor.waste")
    await hass.async_block_till_done()
    assert entry.subentries["drawer"].data["entity_id"] == "binary_sensor.waste"
    await set_state(hass, "binary_sensor.waste", "on")
    assert items(hass)["drawer"].status == "needs_action"


# -- the flows -------------------------------------------------------------------------------------------------------------------------


def robot(hass: HomeAssistant, serial: str, name: str) -> None:
    config = MockConfigEntry(domain="poobots", entry_id=f"poobots-{serial}")
    config.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=config.entry_id, identifiers={("poobots", serial)}, name=name)
    registry = er.async_get(hass)
    for domain, key in (("binary_sensor", "waste_drawer_full"), ("sensor", "litter_level"), ("binary_sensor", "hopper_empty")):
        registry.async_get_or_create(
            domain, "poobots", f"{serial}_{key}", device_id=device.id, config_entry=config, suggested_object_id=f"{serial}_{key}"
        )


async def open_flow(hass: HomeAssistant, entry: MockConfigEntry, **context: Any) -> Any:
    return await hass.config_entries.subentries.async_init((entry.entry_id, SUBENTRY_CHORE), context={"source": SOURCE_USER, **context})


async def submit(hass: HomeAssistant, result: Any, data: dict[str, Any]) -> Any:
    return await hass.config_entries.subentries.async_configure(result["flow_id"], data)


async def test_a_suggestion_is_one_tap_and_is_not_offered_again(hass: HomeAssistant) -> None:
    robot(hass, "a", "Robot A")
    entry = await start(hass)
    result = await open_flow(hass, entry)
    assert result["type"] is FlowResultType.MENU
    assert list(result["menu_options"].values()) == ["Empty the waste drawer", "Refill the litter", "Fill the litter hopper", "Something else"]
    result = await submit(hass, result, {"next_step_id": "suggest_1"})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "Refill the litter"
    assert result["data"] == {"entity_id": "sensor.a_litter_level", "when": "below", "number": 60, "minutes": 60, "words": "Litter low"}
    await hass.async_block_till_done()
    result = await open_flow(hass, entry)
    assert list(result["menu_options"].values()) == ["Empty the waste drawer", "Fill the litter hopper", "Something else"]


async def test_two_robots_name_their_chores(hass: HomeAssistant) -> None:
    robot(hass, "a", "Robot A")
    robot(hass, "b", "Robot B")
    result = await open_flow(hass, await start(hass))
    assert "Empty the waste drawer (Robot A)" in result["menu_options"].values()
    assert "Empty the waste drawer (Robot B)" in result["menu_options"].values()


async def test_the_own_form_takes_the_kind_s_defaults_and_asks_for_what_is_missing(hass: HomeAssistant) -> None:
    await set_state(hass, "sensor.water", "40", unit_of_measurement="%")
    await set_state(hass, "sensor.status", "ready", options=["ready", "full"])
    entry = await start(hass)
    result = await open_flow(hass, entry)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "own"
    result = await submit(hass, result, {"name": "Water", "entity_id": "sensor.water"})
    assert result["errors"] == {"number": "need_number"}
    result = await submit(hass, result, {"name": "Water", "entity_id": "sensor.water", "number": 20})
    assert result["data"] == {"entity_id": "sensor.water", "when": "below", "minutes": 10, "number": 20}

    result = await submit(hass, await open_flow(hass, entry), {"name": "Robot", "entity_id": "sensor.status"})
    assert result["errors"] == {"states": "need_states"}
    result = await submit(hass, result, {"name": "Robot", "entity_id": "sensor.status", "states": ["full"]})
    assert result["data"] == {"entity_id": "sensor.status", "when": "is", "minutes": 0, "states": ["full"]}

    result = await submit(hass, await open_flow(hass, entry), {"name": "Drawer", "entity_id": DRAWER})
    assert result["data"] == {"entity_id": DRAWER, "when": "on", "minutes": 0}
    result = await submit(hass, await open_flow(hass, entry), {"name": " ", "entity_id": DRAWER, "when": "below", "number": 1})
    assert result["errors"] == {"name": "need_name", "when": "not_a_number"}
    result = await submit(hass, await open_flow(hass, entry), {"name": "N", "entity_id": "sensor.water", "when": "on"})
    assert result["errors"] == {"when": "not_on_off"}
    await hass.async_block_till_done()


async def test_a_chore_is_changed_and_removed(hass: HomeAssistant) -> None:
    robot(hass, "a", "Robot A")
    await set_state(hass, "sensor.a_litter_level", "50", unit_of_measurement="%")
    entry = await start(hass, chore("litter", "sensor.a_litter_level", "below", title="Refill", number=60, words="Litter low"))
    assert items(hass)["litter"].status == "needs_action"
    context = {"subentry_id": "litter"}
    result = await hass.config_entries.subentries.async_init((entry.entry_id, SUBENTRY_CHORE), context={"source": "reconfigure", **context})
    assert result["step_id"] == "reconfigure"
    result = await submit(hass, result, {"name": "Top up", "entity_id": "sensor.a_litter_level", "when": "below", "number": 40, "minutes": 0})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    # Another limit: the item ends with the condition; its words are made anew.
    assert entry.subentries["litter"].data == {"entity_id": "sensor.a_litter_level", "when": "below", "number": 40, "minutes": 0}
    assert (items(hass)["litter"].summary, items(hass)["litter"].status) == ("Top up", "completed")
    hass.config_entries.async_remove_subentry(entry, "litter")
    await hass.async_block_till_done()
    assert items(hass) == {}


async def test_the_chores_entry_is_added_once_with_the_displays_that_show_lists(hass: HomeAssistant, show: FakeShow) -> None:
    lists = MockConfigEntry(domain=DOMAIN, title="Wall", unique_id="11:22:33:44:55:66", data={}, options={OPT_TODO_LISTS: ["todo.x"]})
    plain = MockConfigEntry(domain=DOMAIN, title="TV", unique_id="11:22:33:44:55:77", data={})
    lists.add_to_hass(hass)
    plain.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["display", "chores"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "chores"})
    assert result["step_id"] == "chores"
    assert result["data_schema"]({}) == {OPT_DISPLAYS: [lists.entry_id]}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {OPT_DISPLAYS: [plain.entry_id]})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "Chores"
    assert result["options"] == {OPT_DISPLAYS: [plain.entry_id]}
    await hass.async_block_till_done()
    assert hass.states.get(CHORES)
    # A second one is not offered.
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "display"


async def test_a_display_that_shares_it_gets_the_list_as_chores(hass: HomeAssistant, show: FakeShow, entry: MockConfigEntry) -> None:
    show.modules["todo"] = 1
    await setup(hass, entry)
    session = await show.wait_session()
    await session.wait(lambda m: m["m"] == "states" and m["t"] == "snapshot")
    assert not [m for m in session.received if m["m"] == "todo"]

    await set_state(hass, DRAWER, "on")
    chores = await start(hass, chore("drawer", DRAWER, "on"))
    await settle(hass)
    # Not shared yet: the display is left alone.
    assert not [m for m in session.received if m["m"] == "todo"]

    result = await hass.config_entries.options.async_init(chores.entry_id)
    assert result["step_id"] == "displays"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {OPT_DISPLAYS: [entry.entry_id]})
    await settle(hass)
    session = await show.wait_session(count=2)
    listed = await session.wait(lambda m: m["m"] == "todo" and m["t"] == "list")
    assert listed["lists"] == [{"id": CHORES, "name": "Chores"}]
    snapshot = await session.wait(lambda m: m["m"] == "todo" and m["t"] == "snapshot")
    assert snapshot["kind"] == "chores"
    assert [(i["id"], i["text"], i["done"], i["due"]) for i in snapshot["items"]] == [("drawer", "drawer", False, dt_util.now().date().isoformat())]
    # A tick on the display completes the item.
    await session.send({"m": "todo", "t": "change", "op": 1, "list": CHORES, "do": "edit", "id": "drawer", "done": True})
    reply = await session.wait(lambda m: m["m"] == "todo" and m["t"] == "result")
    assert reply == {"m": "todo", "t": "result", "op": 1, "ok": True}
    assert items(hass)["drawer"].status == "completed"
    # The entry removed: the display is told nothing of the list any more.
    assert await hass.config_entries.async_remove(chores.entry_id)
    await settle(hass)
    session = await show.wait_session(count=3)
    await session.wait(lambda m: m["m"] == "states" and m["t"] == "snapshot")
    assert not [m for m in session.received if m["m"] == "todo"]


async def test_only_the_chosen_displays_have_the_list(hass: HomeAssistant) -> None:
    from custom_components.lumashow.chores import chores_list_of

    chores = make(hass, displays=["wall"])
    await setup(hass, chores)
    assert chores_list_of(hass, "wall") == CHORES
    assert chores_list_of(hass, "other") is None
