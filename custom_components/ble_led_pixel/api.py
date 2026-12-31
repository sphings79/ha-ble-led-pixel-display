"""BLE LED Pixel Display Bluetooth API client - Refactored version."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, TYPE_CHECKING
from functools import partial
from math import floor

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.config_entries import ConfigEntry

from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .bluetooth.client import BluetoothClient
from .preview import PanelPreview, fit_image
from .device.commands import (
    make_power_command,
    make_brightness_command,
    make_orientation_command,
)
from .device.clock import make_clock_mode_command, make_time_command
from .device.commands import (
    make_countdown_command,
    make_set_password_command,
    make_verify_password_command,
    password_length,
    make_preset_command,
    make_scoreboard_command,
    make_stopwatch_command,
)
from .capabilities import (
    ALL_FEATURES,
    FEATURE_COUNTDOWN,
    FEATURE_PRESETS,
    FEATURE_SCOREBOARD,
    FEATURE_STOPWATCH,
    resolve_features,
)
from .device.text import make_text_command
from .device.image import make_image_command
from homeassistant.components import bluetooth

from .advertisement import PanelIdentity, parse_identity
from .gallery import async_load_gallery, find as find_motif
from .fonts import resolve_font_for_library
from .unknown_panel import async_report_unknown_panel
from .device.info import (
    build_device_info_command,
    build_firmware_command,
    parse_device_response,
    parse_firmware_response,
)
from .device.mdi_icon import build_mdi_icon_png, fetch_mdi_svg
from .device.composer import build_layout_media, inline_icon_names
from .display.text_renderer import render_text_to_png
from .display.emoji_renderer import render_emoji_to_png
from .const import (
    MAX_WRITABLE_SLOT,
    MIN_WRITABLE_SLOT,
    RECONNECT_BACKOFF_MAX,
    RECONNECT_BACKOFF_START,
)
from .exceptions import BleLedPixelConnectionError, BleLedPixelFeatureUnsupported
from .const import (
    OPT_FORCE_FEATURES,
    OPT_PASSWORD,
    OPT_VERTICAL_SCROLL,
    OPT_OVERRIDE_DIMENSIONS,
    OPT_PANEL_HEIGHT,
    OPT_PANEL_WIDTH,
    TEXT_EFFECT_CODES,
    text_sizes_for_height,
)

try:
    from pypixelcolor.commands.delete import delete as pypixelcolor_delete
except ImportError:
    pypixelcolor_delete = None

_LOGGER = logging.getLogger(__name__)

# Erase everything stored on the panel (opcode 0x8003, deleteAllData in the
# vendor app). See docs/protocol.md, A.8.
DELETE_ALL_COMMAND = bytes([0x04, 0x00, 0x03, 0x80])

# DIY mode off (opcode 0x0104, setDiyFunMode 0). Any unsaved send halts the
# stored play list and the panel then ignores 0x8008; this puts it back on
# its stored content. Probed on the 64x20 panel, see docs/protocol.md, A.8.
DIY_OFF_COMMAND = bytes([0x05, 0x00, 0x04, 0x01, 0x00])

# How long the panel is given between DIY off and the select, as probed.
SHOW_SLOT_SETTLE = 1.0

# Longest play list show_slot sends: one entry per possible slot number.
MAX_PLAY_LIST = 256


def show_slot_command(slots: int | Sequence[int]) -> bytes:
    """Frame that selects stored slots to play (opcode 0x8008).

    ``<6+n> 00 08 80 <n u16 LE> <slot...>`` is a play list: the panel plays
    each slot once round, in the given order, and loops. ``07 00 08 80 01 00
    nn`` is a one-entry list, as pypixelcolor sends it; the vendor app sends
    the whole list of the slots it stored (seen as ``12 00 08 80 0c 00 01 ...
    0c`` for twelve). The panel only obeys it while it is playing stored
    content; after an unsaved send it acknowledges and ignores it until DIY
    mode is turned off (DIY_OFF_COMMAND). The vendor app's ``05 00 08 80 nn``
    is ignored outright by the 64x20 panel. See docs/protocol.md, A.8.
    """
    entries = [slots] if isinstance(slots, int) else list(slots)
    if not 1 <= len(entries) <= MAX_PLAY_LIST:
        raise ValueError(f"a play list holds 1 to {MAX_PLAY_LIST} slots, not {len(entries)}")
    length = 6 + len(entries)
    return bytes(
        [length & 0xFF, length >> 8, 0x08, 0x80, len(entries) & 0xFF, len(entries) >> 8]
        + [slot & 0xFF for slot in entries]
    )


class BleLedPixelAPI:
    """BLE LED pixel panel API client - simplified facade."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        entry: "ConfigEntry | None" = None,
    ) -> None:
        """Initialize the API client.

        Args:
            hass: Home Assistant instance
            address: Bluetooth MAC address
            entry: Config entry holding integration options (dimension overrides, etc.)
        """
        self._hass = hass
        self._address = address
        self._entry = entry
        self._bluetooth = BluetoothClient(hass, address)
        # Reconnect watcher state
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_lock = asyncio.Lock()
        # Raised whenever the panel is seen advertising, so the reconnect loop
        # can stop waiting and try immediately.
        self._advertised = asyncio.Event()
        self._watcher_started = False
        self._unsubscribe_bluetooth = None
        self._unsubscribe_identity = None
        # The panel cannot report whether it is on. It powers up on, so that is
        # the starting assumption; the power switch restores the last state set
        # through Home Assistant over this.
        self._power_state = True
        # One-shot callbacks waiting for the link to come up; see
        # call_when_connected().
        self._on_connected: list[Callable[[], Awaitable[Any]]] = []
        # Called once the panel has told us its size, for entities whose
        # options depend on it and were set up before it was known.
        self._device_info_listeners: list[Callable[[], None]] = []
        # Options this instance was set up with; __init__ compares against it
        # so an entry.data change does not trigger a reload.
        self.setup_options: dict[str, Any] = {}
        # Last (requested, effective) font size reported, so the note is
        # logged when the value changes rather than on every refresh.
        self._font_size_note: tuple[int, int] | None = None
        # Bumped by every request that changes what the panel shows. Text and
        # images render in the executor, so a later request can finish first;
        # an older plan that comes back after newer content was asked for is
        # dropped instead of sent over it. See _claim_content.
        self._content_generation = 0
        # Bumped by delete_all_slots, so a slot save that was requested before
        # the erase but reaches the send lock after it is dropped instead of
        # leaving the panel non-empty.
        self._slot_epoch = 0
        # The same per slot, bumped by delete_slot.
        self._slot_epochs: dict[int, int] = {}
        # Slot the device page's Save/Show/Clear Slot buttons act on, set by
        # the Slot number entity.
        self.selected_slot = 1
        # Display mode, set by the Mode select, which writes its state to
        # Home Assistant only after the update it triggers has already read it.
        self.current_mode: str | None = None
        self._device_info: dict[str, Any] | None = None
        self._device_response: bytes | None = None
        # What the panel was last sent, for the dashboard card.
        self.preview = PanelPreview(hass, address, lambda: self.is_connected)

    def _resolved_dimensions(self, base_info: dict[str, Any]) -> tuple[int, int]:
        """Return (width, height) honoring options-flow overrides if set."""
        if self._entry is None:
            return base_info["width"], base_info["height"]
        options = self._entry.options
        if not options.get(OPT_OVERRIDE_DIMENSIONS):
            return base_info["width"], base_info["height"]
        width = options.get(OPT_PANEL_WIDTH) or base_info["width"]
        height = options.get(OPT_PANEL_HEIGHT) or base_info["height"]
        return width, height
        
    async def connect(self) -> bool:
        """Connect to the LED panel."""
        connected = await self._bluetooth.connect(self._notification_handler)
        if connected:
            await self._unlock_if_needed()
            await self._run_on_connected()
            self._fire_connected()
        return connected

    def _fire_connected(self) -> None:
        """Announce a link that just came up.

        Fires `ble_led_pixel_connected` with the panel's address, so an
        automation can re-send its frame the moment a panel is back instead of
        polling or waiting out its own backoff. Fired after the unlock and the
        waiting jobs, so whatever the automation sends lands on top of them.
        """
        self._hass.bus.async_fire(
            "ble_led_pixel_connected", {"address": self._address}
        )
        self.preview.notify()

    async def disconnect(self) -> None:
        """Disconnect from the device."""
        await self._bluetooth.disconnect()
        self.preview.notify()
    
    async def ensure_connected(self) -> bool:
        """Reconnect if the link dropped. Never raises."""
        was_connected = self.is_connected
        # Pass the handler, so a panel not connected since setup is connected
        # here too (see BluetoothClient.ensure_connected).
        connected = await self._bluetooth.ensure_connected(self._notification_handler)
        if connected:
            if not was_connected:
                # Every other path that restores the link says so. This one is
                # reached from _send_with_reconnect, so a panel brought back
                # by an ordinary write used to recover in complete silence --
                # which made the reconnect watcher look worse than it is.
                _LOGGER.info(
                    "Link to LED panel %s restored while sending", self._address
                )
            await self._unlock_if_needed()
            if not was_connected:
                await self._run_on_connected()
                self._fire_connected()
        return connected

    def restoring(self):
        """Context manager: sends inside it give way to newer content."""
        return self._bluetooth.restoring()

    def call_when_connected(self, job: Callable[[], Awaitable[Any]]) -> None:
        """Run `job` once: now if the link is up, else when it next comes up.

        On a connect, waiting jobs run before connect() returns, so whatever
        command opened the link is sent after them and stays on the panel.
        """
        self._on_connected.append(job)
        if self.is_connected:
            self._hass.async_create_background_task(
                self._run_on_connected(),
                name=f"ble_led_pixel on connect {self._address}",
            )

    async def _run_on_connected(self) -> None:
        """Run the jobs waiting for a connection, each exactly once."""
        if not self.is_connected:
            # The link dropped before this ran: keep the jobs for the next
            # connect rather than spending them on a send that cannot work.
            return
        jobs, self._on_connected = self._on_connected, []
        for job in jobs:
            try:
                await job()
            except Exception as err:  # noqa: BLE001 - a hook must not break connect
                _LOGGER.warning("On-connect job for %s failed: %s", self._address, err)

    @property
    def password(self) -> str | None:
        """The configured password, if the panel is locked."""
        if self._entry is None:
            return None
        password = self._entry.options.get(OPT_PASSWORD)
        return password or None

    @property
    def is_locked(self) -> bool | None:
        """Whether the panel is password protected.

        None until the device info has been read once. The flag is byte 10 of
        that response; the vendor app treats 1 as protected.
        """
        if self._device_info is None:
            return None
        flag = self._device_info.get("password_flag")
        if flag is None:
            return None
        return flag == 1

    async def _unlock_if_needed(self) -> None:
        """Send the password after connecting, when one is configured.

        A panel forgets the unlock when the link drops, so this has to happen
        on every connect rather than once at setup. It runs before anything
        else is sent, because a locked panel silently discards content.

        Never raises: a failure here should leave the entry loaded with a log
        line, not break setup.
        """
        password = self.password
        if password is None:
            return
        # is_locked is None before the first device-info read. Send anyway in
        # that case - the user configured a password, which is a stronger
        # signal than a flag we have not read yet.
        if self.is_locked is False:
            return
        try:
            identity = self.identity
            command = make_verify_password_command(
                password, password_length(identity.cid, identity.pid)
            )
        except ValueError as err:
            _LOGGER.error("Cannot unlock %s: %s", self._address, err)
            return
        try:
            # Deliberately not _send_with_reconnect: that calls back into
            # ensure_connected, which calls this method.
            if await self._bluetooth.send_command(command):
                _LOGGER.debug("Sent the password to %s", self._address)
            else:
                _LOGGER.warning(
                    "Could not send the password to %s; the panel will "
                    "ignore anything sent to it", self._address,
                )
        except Exception as err:  # noqa: BLE001 - unlocking must not break setup
            _LOGGER.warning("Error sending the password to %s: %s", self._address, err)

    async def set_password(self, password: str, enable: bool = True) -> bool:
        """Set or clear the panel's password.

        The panel must be reachable: this is a write, and a command that never
        left is indistinguishable from one the panel ignored.

        On success the password is written into the entry options, or cleared
        from them. That is not a convenience -- it is what keeps the
        integration able to talk to the panel afterwards, because every later
        connect has to present the password again.

        Args:
            password: Digits only. When enabling, the new password; when
                clearing, the current one, which the panel expects to see.
            enable: True to set the password, False to remove it.

        Returns:
            True when the panel accepted the command.

        Raises:
            BleLedPixelFeatureUnsupported: When the password is malformed for
                this model, or the panel is not connected.
        """
        identity = self.identity
        digits = password_length(identity.cid, identity.pid)
        try:
            command = make_set_password_command(password, digits, enable)
        except ValueError as err:
            raise BleLedPixelFeatureUnsupported(str(err)) from err

        if not self.is_connected and not await self.ensure_connected():
            raise BleLedPixelFeatureUnsupported(
                "The panel is not reachable. A password is only worth setting "
                "on a panel that answers, so that a failure is visible now "
                "rather than at the next connect."
            )

        if not await self._bluetooth.send_command(command):
            _LOGGER.error("Panel %s did not accept the password change",
                          self._address)
            return False

        # Remember it, or forget it, before anything else can reconnect.
        entry = self._entry
        if entry is not None:
            self._hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, OPT_PASSWORD: password if enable else ""},
            )

        # The flag lives in the cached device info; correct it so the sensor
        # does not keep reporting the old state until the next reconnect.
        if self._device_info is not None:
            self._device_info["password_flag"] = 1 if enable else 0

        _LOGGER.info("Password %s on %s",
                     "set" if enable else "cleared", self._address)
        return True

    async def unlock(self) -> bool:
        """Send the configured password now.

        Returns:
            True when a password was configured and the command went out.
        """
        if self.password is None:
            return False
        await self._unlock_if_needed()
        return True

    def _schedule_reconnect(self) -> None:
        """Start the reconnect loop, unless one is already running."""
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        # Background task: async_create_task() would make Home Assistant wait
        # for this loop before finishing its start-up phase, and the loop is
        # meant to run indefinitely.
        self._reconnect_task = self._hass.async_create_background_task(
            self._reconnect_loop(), name=f"ble_led_pixel reconnect {self._address}"
        )

    async def _reconnect_loop(self) -> None:
        """Reconnect with a growing backoff until the link is up again."""
        try:
            async with self._reconnect_lock:
                if self.is_connected:
                    return
                delay = RECONNECT_BACKOFF_START
                _LOGGER.warning(
                    "Link to LED panel %s lost; reconnecting (first retry in %.0fs)",
                    self._address, delay,
                )
                while not self.is_connected:
                    # Wait out the backoff, but no longer than it takes for the
                    # panel to advertise. Sleeping through that was the bug:
                    # the watcher promised to reconnect as soon as the panel
                    # was seen, while every sighting during a 30 second sleep
                    # was dropped, because _schedule_reconnect returns early
                    # while this loop is running.
                    self._advertised.clear()
                    # An advertisement cannot cut a connect cooldown short.
                    timeout = max(delay, self._bluetooth.connect_cooldown_remaining())
                    woken = False
                    try:
                        await asyncio.wait_for(self._advertised.wait(), timeout=timeout)
                        woken = True
                    except asyncio.TimeoutError:
                        pass

                    if not self._watcher_started:   # integration unloaded meanwhile
                        return
                    if self._bluetooth.connect_cooldown_remaining() > 0:
                        continue
                    if await self.ensure_connected():
                        _LOGGER.info(
                            "Reconnected to LED panel %s%s", self._address,
                            " after it advertised" if woken else "",
                        )
                        return

                    # An advertisement that did not lead to a connection must
                    # not reset the backoff, or a chatty panel that refuses
                    # connections turns this into a busy loop.
                    delay = min(delay * 2, RECONNECT_BACKOFF_MAX)
                    _LOGGER.warning(
                        "Reconnect to %s failed; next attempt in %.0fs "
                        "(or as soon as it advertises)", self._address, delay,
                    )
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    async def start_watcher(self) -> None:
        """Watch for the panel advertising again and reconnect when it does.

        Home Assistant's Bluetooth manager tells us whenever the panel is seen.
        If we are not connected at that moment, the link is restored right away
        rather than waiting out the backoff - which is what makes a panel that
        was out of range at startup come back on its own.
        """
        if self._watcher_started:
            return
        self._watcher_started = True

        def _advertisement_callback(service_info, change) -> None:
            if self.is_connected:
                return
            # Cut short a loop that is already waiting, and start one if none
            # is running. Without the first half the loop sleeps through this.
            self._advertised.set()
            self._schedule_reconnect()

        self._unsubscribe_bluetooth = bluetooth.async_register_callback(
            self._hass,
            _advertisement_callback,
            {"address": self._address},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        # A dropped link starts the reconnect loop at once. Waiting for the
        # next advertisement that reaches Home Assistant could, from a panel at
        # the edge of range, take minutes or never happen.
        def _link_lost() -> None:
            self.preview.notify()
            if self._watcher_started and not self.is_connected:
                self._schedule_reconnect()

        self._bluetooth.on_disconnect = _link_lost

        # The panel may already be advertising, and no callback fires for what
        # happened before we subscribed - so make one attempt right away.
        if not self.is_connected:
            self._schedule_reconnect()

    async def stop_watcher(self) -> None:
        """Stop watching and cancel a pending reconnect."""
        self._watcher_started = False
        self._bluetooth.on_disconnect = None
        if self._unsubscribe_bluetooth is not None:
            try:
                self._unsubscribe_bluetooth()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error unsubscribing bluetooth callback: %s", err)
            self._unsubscribe_bluetooth = None
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Reconnect task ended with: %s", err)
            self._reconnect_task = None

    def set_current_mode(self, mode: str | None) -> None:
        """Record the display mode the Mode select just chose."""
        self.current_mode = mode

    def _slot_save_check(self, slot: int) -> Callable[[], bool]:
        """A check that neither this slot nor all slots were erased since."""
        epoch = self._slot_epoch
        slot_epoch = self._slot_epochs.get(slot, 0)
        return lambda: (
            epoch == self._slot_epoch
            and slot_epoch == self._slot_epochs.get(slot, 0)
        )

    def _claim_content(self) -> Callable[[], bool]:
        """Mark a new display request and return a check that it is still the latest.

        Every method that changes what the panel shows calls this first, so a
        slow render (text, an image, a layout) can tell when anything newer
        -- of any kind -- was requested while it worked, and drop itself.

        A restore of saved settings only watches: it never advances the
        generation, so it cannot invalidate a live request that started
        before it, and it is itself dropped once a live request starts.
        """
        if BluetoothClient.in_restore():
            generation = self._content_generation
            return lambda: generation == self._content_generation
        self._content_generation += 1
        generation = self._content_generation
        return lambda: generation == self._content_generation

    async def _send_with_reconnect(
        self,
        command: bytes,
        content: bool = False,
        still_current: Callable[[], bool] | None = None,
    ) -> bool:
        """Send a command, reconnecting once when the link turns out to be dead.

        A connection can die between the availability check and the write. In
        that case reconnect and retry once, instead of failing the action and
        leaving the panel stale until someone reloads the integration.
        """
        try:
            if await self._bluetooth.send_command(command, content=content, still_current=still_current):
                return True
        except BleLedPixelConnectionError:
            pass
        if await self.ensure_connected():
            return await self._bluetooth.send_command(command, content=content, still_current=still_current)
        return False

    async def set_power(self, on: bool) -> bool:
        """Set device power state."""
        command = make_power_command(on)
        success = await self._send_with_reconnect(command)
        
        if success:
            self._power_state = on
            _LOGGER.debug("Power set to %s", "ON" if on else "OFF")
        return success
    
    async def set_brightness(self, brightness: int) -> bool:
        """Set device brightness level.
        
        Args:
            brightness: Brightness level from 1 to 100
            
        Returns:
            True if command was sent successfully
        """
        try:
            command = make_brightness_command(brightness)
            success = await self._send_with_reconnect(command)
            
            if success:
                _LOGGER.debug("Brightness set to %d", brightness)
            else:
                _LOGGER.error("Failed to set brightness to %d", brightness)
            return success
            
        except ValueError as err:
            _LOGGER.error("Invalid brightness value: %s", err)
            return False
        except Exception as err:
            _LOGGER.error("Error setting brightness: %s", err)
            return False

    async def sync_time(self) -> bool:
        """Sync current time to the device.

        This is useful for keeping the clock display accurate,
        especially after the device has been running for a while.

        Returns:
            True if time was synced successfully
        """
        try:
            time_command = make_time_command()
            success = await self._send_with_reconnect(time_command)

            if success:
                _LOGGER.debug("Time synchronized to device")
            else:
                _LOGGER.error("Failed to sync time")
            return success

        except Exception as err:
            _LOGGER.error("Error syncing time: %s", err)
            return False

    async def set_clock_mode(
        self,
        style: int = 1,
        date: str = "",
        show_date: bool = True,
        format_24: bool = True
    ) -> bool:
        """Set device to clock display mode.

        Args:
            style: Clock style (0-8)
            date: Date in DD/MM/YYYY format (defaults to today)
            show_date: Whether to show the date
            format_24: Whether to use 24-hour format

        Returns:
            True if command was sent successfully
        """
        still_current = self._claim_content()
        try:
            # Set clock mode
            command = make_clock_mode_command(style, date, show_date, format_24)
            success = await self._send_with_reconnect(command, content=True, still_current=still_current)

            if not success:
                _LOGGER.error("Failed to set clock mode")
                return False

            _LOGGER.info("Clock mode set: style=%d, 24h=%s, show_date=%s",
                       style, format_24, show_date)
            self._record_placeholder(still_current, "clock", mode="clock")

            # Sync current time to the device
            time_success = await self.sync_time()
            if not time_success:
                _LOGGER.warning("Clock mode set but time sync failed")

            return success

        except ValueError as err:
            _LOGGER.error("Invalid clock mode parameters: %s", err)
            return False
        except Exception as err:
            _LOGGER.error("Error setting clock mode: %s", err)
            return False
    
    def _cached_identity(self) -> PanelIdentity:
        """Identity stored on the config entry, if one was ever seen."""
        entry = self._entry
        if entry is None:
            return PanelIdentity(None, None, None, None)
        return PanelIdentity(
            cid=entry.data.get("cid"),
            pid=entry.data.get("pid"),
            around=entry.data.get("around"),
            device_type=entry.data.get("adv_device_type"),
        )

    def _store_identity(self, identity: PanelIdentity) -> None:
        """Persist the identity so it survives the panel going quiet."""
        entry = self._entry
        if entry is None or identity.cid is None:
            return
        if entry.data.get("cid") == identity.cid and entry.data.get("pid") == identity.pid:
            return

        # Logged once, when an identity is first seen or changes. The panel
        # works either way -- dimensions come from the device type, not the
        # brand -- but the manufacturer field stays blank until the id is known.
        if identity.brand is None and identity.cidpid is not None:
            _LOGGER.warning(
                "Panel %s reports product id %s, which is not in the brand "
                "table. Everything works, only the manufacturer stays unset. "
                "Please open an issue with this id and the brand printed on "
                "the packaging so it can be added: "
                "https://github.com/sphings79/ha-ble-led-pixel-display/issues",
                self._address, identity.cidpid,
            )

        try:
            self._hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    "cid": identity.cid,
                    "pid": identity.pid,
                    "around": identity.around,
                    "adv_device_type": identity.device_type,
                },
            )
            _LOGGER.debug("Stored identity for %s: cid=%s pid=%s",
                          self._address, identity.cid, identity.pid)
        except Exception as err:  # noqa: BLE001 - diagnostics must not break setup
            _LOGGER.debug("Could not store identity: %s", err)

        # Device info is queried once and cached, so an identity that arrives
        # afterwards has to be patched in or the sensors keep showing nothing.
        if self._device_info is not None:
            self._device_info["cid"] = identity.cid
            self._device_info["pid"] = identity.pid
            self._device_info["cidpid"] = identity.cidpid
            self._device_info["brand"] = identity.brand

        # The identity can arrive long after setup, once the panel advertises.
        # Re-check then, so the notice about an unknown panel appears - or
        # disappears again - without waiting for the next restart.
        self._hass.async_create_task(
            async_report_unknown_panel(self._hass, self._address, self._device_info)
        )

    def _known_dimensions(self) -> tuple[int | None, int | None]:
        """(width, height) as far as known, either one None when unknown.

        From the panel's own answer with the options-flow override applied,
        or -- before the panel has been queried, e.g. it was offline at setup
        -- from the override alone.
        """
        if self._device_info is not None:
            try:
                return self._resolved_dimensions(self._device_info)
            except (KeyError, TypeError):
                return None, None
        options = self._entry.options if self._entry is not None else {}
        if not options.get(OPT_OVERRIDE_DIMENSIONS):
            return None, None
        return options.get(OPT_PANEL_WIDTH) or None, options.get(OPT_PANEL_HEIGHT) or None

    @property
    def vertical_scroll_allowed(self) -> bool:
        """Whether the Scroll up/down text effects may be used on this panel.

        Always on a 32x32 panel, which pypixelcolor itself allows; elsewhere
        only when turned on in the options.
        """
        if self._entry is not None and self._entry.options.get(OPT_VERTICAL_SCROLL):
            return True
        return self._known_dimensions() == (32, 32)

    def add_device_info_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener when the panel reports its info; returns a remover."""
        self._device_info_listeners.append(listener)

        def remove() -> None:
            if listener in self._device_info_listeners:
                self._device_info_listeners.remove(listener)

        return remove

    async def async_vertical_scroll_allowed(self) -> bool:
        """Like vertical_scroll_allowed, but asks the panel its size first.

        A panel that was out of reach at setup has no size yet, and a 32x32
        one would be refused scroll up/down until something else happened to
        query it.
        """
        if self.vertical_scroll_allowed or self._device_info is not None:
            return self.vertical_scroll_allowed
        try:
            if await self.ensure_connected():
                await self.get_device_info()
        except Exception as err:  # noqa: BLE001 - unknown size just means "not allowed"
            _LOGGER.debug("Could not read the panel size: %s", err)
        return self.vertical_scroll_allowed

    @property
    def orientations(self) -> list[int]:
        """Rotations in degrees this panel can turn its picture by.

        The vendor app offers 90 and 270 only on square panels; any other
        shape just turns upside down (checked on a 64x16 panel, where every
        value but 0 gave the same result).
        """
        width, height = self._known_dimensions()
        if width is not None and width == height:
            return [0, 90, 180, 270]
        return [0, 180]

    async def set_orientation(self, degrees: int) -> bool:
        """Turn the panel's picture, text, clock and effects included."""
        try:
            command = make_orientation_command(degrees)
        except ValueError as err:
            _LOGGER.error("Invalid orientation: %s", err)
            return False
        success = await self._send_with_reconnect(command)
        if success:
            _LOGGER.debug("Orientation set to %d degrees", degrees)
        else:
            _LOGGER.error("Failed to set the orientation to %d degrees", degrees)
        return success

    @property
    def text_sizes(self) -> list[int]:
        """Text-mode character heights this panel can show."""
        _, height = self._known_dimensions()
        return text_sizes_for_height(height)

    @property
    def device_info(self) -> dict[str, Any] | None:
        """Everything known about the panel, or None before it was queried."""
        return self._device_info

    @property
    def identity(self) -> PanelIdentity:
        """Product identity, from the live advertisement or the stored one.

        Does not need a connection: cid and pid are advertised, not queried.
        """
        live = self._read_identity()
        return live if live.cid is not None else self._cached_identity()

    def refresh_brand(self) -> str | None:
        """Re-read the brand after the brand table changed.

        Device info is cached when it is queried, so a brand that becomes
        known later has to be patched in. Returns the current brand.
        """
        brand = self.identity.brand
        if self._device_info is not None:
            self._device_info["brand"] = brand
        return brand

    def start_identity_watch(self) -> None:
        """Cache the product identity whenever the panel advertises.

        A panel stops advertising the moment it is connected, and the
        device-info query only runs once a link is up -- so by the time
        anything asks for cid and pid there is usually nothing on air to read,
        and the entry had nothing stored to fall back on. Listening for
        advertisements catches the identity in the window where it is actually
        being broadcast, which is exactly when the panel is disconnected.
        """
        if self._unsubscribe_identity is not None:
            return

        # Whatever the Bluetooth manager already has cached, before waiting for
        # the next advertisement.
        self._store_identity(self._read_identity())

        @callback
        def _advertisement_seen(service_info, change) -> None:
            identity = parse_identity(service_info.manufacturer_data)
            if identity.cid is None:
                # Say which advertisement failed, so an unparsed panel can be
                # told apart from one that is simply never seen.
                _LOGGER.debug(
                    "No identity in the advertisement of %s (name %r)",
                    self._address, service_info.name,
                )
                return
            self._store_identity(identity)

        try:
            self._unsubscribe_identity = bluetooth.async_register_callback(
                self._hass,
                _advertisement_seen,
                {"address": self._address},
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        except Exception as err:  # noqa: BLE001 - diagnostics must not break setup
            _LOGGER.debug("Could not watch advertisements for %s: %s",
                          self._address, err)

    def stop_identity_watch(self) -> None:
        """Stop listening for advertisements."""
        if self._unsubscribe_identity is None:
            return
        try:
            self._unsubscribe_identity()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not stop the identity watch: %s", err)
        self._unsubscribe_identity = None

    def _read_identity(self) -> PanelIdentity:
        """Read cid and pid from the panel's last seen advertisement.

        Never raises: an identity is a nice-to-have, and a panel that has not
        advertised recently should not stop the rest of the device info from
        being used.
        """
        try:
            service_info = bluetooth.async_last_service_info(
                self._hass, self._address, connectable=True
            )
            if service_info is None:
                return PanelIdentity(None, None, None, None)
            return parse_identity(service_info.manufacturer_data)
        except Exception as err:  # noqa: BLE001 - diagnostics must not break setup
            _LOGGER.debug("Could not read product identity: %s", err)
            return PanelIdentity(None, None, None, None)

    async def _read_firmware(self) -> None:
        """Query the firmware versions and fold them into the device info.

        The device-info response carries no version numbers -- pypixelcolor
        reports "unknown" for both. They come from a second read, opcode
        0x8005, which no traffic-derived implementation had: it looks inert
        because nothing on the panel changes, so it was taken for a no-op.

        Never raises. A panel that does not answer keeps the placeholder
        values rather than failing the whole device-info read.
        """
        try:
            response = await self._bluetooth.send_command_wait_response(
                build_firmware_command(), timeout=5.0
            )
        except Exception as err:  # noqa: BLE001 - versions are a nice-to-have
            _LOGGER.debug("Firmware query failed for %s: %s", self._address, err)
            return

        if not response:
            _LOGGER.debug("No firmware reply from %s", self._address)
            return

        versions = parse_firmware_response(response)
        if versions is None:
            _LOGGER.debug(
                "Unexpected firmware reply from %s: %s", self._address, response.hex()
            )
            return

        if self._device_info is not None:
            self._device_info.update(versions)
        _LOGGER.debug(
            "Firmware of %s: MCU %s (build %s), WiFi %s",
            self._address, versions["mcu_version"],
            versions["mcu_build"], versions["wifi_version"],
        )

    def _override_only_info(self) -> dict[str, Any] | None:
        """Size info built from the options-flow override alone, or None.

        Used when the panel does not answer: a size the user entered by hand
        (both width and height) is not a guess. Never cached, so the next call
        asks the panel again.
        """
        width, height = self._known_dimensions()
        if not width or not height:
            return None
        return {
            "width": width,
            "height": height,
            "device_type": 0,
            "device_type_str": "Unknown",
            "led_type": 0,
            "mcu_version": "Unknown",
            "wifi_version": "Unknown",
            "has_wifi": False,
            "password_flag": 255,
            "cid": None,
            "pid": None,
            "cidpid": None,
            "brand": None,
        }

    async def get_device_info(self) -> dict[str, Any] | None:
        """Query device information and store it (with retry logic)."""
        if self._device_info is not None:
            return self._device_info

        # There is no fallback size: until a panel has said what it is,
        # nothing is drawn for it, and the send fails (and is retried). The
        # sends read the size before their own reconnect, so connect here
        # first; the send would have tried anyway.
        if not self.is_connected and not await self.ensure_connected():
            fallback = self._override_only_info()
            if fallback is not None:
                return fallback
            raise BleLedPixelConnectionError(
                f"Panel {self._address} not connected; its size is not known yet"
            )

        max_retries = 3

        for attempt in range(max_retries):
            try:
                command = build_device_info_command()

                # Uses the persistent notification subscription instead of a
                # start_notify/stop_notify cycle per call, which is what caused
                # the "Notify acquired" errors PR #30 worked around.
                response = await self._bluetooth.send_command_wait_response(command, timeout=10.0)

                if response:
                    # cid/pid ride in the advertisement, not in this response,
                    # and they decide which hardware generation a device type
                    # refers to -- so read them first and pass the pid in.
                    identity = self.identity
                    self._store_identity(identity)
                    self._device_info = parse_device_response(response, identity.pid)
                    self._device_info["cid"] = identity.cid
                    self._device_info["pid"] = identity.pid
                    self._device_info["cidpid"] = identity.cidpid
                    self._device_info["brand"] = identity.brand
                    await self._read_firmware()
                    _LOGGER.info("Device info retrieved on attempt %d: %s", attempt + 1, self._device_info)
                    self._notify_device_info()
                    return self._device_info

                raise Exception("No response received")
            
            except asyncio.TimeoutError:
                _LOGGER.warning("Timeout waiting for device info (attempt %d/%d)", attempt + 1, max_retries)
            except Exception as err:
                _LOGGER.warning("Attempt %d/%d failed to get device info: %s", attempt + 1, max_retries, err)
                
            # Short delay before next attempt
            if attempt < max_retries - 1:
                await asyncio.sleep(1.0)
                
        # No defaults: a panel that did not answer (yet) would be stuck with a
        # guessed 64x16 size until a restart. Not cached, so the next call
        # asks the panel again. The one exception is a size the user set by hand.
        fallback = self._override_only_info()
        if fallback is not None:
            return fallback
        raise BleLedPixelConnectionError(
            f"Panel {self._address} did not report its size after {max_retries} attempts"
        )

    def _notify_device_info(self) -> None:
        for listener in list(self._device_info_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one entity must not break the query
                _LOGGER.exception("Device info listener failed")
    
    def _record_image(
        self,
        still_current: Callable[[], bool] | None,
        data: bytes,
        content_type: str = "image/png",
        **meta: Any,
    ) -> None:
        """Remember a picture the panel now shows, for the dashboard card.

        Skipped when newer content was requested meanwhile (the send was then
        dropped, and the newer request records itself). Never raises: the
        preview is cosmetic and must not fail a send that worked.
        """
        try:
            if still_current is not None and not still_current():
                return
            self.preview.set_image(data, content_type, **meta)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not record the preview: %s", err)

    def _record_placeholder(
        self, still_current: Callable[[], bool] | None, label: str, **meta: Any
    ) -> None:
        """Remember content the panel draws itself, so the card says so."""
        try:
            if still_current is not None and not still_current():
                return
            self.preview.set_placeholder(label, **meta)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not record the preview: %s", err)

    async def _make_image_plan(self, **kwargs):
        """Build an image SendPlan off the event loop.

        pypixelcolor decodes, resizes and encodes the picture, which takes
        long enough to stall Home Assistant if done on the loop.
        """
        return await self._hass.async_add_executor_job(
            partial(make_image_command, **kwargs)
        )

    async def display_text(self, text: str, antialias: bool = True, font_size: float | None = None, font: str | None = None, line_spacing: int = 0, text_color: str = "ffffff", bg_color: str = "000000", save_slot: int = 0) -> bool:
        """Display text as image using PIL and pypixelcolor with color gradient mapping.

        Args:
            text: Text to display (supports multiline with \n)
            antialias: Enable text antialiasing for smoother rendering
            font_size: Fixed font size in pixels (can be fractional), or None for auto-sizing
            font: Font name from fonts/ folder, or None for default
            line_spacing: Additional spacing between lines in pixels
            text_color: Foreground/text color in hex format (e.g., 'ffffff')
            bg_color: Background color in hex format (e.g., '000000')
            save_slot: If >= 1, also store the rendered picture in that slot.
        """
        still_current = self._claim_content()
        if save_slot >= 1:
            # Saving to a slot is storage, not just display: newer content
            # does not drop it, only an erase of that slot (or all) since.
            still_current = self._slot_save_check(save_slot)
        try:
            # Get device dimensions (honors options-flow override if set)
            base_info = await self.get_device_info()
            width, height = self._resolved_dimensions(base_info)
            device_info = {**base_info, "width": width, "height": height}

            # Render text to PNG with color gradient
            # Opens the font and walks every pixel: off the event loop.
            png_data = await self._hass.async_add_executor_job(
                partial(
                    render_text_to_png, text, width, height, antialias,
                    font_size, font, line_spacing, text_color, bg_color,
                )
            )

            # Generate image commands using pypixelcolor
            plan = await self._make_image_plan(
                image_bytes=png_data,
                file_extension=".png",
                resize_method="crop",
                device_info_dict=device_info,
                save_slot=save_slot,
            )

            # A SendPlan, not a list of frames: an image is larger than one
            # BLE packet, and send_plan chunks each window and waits for the
            # panel's per-window acknowledgement. Iterating it here treated it
            # as frames and raised on every single update.
            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send the rendered text to the panel")
                return False

            self._record_image(
                still_current, png_data, "image/png", kind="image",
                mode="textimage", text=text, color=text_color, bg_color=bg_color,
            )
            _LOGGER.info(
                "Text rendered as image: '%s' (%dx%d, %d bytes PNG)",
                text,
                width,
                height,
                len(png_data),
            )
            return True

        except Exception as err:
            _LOGGER.error("Error displaying text: %s", err)
            return False

    async def send_mdi_icon(
        self,
        icon: str,
        color: str = "ffffff",
        bg_color: str = "000000",
        scale: int = 100,
        save_slot: int = 0,
    ) -> bool:
        """Render a Home Assistant MDI icon and display it on the device.

        The icon is downloaded from the jsDelivr CDN mirror of @mdi/svg,
        recolored, rasterized and centered on a canvas matching the
        device's own reported width/height (same convention already used
        by display_text), then sent via pypixelcolor's send_image_hex.

        Args:
            icon: MDI icon name, e.g. 'mdi:battery-outline' or 'battery-outline'.
            color: Icon fill color in hex (with or without '#'), e.g. 'ffffff'.
            bg_color: Canvas background color in hex (with or without '#').
            scale: Icon size as a percentage of the panel's smaller
                dimension (1-100). 100 fills edge to edge on the short side.
            save_slot: If >= 1, saves the image to that device memory slot.
        """
        still_current = self._claim_content()
        if save_slot >= 1:
            # Saving to a slot is storage, not just display: newer content
            # does not drop it, only an erase of that slot (or all) since.
            still_current = self._slot_save_check(save_slot)
        try:
            device_info = await self.get_device_info()
            width = device_info["width"]
            height = device_info["height"]

            session = async_get_clientsession(self._hass)
            png_data = await build_mdi_icon_png(
                icon=icon,
                session=session,
                canvas_width=width,
                canvas_height=height,
                color_hex=color,
                bg_color_hex=bg_color,
                scale_percent=scale,
            )

            plan = await self._make_image_plan(
                image_bytes=png_data,
                file_extension=".png",
                resize_method="crop",
                device_info_dict=device_info,
                save_slot=save_slot,
            )

            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send MDI icon '%s'", icon)
                return False

            self._record_image(
                still_current, png_data, "image/png", kind="image", mode="icon",
                color=color, bg_color=bg_color,
            )

            _LOGGER.info(
                "MDI icon '%s' sent (%dx%d, %d bytes PNG)",
                icon, width, height, len(png_data),
            )
            return True

        except Exception as err:
            _LOGGER.error("Error sending MDI icon '%s': %s", icon, err)
            return False

    async def send_layout(
        self,
        icon: str | None = None,
        icon_x: int = 0,
        icon_y: int = 0,
        icon_size: int | None = None,
        icon_color: str = "ffffff",
        icon_blink: bool = False,
        icon_blink_interval_ms: int = 500,
        icons: list[dict] | None = None,
        image_path: str | None = None,
        image_x: int = 0,
        image_y: int = 0,
        image_width: int | None = None,
        image_height: int | None = None,
        text: str | None = None,
        text_x: int = 0,
        text_y: int = 0,
        text_size: float = 6,
        text_font: str | None = None,
        text_color: str = "ffffff",
        text_wrap: bool = True,
        text_line_spacing: int = 1,
        text_align: str = "left",
        text_scroll: bool = False,
        text_blink: bool = False,
        text_blink_interval_ms: int = 500,
        texts: list[dict] | None = None,
        scroll_step: int = 2,
        scroll_frame_ms: int = 80,
        scroll_gap: int = 16,
        scroll_pause_ms: int = 0,
        bg_color: str = "000000",
        save_slot: int = 0,
    ) -> bool:
        """Compose up to 4 MDI icons, an image, and up to 4 text elements, and display it.

        All elements are optional but at least one should be given.
        Positions are the top-left corner of each element, in device pixels.

        For a single icon, use the flat icon/icon_x/... parameters (kept
        for backward compatibility). For more than one icon (up to 4), use
        `icons` instead - a list of dicts, each with the same shape as the
        flat parameters (icon, x, y, size, color_hex), e.g.:
            icons=[
                {"icon": "mdi:weather-sunny", "x": 0, "y": 0, "size": 16},
                {"icon": "mdi:water-percent", "x": 20, "y": 0, "size": 16},
            ]
        If `icons` is given, the flat icon/icon_x/... parameters are ignored.

        For a single text, use the flat text/text_x/... parameters (kept for
        backward compatibility). For more than one text (up to 4), use
        `texts` instead - a list of dicts, each with the same shape as the
        flat parameters (text, x, y, size, font, color_hex, wrap, scroll,
        line_spacing). If `texts` is given, the flat text/text_x/...
        parameters are ignored.

        Args:
            icon: Single MDI icon name, e.g. 'mdi:battery-outline'.
                Ignored if `icons` is given. None to skip.
            icon_x: Icon top-left X position in pixels.
            icon_y: Icon top-left Y position in pixels.
            icon_size: Icon size in pixels (square). Defaults to the panel's
                smaller dimension if not given.
            icon_color: Icon fill color in hex (with or without '#').
            icon_blink: If True, the icon blinks on/off (ignored if
                `icons` is given - set 'blink' per item there instead).
            icon_blink_interval_ms: Milliseconds each blink state (on or
                off) lasts.
            icons: List of up to 4 icon dicts - see above. Takes priority
                over icon/icon_x/... if given. Icons are always static (no
                scrolling).
            image_path: Absolute path to an image/GIF file to insert (only
                its first frame, if animated), readable by Home Assistant
                (e.g. under /config/www/). None to skip.
            image_x: Image top-left X position in pixels.
            image_y: Image top-left Y position in pixels.
            image_width: If given, resize the image to this width.
            image_height: If given, resize the image to this height.
            text: Single text to display (ignored if `texts` is given).
                None to skip. '\n' always forces a line break regardless
                of text_wrap.
            text_x: Text top-left X position in pixels.
            text_y: Text top-left Y position in pixels.
            text_size: Font size in pixels (can be fractional) - scales the
                text dynamically.
            text_font: Bundled font name ('3x5-de', 'Lepidos',
                'OpenSans-Light', 'WP7xn'), or None for the smallest bundled font.
            text_color: Text color in hex (with or without '#').
            text_wrap: If True (default), automatically word-wrap text that
                would run past the panel's right edge. If False, only
                explicit '\n' breaks lines.
            text_line_spacing: Extra vertical gap between lines, in pixels.
            text_align: Horizontal alignment within the text's own block:
                'left' (default), 'right', or 'center'. Mainly matters with
                multiple '\\n'-separated lines of different widths.
            text_blink: If True, the text blinks on/off (ignored if
                `texts` is given - set 'blink' per item there instead).
            text_blink_interval_ms: Milliseconds each blink state (on or
                off) lasts.
            text_scroll: If True, text too wide to fit scrolls continuously
                (looping GIF) instead of being clipped. No effect if the
                text already fits. Ignored together with text_wrap - wrap
                takes priority when both would apply to fitting text.
            texts: List of up to 4 text element dicts - see above. Takes
                priority over text/text_x/... if given.
            scroll_step: Pixels moved per animation frame, shared by every
                scrolling text so their loops can stay in sync.
            scroll_frame_ms: Duration of each animation frame, in ms.
            scroll_gap: Blank pixels between consecutive loop passes.
            scroll_pause_ms: Rest at the start of each looping text pass, in ms.
            bg_color: Canvas background color in hex (with or without '#').
            save_slot: If >= 1, saves the image to that device memory slot.
        """
        still_current = self._claim_content()
        if save_slot >= 1:
            # Saving to a slot is storage, not just display: newer content
            # does not drop it, only an erase of that slot (or all) since.
            still_current = self._slot_save_check(save_slot)
        try:
            device_info = await self.get_device_info()
            width = device_info["width"]
            height = device_info["height"]

            image_bytes = None
            if image_path:
                image_bytes = await self._hass.async_add_executor_job(Path(image_path).read_bytes)

            if icons is None and icon:
                icons = [{
                    "icon": icon, "x": icon_x, "y": icon_y,
                    "size": icon_size, "color_hex": icon_color,
                    "blink": icon_blink, "blink_interval_ms": icon_blink_interval_ms,
                }]

            if texts is None and text:
                texts = [{
                    "text": text, "x": text_x, "y": text_y, "size": text_size,
                    "font": text_font, "color_hex": text_color, "wrap": text_wrap,
                    "align": text_align, "scroll": text_scroll,
                    "line_spacing": text_line_spacing,
                    "blink": text_blink, "blink_interval_ms": text_blink_interval_ms,
                }]

            session = async_get_clientsession(self._hass)
            png_data, file_ext = await build_layout_media(
                canvas_width=width,
                canvas_height=height,
                session=session,
                bg_color_hex=bg_color,
                icons=icons,
                image_bytes=image_bytes,
                image_x=image_x,
                image_y=image_y,
                image_width=image_width,
                image_height=image_height,
                texts=texts,
                scroll_step=scroll_step,
                scroll_frame_ms=scroll_frame_ms,
                scroll_gap=scroll_gap,
                scroll_pause_ms=scroll_pause_ms,
            )

            plan = await self._make_image_plan(
                image_bytes=png_data,
                file_extension=file_ext,
                resize_method="crop",
                device_info_dict=device_info,
                save_slot=save_slot,
            )

            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send layout (icons=%s, texts=%s)", icons, texts)
                return False

            self._record_image(
                still_current, png_data,
                "image/gif" if str(file_ext).lower().endswith("gif") else "image/png",
                kind="image", mode="layout", bg_color=bg_color,
            )

            _LOGGER.info(
                "Layout sent (%dx%d, n_icons=%d, n_texts=%d)",
                width, height, len(icons or []), len(texts or []),
            )
            return True

        except Exception as err:
            _LOGGER.error("Error sending layout: %s", err)
            return False

    async def send_image_file(
        self,
        file_path: str,
        resize_method: str = "crop",
        save_slot: int = 0,
    ) -> bool:
        """Send an existing image or GIF file (read from disk) to the panel.

        The file must be readable by Home Assistant (e.g. under
        /config/www/), and can be any format pypixelcolor's send_image_hex
        supports (PNG, GIF, JPEG, BMP, TIFF, WEBP, HEIC/HEIF). Animated
        GIFs are sent as-is (frame-by-frame, with their own durations).

        Args:
            file_path: Absolute path to the image/GIF file.
            resize_method: 'crop' (default, fills the panel and crops
                excess) or 'fit' (fits the whole image with black padding).
            save_slot: If >= 1, saves the image to that device memory slot.
        """
        still_current = self._claim_content()
        if save_slot >= 1:
            # Saving to a slot is storage, not just display: newer content
            # does not drop it, only an erase of that slot (or all) since.
            still_current = self._slot_save_check(save_slot)
        try:
            path = Path(file_path)
            file_bytes = await self._hass.async_add_executor_job(path.read_bytes)

            device_info = await self.get_device_info()

            plan = await self._make_image_plan(
                image_bytes=file_bytes,
                file_extension=path.suffix or ".png",
                resize_method=resize_method,
                device_info_dict=device_info,
                save_slot=save_slot,
            )

            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send image file '%s'", file_path)
                return False

            try:
                width, height = self._resolved_dimensions(device_info)
                shown, shown_type = await self._hass.async_add_executor_job(
                    fit_image, file_bytes, width, height, resize_method
                )
                self._record_image(
                    still_current, shown, shown_type, kind="image", mode="image",
                )
            except Exception as err:  # noqa: BLE001 - the picture was sent fine
                _LOGGER.debug("Could not build the preview of '%s': %s", file_path, err)

            _LOGGER.info("Image file '%s' sent (%d bytes)", file_path, len(file_bytes))
            return True

        except Exception as err:
            _LOGGER.error("Error sending image file '%s': %s", file_path, err)
            return False

    async def show_gallery_image(
        self,
        motif: str,
        save_slot: int = 0,
        resize_method: str = "fit",
    ) -> bool:
        """Show one of the bundled pictures.

        The pictures are drawn for a 32x32 panel, so the default here is "fit"
        rather than send_image_file's "crop": on a wide panel a crop would take
        a 32-pixel-tall slice out of the middle and throw the rest away.

        Args:
            motif: Motif id, name, or the "Category - Name" label the select
                entity shows. All three resolve to the same picture.
            save_slot: 1-10 to also store it on the panel, 0 to just show it.
            resize_method: 'fit' (default) or 'crop'.

        Returns:
            True when the picture was sent.
        """
        motifs = await async_load_gallery(self._hass)
        found = find_motif(motifs, motif)
        if found is None:
            _LOGGER.error(
                "No bundled picture called %r. The gallery holds %d motifs.",
                motif,
                len(motifs),
            )
            return False

        return await self.send_image_file(
            str(found.path), resize_method=resize_method, save_slot=save_slot
        )

    async def preload_gallery(self, motifs: list[str], first_slot: int = 1) -> bool:
        """Store several bundled pictures on the panel, one per slot.

        A stored picture is recalled with seven bytes instead of a full frame
        buffer, so anything shown repeatedly is worth putting here. The panel
        takes ten writable slots, which is the real limit on how many
        favourites can live on it.

        Args:
            motifs: Motif ids, names or labels, in the order they should sit
                in the slots.
            first_slot: Slot the first picture goes to, 1-10.

        Returns:
            True only when every picture was stored.
        """
        available = await async_load_gallery(self._hass)
        ok = True
        for offset, wanted in enumerate(motifs):
            slot = first_slot + offset
            if slot > MAX_WRITABLE_SLOT:
                _LOGGER.error(
                    "Panel has slots %d-%d, so %r and anything after it was skipped",
                    MIN_WRITABLE_SLOT,
                    MAX_WRITABLE_SLOT,
                    wanted,
                )
                return False

            found = find_motif(available, wanted)
            if found is None:
                _LOGGER.error("No bundled picture called %r, skipping", wanted)
                ok = False
                continue

            if not await self.send_image_file(
                str(found.path), resize_method="fit", save_slot=slot
            ):
                ok = False
                continue
            _LOGGER.info("Stored %s in slot %d", found.motif_id, slot)

        return ok

    async def send_test_pattern(self) -> bool:
        """DIAGNOSTIC ONLY: send a 4-quadrant colored test pattern.

        Sized to the device's own reported (width, height). Used to
        empirically determine how the logical buffer maps onto the
        physical panel when the two don't match (e.g. device reports
        64x16 but the panel is physically a 32x32 square). Remove once
        the mapping is confirmed and no longer needed.

        Quadrants (in logical buffer space, left/right = width split,
        top/bottom = height split): TL=red, TR=green, BL=blue, BR=yellow.
        """
        still_current = self._claim_content()
        try:
            device_info = await self.get_device_info()
            width = device_info["width"]
            height = device_info["height"]

            from PIL import Image
            import io

            img = Image.new("RGB", (width, height))
            px = img.load()
            for y in range(height):
                for x in range(width):
                    left = x < width / 2
                    top = y < height / 2
                    if left and top:
                        px[x, y] = (255, 0, 0)
                    elif not left and top:
                        px[x, y] = (0, 255, 0)
                    elif left and not top:
                        px[x, y] = (0, 0, 255)
                    else:
                        px[x, y] = (255, 255, 0)

            buf = io.BytesIO()
            img.save(buf, format="PNG")

            plan = await self._make_image_plan(
                image_bytes=buf.getvalue(),
                file_extension=".png",
                resize_method="crop",
                device_info_dict=device_info,
                save_slot=0,
            )
            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send test pattern")
                return False

            shown = await self._bluetooth.send_command(
                show_slot_command(0), content=True, still_current=still_current
            )
            if not shown:
                _LOGGER.error("Failed to show_slot(0) after sending test pattern")
                return False

            _LOGGER.info("Test pattern sent (%dx%d), save_slot=0, shown via slot 0", width, height)
            return True
        except Exception as err:
            _LOGGER.error("Error sending test pattern: %s", err)
            return False

    async def send_raw_frames(
        self, frames: list[bytes], gap: float = 0.5, listen: float = 2.0
    ) -> list[dict[str, str]]:
        """Send frames exactly as given and report what the panel answers.

        A debugging aid for working out commands on real hardware, such as
        which form of show slot a panel accepts. Anything queued before this
        call is treated as superseded.

        Raises:
            BleLedPixelConnectionError: If the panel cannot be reached.
        """
        self._claim_content()
        if not await self.ensure_connected():
            raise BleLedPixelConnectionError("Device not connected")
        log = await self._bluetooth.send_raw_frames(frames, gap=gap, listen=listen)
        for entry in log:
            _LOGGER.info("Raw command %s", entry)
        return log

    async def show_slot(self, slot: int | Sequence[int]) -> bool:
        """Display content already stored on the panel.

        Any unsaved send halts the panel's stored play list, and while it is
        halted the select frame is acknowledged and ignored. DIY mode off
        restarts the play list, so it goes first; the select then picks the
        slot. The panel briefly shows the stored slot it played last.

        Args:
            slot: Slot number, or a list of slots that the panel then plays
                in turn by itself, each once round, and loops. An empty slot
                makes the panel cycle through the slots that do hold
                something, rather than showing nothing.

        Returns:
            True when both writes were sent.
        """
        if not isinstance(slot, int):
            slot = list(slot)
            if len(slot) == 1:
                slot = slot[0]
        still_current = self._claim_content()
        try:
            if not await self._send_with_reconnect(
                DIY_OFF_COMMAND, content=True, still_current=still_current
            ):
                _LOGGER.error("Failed to prepare the panel to show slot %s", slot)
                return False
            await asyncio.sleep(SHOW_SLOT_SETTLE)
            success = await self._send_with_reconnect(
                show_slot_command(slot), content=True, still_current=still_current
            )
        except Exception as err:  # noqa: BLE001 - reported as a failed action
            _LOGGER.error("Error showing slot %s: %s", slot, err)
            return False
        if success:
            self._record_placeholder(still_current, "slot", mode="slot", text=str(slot))
            _LOGGER.debug("Showing slot %s", slot)
        else:
            _LOGGER.error("Failed to show slot %s", slot)
        return success

    async def delete_slot(self, slot: int) -> bool:
        """Erase one stored picture from the panel.

        Args:
            slot: Slot number, 0-255.

        Returns:
            True when the command was sent.
        """
        if pypixelcolor_delete is None:
            _LOGGER.error("pypixelcolor is not available")
            return False
        # A save to this slot still rendering would otherwise land after it.
        self._slot_epochs[slot] = self._slot_epochs.get(slot, 0) + 1
        try:
            success = await self._bluetooth.send_plan(pypixelcolor_delete(slot))
            if success:
                _LOGGER.debug("Deleted slot %d", slot)
            else:
                _LOGGER.error("Failed to delete slot %d", slot)
            return success
        except Exception as err:
            _LOGGER.error("Error deleting slot %d: %s", slot, err)
            return False

    async def delete_all_slots(self) -> bool:
        """Erase everything stored on the panel (opcode 0x8003).

        The vendor app calls this deleteAllData. The panel cannot report which
        slots hold something, so this is the only way to a known-clean state.
        """
        # Earlier slot saves still rendering or waiting for the link would
        # otherwise land after the erase.
        self._slot_epoch += 1
        try:
            success = await self._send_with_reconnect(DELETE_ALL_COMMAND)
        except Exception as err:  # noqa: BLE001 - reported as a failed action
            _LOGGER.error("Error erasing stored content: %s", err)
            return False
        if success:
            _LOGGER.info("Erased all stored content on %s", self._address)
        else:
            _LOGGER.error("Failed to erase stored content on %s", self._address)
        return success

    @property
    def features(self) -> frozenset[str]:
        """Extra features this panel supports.

        Resolved from the LED type and the advertised product id, because two
        panels of the same resolution can differ. The options flow can force
        the full set on for hardware newer than the table.
        """
        entry = self._entry
        if entry is not None and entry.options.get(OPT_FORCE_FEATURES):
            return ALL_FEATURES

        led_type = None
        if self._device_info is not None:
            led_type = self._device_info.get("led_type")
        identity = self.identity
        return resolve_features(led_type, identity.cid, identity.pid)

    def supports(self, feature: str) -> bool:
        """Whether this panel supports one feature."""
        return feature in self.features

    async def _send_feature_command(
        self, feature: str, command: bytes, description: str
    ) -> bool:
        """Send a command that only some panels implement.

        Refuses rather than sending into the void: a command a panel does not
        implement produces no error and no effect, which is the most confusing
        possible outcome for an automation.
        """
        if not self.supports(feature):
            raise BleLedPixelFeatureUnsupported(
                f"This panel does not support {feature}. The vendor app does "
                f"not offer it for this model either. If yours does have it, "
                f"turn on the feature override in the integration options."
            )
        still_current = self._claim_content()
        success = await self._send_with_reconnect(command, content=True, still_current=still_current)
        if success:
            self._record_placeholder(still_current, feature, mode=feature)
            _LOGGER.debug("%s", description)
        else:
            _LOGGER.error("Failed: %s", description)
        return success

    async def show_preset(self, preset: int, language: int = 0) -> bool:
        """Show one of the presets stored in the panel's firmware.

        Args:
            preset: Preset number, 1-20.
            language: Language byte for presets that contain wording.
        """
        return await self._send_feature_command(
            FEATURE_PRESETS,
            make_preset_command(preset, language),
            f"Showing preset {preset}",
        )

    async def set_scoreboard(self, home: int, away: int) -> bool:
        """Put two scores on the panel.

        Args:
            home: First score, 0-65535.
            away: Second score, 0-65535.
        """
        return await self._send_feature_command(
            FEATURE_SCOREBOARD,
            make_scoreboard_command(home, away),
            f"Scoreboard set to {home}:{away}",
        )

    async def set_countdown(
        self, running: bool, minutes: int = 0, seconds: int = 0
    ) -> bool:
        """Start or stop the countdown timer.

        Args:
            running: True starts counting down, False stops.
            minutes: Minutes to start from, 0-99.
            seconds: Seconds to start from, 0-59.
        """
        return await self._send_feature_command(
            FEATURE_COUNTDOWN,
            make_countdown_command(running, minutes, seconds),
            f"Countdown {'started' if running else 'stopped'} "
            f"at {minutes:02d}:{seconds:02d}",
        )

    async def set_stopwatch(self, running: bool) -> bool:
        """Start or stop the stopwatch.

        The panel counts on its own; the elapsed time cannot be read back.
        """
        return await self._send_feature_command(
            FEATURE_STOPWATCH,
            make_stopwatch_command(running),
            f"Stopwatch {'started' if running else 'stopped'}",
        )

    async def _record_text_mode(
        self, still_current, text, color, bg_color, font, animation, speed,
        rainbow_mode, char_height, base_info,
    ) -> None:
        """Preview of a text-mode send: the first view plus what the card animates.

        The panel lays this text out itself, so the picture is this
        integration's own rendering of the same words, cell by cell the way
        text mode sends them -- close, not identical.
        """
        try:
            if still_current is not None and not still_current():
                return
            from .preview import build_text_preview

            width, height = self._resolved_dimensions(base_info)
            try:
                png, line = await self._hass.async_add_executor_job(
                    build_text_preview, text, color, bg_color,
                    resolve_font_for_library(font), char_height,
                    width, height, animation,
                )
            except Exception as err:  # noqa: BLE001 - fall back to a still picture
                _LOGGER.debug("Text preview fell back to the plain renderer: %s", err)
                from .common import strip_inline_color_tags
                from .display.text_renderer import render_text_to_png

                png = await self._hass.async_add_executor_job(
                    partial(
                        render_text_to_png,
                        strip_inline_color_tags(text, where="the preview"),
                        width, height, False, char_height, None, 0,
                        color, bg_color or "000000",
                    )
                )
                line = None
            # The render awaited: a newer request may have taken over since.
            if still_current is not None and not still_current():
                return
            self.preview.set_image(
                png, "image/png", kind="text", mode="text", text=text,
                effect=TEXT_EFFECT_CODES.get(animation), effect_code=animation,
                speed=speed, rainbow_mode=rainbow_mode,
                color=color, bg_color=bg_color or "000000", strip=line,
            )
        except Exception as err:  # noqa: BLE001 - cosmetic
            _LOGGER.debug("Could not build the text preview: %s", err)

    async def display_text_pypixelcolor(
        self,
        text: str,
        color: str = "ffffff",
        bg_color: str | None = None,
        font: str | None = None,
        animation: int = 0,
        speed: int = 80,
        rainbow_mode: int = 0,
        font_size: int = 16,
        save_slot: int = 0,
    ) -> bool:
        """Display text using pypixelcolor.

        Args:
            text: Text to display (supports emojis)
            color: Text color in hex format (e.g., 'ffffff')
            bg_color: Background color in hex format (e.g., '000000'), or None for transparent
            font: Font name or file path. Resolved through fonts.py, so the
                library never sees one of its own volatile built-in names.
            animation: Effect code. See TEXT_EFFECTS in const.py for the
                names; 3 and 4 are omitted because pypixelcolor rejects
                them on anything but a 32x32 panel.
            speed: Animation speed (0-100)
            rainbow_mode: Rainbow mode (0-9)
            font_size: Font size (16, 32, 48, 64) defaults to 16
            save_slot: If >= 1, also store the text in that slot.

        Returns:
            True if text was sent successfully
        """
        still_current = self._claim_content()
        if save_slot >= 1:
            # Saving to a slot is storage, not just display: newer content
            # does not drop it, only an erase of that slot (or all) since.
            still_current = self._slot_save_check(save_slot)
        try:
            # Get device info for height (honors options-flow override if set)
            base_info = await self.get_device_info()
            _, device_height = self._resolved_dimensions(base_info)

            # The panel's own text renderer works in whole rows of 16px, so
            # the requested size is capped at the panel height, raised to at
            # least 16, and then rounded down to a multiple of 16. Anything in
            # between has no effect, and a 0 meaning "auto" in image mode
            # becomes 16 here. Say so rather than let the number entity look
            # finer-grained than it is.
            requested = font_size
            if font_size > device_height:
                font_size = device_height
            if font_size < 16:
                font_size = 16
            char_height = floor(font_size / 16) * 16
            if char_height != requested:
                note = (requested, char_height)
                if self._font_size_note != note:
                    self._font_size_note = note
                    _LOGGER.info(
                        "Font size %s is not available in text mode; using %spx. "
                        "This mode renders in whole 16px rows, so only 16, 32, "
                        "48 and 64 differ%s.",
                        "auto" if requested == 0 else f"{requested}px",
                        char_height,
                        " (and the panel is only "
                        f"{device_height}px tall)" if device_height < 64 else "",
                    )
            else:
                self._font_size_note = None

            # Inline [mdi:name] icons are downloaded here, on the event loop;
            # rendering them happens with the rest of the text below.
            svgs: dict[str, str] = {}
            icon_names = inline_icon_names(text)
            if icon_names:
                session = async_get_clientsession(self._hass)
                for name in dict.fromkeys(icon_names):
                    try:
                        svgs[name] = await fetch_mdi_svg(name, session)
                    except ValueError as err:
                        _LOGGER.warning("Inline icon %s skipped: %s", name, err)

            # Generate text commands using pypixelcolor
            # Off the event loop: reads the font file and its metrics, and
            # renders every glyph.
            commands = await self._hass.async_add_executor_job(
                partial(
                    make_text_command,
                    text=text,
                    color=color,
                    bg_color=bg_color,
                    font=resolve_font_for_library(font),
                    animation=animation,
                    speed=speed,
                    rainbow_mode=rainbow_mode,
                    save_slot=save_slot,
                    char_height=char_height,
                    svgs=svgs,
                )
            )

            if still_current is not None and not still_current():
                _LOGGER.debug("Dropping text '%s': newer content superseded it", text)
                return True

            # A SendPlan, not a list of frames: longer texts exceed one BLE
            # packet, so send_plan chunks each window and awaits its ACK.
            if not await self.ensure_connected():
                _LOGGER.error("Cannot connect to send text plan")
                return False

            # Checked again under the send lock: reconnecting (which runs any
            # queued restore) and waiting for the lock are both awaits a newer
            # request can overtake this one in.
            success = await self._bluetooth.send_plan(
                commands,
                ack_timeout=25.0,
                still_current=still_current,
            )
            if not success:
                _LOGGER.error("Failed to send pypixelcolor text plan")
                return False

            await self._record_text_mode(
                still_current, text, color, bg_color, font, animation, speed,
                rainbow_mode, char_height, base_info,
            )

            _LOGGER.info(
                "Pypixelcolor text sent: '%s' (color=%s, bg=%s, font=%s, anim=%d, speed=%d, frames=%d)",
                text,
                color,
                bg_color or "none",
                font,
                animation,
                speed,
                len(list(commands.windows))
            )
            return True

        except Exception as err:
            _LOGGER.error("Error displaying pypixelcolor text: %s", err)
            return False

    async def display_emoji(
        self,
        emoji: str,
        bg_color: str = "000000",
        width_override: int | None = None,
        height_override: int | None = None,
    ) -> bool:
        """Display an emoji as a Twemoji image, downloaded async and cached locally.

        Unlike display_text_pypixelcolor (which delegates emoji handling to
        pypixelcolor and currently triggers a blocking HTTP call inside the
        event loop), this method downloads the Twemoji PNG asynchronously,
        caches it under hass.config.path(".storage/ble_led_pixel_emoji_cache"), and
        composes it onto a canvas matching the device dimensions.

        Args:
            emoji: Unicode emoji character (e.g. '🔔', '🚨', '⚠️')
            bg_color: Background color in hex (default '000000')
            width_override: Optional canvas width override. Useful when the
                firmware reports incorrect dimensions for the physical panel.
                Defaults to device_info width.
            height_override: Optional canvas height override.

        Returns:
            True if the emoji was rendered and sent successfully.
        """
        still_current = self._claim_content()
        try:
            base_info = await self.get_device_info()
            width = width_override or base_info["width"]
            height = height_override or base_info["height"]
            device_info = {**base_info, "width": width, "height": height}

            png_data = await render_emoji_to_png(self._hass, emoji, width, height, bg_color)
            if png_data is None:
                _LOGGER.error("Could not render emoji %r (download or cache miss)", emoji)
                return False

            plan = await self._make_image_plan(
                image_bytes=png_data,
                file_extension=".png",
                resize_method="crop",
                device_info_dict=device_info,
            )

            if not self.is_connected:
                await self.ensure_connected()  # respects the connect cooldown

            # As in display_text: a SendPlan is not a sequence of frames.
            success = await self._bluetooth.send_plan(plan, ack_timeout=25.0, still_current=still_current)
            if not success:
                _LOGGER.error("Failed to send emoji %r to the panel", emoji)
                return False

            self._record_image(
                still_current, png_data, "image/png", kind="image", mode="emoji",
                bg_color=bg_color,
            )

            _LOGGER.info("Emoji %r displayed (%dx%d)", emoji, width, height)
            return True

        except Exception as err:
            _LOGGER.exception("Error displaying emoji %r: %s", emoji, err)
            return False

    def _notification_handler(self, sender: Any, data: bytearray) -> None:
        """Handle notifications from the device."""
        _LOGGER.debug("Notification from %s: %s", sender, data.hex())
    
    @property
    def is_connected(self) -> bool:
        """Return True if connected to device."""
        return self._bluetooth.is_connected
    
    @property
    def power_state(self) -> bool:
        """Return current power state."""
        return self._power_state

    def restore_power_state(self, on: bool) -> None:
        """Seed the cached power state from Home Assistant's last known state."""
        self._power_state = on

    @property
    def address(self) -> str:
        """Return device address."""
        return self._address


# Export at module level for convenience
__all__ = [
    "BleLedPixelAPI",
    "BleLedPixelError",
    "BleLedPixelConnectionError",
    "BleLedPixelFeatureUnsupported",
    "BleLedPixelTimeoutError",
]
from .exceptions import (
    BleLedPixelConnectionError,
    BleLedPixelError,
    BleLedPixelFeatureUnsupported,
    BleLedPixelTimeoutError,
)
