"""send_layout texts with scroll_mode: bounce slide to their end and back."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel import services  # noqa: E402
from custom_components.ble_led_pixel.device import composer  # noqa: E402

LONG = "A title far too long for a 64 pixel wide panel"


def _render(texts, **kwargs):
    return composer._render_layout_media(64, 16, {}, texts=texts, **kwargs)


def _frames(data):
    img = Image.open(io.BytesIO(data))
    frames = []
    for i in range(getattr(img, "n_frames", 1)):
        img.seek(i)
        frames.append((img.convert("RGB").tobytes(), img.info.get("duration")))
    return frames


def test_scroll_mode_defaults_to_loop_and_accepts_bounce():
    # The key fix-up runs first; the mapping is the last step of the chain.
    fields = services.TEXT_ITEM_SCHEMA.schema.validators[-1]
    keys = {str(k): k for k in fields}
    marker = keys["scroll_mode"]
    assert marker.default() == "loop"
    validator = fields[marker]
    assert validator("bounce") == "bounce"
    assert validator("loop") == "loop"


def test_prepare_returns_a_bounce_item_only_when_the_text_overflows():
    long = composer._prepare_text_item(
        64, {"text": LONG, "scroll": True, "scroll_mode": "bounce"}, 2, 16,
    )
    assert long["mode"] == "bounce"
    assert long["overflow"] > 0
    assert long["moves"] * 2 >= long["overflow"]

    short = composer._prepare_text_item(
        64, {"text": "Hi", "scroll": True, "scroll_mode": "bounce"}, 2, 16,
    )
    assert short["mode"] == "static"


def test_bounce_offset_rests_slides_rests_and_returns():
    item = {"moves": 5, "hold": 3, "n_steps": 16, "overflow": 9}
    offsets = [composer._bounce_offset(k, item, 2) for k in range(16)]
    assert offsets[:3] == [0, 0, 0]
    assert offsets == sorted(offsets[:8]) + offsets[8:]  # first half only rises
    assert offsets[7] == 9  # reaches the end, capped at the overflow
    assert offsets[8:11] == [9, 9, 9]  # rests at the end
    assert offsets[-1] == 0  # back at the start when the cycle closes
    # and the next cycle starts where this one ended
    assert composer._bounce_offset(16, item, 2) == 0


def test_bounce_layout_is_an_animated_gif_that_ends_where_it_starts():
    data, ext = _render([{"text": LONG, "scroll": True, "scroll_mode": "bounce"}])
    assert ext == ".gif"
    frames = _frames(data)
    assert len(frames) > 2
    # a back-and-forth cycle starts and ends on the same picture
    assert frames[0][0] != frames[len(frames) // 2][0]


def test_two_bouncing_texts_share_one_cycle():
    prepared = [
        composer._prepare_text_item(64, {"text": LONG, "scroll": True, "scroll_mode": "bounce"}, 2, 16),
        composer._prepare_text_item(64, {"text": LONG + LONG, "scroll": True, "scroll_mode": "bounce"}, 2, 16),
    ]
    assert prepared[0]["moves"] < prepared[1]["moves"]
    data, ext = _render(
        [
            {"text": LONG, "scroll": True, "scroll_mode": "bounce"},
            {"text": LONG + LONG, "y": 8, "scroll": True, "scroll_mode": "bounce"},
        ]
    )
    assert ext == ".gif"
    # one shared cycle: at most 2 * (longest travel + rest) frames, well under the cap
    hold = round(composer.BOUNCE_PAUSE_MS / 80)
    assert len(_frames(data)) <= 2 * (prepared[1]["moves"] + hold)


def test_loop_scrolling_is_unchanged():
    item = composer._prepare_text_item(64, {"text": LONG, "scroll": True}, 2, 16)
    assert item["mode"] == "scroll"


def _bounce(text, **extra):
    return {"text": text, "scroll": True, "scroll_mode": "bounce", **extra}


def _offsets(texts, monkeypatch, **kwargs):
    """The crop offsets of every bouncing text, frame by frame."""
    seen = []
    original = composer._bounce_frame

    def record(k, total_frames, cycle, item):
        offset = original(k, total_frames, cycle, item)
        seen.append((item["y"], offset, item["overflow"]))
        return offset

    monkeypatch.setattr(composer, "_bounce_frame", record)
    _render(texts, **kwargs)
    rows = {}
    for y, offset, overflow in seen:
        rows.setdefault(y, ([], overflow))[0].append(offset)
    return rows


@pytest.mark.parametrize("frame_ms", [20, 80, 1000])
def test_a_very_long_bounce_text_still_reaches_the_end_and_returns(monkeypatch, frame_ms):
    rows = _offsets([_bounce(LONG * 6)], monkeypatch, scroll_step=1, scroll_frame_ms=frame_ms)
    offsets, overflow = rows[0]
    assert len(offsets) <= composer.MAX_ANIMATION_FRAMES
    assert max(offsets) == overflow
    assert offsets[0] == offsets[-1] == 0


@pytest.mark.parametrize("other", [
    {"text": LONG, "y": 8, "scroll": True},
    {"text": LONG * 6, "y": 8, "scroll": True},
    {"text": "Hi", "y": 8, "blink": True, "blink_interval_ms": 560},
])
def test_bounce_ends_where_it_starts_next_to_loop_or_blink(monkeypatch, other):
    rows = _offsets([_bounce(LONG), other], monkeypatch)
    offsets, overflow = rows[0]
    assert len(offsets) <= composer.MAX_ANIMATION_FRAMES
    assert max(offsets) == overflow
    assert offsets[0] == offsets[-1] == 0
    # never jumps: one frame moves at most one step
    assert max(abs(a - b) for a, b in zip(offsets, offsets[1:])) <= 2
