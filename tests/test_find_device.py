"""The device lookup works with old and new Home Assistant registries."""
from __future__ import annotations

from types import SimpleNamespace

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.entity import find_device  # noqa: E402
from custom_components.ble_led_pixel.const import DOMAIN  # noqa: E402

ADDRESS = "AA:BB:CC:DD:EE:FF"


def test_uses_the_lookup_by_identifier_where_it_exists():
    calls = []
    registry = SimpleNamespace(
        async_get_device_by_identifier=lambda *args: calls.append(args) or "device",
    )

    assert find_device(registry, ADDRESS, "entry-1") == "device"
    assert calls == [((DOMAIN, ADDRESS), "entry-1")]


def test_falls_back_on_older_home_assistant():
    registry = SimpleNamespace(
        async_get_device=lambda identifiers: identifiers,
    )

    assert find_device(registry, ADDRESS, "entry-1") == {(DOMAIN, ADDRESS)}
