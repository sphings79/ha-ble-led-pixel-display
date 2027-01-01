"""Bluetooth client management for BLE LED pixel panels."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextvars import ContextVar
from typing import Any, Callable, TYPE_CHECKING

from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from homeassistant.components import bluetooth

from ..const import (
    CONNECT_COOLDOWN_MAX,
    CONNECT_COOLDOWN_START,
    NOTIFY_UUID,
    REDISCOVERY_ATTEMPTS,
    REDISCOVERY_DELAY,
    STABLE_LINK_SECONDS,
    WRITE_UUID,
)
from ..exceptions import BleLedPixelConnectionError

# Set while a restore is running in the current task: the number of content
# writes from elsewhere at the moment it began. See BluetoothClient.restoring().
_RESTORE_SINCE: ContextVar[int | None] = ContextVar("ble_led_pixel_restore_since", default=None)

try:
    from pypixelcolor.lib.transport.send_plan import send_plan as pypixelcolor_send_plan
    from pypixelcolor.lib.transport.ack_manager import AckManager
except ImportError:
    pypixelcolor_send_plan = None
    AckManager = None

_LOGGER = logging.getLogger(__name__)


# A panel that stops acknowledging sends over a link that is still up
# sometimes answers again after a fresh connect. After this many unanswered
# sends in a row the link is dropped and reconnected...
SILENT_SENDS_BEFORE_RECONNECT = 3
# ...but only this many times in a row: if no send has succeeded since, the
# panel itself has hung (it needs a power-cycle), and reconnecting it again
# and again would only churn the Bluetooth stack.
SILENT_RECONNECTS_MAX = 3


def _is_unanswered(message: str) -> bool:
    """True if a send failed because the panel did not acknowledge it."""
    message = message.lower()
    return "no_answer" in message or "no ack" in message or "no final ack" in message


def _link_is_gone(err: BaseException) -> bool:
    """True if a send failed because BlueZ no longer has the link.

    BlueZ answers a write on a dropped link with "Not connected"
    (org.bluez.Error.Failed or org.bluez.Error.NotConnected).
    """
    message = str(err).lower()
    return "not connected" in message or "notconnected" in message


# Password frames: [7, 0, 5, 2, ...] verifies, [8, 0, 4, 2, ...] sets or clears.
# Both carry the PIN in the payload, one decimal pair per byte.
_PASSWORD_OPCODES = (bytes([0x05, 0x02]), bytes([0x04, 0x02]))


def loggable_command(command: bytes) -> str:
    """Hex for the log, with the payload of a password frame left out.

    Debug logs end up pasted into bug reports, and a password frame holds the
    PIN in plain digits. Only the frame header is shown for those.
    """
    if len(command) >= 4 and bytes(command[2:4]) in _PASSWORD_OPCODES:
        return f"{bytes(command[:4]).hex()}... (password frame, payload hidden)"
    return command.hex()


class BluetoothClient:
    """Manages Bluetooth connection and communication.

    Notification handling: a SINGLE notify subscription is enabled once in
    connect() and stays active for the whole connection lifetime, exactly
    matching pypixelcolor's own reference client (DeviceSession), which
    creates one AckManager at connect() and reuses it for every command
    without ever stopping/restarting notifications in between.

    An earlier version of this file stopped and restarted notifications
    around every single send_command()/send_plan() call. That repeated
    stop/start churn is a likely source of dropped ACKs on real hardware
    (a notification arriving in the brief window between stop and start
    would be silently lost) - especially for images, whose multi-chunk
    transfer depends on ACKs arriving reliably window by window.
    """

    def __init__(self, hass: HomeAssistant, address: str) -> None:
        """Initialize Bluetooth client.

        Args:
            hass: Home Assistant instance
            address: Bluetooth MAC address
        """
        self._hass = hass
        self._address = address
        self._client: BleakClientWithServiceCache | None = None
        self._connected = False
        self._notification_handler: Callable | None = None
        self._ack_mgr = None
        self._extra_listeners: list[Callable[[Any, bytearray], None]] = []
        # Serializes connection attempts. Several entities updating at once
        # would otherwise each start their own connect and stampede the radio.
        self._connect_lock = asyncio.Lock()
        # Serializes writes. A multi-window plan shares the AckManager's
        # acknowledgement events with everything else on the link, so two
        # sends at once interleave their chunks and steal each other's ACKs.
        self._send_lock = asyncio.Lock()
        # Writes that changed what the panel shows, not counting restores.
        self._content_writes = 0
        # Called (on the event loop) when the link drops.
        self.on_disconnect: Callable[[], None] | None = None
        # Unanswered sends in a row on this link, and reconnects made for
        # them since the last send that succeeded.
        self._silent_sends = 0
        self._silent_reconnects = 0
        # Connect cooldown, shared by every path that reconnects on its own
        # (sends, the reconnect loop, advertisements). Without it a panel at
        # the edge of range gets a fresh connect on every advertisement, which
        # can churn through dozens of link drops a minute.
        self._connect_failures = 0
        self._next_connect_at = 0.0  # time.monotonic()
        self._connected_at: float | None = None
        # An unreachable panel is warned about once, not on every attempt.
        self._unreachable = False

    def connect_cooldown_remaining(self) -> float:
        """Seconds until the next automatic connect is allowed (0 if now)."""
        return max(0.0, self._next_connect_at - time.monotonic())

    def _note_connect_failure(self, why: str) -> None:
        """Back off further after a failed or short-lived connect."""
        # The exponent is bounded: a panel can stay out of reach for weeks.
        delay = min(
            CONNECT_COOLDOWN_START * 2 ** min(self._connect_failures, 16),
            CONNECT_COOLDOWN_MAX,
        )
        self._connect_failures += 1
        self._next_connect_at = time.monotonic() + delay
        _LOGGER.log(
            logging.WARNING if self._connect_failures == 1 else logging.DEBUG,
            "LED panel %s: %s; no new connect for %.0fs (failure %d in a row)",
            self._address, why, delay, self._connect_failures,
        )

    def _disconnected_callback(self, client: BleakClientWithServiceCache) -> None:
        """Called when device disconnects."""
        _LOGGER.warning("LED panel %s disconnected", self._address)
        # Only a link that was fully up counts: bleak-retry-connector's own
        # tries also end up here, before _connected_at is set.
        if self._connected_at is not None:
            uptime = time.monotonic() - self._connected_at
            self._connected_at = None
            if uptime < STABLE_LINK_SECONDS:
                self._note_connect_failure(f"link died after {uptime:.0f}s")
            else:
                self._connect_failures = 0
                self._next_connect_at = 0.0
        self._connected = False
        # Tell the API, so it starts reconnecting right away instead of on
        # the next advertisement that gets through.
        if self.on_disconnect is not None:
            self._hass.loop.call_soon_threadsafe(self.on_disconnect)

    def _dispatch_notification(self, sender: Any, data: bytearray) -> None:
        """Single persistent notify callback: fan out to all consumers.

        Called for every notification for the whole connection lifetime.
        Forwards to: the AckManager (for send_plan's per-window ACKs), any
        temporary listeners registered by send_command(), and the original
        handler passed to connect() (currently just debug logging).
        """
        if self._ack_mgr is not None:
            try:
                self._ack_mgr.make_notify_handler()(sender, data)
            except Exception as err:
                _LOGGER.debug("AckManager handler error: %s", err)

        for listener in list(self._extra_listeners):
            try:
                listener(sender, data)
            except Exception as err:
                _LOGGER.debug("Extra notification listener error: %s", err)

        if self._notification_handler:
            try:
                self._notification_handler(sender, data)
            except Exception as err:
                _LOGGER.debug("Notification handler error: %s", err)

    async def _get_ble_device(self):
        """Return the BLEDevice, asking for a re-scan when the cache is stale.

        After a dropped link Home Assistant's Bluetooth manager may have lost
        track of the panel even though it is still advertising perfectly well.
        Without this, a reconnect fails with "Device not found" and nothing
        ever recovers until the config entry is reloaded by hand.
        """
        ble_device = bluetooth.async_ble_device_from_address(
            self._hass, self._address, connectable=True
        )
        if ble_device:
            return ble_device

        _LOGGER.debug(
            "Device %s not in the Bluetooth cache, asking for rediscovery",
            self._address,
        )
        bluetooth.async_rediscover_address(self._hass, self._address)
        for _ in range(REDISCOVERY_ATTEMPTS):
            await asyncio.sleep(REDISCOVERY_DELAY)
            ble_device = bluetooth.async_ble_device_from_address(
                self._hass, self._address, connectable=True
            )
            if ble_device:
                _LOGGER.debug("Device %s reappeared after rediscovery", self._address)
                return ble_device
        return None

    async def connect(self, notification_handler: Callable[[Any, bytearray], None]) -> bool:
        """Connect to the LED panel.

        Args:
            notification_handler: Callback for device notifications

        Returns:
            True if connected successfully

        Raises:
            BleLedPixelConnectionError: If connection fails
        """
        async with self._connect_lock:
            return await self._connect_locked(notification_handler)

    async def ensure_connected(
        self, notification_handler: Callable[[Any, bytearray], None] | None = None
    ) -> bool:
        """Return True if connected, reconnecting when the link was lost.

        Unlike connect() this never raises - it is the entry point for command
        paths that want to recover quietly. Returns False when the attempt
        failed, or when there is no handler to connect with.

        `notification_handler` lets a panel that was never connected (e.g.
        unreachable at setup) be connected here, so the reconnect watcher can
        bring it up without a reload.
        """
        if self.is_connected:
            return True
        if self._notification_handler is None:
            if notification_handler is None:
                return False
            self._notification_handler = notification_handler

        async with self._connect_lock:
            # Another caller may have reconnected while we waited for the lock.
            if self.is_connected:
                return True
            remaining = self.connect_cooldown_remaining()
            if remaining > 0:
                _LOGGER.debug(
                    "Not connecting to %s: cooldown, %.0fs left", self._address, remaining
                )
                return False
            try:
                return await self._connect_locked(self._notification_handler)
            except BleLedPixelConnectionError as err:
                _LOGGER.debug("Reconnect to %s failed: %s", self._address, err)
                return False

    async def _connect_locked(self, notification_handler: Callable[[Any, bytearray], None]) -> bool:
        """Establish the link. Caller must hold the connect lock."""
        _LOGGER.debug("Connecting to LED panel at %s", self._address)
        self._connected_at = None
        # A panel that is not found was not contacted, so it needs no cooldown:
        # it should connect as soon as it advertises.
        contacted = False

        try:
            ble_device = await self._get_ble_device()

            if not ble_device:
                raise BleLedPixelConnectionError(
                    f"Device {self._address} not found. "
                    "Ensure the device is powered on and in range."
                )

            # Use establish_connection with service caching for reliable connection
            # This handles retries, timeouts, and works with Bluetooth proxies
            _LOGGER.debug("Establishing connection to %s using bleak-retry-connector", self._address)
            contacted = True
            self._client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                ble_device.name or "LED panel Display",
                disconnected_callback=self._disconnected_callback,
                max_attempts=3,
            )

            self._connected = True
            self._notification_handler = notification_handler

            # Create ONE persistent AckManager for the whole connection, and
            # enable notifications ONCE via the dispatcher above. Never
            # stopped/restarted again until disconnect().
            if AckManager is not None:
                self._ack_mgr = AckManager()

            # If notifications can't be enabled (e.g. BlueZ has a
            # stale GATT tree: "StartNotify ... doesn't exist"), the link is up
            # but no ACK can ever arrive. Leaving _connected set made
            # is_connected true, so the reconnect loop stopped and every send
            # failed with "no ack" until a reload. Drop the half-open link.
            try:
                await self._client.start_notify(NOTIFY_UUID, self._dispatch_notification)
            except BaseException:
                await self._drop_half_open_link()
                raise
            self._connected_at = time.monotonic()
            _LOGGER.info("Successfully connected to LED panel")
            if self._unreachable:
                self._unreachable = False
                _LOGGER.info("LED panel %s is reachable again", self._address)
            return True

        except BleakError as err:
            self._note_unreachable(err)
            if contacted:
                self._note_connect_failure("connect failed")
            raise BleLedPixelConnectionError(f"Connection failed: {err}") from err
        except Exception as err:
            self._note_unreachable(err)
            if contacted:
                self._note_connect_failure("connect failed")
            raise BleLedPixelConnectionError(f"Connection failed: {err}") from err

    def _note_unreachable(self, err: Exception) -> None:
        """Warn about the first failed connect; the rest is debug output."""
        _LOGGER.log(
            logging.DEBUG if self._unreachable else logging.WARNING,
            "LED panel %s is unreachable: %s (further failed attempts are "
            "only logged at debug level)", self._address, err,
        )
        self._unreachable = True

    async def _drop_half_open_link(self) -> None:
        """Forget a link whose notifications could not be enabled."""
        self._connected = False
        self._ack_mgr = None
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as err:
            _LOGGER.debug("Error dropping half-open link to %s: %s", self._address, err)

    async def _drop_dead_link(self, why: str) -> None:
        """Forget a link that no longer works, and start reconnecting.

        Sometimes the disconnect is never reported: the client still counts
        as connected, so nothing reconnects, and every send fails with
        "Not connected" until the config entry is reloaded. Also used for a
        panel that keeps leaving sends unanswered.
        """
        _LOGGER.warning("LED panel %s: %s; dropping the stale link", self._address, why)
        self._disconnected_callback(self._client)
        await self._drop_half_open_link()

    async def disconnect(self) -> None:
        """Disconnect from the device."""
        self._connected_at = None  # on purpose, so not a link that died young
        if self._client and self._connected:
            try:
                # A failing stop_notify (e.g. "No notify session
                # started" on a half-open link) must not skip the disconnect.
                try:
                    await self._client.stop_notify(NOTIFY_UUID)
                except BleakError as err:
                    _LOGGER.debug("stop_notify on %s failed: %s", self._address, err)
                await self._client.disconnect()
                _LOGGER.debug("Disconnected from LED panel")
            except BleakError as err:
                _LOGGER.error("Error during disconnect: %s", err)
            finally:
                self._connected = False
                self._client = None  # Don't reuse client - create fresh for next connection
                self._ack_mgr = None
                self._extra_listeners = []

    async def _send_command_unlocked(self, command: bytes) -> bool:
        """Send a small, single-packet command and log any response.

        Uses the persistent notification subscription (no stop/start
        churn): registers a temporary listener in self._extra_listeners
        for the duration of this call only.

        Args:
            command: Command bytes to send

        Returns:
            True if command was sent successfully

        Raises:
            BleLedPixelConnectionError: If not connected
        """
        if not self._connected or not self._client:
            raise BleLedPixelConnectionError("Device not connected")

        response_data = []
        response_received = asyncio.Event()

        def response_handler(sender: Any, data: bytearray) -> None:
            response_data.append(bytes(data))
            response_received.set()
            _LOGGER.info("Device response: %s", data.hex())

        self._extra_listeners.append(response_handler)
        try:
            _LOGGER.debug("Sending command: %s", loggable_command(command))
            await self._client.write_gatt_char(WRITE_UUID, command)

            try:
                await asyncio.wait_for(response_received.wait(), timeout=2.0)
                if response_data:
                    _LOGGER.info("Command response received: %s", response_data[-1].hex())
                else:
                    _LOGGER.debug("No response received within timeout")
            except asyncio.TimeoutError:
                _LOGGER.debug("No response received within 2 seconds")

            return True
        except BleakError as err:
            _LOGGER.error("Failed to send command: %s", err)
            if _link_is_gone(err):
                await self._drop_dead_link(f"send failed with '{err}'")
            return False
        finally:
            if response_handler in self._extra_listeners:
                self._extra_listeners.remove(response_handler)

    async def _send_command_wait_response_unlocked(self, command: bytes, timeout: float = 5.0) -> bytes | None:
        """Send a command and return the raw response bytes, if any arrive.

        Same persistent-notification mechanism as send_command(), but
        returns the response payload instead of a bool - for callers that
        need to parse it (e.g. device info queries).

        Args:
            command: Command bytes to send.
            timeout: How long to wait for a response, in seconds.

        Returns:
            The response bytes, or None if no response arrived in time.

        Raises:
            BleLedPixelConnectionError: If not connected.
        """
        if not self._connected or not self._client:
            raise BleLedPixelConnectionError("Device not connected")

        response_data = []
        response_received = asyncio.Event()

        def response_handler(sender: Any, data: bytearray) -> None:
            response_data.append(bytes(data))
            response_received.set()

        self._extra_listeners.append(response_handler)
        try:
            await self._client.write_gatt_char(WRITE_UUID, command)
            try:
                await asyncio.wait_for(response_received.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                _LOGGER.debug("No response received within %.1f seconds", timeout)
                return None
            return response_data[-1] if response_data else None
        finally:
            if response_handler in self._extra_listeners:
                self._extra_listeners.remove(response_handler)

    async def _send_plan_unlocked(self, plan, ack_timeout: float = 8.0) -> bool:
        """Send a pypixelcolor SendPlan using the library's own transport.

        Uses the persistent AckManager created in connect() (no stop/start
        of notifications): each window is split into plan.chunk_size (244)
        byte chunks, and a per-window ACK is awaited via the AckManager
        before continuing. Needed for any multi-byte payload (currently:
        images).

        Args:
            plan: A pypixelcolor SendPlan object (e.g. from send_image_hex).
            ack_timeout: How long to wait for each window's ACK, in
                seconds. pypixelcolor's own default (8s) is tuned for small
                payloads; a complex GIF may need noticeably longer for the
                device to process before it acks - callers sending images/
                GIFs should pass a higher value (e.g. 20-30s).

        Returns:
            True if the plan was sent and acknowledged successfully.

        Raises:
            BleLedPixelConnectionError: If not connected.
            ImportError: If pypixelcolor is not available.
        """
        if pypixelcolor_send_plan is None:
            raise ImportError("pypixelcolor library is not installed")
        if not self._connected or not self._client:
            raise BleLedPixelConnectionError("Device not connected")
        if self._ack_mgr is None:
            raise BleLedPixelConnectionError("AckManager not initialized - not connected?")

        try:
            result = await pypixelcolor_send_plan(
                self._client, plan, self._ack_mgr, ack_timeout=ack_timeout,
            )
            if not result.success:
                _LOGGER.error("send_plan '%s' failed: %s", plan.id, result.message)
                await self._note_failed_send(str(result.message))
                return False
            self._silent_sends = 0
            self._silent_reconnects = 0
            return True
        except Exception as err:
            _LOGGER.error("Error sending plan '%s': %s", plan.id, err)
            if _link_is_gone(err):
                await self._drop_dead_link(f"send failed with '{err}'")
            else:
                await self._note_failed_send(str(err))
            return False

    async def _note_failed_send(self, message: str) -> None:
        """Reconnect a panel that keeps leaving sends unanswered, a few times."""
        if not _is_unanswered(message):
            return
        self._silent_sends += 1
        if self._silent_sends < SILENT_SENDS_BEFORE_RECONNECT:
            return
        self._silent_sends = 0
        if self._silent_reconnects >= SILENT_RECONNECTS_MAX:
            if self._silent_reconnects == SILENT_RECONNECTS_MAX:
                self._silent_reconnects += 1  # log this only once
                _LOGGER.warning(
                    "LED panel %s still does not answer after %d reconnects; leaving "
                    "the link alone until a send succeeds (the panel may need a "
                    "power-cycle)",
                    self._address, SILENT_RECONNECTS_MAX,
                )
            return
        self._silent_reconnects += 1
        await self._drop_dead_link(
            f"{SILENT_SENDS_BEFORE_RECONNECT} sends in a row were not answered "
            f"(reconnect {self._silent_reconnects} of {SILENT_RECONNECTS_MAX})"
        )

    @contextlib.contextmanager
    def restoring(self):
        """Mark the sends made inside this block as a restore of saved state.

        A restore must never replace content that was sent after it was
        started. Its writes are therefore dropped, under the send lock, once
        anything else has changed the panel's content since the block began.
        """
        token = _RESTORE_SINCE.set(self._content_writes)
        try:
            yield
        finally:
            _RESTORE_SINCE.reset(token)

    @staticmethod
    def in_restore() -> bool:
        """Whether the current task is inside a restoring() block."""
        return _RESTORE_SINCE.get() is not None

    def _claim_content_write(self) -> bool:
        """Account for a content write; False when a restore is superseded.

        Called with the send lock held, so the check and the write that
        follows cannot be separated by another sender.
        """
        since = _RESTORE_SINCE.get()
        if since is None:
            self._content_writes += 1
            return True
        if self._content_writes != since:
            _LOGGER.debug(
                "Skipping restore write to %s: newer content was sent", self._address
            )
            return False
        return True

    async def send_command(
        self,
        command: bytes,
        content: bool = False,
        still_current: Callable[[], bool] | None = None,
    ) -> bool:
        """Send a small, single-packet command and log any response.

        Args:
            command: Command bytes to send.
            content: True for commands that change what the panel shows
                (clock mode, presets, scoreboard), as opposed to settings
                such as power, brightness or the password.
            still_current: As for send_plan: asked once the link is ours,
                and the command is dropped if newer content was requested.

        Raises:
            BleLedPixelConnectionError: If not connected
        """
        async with self._send_lock:
            if still_current is not None and not still_current():
                _LOGGER.debug("Dropping a superseded command")
                return True
            if content and not self._claim_content_write():
                return True
            return await self._send_command_unlocked(command)

    async def send_raw_frames(
        self, frames: list[bytes], gap: float = 0.5, listen: float = 2.0
    ) -> list[dict[str, Any]]:
        """Write frames as given and collect every notification (debug only).

        For trying commands on hardware. Frames go out one after another on
        this link, gap seconds apart, and the panel is listened to for listen
        seconds after the last one. Nothing is checked or retried.

        Returns:
            One entry per write and per notification, in the order they
            happened: {"sent": hex} or {"received": hex}.

        Raises:
            BleLedPixelConnectionError: If not connected.
        """
        async with self._send_lock:
            if not self._connected or not self._client:
                raise BleLedPixelConnectionError("Device not connected")
            self._claim_content_write()
            log: list[dict[str, Any]] = []

            def listener(sender: Any, data: bytearray) -> None:
                log.append({"received": bytes(data).hex(" ")})

            self._extra_listeners.append(listener)
            try:
                for index, frame in enumerate(frames):
                    if index:
                        await asyncio.sleep(gap)
                    log.append({"sent": frame.hex(" ")})
                    await self._client.write_gatt_char(WRITE_UUID, frame)
                await asyncio.sleep(listen)
            finally:
                if listener in self._extra_listeners:
                    self._extra_listeners.remove(listener)
            return log

    async def send_command_wait_response(self, command: bytes, timeout: float = 5.0) -> bytes | None:
        """Send a command and return the raw response bytes, if any arrive.

        Raises:
            BleLedPixelConnectionError: If not connected.
        """
        async with self._send_lock:
            return await self._send_command_wait_response_unlocked(command, timeout)

    async def send_plan(
        self, plan, ack_timeout: float = 8.0, still_current: Callable[[], bool] | None = None
    ) -> bool:
        """Send a pypixelcolor SendPlan, one at a time on this link.

        still_current, if given, is asked once the link is ours: a plan that
        was overtaken while it waited (rendering, reconnecting, or queued
        behind another send) is dropped there rather than sent over the newer
        content.

        Raises:
            BleLedPixelConnectionError: If not connected.
            ImportError: If pypixelcolor is not available.
        """
        async with self._send_lock:
            if still_current is not None and not still_current():
                _LOGGER.debug("Dropping a superseded plan")
                return True
            if not self._claim_content_write():
                return True
            return await self._send_plan_unlocked(plan, ack_timeout)

    @property
    def is_connected(self) -> bool:
        """Return True if connected to device."""
        return self._connected and self._client and self._client.is_connected

    @property
    def address(self) -> str:
        """Return device address."""
        return self._address
