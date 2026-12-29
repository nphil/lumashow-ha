"""LumaShow: Home Assistant's end of the channel to a LumaShow device (an Echo Show or another).

Home Assistant pushes to each Show only what the person chose to share with it, and the Show asks for actions that this integration decides
(docs/protocol.md). Nothing is shared until the person adds something: Settings, Devices & services, LumaShow, Configure.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant

from .alarms import MODULE as ALARMS
from .alarms import AlarmsModule
from .calendar import MODULE as CALENDAR
from .calendar import CalendarModule
from .camera_events import MODULE as CAMERA_EVENTS
from .camera_events import CameraEventsModule
from .camera_live import MODULE as CAMERA_LIVE
from .camera_live import CameraLiveModule
from .chores import ChoreBook, is_chores
from .hub import Hub, module_handlers
from .todo_lists import MODULE as TODO
from .todo_lists import TodoModule, async_reshare
from .weather import MODULE as WEATHER
from .weather import WeatherModule

PLATFORMS = [Platform.BINARY_SENSOR, Platform.NOTIFY, Platform.SENSOR, Platform.SWITCH]

# The *Chores* entry has the list and nothing else.
CHORES_PLATFORMS = [Platform.TODO]

type LumaShowConfigEntry = ConfigEntry[Hub]


async def async_setup_entry(hass: HomeAssistant, entry: LumaShowConfigEntry) -> bool:
    """Starts the hub (it connects by itself, and again whenever the Show is not there) and the entities; for the *Chores* entry, the list."""
    if is_chores(entry):
        return await _async_setup_chores(hass, entry)
    # The owner of module `alarms` (the alarm clocks of several Shows): one for every Show; it runs only while a Show shares alarms.
    module_handlers(hass).setdefault(ALARMS, AlarmsModule(hass))
    # The owner of module `camera_events` (what a shared camera's detectors see, for a pop-up): runs only while a device shares them.
    module_handlers(hass).setdefault(CAMERA_EVENTS, CameraEventsModule(hass))
    # The owner of module `camera_live` (a shared camera's stream for a device with a decoder, without the camera's address): offered with the events.
    module_handlers(hass).setdefault(CAMERA_LIVE, CameraLiveModule(hass))
    # The owner of module `weather` (one weather entity's reading and forecasts, chosen on the device): runs only while a device shares it.
    module_handlers(hass).setdefault(WEATHER, WeatherModule(hass))
    # The owner of module `calendar` (the events of the calendars the person shared with a device): runs only while a device shares some.
    module_handlers(hass).setdefault(CALENDAR, CalendarModule(hass))
    # The owner of module `todo` (the to-do lists the person shared with a device, which it may change): runs only while a device shares some.
    module_handlers(hass).setdefault(TODO, TodoModule(hass))
    hub = Hub(hass, entry)
    await hub.async_start()
    entry.runtime_data = hub

    async def _shutdown(_: Event) -> None:
        # Home Assistant does not unload entries when it stops: the Show is told, and drops everything at once.
        await hub.async_stop("shutdown")

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _shutdown))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_setup_chores(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    book = ChoreBook(hass, entry)
    entry.runtime_data = book
    await book.async_start()

    async def _changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
        # A chore added, changed or removed, or other displays chosen: nothing is reloaded that need not be.
        book.rules_changed()
        async_reshare(hass)

    entry.async_on_unload(entry.add_update_listener(_changed))
    await hass.config_entries.async_forward_entry_setups(entry, CHORES_PLATFORMS)
    async_reshare(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if is_chores(entry):
        async_reshare(hass)


async def async_unload_entry(hass: HomeAssistant, entry: LumaShowConfigEntry) -> bool:
    """Unloading (disabling the entry, reloading it, removing it) cuts the Show off: it is told, and drops everything at once."""
    if is_chores(entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, CHORES_PLATFORMS)
        if unloaded:
            await entry.runtime_data.async_stop()
            if entry.disabled_by:
                async_reshare(hass)
        return unloaded
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop("disabled" if entry.disabled_by else "unloaded")
    return unloaded
