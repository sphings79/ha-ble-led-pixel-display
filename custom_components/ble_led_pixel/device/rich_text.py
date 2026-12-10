"""Inline colour tags and MDI icons for send_text, scrolled by the panel itself.

The panel's text mode does not receive characters: it receives a row of
one-colour bitmap blocks, 8 or 16 pixels wide and one text row high, and
scrolls that row on its own. pypixelcolor renders a font into those blocks,
but for variable-width fonts it cuts the rendered text into 8-pixel blocks
without regard to colour, so it drops colour tags for those fonts, and it
has no MDI icons at all.

This module renders the text here instead, with composer.render_rich_text
(the same renderer as send_layout), and cuts it into blocks so that each
block holds one colour. Where the colour changes, the blank gap between the
two runs is stretched or shrunk by a few pixels so that the new colour
starts on a block boundary. The result is a text upload of a few hundred
bytes to a couple of kilobytes, where the same text as a scrolling
send_layout animation is tens of kilobytes; the panel then scrolls it
smoothly at its own speed setting.
"""
from __future__ import annotations

import logging
from typing import Optional

from PIL import Image, ImageFont

from .composer import _parse_inline_markup, render_rich_text

try:
    from pypixelcolor.commands.send_text import (
        build_text_properties,
        build_text_send_plan,
    )
    from pypixelcolor.commands.send_text.encoding import (
        _logic_reverse_bits_order_bytes,
        encode_character_block,
    )
    from pypixelcolor.commands.send_text.image_processing import encode_char_img
    from pypixelcolor.lib.transport.send_plan import SendPlan
except ImportError:  # pragma: no cover - pypixelcolor is a requirement
    build_text_properties = None
    SendPlan = None

_LOGGER = logging.getLogger(__name__)

BLOCK = 8          # narrow block width; wide blocks are two of these
MAX_BLOCKS = 255   # the block count is sent as one byte
MIN_GAP = 2        # never squeeze two colours closer than this
# Effect codes that scroll sideways; right-to-left text is sent reversed.
SCROLL_RIGHT = 2


def _column_colours(img: Image.Image) -> list[tuple[int, int, int] | None]:
    """The colour of each column of an RGBA strip, None for an empty one.

    A column holding two colours (glyphs of neighbouring runs that touch)
    gets the one with the most pixels.
    """
    px = img.load()
    cols: list[tuple[int, int, int] | None] = []
    for x in range(img.width):
        counts: dict[tuple[int, int, int], int] = {}
        for y in range(img.height):
            r, g, b, a = px[x, y]
            if a:
                counts[(r, g, b)] = counts.get((r, g, b), 0) + 1
        cols.append(max(counts, key=counts.get) if counts else None)
    return cols


def _segments(cols: list) -> list[tuple[int, int, tuple[int, int, int]]]:
    """Runs of one colour as (first column, end column, colour).

    A run spans from its first to its last coloured column; the blank
    columns between runs of different colours are the gaps that may be
    resized.
    """
    segs: list[list] = []
    for x, colour in enumerate(cols):
        if colour is None:
            continue
        if segs and segs[-1][2] == colour:
            segs[-1][1] = x + 1
        else:
            segs.append([x, x + 1, colour])
    return [tuple(s) for s in segs]


def _aligned_start(prev_end: int, wanted_gap: int) -> int:
    """Where to start a new colour after one that ends at prev_end.

    The start must be a block boundary at least MIN_GAP (or the original
    gap, if that was smaller) past prev_end; of those, the one closest to
    the original gap wins, the narrower on a tie.
    """
    min_gap = min(MIN_GAP, wanted_gap)
    first = -(-(prev_end + min_gap) // BLOCK) * BLOCK
    target = prev_end + wanted_gap
    best = first
    candidate = first
    while candidate <= target + BLOCK:
        if abs(candidate - target) < abs(best - target):
            best = candidate
        candidate += BLOCK
    return best


def pack_strip(strip: Image.Image, default_rgb: tuple[int, int, int]):
    """Lay an RGBA strip out so that every 8-pixel block has one colour.

    Returns (mask, block_colours): a black/white 'L' image of the re-spaced
    text, its width a multiple of 8, and the colour of each 8-pixel block.
    """
    cols = _column_colours(strip)
    segs = _segments(cols)
    alpha = strip.getchannel("A").point(lambda a: 255 if a else 0)

    placed: list[tuple[int, tuple[int, int], tuple[int, int, int]]] = []
    prev_end = None
    src_prev_end = 0
    prev_colour = None
    for start, end, colour in segs:
        if prev_end is None:
            dest = start  # keep any leading blank columns
        else:
            gap = start - src_prev_end
            if colour == prev_colour:
                dest = prev_end + gap
            else:
                dest = _aligned_start(prev_end, gap)
        placed.append((dest, (start, end), colour))
        prev_end = dest + (end - start)
        src_prev_end = end
        prev_colour = colour

    trailing = (strip.width - segs[-1][1]) if segs else strip.width
    width = (prev_end or 0) + trailing
    width = max(BLOCK, -(-width // BLOCK) * BLOCK)

    mask = Image.new("L", (width, strip.height), 0)
    block_colours: list[tuple[int, int, int] | None] = [None] * (width // BLOCK)
    for dest, (start, end), colour in placed:
        mask.paste(alpha.crop((start, 0, end, strip.height)), (dest, 0))
        for x in range(dest, dest + end - start):
            if cols[start + x - dest] is not None:
                block_colours[x // BLOCK] = colour

    return mask, [c or default_rgb for c in block_colours]


def _blocks(mask: Image.Image, colours: list[tuple[int, int, int]]):
    """(x, width, colour) for 16-pixel blocks where two same-colour (or
    blank) 8-pixel blocks sit side by side, 8-pixel blocks elsewhere."""
    blank = [
        mask.crop((i * BLOCK, 0, (i + 1) * BLOCK, mask.height)).getbbox() is None
        for i in range(len(colours))
    ]
    out = []
    i = 0
    while i < len(colours):
        if i + 1 < len(colours) and (
            colours[i] == colours[i + 1] or blank[i] or blank[i + 1]
        ):
            colour = colours[i + 1] if blank[i] else colours[i]
            out.append((i * BLOCK, 2 * BLOCK, colour))
            i += 2
        else:
            out.append((i * BLOCK, BLOCK, colours[i]))
            i += 1
    return out


def render_rich_strip(
    text: str,
    font_path: str,
    font_size: int,
    offset: tuple[int, int],
    char_height: int,
    color_hex: str,
    svgs: dict[str, str],
) -> Image.Image:
    """The text as one RGBA row, char_height tall, placed as pypixelcolor
    would place the same font (drawn at ``offset`` on the row)."""
    font = ImageFont.truetype(font_path, size=max(1, int(font_size)))
    flat = text.replace("\n", " ").replace("\\n", " ")
    line = render_rich_text(flat, font_size, None, color_hex, svgs, font=font)
    # render_rich_text starts the line at the top of 'Hg', or higher where a
    # character of the text reaches further up (umlauts, accents, brackets);
    # pypixelcolor draws the font at ``offset`` on a char_height row. Paste
    # the line where that top falls on the row (paste, unlike
    # alpha_composite, takes a negative position).
    line_top = font.getbbox("Hg")[1]
    for kind, value, _color in _parse_inline_markup(flat, color_hex):
        if kind == "text" and value.strip():
            line_top = min(line_top, font.getbbox(value)[1])
    top = offset[1] + line_top
    row = Image.new("RGBA", (line.width, char_height), (0, 0, 0, 0))
    row.paste(line, (0, top), line)
    return row


def make_rich_text_plan(
    text: str,
    font_config,
    color: str,
    bg_color: Optional[str],
    animation: int,
    speed: int,
    rainbow_mode: int,
    save_slot: int,
    char_height: int,
    svgs: dict[str, str],
) -> "SendPlan":
    """A pypixelcolor text SendPlan for text with inline markup.

    Blocking (renders the text); call it from an executor.

    Raises:
        ValueError: if the text needs more than 255 blocks.
    """
    if build_text_properties is None:
        raise ImportError("pypixelcolor library is not installed")
    default_rgb = tuple(bytes.fromhex(color.lstrip("#")))
    strip = render_rich_strip(
        text, font_config.path, font_config.font_size or char_height,
        tuple(font_config.offset), char_height, color, svgs,
    )
    mask, colours = pack_strip(strip, default_rgb)
    blocks = _blocks(mask, colours)
    if animation == SCROLL_RIGHT:
        blocks.reverse()
    if len(blocks) > MAX_BLOCKS:
        raise ValueError(
            f"Text is too long for the panel's text mode ({len(blocks)} blocks, "
            f"at most {MAX_BLOCKS})"
        )

    payload = bytearray()
    for x, width, colour in blocks:
        tile = mask.crop((x, 0, x + width, char_height))
        char_bytes = _logic_reverse_bits_order_bytes(encode_char_img(tile))
        payload += encode_character_block(
            char_bytes, char_height, bytes(colour), char_width=width
        )

    properties = build_text_properties(
        animation, speed, rainbow_mode, bytes(default_rgb),
        bytes.fromhex(bg_color.lstrip("#")) if bg_color else None,
    )
    data = bytes([len(blocks)]) + properties + bytes(payload)
    _LOGGER.debug(
        "Rich text: %d px wide, %d blocks, %d bytes", mask.width, len(blocks), len(data)
    )
    return build_text_send_plan(data, save_slot=int(save_slot))
