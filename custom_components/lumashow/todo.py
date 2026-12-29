"""The ``todo`` platform: the list "Chores" of the *Chores* entry (``chores.py`` keeps it)."""

from __future__ import annotations

import datetime as dt
import uuid

from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntity, TodoListEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .chores import ChoreBook


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([ChoresList(entry.runtime_data)])


class ChoresList(TodoListEntity):
    """The list as Home Assistant shows and changes it."""

    _attr_name = "Chores"
    _attr_should_poll = False
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
        | TodoListEntityFeature.SET_DUE_DATE_ON_ITEM
    )

    def __init__(self, book: ChoreBook) -> None:
        self.book = book
        self._attr_unique_id = book.entry.entry_id

    @property
    def todo_items(self) -> list[TodoItem]:
        return [
            TodoItem(
                uid=item["uid"],
                summary=item["summary"],
                status=TodoItemStatus(item["status"]),
                description=item["description"],
                due=dt.date.fromisoformat(item["due"]) if item["due"] else None,
                completed=dt.datetime.fromisoformat(item["completed"]) if item["completed"] else None,
            )
            for item in self.book.items
        ]

    async def async_added_to_hass(self) -> None:
        self.book.listener = self._book_changed

        @callback
        def leave() -> None:
            self.book.listener = None

        self.async_on_remove(leave)

    @callback
    def _book_changed(self) -> None:
        self.async_write_ha_state()

    async def async_create_todo_item(self, item: TodoItem) -> None:
        self.book.add(
            uuid.uuid4().hex,
            item.summary or "",
            item.status or TodoItemStatus.NEEDS_ACTION,
            item.description,
            item.due.isoformat() if item.due else None,
        )

    async def async_update_todo_item(self, item: TodoItem) -> None:
        self.book.update(
            item.uid,
            item.summary or "",
            item.status or TodoItemStatus.NEEDS_ACTION,
            item.description,
            item.due.isoformat() if item.due else None,
        )

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        self.book.delete(uids)
