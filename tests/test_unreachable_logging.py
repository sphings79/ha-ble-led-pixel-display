"""A panel that is out of reach is warned about once, not on every attempt."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from bleak.exc import BleakError

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.common import _failure_level  # noqa: E402
from custom_components.ble_led_pixel.exceptions import (  # noqa: E402
    BleLedPixelConnectionError,
)

from tests.test_connect_cooldown import panel  # noqa: E402, F401


def loud(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_absent_panel_is_warned_about_once(panel, caplog):
    panel.found = False
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            panel.ensure()

    assert len(loud(caplog)) == 1
    assert "is unreachable" in loud(caplog)[0]


def test_it_is_warned_about_again_after_it_was_back(panel, caplog):
    panel.found = False
    with caplog.at_level(logging.DEBUG):
        panel.ensure()
        panel.found = True
        assert panel.ensure() is True
        panel.client._connected = False
        panel.found = False
        panel.ensure()

    assert len(loud(caplog)) == 2
    assert "is reachable again" in caplog.text


def test_repeated_connect_failures_are_quiet_too(panel, caplog):
    panel.error = BleakError("TimeoutError")
    with caplog.at_level(logging.DEBUG):
        for _ in range(4):
            panel.ensure()
            panel.now += panel.cooldown

    # The first failure: unreachable, and the start of the cooldown.
    assert len(loud(caplog)) == 2


def test_failed_updates_are_quiet_only_when_the_panel_is_away():
    away = SimpleNamespace(is_connected=False)
    there = SimpleNamespace(is_connected=True)

    assert _failure_level(err=BleLedPixelConnectionError("x")) == logging.DEBUG
    assert _failure_level(api=away) == logging.DEBUG
    assert _failure_level(api=there) == logging.ERROR
    assert _failure_level(err=ValueError("x")) == logging.ERROR
