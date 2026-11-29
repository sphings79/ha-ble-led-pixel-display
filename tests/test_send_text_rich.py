"""send_text with inline colour tags and MDI icons, scrolled by the panel."""
from __future__ import annotations

from pathlib import Path

from tests import ha_stubs

ha_stubs.install()

from custom_components.ble_led_pixel.device import composer, rich_text, text  # noqa: E402
from PIL import Image  # noqa: E402
import pytest  # noqa: E402

FONTS = Path(__file__).resolve().parent.parent / "custom_components" / "ble_led_pixel" / "fonts"
MICRO5 = str(FONTS / "Micro5.ttf")


@pytest.fixture(autouse=True)
def _square_icons(monkeypatch):
    """resvg is stubbed out in the test environment: draw icons as squares."""
    def render(svg_markup, icon_size_px, color_hex="ffffff"):
        rgb = tuple(int(color_hex.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        return Image.new("RGBA", (icon_size_px, icon_size_px), rgb + (255,))
    monkeypatch.setattr(composer, "render_mdi_icon", render)


def _strip(markup):
    return rich_text.render_rich_strip(markup, MICRO5, 23, (0, -3), 16, "ffffff", {"mdi:train": "x"})


def test_every_block_holds_one_colour():
    strip = _strip("[mdi:train][#00ff00]4m[/] S2 [#ff0000]Breukelen[/] [#808080]|[/]")
    mask, colours = rich_text.pack_strip(strip, (255, 255, 255))
    assert mask.width % rich_text.BLOCK == 0
    assert len(colours) == mask.width // rich_text.BLOCK
    assert {(0, 255, 0), (255, 255, 255), (255, 0, 0), (128, 128, 128)} <= set(colours)


def test_colour_changes_start_on_a_block_boundary_and_keep_a_gap():
    strip = _strip("[#00ff00]4m[/] [#ff0000]S2[/]")
    mask, colours = rich_text.pack_strip(strip, (255, 255, 255))
    first_red = colours.index((255, 0, 0))
    green_end = max(
        x for x in range(first_red * rich_text.BLOCK)
        if mask.crop((x, 0, x + 1, 16)).getbbox()
    )
    assert first_red * rich_text.BLOCK - green_end - 1 >= rich_text.MIN_GAP


def test_same_colour_text_keeps_its_spacing():
    strip = _strip("Breukelen Utrecht")
    mask, _ = rich_text.pack_strip(strip, (255, 255, 255))
    assert mask.crop((0, 0, strip.width, 16)).tobytes() == (
        strip.getchannel("A").point(lambda a: 255 if a else 0).tobytes()
    )


def test_wide_blocks_where_the_colour_allows():
    mask, colours = rich_text.pack_strip(_strip("Breukelen Utrecht"), (255, 255, 255))
    widths = [w for _, w, _ in rich_text._blocks(mask, colours)]
    assert widths.count(16) >= len(widths) - 1


def test_make_text_command_routes_markup_in_a_var_width_font_here():
    plan = text.make_text_command(
        "[#ff0000]Hoi[/] [mdi:train]", MICRO5, animation=1, char_height=16,
        svgs={"mdi:train": "x"},
    )
    data = plan.windows[0].data
    # Prefix (2) + frame header (13) + block count (1) + properties (13), then blocks.
    blocks = data[2 + 13 + 1 + 13:]
    assert blocks[0] in (0x00, 0x01)
    assert blocks[1:4] == bytes((255, 0, 0))


def test_plain_text_still_goes_through_pypixelcolor(monkeypatch):
    called = []
    monkeypatch.setattr(rich_text, "make_rich_text_plan", lambda *a, **k: called.append(1))
    text.make_text_command("plain", MICRO5, char_height=16)
    assert not called


def test_a_text_too_long_for_one_byte_of_blocks_is_refused():
    long_text = " [#ff0000]|[/] ".join(["[#00ff00]x[/]"] * 200)
    with pytest.raises(ValueError, match="too long"):
        text.make_text_command(long_text, MICRO5, char_height=16, svgs={})


def test_a_tall_character_does_not_move_the_rest_of_the_text():
    """Since render_rich_text grows a line for accents and umlauts, the strip
    must still put the baseline where pypixelcolor would."""
    plain = _strip("Hoi")
    tall = _strip("Hoi [#ff0000]É[/]")
    width = plain.getchannel("A").getbbox()[2]
    assert tall.crop((0, 0, width, 16)).getchannel("A").tobytes() == (
        plain.crop((0, 0, width, 16)).getchannel("A").tobytes()
    )
def test_an_antialiased_icon_stays_in_one_piece(monkeypatch):
    """resvg gives edge pixels slightly different colours; the icon must still
    count as one colour, or it would be torn apart at block boundaries."""
    def render(svg_markup, icon_size_px, color_hex="ffffff"):
        img = Image.new("RGBA", (icon_size_px, icon_size_px))
        for x in range(icon_size_px):
            for y in range(icon_size_px):
                img.putpixel((x, y), (255 - x, 187 - y, 23, 255 if (x + y) % 5 else 120))
        return img
    monkeypatch.setattr(composer, "render_mdi_icon", render)
    strip = _strip("[#ffbb17][mdi:train]Hoi[/]")
    mask, colours = rich_text.pack_strip(strip, (255, 255, 255))
    inked = [
        c for i, c in enumerate(colours)
        if mask.crop((i * rich_text.BLOCK, 0, (i + 1) * rich_text.BLOCK, 16)).getbbox()
    ]
    assert set(inked) == {(255, 187, 23)}
    assert mask.width == -(-strip.width // rich_text.BLOCK) * rich_text.BLOCK
