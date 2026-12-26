"""send_layout scroll_pause_ms rests looping text at its starting position."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.device import composer  # noqa: E402

LONG = "A title far too long for a 64 pixel wide panel"


def _render(texts, **kwargs):
    data, ext = composer._render_layout_media(64, 16, {}, texts=texts, **kwargs)
    img = Image.open(io.BytesIO(data))
    frames = []
    for i in range(getattr(img, "n_frames", 1)):
        img.seek(i)
        frames.append((img.convert("RGB").tobytes(), img.info.get("duration")))
    return ext, frames


def test_pause_only_lengthens_the_first_frame():
    texts = [{"text": LONG, "scroll": True}]
    _, plain = _render(texts)
    _, paused = _render(texts, scroll_pause_ms=1500)
    assert [f for f, _ in paused] == [f for f, _ in plain]
    assert paused[0][1] == plain[0][1] + 1500
    assert [d for _, d in paused[1:]] == [d for _, d in plain[1:]]


def test_pause_leaves_static_and_bouncing_text_alone():
    ext, _ = _render([{"text": "Hi", "scroll": True}], scroll_pause_ms=1500)
    assert ext == ".png"
    bounce = [{"text": LONG, "scroll": True, "scroll_mode": "bounce"}]
    assert _render(bounce, scroll_pause_ms=1500) == _render(bounce)


def _rests(texts, **kwargs):
    """Frames shown longer than the pause, as (picture, duration)."""
    _, frames = _render(texts, scroll_pause_ms=1500, **kwargs)
    return [(f, d) for f, d in frames if d > 1500]


def test_every_pass_rests_when_blinking_makes_the_animation_longer():
    texts = [
        {"text": LONG, "scroll": True},
        {"text": "on", "y": 8, "blink": True, "blink_interval_ms": 480},
    ]
    item = composer._prepare_text_item(64, texts[0], 2, 16, {})
    cycle = composer._blink_cycle_frames(480, 80)
    total = composer._lcm(item["n_steps"], cycle)
    passes = total // item["n_steps"]
    assert passes > 1 and total <= composer.MAX_ANIMATION_FRAMES

    rests = _rests(texts)
    assert len(rests) == passes
    # The blinking text is visible during every rest.
    assert len({f for f, _ in rests}) == 1


def test_a_blinking_looping_text_is_visible_while_it_rests():
    texts = [{"text": LONG, "scroll": True, "blink": True, "blink_interval_ms": 480}]
    black = bytes(64 * 16 * 3)
    rests = _rests(texts)
    assert rests
    assert all(f != black for f, _ in rests)


@pytest.mark.parametrize("step", [1, 2, 3, 7])
def test_a_pass_always_starts_at_offset_zero(step):
    item = composer._prepare_text_item(64, {"text": LONG, "scroll": True}, step, 16, {})
    assert (item["n_steps"] - 1) * step < item["strip_w"] <= item["n_steps"] * step

    texts = [{"text": LONG, "scroll": True}]
    # A second, blinking item makes the GIF hold several passes; each one must
    # show the same picture at its start.
    both = texts + [{"text": ".", "x": 63, "y": 12, "blink": True, "blink_interval_ms": 480}]
    rests = _rests(both, scroll_step=step)
    total = min(composer._lcm(item["n_steps"], composer._blink_cycle_frames(480, 80)),
                composer.MAX_ANIMATION_FRAMES)
    assert len(rests) == -(-total // item["n_steps"])
    assert len({f for f, _ in rests}) == 1
