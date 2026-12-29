"""Failed and short-lived connects are followed by a growing pause."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel import api as api_module  # noqa: E402
from custom_components.ble_led_pixel.bluetooth import client as client_module  # noqa: E402
from custom_components.ble_led_pixel.bluetooth.client import BluetoothClient  # noqa: E402
from custom_components.ble_led_pixel.const import (  # noqa: E402
    CONNECT_COOLDOWN_MAX,
    CONNECT_COOLDOWN_START,
    STABLE_LINK_SECONDS,
)

from tests.test_half_open_link import FakeBleakClient  # noqa: E402


class Panel:
    """A client on a fake clock, with a panel that can be absent or refuse."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.found = True
        self.error = None
        self.connects = 0

        async def establish(*args, **kwargs):
            self.connects += 1
            if self.error:
                raise self.error
            return FakeBleakClient()

        async def get_ble_device(client):
            return SimpleNamespace(name="panel") if self.found else None

        monkeypatch.setattr(client_module, "establish_connection", establish)
        monkeypatch.setattr(BluetoothClient, "_get_ble_device", get_ble_device)
        monkeypatch.setattr(
            client_module, "time", SimpleNamespace(monotonic=lambda: self.now)
        )
        self.client = BluetoothClient(SimpleNamespace(), "AA:BB:CC:DD:EE:FF")

    def ensure(self):
        return asyncio.run(self.client.ensure_connected(lambda sender, data: None))

    def drop(self):
        self.client._disconnected_callback(None)

    @property
    def cooldown(self):
        return self.client.connect_cooldown_remaining()


@pytest.fixture
def panel(monkeypatch):
    return Panel(monkeypatch)


def test_failed_connects_back_off_up_to_the_cap(panel):
    panel.error = BleakError("TimeoutError")
    seen = []
    for _ in range(7):
        assert panel.ensure() is False
        seen.append(panel.cooldown)
        panel.now += panel.cooldown

    assert seen[:3] == [CONNECT_COOLDOWN_START * n for n in (1, 2, 4)]
    assert seen[-1] == CONNECT_COOLDOWN_MAX
    assert panel.connects == 7


def test_no_connect_is_tried_during_the_cooldown(panel):
    panel.error = BleakError("TimeoutError")
    panel.ensure()
    panel.error = None

    assert panel.ensure() is False
    assert panel.connects == 1

    panel.now += CONNECT_COOLDOWN_START
    assert panel.ensure() is True


def test_an_absent_panel_gets_no_cooldown(panel):
    panel.found = False
    assert panel.ensure() is False
    assert panel.cooldown == 0

    panel.found = True
    assert panel.ensure() is True


def test_a_link_that_dies_young_counts_as_a_failure(panel):
    panel.ensure()
    panel.now += STABLE_LINK_SECONDS - 1
    panel.drop()
    assert panel.cooldown == CONNECT_COOLDOWN_START

    panel.now += panel.cooldown
    panel.ensure()
    panel.now += 1
    panel.drop()
    assert panel.cooldown == 2 * CONNECT_COOLDOWN_START


def test_a_stable_link_clears_the_count(panel):
    panel.error = BleakError("TimeoutError")
    panel.ensure()
    panel.now += panel.cooldown
    panel.error = None
    panel.ensure()
    panel.now += STABLE_LINK_SECONDS
    panel.drop()

    assert panel.cooldown == 0
    assert panel.client._connect_failures == 0


def test_a_requested_disconnect_is_not_a_failure(panel):
    panel.ensure()
    fake = panel.client._client
    real_disconnect = fake.disconnect

    async def disconnect():
        await real_disconnect()
        panel.drop()

    fake.disconnect = disconnect
    asyncio.run(panel.client.disconnect())
    assert panel.cooldown == 0


def test_an_explicit_connect_ignores_the_cooldown(panel):
    panel.error = BleakError("TimeoutError")
    panel.ensure()
    panel.error = None

    assert asyncio.run(panel.client.connect(lambda sender, data: None)) is True


def test_an_advertisement_does_not_cut_the_cooldown_short(monkeypatch):
    """The reconnect loop waits it out, then connects."""
    remaining = iter([0.02, 0.02, 0.02, 0.02])
    calls = []

    async def run():
        api = object.__new__(api_module.BleLedPixelAPI)
        api._address = "AA:BB:CC:DD:EE:FF"
        api._reconnect_lock = asyncio.Lock()
        api._reconnect_task = None
        api._advertised = asyncio.Event()
        api._watcher_started = True
        state = SimpleNamespace(
            is_connected=False,
            connect_cooldown_remaining=lambda: next(remaining, 0),
        )
        api._bluetooth = state

        async def ensure_connected():
            calls.append(next(remaining, None))
            state.is_connected = True
            return True

        api.ensure_connected = ensure_connected
        loop_task = asyncio.create_task(api._reconnect_loop())
        while not loop_task.done():
            api._advertised.set()
            await asyncio.sleep(0)
        await loop_task

    asyncio.run(asyncio.wait_for(run(), 5))
    assert calls == [None]  # one connect, only after the cooldown had run out
