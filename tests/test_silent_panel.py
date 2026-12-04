"""A panel that keeps leaving sends unanswered is reconnected, a few times."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.bluetooth import client as client_module  # noqa: E402

from tests.test_stale_link import WritingFakeBleakClient, connected_client  # noqa: E402

NO_ACK = Exception("cur12k_no_answer: no ack from device")
SENDS = client_module.SILENT_SENDS_BEFORE_RECONNECT
MAX = client_module.SILENT_RECONNECTS_MAX


def send(client):
    return asyncio.run(client.send_plan(SimpleNamespace(id="plan")))


def reconnect(client, monkeypatch, fake):
    """Bring the link up again, as the reconnect loop would."""
    fake.is_connected = True
    asyncio.run(client.connect(lambda sender, data: None))
    assert client.is_connected


def test_a_few_unanswered_sends_keep_the_link(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=NO_ACK)

    for _ in range(SENDS - 1):
        assert send(client) is False

    assert client.is_connected
    assert client.on_disconnect_calls == 0


def test_unanswered_sends_in_a_row_drop_the_link(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=NO_ACK)

    for _ in range(SENDS):
        send(client)

    assert not client.is_connected
    assert client._client is None
    assert client.on_disconnect_calls >= 1


def test_a_successful_send_resets_the_count(monkeypatch):
    fake = WritingFakeBleakClient()
    results = iter([NO_ACK] * (SENDS - 1) + [None] + [NO_ACK] * (SENDS - 1))

    async def fake_send_plan(client, plan, ack_mgr, ack_timeout):
        error = next(results)
        if error:
            raise error
        return SimpleNamespace(success=True, message="")

    client = connected_client(monkeypatch, fake)
    monkeypatch.setattr(client_module, "pypixelcolor_send_plan", fake_send_plan)

    for _ in range(2 * SENDS - 1):
        send(client)

    assert client.is_connected


def test_reconnects_stop_after_the_cap(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=NO_ACK)

    for _ in range(MAX):
        for _ in range(SENDS):
            send(client)
        assert not client.is_connected
        reconnect(client, monkeypatch, fake)

    drops = client.on_disconnect_calls
    for _ in range(3 * SENDS):
        send(client)

    assert client.is_connected
    assert client.on_disconnect_calls == drops


def test_a_success_after_the_cap_allows_reconnects_again(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=NO_ACK)
    for _ in range(MAX):
        for _ in range(SENDS):
            send(client)
        reconnect(client, monkeypatch, fake)
    for _ in range(SENDS):
        send(client)
    assert client.is_connected

    async def ok(client, plan, ack_mgr, ack_timeout):
        return SimpleNamespace(success=True, message="")

    monkeypatch.setattr(client_module, "pypixelcolor_send_plan", ok)
    assert send(client) is True

    async def silent(client, plan, ack_mgr, ack_timeout):
        raise NO_ACK

    monkeypatch.setattr(client_module, "pypixelcolor_send_plan", silent)
    for _ in range(SENDS):
        send(client)
    assert not client.is_connected


def test_other_errors_do_not_count(monkeypatch):
    fake = WritingFakeBleakClient()
    client = connected_client(monkeypatch, fake, send_error=Exception("something else"))

    for _ in range(3 * SENDS):
        send(client)

    assert client.is_connected
