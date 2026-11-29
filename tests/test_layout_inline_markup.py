"""Inline colour tags and inline MDI icons inside send_layout texts."""
from __future__ import annotations

import asyncio

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.device import composer  # noqa: E402
from PIL import Image  # noqa: E402
import pytest  # noqa: E402

# A filled square, shaped like an MDI icon file (24x24 viewBox, one path).
SQUARE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<path d="M0 0H24V24H0Z"/></svg>'
)


@pytest.fixture(autouse=True)
def _square_icons(monkeypatch):
    """resvg is stubbed out in the test environment: draw icons as squares."""
    def render(svg_markup, icon_size_px, color_hex="ffffff"):
        rgb = tuple(int(color_hex.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        return Image.new("RGBA", (icon_size_px, icon_size_px), rgb + (255,))
    monkeypatch.setattr(composer, "render_mdi_icon", render)


def _colours(img):
    return {px[:3] for px in img.getdata() if px[3] > 0}


def test_markup_detection_and_icon_names():
    assert not composer.has_inline_markup("plain text")
    assert composer.has_inline_markup("[#ff0000]red[/]")
    assert composer.has_inline_markup("[mdi:train] 4m")
    assert composer.inline_icon_names("[mdi:train] a [MDI:Flash] [#00ff00]b[/]") == ["mdi:train", "mdi:flash"]


def test_parse_runs_follow_nested_colours():
    runs = composer._parse_inline_markup("a[#ff0000]b[#00ff00]c[/]d[/]e[mdi:x]", "ffffff")
    assert runs == [
        ("text", "a", "ffffff"),
        ("text", "b", "ff0000"),
        ("text", "c", "00ff00"),
        ("text", "d", "ff0000"),
        ("text", "e", "ffffff"),
        ("icon", "mdi:x", "ffffff"),
    ]


def test_rich_text_draws_each_run_in_its_colour():
    img = composer.render_rich_text("[#ff0000]AA[/][#00ff00]BB[/]", 11, "Micro5")
    assert _colours(img) == {(255, 0, 0), (0, 255, 0)}


def test_rich_text_places_an_icon_as_tall_as_the_line():
    plain = composer.render_rich_text("[#ffffff]4m[/]", 11, "Micro5")
    with_icon = composer.render_rich_text(
        "[#00ff00][mdi:sq][/]4m", 11, "Micro5", svgs={"mdi:sq": SQUARE_SVG},
    )
    assert with_icon.height == plain.height
    assert with_icon.width == plain.width + plain.height + 1  # icon + 1px gap
    assert (0, 255, 0) in _colours(with_icon)


def test_inline_icon_is_drawn_in_exactly_the_run_colour(monkeypatch):
    """resvg leaves antialiased edge pixels in slightly different colours."""
    def render(svg_markup, icon_size_px, color_hex="ffffff"):
        img = Image.new("RGBA", (icon_size_px, icon_size_px))
        for x in range(icon_size_px):
            for y in range(icon_size_px):
                img.putpixel((x, y), (250 - x, 250 - y, 3, 255))
        return img
    monkeypatch.setattr(composer, "render_mdi_icon", render)
    img = composer.render_rich_text("[#00ff00][mdi:sq][/]", 11, "Micro5", svgs={"mdi:sq": SQUARE_SVG})
    assert _colours(img) == {(0, 255, 0)}


def test_missing_icon_is_left_out_instead_of_failing():
    img = composer.render_rich_text("[mdi:nope]4m", 11, "Micro5", svgs={})
    assert img.width == composer.render_rich_text("[#ffffff]4m[/]", 11, "Micro5").width


def test_plain_text_still_uses_the_plain_renderer(monkeypatch):
    called = []
    monkeypatch.setattr(composer, "render_rich_text", lambda *a, **k: called.append(1))
    composer._prepare_text_item(64, {"text": "no markup here"}, 2, 16)
    assert not called


def test_layout_fetches_inline_icons(monkeypatch):
    fetched = []

    async def fetch(name, session):
        fetched.append(name)
        return SQUARE_SVG

    captured = {}

    def render(canvas_width, canvas_height, svgs, *args, **kwargs):
        captured["svgs"] = svgs
        return b"png", ".png"

    monkeypatch.setattr(composer, "fetch_mdi_svg", fetch)
    monkeypatch.setattr(composer, "_render_layout_media", render)
    asyncio.run(composer.build_layout_media(
        64, 16, session=None, texts=[{"text": "[mdi:train]4m [mdi:train] [mdi:flash]"}],
    ))
    assert fetched == ["mdi:train", "mdi:flash"]
    assert set(captured["svgs"]) == {"mdi:train", "mdi:flash"}


def test_a_failing_inline_icon_does_not_sink_the_layout(monkeypatch):
    async def fetch(name, session):
        raise ValueError("not found")

    monkeypatch.setattr(composer, "fetch_mdi_svg", fetch)
    monkeypatch.setattr(composer, "_render_layout_media", lambda *a, **k: (b"png", ".png"))
    assert asyncio.run(composer.build_layout_media(
        64, 16, session=None, texts=[{"text": "[mdi:typo]4m"}],
    )) == (b"png", ".png")


def test_rich_text_scrolls_and_bounces():
    text = "[mdi:sq][#ff2020]4m[/] S3 Rhenen [#606060]|[/] [mdi:sq][#00e050]18m[/] S2 Breukelen"
    for mode in ("loop", "bounce"):
        item = composer._prepare_text_item(
            64, {"text": text, "font": "Micro5", "size": 11, "scroll": True, "scroll_mode": mode},
            2, 16, {"mdi:sq": SQUARE_SVG},
        )
        assert item["mode"] == ("scroll" if mode == "loop" else "bounce")


def test_inline_icons_are_drawn_with_crisp_pixels(monkeypatch):
    def soft(svg_markup, icon_size_px, color_hex="ffffff"):
        img = Image.new("RGBA", (icon_size_px, icon_size_px), (0, 255, 0, 0))
        img.putpixel((1, 1), (0, 255, 0, 200))  # strong edge pixel: kept, fully
        img.putpixel((2, 2), (0, 255, 0, 40))   # faint edge pixel: dropped
        return img

    monkeypatch.setattr(composer, "render_mdi_icon", soft)
    img = composer.render_rich_text("[mdi:x]", 11, "Micro5", svgs={"mdi:x": "<svg/>"})
    assert img.getpixel((1, 1))[3] == 255
    assert img.getpixel((2, 2))[3] == 0
