"""Kinekt: share chosen Home Assistant readings with your family, run scheduled light effects, and (1.3) lights
turned on or off from Kinekt now or on a schedule, and (1.4) locks locked or unlocked from Kinekt, only when the
family turns that on in this integration's options; (1.5) lock timers, and door codes for a time window; (1.7) TVs:
Remote Mode's presses, ▶ Watch, and bedtimes (kept off until morning with the TV's kids' rules); (1.8) Android TVs.

Changes go out when Home Assistant sees them, with a check-in every 10 minutes, and Kinekt's news arrives on one
outbound request that waits. Nothing connects into the home.
"""
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .bridge import KinektBridge
from . import logic
from .const import CONF_ALLOW_LOCKS, CONF_API_URL, CONF_CODE_SLOTS, CONF_CREDENTIAL, HEARTBEAT_SECONDS, LOCAL_SECONDS


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # Set up even when Kinekt is unreachable: saved effects must still be restored on time.
    bridge = KinektBridge(hass, entry.entry_id, entry.data[CONF_API_URL], entry.data[CONF_CREDENTIAL])
    await bridge.async_load()
    _take_options(bridge, entry)
    bridge.on_revoked = lambda: entry.async_start_reauth(hass)
    entry.runtime_data = bridge
    entry.async_on_unload(async_track_time_interval(hass, bridge.heartbeat, timedelta(seconds=HEARTBEAT_SECONDS), name='Kinekt home bridge check-in'))
    entry.async_on_unload(async_track_time_interval(hass, bridge.local_tick, timedelta(seconds=LOCAL_SECONDS), name='Kinekt home effects deadlines and light schedules'))
    entry.async_on_unload(bridge.stop_watching)
    entry.async_create_background_task(hass, bridge.run(), 'Kinekt home bridge')
    entry.async_on_unload(entry.add_update_listener(_options_changed))
    return True


async def _options_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Lock control turned on or off: takes effect at once, and Kinekt hears it on the next report."""
    bridge = entry.runtime_data
    _take_options(bridge, entry)
    await bridge.check_in(fetch=False)
    async with bridge.lock:
        await bridge.run_codes()
        await bridge.run_windows()  # 1.6: turned off, an open unlock window locks


def _take_options(bridge, entry):
    bridge.allow_locks = bool(entry.options.get(CONF_ALLOW_LOCKS, False))
    try:
        bridge.code_slots = logic.parse_slots(entry.options.get(CONF_CODE_SLOTS, ''))
    except ValueError:
        bridge.code_slots = []


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # A restart unloads too: effects stay on and continue from the saved ledger afterwards.
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Deleting the integration puts every device back the way it was, then forgets the ledger."""
    bridge = KinektBridge(hass, entry.entry_id, entry.data[CONF_API_URL], entry.data[CONF_CREDENTIAL])
    await bridge.async_load()
    if await bridge.drain():
        await bridge.store.async_remove()
