"""The BLE LED Pixel Display integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

# Aliased on purpose: this package has its own ``bluetooth`` subpackage, and
# importing that sets the name ``bluetooth`` on this module, which would
# silently replace Home Assistant's component.
from homeassistant.components import bluetooth as ha_bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .card import async_register_card
from .api import BleLedPixelAPI, BleLedPixelConnectionError, BleLedPixelTimeoutError
from . import brands
from .const import DOMAIN, CONF_ADDRESS, CONF_NAME, OPT_REMOTE_BRANDS
from .entity import find_device
from .fonts import build_font_index, set_config_fonts_dir
from .services import async_setup_services
from .unknown_panel import async_report_unknown_panel, report_info_for

_LOGGER = logging.getLogger(__name__)

# Platforms supported by this integration
PLATFORMS: list[Platform] = [Platform.SWITCH, Platform.TEXT, Platform.SENSOR, Platform.SELECT, Platform.NUMBER, Platform.BUTTON, Platform.LIGHT, Platform.IMAGE]

# Longest the initial connect may hold up setup. Home Assistant's start-up
# waits for every integration, so an unresponsive panel must not stall it;
# the reconnect watcher carries on in the background after this.
SETUP_CONNECT_TIMEOUT = 15.0

# Set up from the UI only; async_setup exists to register the actions.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)




# Type alias for LED panel config entries


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the BLE LED Pixel Display integration (not tied to any config entry).

    Registers all ble_led_pixel.* actions here so they exist in Home
    Assistant's service registry immediately at startup - see
    https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/action-setup/
    """
    # Build the font index once, off the event loop. Every later lookup -
    # the font selector, text rendering, the send_text action - reads from
    # that cache instead of scanning the filesystem.
    set_config_fonts_dir(hass.config.path("fonts"))
    await hass.async_add_executor_job(build_font_index)

    async_setup_services(hass)
    await async_register_card(hass)
    return True


# Entities this integration used to create. Left behind in the registry they
# would sit there as permanently unavailable, so they are removed on setup.
# (unique_id suffix, platform)
REMOVED_ENTITIES: tuple[tuple[str, str], ...] = (
    # Replaced in 2.0.0 by select.<panel>_text_effect, which names the effects
    # instead of numbering them.
    ("text_animation", Platform.NUMBER),
    # Replaced in 2.1.0 by select.<panel>_text_gradient, which describes the
    # gradients instead of numbering them.
    ("text_rainbow", Platform.NUMBER),
)


@callback
def _remove_retired_entities(hass: HomeAssistant, address: str) -> None:
    """Drop registry entries for entities this version no longer creates."""
    registry = er.async_get(hass)
    for suffix, platform in REMOVED_ENTITIES:
        entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{address}_{suffix}")
        if entity_id is None:
            continue
        registry.async_remove(entity_id)
        _LOGGER.info("Removed %s, which this version no longer provides", entity_id)


def _start_brand_updates(
    hass: HomeAssistant, entry: ConfigEntry, api: BleLedPixelAPI, name: str
) -> None:
    """Fetch the brand table now and then daily, for as long as the entry lives."""
    address = entry.data[CONF_ADDRESS]

    async def _apply() -> None:
        # The brand may be known now where it was not before: patch it into
        # the cached device info and the device registry, and let the repair
        # notice go away without a restart.
        brand = api.refresh_brand()
        if brand:
            registry = dr.async_get(hass)
            device = find_device(registry, address, entry.entry_id)
            if device is not None and device.manufacturer != brand:
                registry.async_update_device(device.id, manufacturer=brand)
        await async_report_unknown_panel(hass, address, report_info_for(api))

    async def _refresh(_now=None) -> None:
        try:
            if await brands.async_refresh(hass):
                await _apply()
        except Exception as err:  # noqa: BLE001 - cosmetic, never a failure
            _LOGGER.debug("Brand table refresh failed: %s", err)

    async def _first() -> None:
        try:
            if await brands.async_load_cache(hass):
                await _apply()
        except Exception as err:  # noqa: BLE001 - cosmetic, never a failure
            _LOGGER.debug("Brand table cache failed: %s", err)
        await _refresh()

    entry.async_create_background_task(
        hass, _first(), name=f"ble_led_pixel brands {address}"
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass, _refresh, timedelta(hours=brands.REFRESH_INTERVAL_HOURS)
        )
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up BLE LED Pixel Display from a config entry."""
    address = entry.data[CONF_ADDRESS]
    name = entry.data[CONF_NAME]
    
    _LOGGER.debug("Setting up BLE LED Pixel Display for %s (%s)", name, address)
    
    _remove_retired_entities(hass, address)

    # Rescan the fonts, so fonts dropped into <config>/fonts show up after
    # reloading the integration instead of only after a restart.
    await hass.async_add_executor_job(build_font_index)

    # Create API instance with hass for Bluetooth proxy support
    api = BleLedPixelAPI(hass, address, entry=entry)

    # Start this before connecting. A panel stops advertising once it is
    # connected, so the product identity is only on air while the link is
    # down -- catching it here is what makes it survive the connect.
    api.start_identity_watch()
    
    # Try to connect, but do not fail the setup when the panel is not reachable
    # right now. A battery-less BLE panel comes and goes: at startup Home
    # Assistant's Bluetooth manager often has no fresh advertisement cached yet,
    # and aborting here left the entry unloaded with nothing scheduling a retry
    # once the panel reappeared. The watcher started below handles that, so the
    # entities exist immediately and turn available as soon as the link is up.
    #
    # A panel that is not in the Bluetooth cache is not even tried here: the
    # lookup alone waits several seconds for a rediscovery, and the watcher
    # makes an immediate attempt of its own, so waiting would only delay
    # Home Assistant's start-up for nothing.
    if ha_bluetooth.async_ble_device_from_address(hass, address, connectable=True) is None:
        _LOGGER.warning(
            "LED panel %s not seen by Bluetooth yet; the reconnect watcher will "
            "connect as soon as it advertises", address,
        )
    else:
        try:
            async with asyncio.timeout(SETUP_CONNECT_TIMEOUT):
                if await api.connect():
                    _LOGGER.info("Successfully connected to LED panel %s", address)
                    await api.get_device_info()
                else:
                    _LOGGER.warning(
                        "LED panel %s not reachable yet; the reconnect watcher will "
                        "connect as soon as it advertises", address,
                    )
        except TimeoutError:
            _LOGGER.warning(
                "LED panel %s did not answer within %.0fs; the reconnect watcher "
                "will connect as soon as it advertises", address, SETUP_CONNECT_TIMEOUT,
            )
        except (BleLedPixelTimeoutError, BleLedPixelConnectionError) as err:
            _LOGGER.warning(
                "LED panel %s not reachable yet (%s); the reconnect watcher will "
                "connect as soon as it advertises", address, err,
            )

    # What the panel showed before the restart, for the dashboard card.
    await api.preview.async_load()

    # Store API instance in hass.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = api
    entry.runtime_data = api

    # An unrecognised panel gets a repair notice with a prefilled bug report.
    # Everything technical is already known at this point; only the name on the
    # box is not, and that is what the notice asks for.
    await async_report_unknown_panel(hass, address, report_info_for(api))

    # Pick up brand names for models newer than this release. Not awaited:
    # the brand is cosmetic and must never hold up the setup.
    if entry.options.get(OPT_REMOTE_BRANDS, True):
        _start_brand_updates(hass, entry, api, name)

    # Watch for the panel dropping its link and bring it back automatically.
    # Without this a lost connection stays lost until someone reloads the
    # config entry by hand - which is what happens after a restart when the
    # panel was not in Home Assistant's Bluetooth cache at setup time.
    await api.start_watcher()

    # Reload the entry whenever options change (e.g. dimension overrides).
    # Remember what it was set up with, because the listener fires on any
    # change to the entry -- including the identity the advertisement watcher
    # writes into entry.data, which must not restart the integration.
    api.setup_options = dict(entry.options)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Once Home Assistant has started (entities restored, templates ready),
    # send the restored settings so the panel matches what Home Assistant
    # shows. A panel not connected by then gets them when its link comes up.
    async def _restore_display(attempt: int = 1) -> None:
        from .common import restore_panel_display_with_retry

        try:
            await restore_panel_display_with_retry(
                hass, name, api, _schedule_restore, attempt
            )
        except Exception as err:  # noqa: BLE001 - never fail over this
            _LOGGER.warning("Could not restore the panel display: %s", err)

    def _schedule_restore(delay: float, attempt: int) -> None:
        # Not awaited here: this runs inside the connect that triggered it,
        # which must not be held up for the delay.
        async def _later() -> None:
            await asyncio.sleep(delay)
            api.call_when_connected(lambda: _restore_display(attempt))

        entry.async_create_background_task(
            hass, _later(), name=f"ble_led_pixel restore retry {address}"
        )

    @callback
    def _at_started(_hass: HomeAssistant) -> None:
        api.call_when_connected(_restore_display)

    entry.async_on_unload(async_at_started(hass, _at_started))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading BLE LED Pixel Display integration")
    
    # Unload platforms
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        # Disconnect from device
        api: BleLedPixelAPI = hass.data[DOMAIN].pop(entry.entry_id)
        api.stop_identity_watch()
        await api.preview.async_save_now()
        await api.stop_watcher()
        try:
            await api.disconnect()
            _LOGGER.debug("Disconnected from LED panel")
        except Exception as err:
            _LOGGER.error("Error disconnecting from device: %s", err)
    
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry, but only when its options actually changed."""
    api = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if api is not None and getattr(api, "setup_options", None) == dict(entry.options):
        _LOGGER.debug("Entry data changed without an options change; not reloading")
        return

    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)