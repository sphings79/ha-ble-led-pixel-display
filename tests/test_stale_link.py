"""A link BlueZ has dropped without telling us is forgotten on the next send."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bleak.exc import BleakError

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.bluetooth import client as client_module  # noqa: E402
from custom_components.ble_led_pixel.bluetooth.client import BluetoothClient  # noqa: E402

from tests.test_half_open_link import FakeBleakClient  # noqa: E402

NOT_CONNECTED = BleakError("[org.bluez.Error.Failed] Not connected")


class WritingFakeBleakClient(FakeBleakClient):
    def __init__(self, write_error=None):
        super().__init__()
        self.write_error = write_error

    async def write_gatt_char(self, uuid, data):
        if self.write_error:
            raise self.write_error


def connected_client(monkeypatch, fake, send_error=None):
    """A client with a live link, whose plan sends raise send_error."""
    async def fake_establish(*args, **kwargs):
        return fake

    async def fake_get_ble_device(self):
        return SimpleNamespace(name="panel")

    async def fake_send_plan(client, plan, ack_mgr, ack_timeout):
        if send_error:
            raise send_error
        return SimpleNamespace(success=True, message="")

    monkeypatch.setattr(client_module, "establish_connection", fake_establish)
    monkeypatch.setattr(BluetoothClient, "_get_ble_device", fake_get_ble_device)
    monkeypatch.setattr(client_module, "pypixelcolor_send_plan", fake_send_plan)
    hass = SimpleNamespace(loop=SimpleNamespace(call_soon_threadsafe=lambda f: f()))
    client = BluetoothClient(hass, "AA:BB:CC:DD:EE:FF")
    client.on_disconnect_calls = 0

    def on_disconnect():
        client.on_disconnect_calls += 1

    client.on_disconnect = on_disconnect
    asyncio.run(client.connect(lambda sender, data: None))
    assert client.is_connected
    return client


def test_not_connected_on_a_plan_drops_the_link_and_reconnects(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=NOT_CONNECTED)

    assert asyncio.run(client.send_plan(SimpleNamespace(id="plan"))) is False

    assert not client.is_connected
    assert client._client is None
    assert fake.disconnect_calls == 1
    assert client.on_disconnect_calls >= 1


def test_not_connected_on_a_command_drops_the_link(monkeypatch):
    fake = WritingFakeBleakClient(write_error=NOT_CONNECTED)
    client = connected_client(monkeypatch, fake)

    assert asyncio.run(client.send_command(b"\x01")) is False

    assert not client.is_connected
    assert client._client is None
    assert client.on_disconnect_calls >= 1


def test_other_send_errors_keep_the_link(monkeypatch):
    fake = WritingFakeBleakClient()
    error = Exception("cur12k_no_answer: no ack from device")
    client = connected_client(monkeypatch, fake, send_error=error)

    assert asyncio.run(client.send_plan(SimpleNamespace(id="plan"))) is False

    assert client.is_connected
    assert fake.disconnect_calls == 0
    assert client.on_disconnect_calls == 0
