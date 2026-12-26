"""Compose an MDI icon, an image, and/or up to 4 text elements on one canvas.

Unlike send_mdi_icon (which centers one icon on the whole panel) or the
native send_text (device-rendered, no positioning control, whole-panel
only), this lets you place icons, an image, and several text labels
independently, each at its own top-left (x, y) position - then sends the
whole composed canvas as a single image (static PNG, or an animated GIF
if anything scrolls or blinks).

Native device-side text scrolling (pypixelcolor's send_text) is lighter
and faster, but it replaces the whole panel with one animated string -
it has no concept of a sub-region, and can't be combined with an icon or
other text. Scrolling/blinking within a composed layout is only
achievable by generating the frames ourselves, which is inherently
heavier to transfer - the single biggest lever to reduce transfer time
is scroll_step (fewer, bigger jumps = far fewer frames).
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import re

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from ..color import hex_to_rgb
from ..fonts import get_font_path
from .mdi_icon import fetch_mdi_svg, render_mdi_icon

_LOGGER = logging.getLogger(__name__)

# Smallest bundled bitmap font - use this when no explicit font is requested
DEFAULT_SMALL_FONT = "3x5-de"
DEFAULT_SMALL_FONT_SIZE = 6

# Up to 4 independent text elements per layout (same idea as "lines" on the panel)
MAX_TEXT_ELEMENTS = 4

# Up to 4 independent MDI icons per layout
MAX_ICON_ELEMENTS = 4

# Hard cap on generated frames, in case multiple independently-looping
# scroll/blink cycles have a combined length (LCM) that would otherwise be huge
MAX_ANIMATION_FRAMES = 240
# How long a back-and-forth (scroll_mode: bounce) text rests at each end
# before turning around.
BOUNCE_PAUSE_MS = 1000


def _lcm(a: int, b: int) -> int:
    """Least common multiple of two positive integers."""
    return a * b // math.gcd(a, b)


def _split_word_to_width(word: str, font_obj: ImageFont.FreeTypeFont, draw: ImageDraw.ImageDraw, max_width: int) -> list[str]:
    """Split a single space-free word into pieces that each fit max_width.

    Used as a fallback when a whole 'word' (e.g. a long digit string with
    no spaces) is wider than max_width on its own - breaks it character by
    character instead of letting it overflow.
    """
    pieces: list[str] = []
    current = ""
    for ch in word:
        candidate = current + ch
        width = draw.textbbox((0, 0), candidate, font=font_obj)[2]
        if width <= max_width or not current:
            current = candidate
        else:
            pieces.append(current)
            current = ch
    if current:
        pieces.append(current)
    return pieces


def _wrap_line(line: str, font_obj: ImageFont.FreeTypeFont, draw: ImageDraw.ImageDraw, max_width: int) -> list[str]:
    """Greedily word-wrap a single line to fit within max_width pixels.

    Args:
        line: A single line of text (no '\\n').
        font_obj: The font to measure with.
        draw: An ImageDraw instance used for measurement only.
        max_width: Maximum line width in pixels.

    Returns:
        List of wrapped sub-lines. A word wider than max_width even on its
        own (e.g. a long digit string with no spaces) is split character
        by character instead of overflowing. Note: word wrapping reflows
        text and does not preserve exact original spacing between words -
        if you need exact spacing (e.g. manual alignment via leading/
        trailing spaces), disable wrap.
    """
    words = line.split(" ")
    wrapped: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        width = draw.textbbox((0, 0), candidate, font=font_obj)[2]
        if width <= max_width:
            current = candidate
            continue

        if current:
            wrapped.append(current)
            current = ""

        word_width = draw.textbbox((0, 0), word, font=font_obj)[2]
        if word_width <= max_width:
            current = word
        else:
            pieces = _split_word_to_width(word, font_obj, draw, max_width)
            if pieces:
                wrapped.extend(pieces[:-1])
                current = pieces[-1]
    if current:
        wrapped.append(current)
    return wrapped


def render_text_element(
    text: str,
    font_size: float = DEFAULT_SMALL_FONT_SIZE,
    font_name: str | None = None,
    color_hex: str = "ffffff",
    max_width: int | None = None,
    line_spacing: int = 1,
    align: str = "left",
) -> Image.Image:
    """Render text sized to its own advance width/height (no fixed canvas).

    Explicit '\\n' in the text always forces a line break, regardless of
    max_width. If max_width is given, each resulting line is additionally
    word-wrapped to fit within it (e.g. to avoid running off the edge of
    the panel) - but wrapping reflows words and does not preserve exact
    spacing; leave max_width=None (wrap=False at the caller level) if you
    need leading/trailing/internal spaces preserved exactly as given (e.g.
    for manual alignment).

    Width is measured via the font's advance metrics, not the ink bounding
    box, so leading/trailing spaces contribute to the width instead of
    being invisibly cropped away.

    Args:
        text: Text to render. '\\n' forces a line break.
        font_size: Font size in pixels (can be fractional).
        font_name: Bundled font name (e.g. '3x5-de',
            'Lepidos', 'OpenSans-Light', 'WP7xn'), or None for the
            smallest bundled font.
        color_hex: Text color in hex, with or without '#'.
        max_width: If given, word-wrap each line to fit within this many
            pixels. None disables automatic wrapping (only '\\n' breaks lines).
        line_spacing: Extra vertical gap between lines, in pixels.
        align: Horizontal alignment of each line within the block's own
            width: 'left' (default), 'right', or 'center'. Only matters
            with multiple lines of different widths, or when the caller
            positions this block by an edge other than its left.

    Returns:
        RGBA PIL Image sized to the rendered (possibly multi-line) text.
    """
    # No explicit locations: that lets get_font_path use the prebuilt index
    # instead of walking the filesystem on the event loop.
    font_path = get_font_path(font_name or DEFAULT_SMALL_FONT)

    # Accept both a real newline character and a literal '\n' (two chars,
    # backslash + n) as a forced line break - the latter is what arrives
    # when someone types \n into a plain GUI text field (no YAML escape
    # processing happens there), rather than an actual newline.
    text = text.replace("\\n", "\n")

    if font_path is not None:
        font_obj = ImageFont.truetype(str(font_path), size=max(1, round(font_size)))
    else:
        _LOGGER.warning("Font '%s' not found, falling back to PIL default", font_name)
        font_obj = ImageFont.load_default()

    probe = Image.new("RGBA", (1, 1))
    probe_draw = ImageDraw.Draw(probe)

    # Explicit '\n' always breaks; max_width additionally wraps each of those lines
    raw_lines = text.split("\n")
    if max_width is not None:
        lines: list[str] = []
        for raw_line in raw_lines:
            lines.extend(_wrap_line(raw_line, font_obj, probe_draw, max_width) or [""])
    else:
        lines = raw_lines

    # Width via advance metrics (preserves leading/trailing spaces); height
    # via a uniform per-line box so blank/whitespace-only lines still take
    # up vertical space instead of collapsing to nothing.
    line_widths = [max(1, round(probe_draw.textlength(line, font=font_obj))) for line in lines]
    line_boxes = [probe_draw.textbbox((0, 0), line or " ", font=font_obj) for line in lines]
    line_heights = [max(1, box[3] - box[1]) for box in line_boxes]

    text_w = max(line_widths)
    text_h = sum(line_heights) + line_spacing * (len(lines) - 1)

    # Render onto a grayscale mask first, then threshold to pure black/white
    # (no gray edge pixels). FreeType antialiases outlines by default, which
    # blurs the crisp square edges a pixel-style font is supposed to have on
    # an LED matrix - thresholding removes that blur regardless of font size.
    mask_img = Image.new("L", (text_w, text_h), 0)
    mask_draw = ImageDraw.Draw(mask_img)

    y_offset = 0
    for line, box, height, width in zip(lines, line_boxes, line_heights, line_widths):
        if align == "right":
            x_offset = text_w - width
        elif align == "center":
            x_offset = (text_w - width) // 2
        else:
            x_offset = 0
        mask_draw.text((x_offset - box[0], y_offset - box[1]), line, font=font_obj, fill=255)
        y_offset += height + line_spacing

    mask_img = mask_img.point(lambda p: 255 if p >= 128 else 0)

    rgb = hex_to_rgb(color_hex)
    img = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
    solid = Image.new("RGBA", (text_w, text_h), rgb + (255,))
    img.paste(solid, (0, 0), mask=mask_img)

    return img


# Inline markup inside send_layout texts:
#   [#rrggbb]...[/]   colour the enclosed characters (tags nest)
#   [mdi:name]        an MDI icon, line height, in the colour active there
INLINE_TOKEN_RE = re.compile(
    r"\[#([0-9a-fA-F]{6})\]|(\[/\])|\[mdi:([a-z0-9][a-z0-9-]*)\]", re.IGNORECASE
)


# Alpha at or above which a pixel of an inline icon is drawn (fully); below
# it the pixel stays empty.
INLINE_ICON_ALPHA_THRESHOLD = 96


def has_inline_markup(text: str) -> bool:
    """Whether a layout text uses inline colour tags or inline MDI icons."""
    return bool(INLINE_TOKEN_RE.search(text or ""))


def inline_icon_names(text: str) -> list[str]:
    """The MDI icon names used inline in a layout text, as 'mdi:name'."""
    return [f"mdi:{m.group(3).lower()}" for m in INLINE_TOKEN_RE.finditer(text or "") if m.group(3)]


def _parse_inline_markup(line: str, default_color: str) -> list[tuple[str, str, str]]:
    """Split one line into ('text' | 'icon', value, colour_hex) runs."""
    runs: list[tuple[str, str, str]] = []
    stack = [default_color.lstrip("#").lower()]
    last = 0
    for match in INLINE_TOKEN_RE.finditer(line):
        if match.start() > last:
            runs.append(("text", line[last:match.start()], stack[-1]))
        color, close, icon = match.groups()
        if color is not None:
            stack.append(color.lower())
        elif close is not None:
            if len(stack) > 1:
                stack.pop()
        else:
            runs.append(("icon", f"mdi:{icon.lower()}", stack[-1]))
        last = match.end()
    if last < len(line):
        runs.append(("text", line[last:], stack[-1]))
    return runs


def _load_font(font_name: str | None, font_size: float):
    """The layout font object for a bundled font name and size."""
    font_path = get_font_path(font_name or DEFAULT_SMALL_FONT)
    if font_path is not None:
        return ImageFont.truetype(str(font_path), size=max(1, round(font_size)))
    _LOGGER.warning("Font '%s' not found, falling back to PIL default", font_name)
    return ImageFont.load_default()


def render_rich_text(
    text: str,
    font_size: float = DEFAULT_SMALL_FONT_SIZE,
    font_name: str | None = None,
    color_hex: str = "ffffff",
    svgs: dict[str, str] | None = None,
    line_spacing: int = 1,
    align: str = "left",
    font: ImageFont.FreeTypeFont | None = None,
) -> Image.Image:
    """Render text with inline colour tags and inline MDI icons.

    Like render_text_element, but every run of characters gets its own
    colour and [mdi:name] tokens become icons as tall as the line, drawn in
    the colour active at that point, with a one-pixel gap after them. Lines
    break only at '\\n' - text with inline markup is never word-wrapped.
    All lines share one height and baseline: that of 'Hg' in the font,
    extended where any character of the text reaches further up or down
    (umlauts, accents, brackets), so nothing is cut off. Icons are as tall
    as 'Hg'.
    A font object passed as ``font`` is used as is, instead of loading
    ``font_name`` at ``font_size``.
    """
    svgs = svgs or {}
    font_obj = font or _load_font(font_name, font_size)
    probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    ref_box = probe_draw.textbbox((0, 0), "Hg", font=font_obj)
    icon_px = max(1, ref_box[3] - ref_box[1])

    parsed = [
        _parse_inline_markup(line, color_hex)
        for line in text.replace("\\n", "\n").split("\n")
    ]

    # Vertical extent shared by all lines.
    top, bottom = ref_box[1], ref_box[1] + icon_px
    for runs in parsed:
        for kind, value, _color in runs:
            if kind == "text" and value.strip():
                box = probe_draw.textbbox((0, 0), value, font=font_obj)
                top, bottom = min(top, box[1]), max(bottom, box[3])
    line_h = bottom - top

    rendered_lines: list[Image.Image] = []
    for runs in parsed:
        # First pass: place every run and find how far its ink reaches.
        pieces: list[tuple[str, object, str, int]] = []
        x = 0
        ink_left = ink_right = 0
        for kind, value, color in runs:
            if kind == "icon":
                svg = svgs.get(value)
                if svg is None:
                    _LOGGER.warning("Inline icon %s could not be loaded; leaving it out", value)
                    continue
                try:
                    icon_img = render_mdi_icon(svg, icon_px, color)
                except Exception as err:  # noqa: BLE001 - one bad icon must not sink the layout
                    _LOGGER.warning("Inline icon %s could not be drawn: %s", value, err)
                    continue
                # Crisp pixels in exactly the run's colour, like the text: at
                # line height an icon is a handful of pixels, and its
                # antialiased edge would otherwise fade to near-black once
                # composed onto the frame, or come out in off shades of the
                # colour.
                solid = Image.new("RGBA", icon_img.size, hex_to_rgb(color) + (255,))
                solid.putalpha(icon_img.getchannel("A").point(
                    lambda a: 255 if a >= INLINE_ICON_ALPHA_THRESHOLD else 0
                ))
                pieces.append((kind, solid, color, x))
                ink_right = max(ink_right, x + icon_px)
                x += icon_px + 1
                continue
            if value.strip():
                box = probe_draw.textbbox((0, 0), value, font=font_obj)
                # Like render_text_element, a line starts at its first ink
                # rather than at the font's side bearing.
                if not pieces:
                    x = -box[0]
                ink_left = min(ink_left, x + box[0])
                ink_right = max(ink_right, x + box[2])
            pieces.append((kind, value, color, x))
            x += max(1, round(probe_draw.textlength(value, font=font_obj)))

        # Second pass: draw on one canvas, so a character reaching into its
        # neighbour's space is not cut at the run boundary.
        shift = -ink_left
        line_w = max(1, x + shift, ink_right + shift)
        line_img = Image.new("RGBA", (line_w, line_h), (0, 0, 0, 0))
        for kind, value, color, px in pieces:
            if kind == "icon":
                line_img.alpha_composite(value, (px + shift, ref_box[1] - top))
                continue
            mask = Image.new("L", (line_w, line_h), 0)
            ImageDraw.Draw(mask).text((px + shift, -top), value, font=font_obj, fill=255)
            mask = mask.point(lambda p: 255 if p >= 128 else 0)
            solid = Image.new("RGBA", (line_w, line_h), hex_to_rgb(color) + (255,))
            line_img.paste(solid, (0, 0), mask=mask)
        rendered_lines.append(line_img)

    text_w = max(img.width for img in rendered_lines)
    text_h = line_h * len(rendered_lines) + line_spacing * (len(rendered_lines) - 1)
    img = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
    y = 0
    for line_img in rendered_lines:
        if align == "right":
            lx = text_w - line_img.width
        elif align == "center":
            lx = (text_w - line_img.width) // 2
        else:
            lx = 0
        img.alpha_composite(line_img, (lx, y))
        y += line_h + line_spacing
    return img


def _build_base_canvas(
    canvas_width: int,
    canvas_height: int,
    svgs: dict[str, str],
    bg_color_hex: str,
    icons: list[dict] | None = None,
    image_bytes: bytes | None = None,
    image_x: int = 0,
    image_y: int = 0,
    image_width: int | None = None,
    image_height: int | None = None,
) -> tuple[Image.Image, list[dict]]:
    """Build the background+non-blinking-icons+image canvas.

    Returns (canvas, blinking_icons) - blinking icons are rendered here
    (so they're only fetched/rasterized once) but not pasted onto the
    canvas, since they need to be drawn per-frame in the animation loop.

    Blocking (rasterizes and pastes); call it off the event loop.

    Args:
        svgs: MDI icon markup by icon name, fetched beforehand.
        icons: List of up to MAX_ICON_ELEMENTS dicts, each with: icon
            (required, MDI name), x, y, size, color_hex, blink,
            blink_interval_ms (all optional besides icon). Extra items
            beyond the limit are ignored (with a warning).
    """
    bg_rgb = hex_to_rgb(bg_color_hex)
    canvas = Image.new("RGB", (canvas_width, canvas_height), bg_rgb)

    icons = [i for i in (icons or []) if i.get("icon")]
    if len(icons) > MAX_ICON_ELEMENTS:
        _LOGGER.warning(
            "%d icons given, only the first %d are used", len(icons), MAX_ICON_ELEMENTS,
        )
        icons = icons[:MAX_ICON_ELEMENTS]

    blinking_icons = []
    for item in icons:
        x = int(item.get("x", 0))
        y = int(item.get("y", 0))
        size_px = item.get("size") or min(canvas_width, canvas_height)
        color_hex = item.get("color_hex", "ffffff")
        svg_markup = svgs[item["icon"]]
        icon_img = render_mdi_icon(svg_markup, size_px, color_hex)

        if item.get("blink"):
            blinking_icons.append({
                "x": x, "y": y, "img": icon_img,
                "blink_interval_ms": int(item.get("blink_interval_ms", 500)),
            })
        else:
            canvas.paste(icon_img, (x, y), mask=icon_img)

    if image_bytes is not None:
        img = Image.open(io.BytesIO(image_bytes))
        if getattr(img, "is_animated", False):
            img.seek(0)  # static insertion: first frame only
        img = img.convert("RGBA")
        if image_width or image_height:
            target_w = image_width or img.width
            target_h = image_height or img.height
            img = img.resize((target_w, target_h))
        canvas.paste(img, (image_x, image_y), mask=img)

    return canvas, blinking_icons


def _prepare_text_item(
    canvas_width: int,
    item: dict,
    scroll_step: int,
    scroll_gap: int,
    svgs: dict[str, str] | None = None,
) -> dict:
    """Render one text item and decide whether it needs to scroll.

    `x` is the anchor point according to `align`: for 'left' (default) it's
    the text block's left edge, for 'right' its right edge, for 'center'
    its horizontal center - in all cases `x` is where that reference point
    of the (possibly multi-line) text block ends up on the canvas.
    Scrolling text always anchors its left edge at `x` and moves rightward
    through the available space, regardless of `align` (a moving block has
    no fixed edge to anchor by the time it's mid-scroll).

    Args:
        canvas_width: Device width, used to compute available space for
            wrapping/scrolling.
        item: Dict with keys 'text' (required), 'x', 'y', 'size', 'font',
            'color_hex', 'wrap', 'scroll', 'scroll_mode', 'line_spacing',
            'align', 'blink', 'blink_interval_ms' (all optional).
            scroll_mode is 'loop' (default: the text runs through and
            wraps around) or 'bounce' (the text slides to its end, rests,
            and slides back).
        scroll_step: Pixels moved per animation frame (shared by all
            scrolling items, so their loops can be kept in sync).
        scroll_gap: Blank pixels between loop passes (shared).
        svgs: MDI icon markup by 'mdi:name', for inline [mdi:name] icons.

    Text holding inline markup ([#rrggbb]...[/] colour tags or
    [mdi:name] icons) goes through render_rich_text and is not
    word-wrapped.

    Returns:
        A prepared dict ready for static pasting or frame-by-frame scrolling.
    """
    x = int(item.get("x", 0))
    y = int(item.get("y", 0))
    size = item.get("size", DEFAULT_SMALL_FONT_SIZE)
    font = item.get("font")
    color_hex = item.get("color_hex", "ffffff")
    wrap = item.get("wrap", True)
    scroll = item.get("scroll", False)
    scroll_mode = item.get("scroll_mode", "loop")
    line_spacing = int(item.get("line_spacing", 1))
    align = item.get("align", "left")
    blink = bool(item.get("blink", False))
    blink_interval_ms = int(item.get("blink_interval_ms", 500))

    # Scrolling always measures available space to the right of x (its
    # fixed left-anchor while moving); wrapping/static content measures
    # available space per the chosen anchor instead.
    scroll_avail = max(1, canvas_width - x)
    if align == "right":
        wrap_avail = max(1, x)
    elif align == "center":
        wrap_avail = max(1, 2 * min(x, canvas_width - x))
    else:
        wrap_avail = scroll_avail

    rich = has_inline_markup(item["text"])
    if rich:
        natural_img = render_rich_text(
            item["text"], size, font, color_hex, svgs=svgs,
            line_spacing=line_spacing, align=align,
        )
    else:
        natural_img = render_text_element(
            item["text"], size, font, color_hex, max_width=None,
            line_spacing=line_spacing, align=align,
        )

    if scroll and scroll_mode == "bounce" and natural_img.width > scroll_avail:
        # Back and forth: slide until the text's right edge reaches the end
        # of the available space, rest, slide back. The cycle length (and
        # the rest at each end) is settled in _render_layout_media, so every
        # bouncing text turns around at the same moment.
        overflow = natural_img.width - scroll_avail
        return {
            "mode": "bounce", "x": x, "y": y, "avail": scroll_avail,
            "img": natural_img, "overflow": overflow,
            "moves": max(1, math.ceil(overflow / max(1, scroll_step))),
            "h": natural_img.height, "blink": blink,
            "blink_interval_ms": blink_interval_ms,
        }

    if scroll and natural_img.width > scroll_avail:
        strip_w = natural_img.width + scroll_gap
        strip = Image.new("RGBA", (strip_w * 2, natural_img.height), (0, 0, 0, 0))
        strip.paste(natural_img, (0, 0), mask=natural_img)
        strip.paste(natural_img, (strip_w, 0), mask=natural_img)
        # Rounded up: the last step of a pass is shorter if the strip is no
        # multiple of the step, so every pass starts at offset 0 again.
        n_steps = max(1, math.ceil(strip_w / max(1, scroll_step)))
        return {
            "mode": "scroll", "x": x, "y": y, "avail": scroll_avail,
            "strip": strip, "strip_w": strip_w, "n_steps": n_steps,
            "h": natural_img.height, "blink": blink,
            "blink_interval_ms": blink_interval_ms,
        }

    if rich:
        static_img = natural_img
    else:
        static_img = render_text_element(
            item["text"], size, font, color_hex,
            max_width=(wrap_avail if wrap else None), line_spacing=line_spacing, align=align,
        )

    if align == "right":
        paste_x = x - static_img.width
    elif align == "center":
        paste_x = x - static_img.width // 2
    else:
        paste_x = x

    return {
        "mode": "static", "x": paste_x, "y": y, "img": static_img,
        "blink": blink, "blink_interval_ms": blink_interval_ms,
    }


def _blink_cycle_frames(blink_interval_ms: int, frame_ms: int) -> int:
    """Frames for one full on+off blink cycle, at the shared frame cadence."""
    frames_per_state = max(1, round(blink_interval_ms / max(1, frame_ms)))
    return 2 * frames_per_state


def _is_blink_visible(k: int, blink_interval_ms: int, frame_ms: int) -> bool:
    """Whether a blinking item is in its 'on' state at frame k."""
    frames_per_state = max(1, round(blink_interval_ms / max(1, frame_ms)))
    return (k // frames_per_state) % 2 == 0


def _bounce_offset(k: int, item: dict, scroll_step: int) -> int:
    """Horizontal crop offset of a bouncing text at frame k.

    One cycle of item["n_steps"] frames: rest at the start, slide to the
    end, rest at the end, slide back. The rests last item["hold"] frames
    plus the frame on which the text arrives.
    """
    t = k % item["n_steps"]
    half = item["n_steps"] // 2
    if t < half:
        pos = max(0, t - item["hold"] + 1)
    else:
        pos = max(0, item["moves"] - max(0, t - half - item["hold"] + 1))
    return min(item["overflow"], pos * scroll_step)


def _fit_bounce_items(items: list[dict], scroll_step: int, scroll_frame_ms: int) -> int:
    """Settle the shared bounce cycle; returns its length in frames.

    The cycle has to fit into MAX_ANIMATION_FRAMES, otherwise the animation
    would jump back mid-travel. A text too long for that moves in bigger
    steps than scroll_step. Sets 'step' and 'moves' on every item.
    """
    max_half = MAX_ANIMATION_FRAMES // 2
    hold = min(max_half - 1, max(1, round(BOUNCE_PAUSE_MS / max(1, scroll_frame_ms))))
    max_moves = max_half - hold
    for item in items:
        item["step"] = max(1, scroll_step)
        if item["moves"] > max_moves:
            item["step"] = math.ceil(item["overflow"] / max_moves)
            item["moves"] = math.ceil(item["overflow"] / item["step"])
            _LOGGER.warning(
                "Bouncing text is too long for %d frames; moving it %d pixels per frame",
                MAX_ANIMATION_FRAMES, item["step"],
            )
    return 2 * (max(item["moves"] for item in items) + hold)


def _bounce_frame(k: int, total_frames: int, cycle: int, item: dict) -> int:
    """Crop offset of a bouncing text at frame k of the whole animation.

    The animation holds a whole number of back-and-forth passes, so it
    always ends where it starts. If its length is no multiple of the shared
    cycle, the passes are stretched evenly by resting longer.
    """
    passes = max(1, total_frames // cycle)
    index = k * passes // total_frames
    start = -(-index * total_frames // passes)
    end = -(-(index + 1) * total_frames // passes)
    length = end - start
    stretched = {**item, "n_steps": length, "hold": length // 2 - item["moves"]}
    return _bounce_offset(k - start, stretched, item["step"])


async def build_layout_media(
    canvas_width: int,
    canvas_height: int,
    session: aiohttp.ClientSession,
    bg_color_hex: str = "000000",
    icons: list[dict] | None = None,
    image_bytes: bytes | None = None,
    image_x: int = 0,
    image_y: int = 0,
    image_width: int | None = None,
    image_height: int | None = None,
    texts: list[dict] | None = None,
    scroll_step: int = 2,
    scroll_frame_ms: int = 80,
    scroll_gap: int = 16,
    scroll_pause_ms: int = 0,
) -> tuple[bytes, str]:
    """Compose the layout picture; arguments as for _render_layout_media.

    Only the icon download happens on the event loop. Everything else --
    opening fonts, rendering text, rasterizing icons, building the frames --
    is blocking work and runs in a worker thread.

    Args:
        session: aiohttp session for fetching MDI icons (if any).
    """
    wanted = [i for i in (icons or []) if i.get("icon")][:MAX_ICON_ELEMENTS]
    svgs: dict[str, str] = {}
    for item in wanted:
        name = item["icon"]
        if name not in svgs:
            svgs[name] = await fetch_mdi_svg(name, session)
    for text_item in texts or []:
        for name in inline_icon_names(text_item.get("text", "")):
            if name in svgs:
                continue
            try:
                svgs[name] = await fetch_mdi_svg(name, session)
            except ValueError as err:
                # A typo in one inline icon should not cost the whole layout.
                _LOGGER.warning("Inline icon %s skipped: %s", name, err)

    return await asyncio.to_thread(
        _render_layout_media,
        canvas_width, canvas_height, svgs, bg_color_hex,
        icons, image_bytes, image_x, image_y, image_width, image_height,
        texts, scroll_step, scroll_frame_ms, scroll_gap, scroll_pause_ms,
    )


def _render_layout_media(
    canvas_width: int,
    canvas_height: int,
    svgs: dict[str, str],
    bg_color_hex: str = "000000",
    icons: list[dict] | None = None,
    image_bytes: bytes | None = None,
    image_x: int = 0,
    image_y: int = 0,
    image_width: int | None = None,
    image_height: int | None = None,
    texts: list[dict] | None = None,
    scroll_step: int = 2,
    scroll_frame_ms: int = 80,
    scroll_gap: int = 16,
    scroll_pause_ms: int = 0,
) -> tuple[bytes, str]:
    """Compose up to 4 MDI icons, a static image/GIF-first-frame, and up to 4 texts.

    Returns a static PNG unless at least one element scrolls (text only)
    or blinks (text or icons) - in which case a looping animated GIF is
    built, with every scrolling/blinking element's cycle kept in sync via
    the least common multiple of their individual cycle lengths (in
    frames, at the shared scroll_frame_ms cadence), capped at
    MAX_ANIMATION_FRAMES to avoid runaway frame counts on awkward
    combinations.

    Args:
        canvas_width: Device width in pixels.
        canvas_height: Device height in pixels.
        svgs: MDI icon markup by icon name, fetched beforehand.
        bg_color_hex: Canvas background color, hex without '#'.
        icons: List of up to MAX_ICON_ELEMENTS dicts, each with: icon
            (required, MDI name with or without 'mdi:'), x, y, size,
            color_hex, blink, blink_interval_ms (all optional besides
            icon; size defaults to the canvas's smaller dimension,
            color_hex to 'ffffff'). Extra items beyond the limit are
            ignored (with a warning). Icons never scroll.
        image_bytes: Raw bytes of an image/GIF file to insert (only its
            first frame, if animated) at (image_x, image_y). None to skip.
        image_x: Image top-left X position in pixels.
        image_y: Image top-left Y position in pixels.
        image_width: If given, resize the image to this width.
        image_height: If given, resize the image to this height.
        texts: List of up to MAX_TEXT_ELEMENTS dicts, each with:
            text (required), x, y, size, font, color_hex, wrap, scroll,
            scroll_mode ('loop'/'bounce'), line_spacing, align
            ('left'/'right'/'center'), blink, blink_interval_ms (all
            optional). The text itself may hold inline [#rrggbb]...[/]
            colour tags and [mdi:name] icons. Extra items beyond the
            limit are ignored (with a warning).
        scroll_step: Pixels moved per animation frame, shared by every
            scrolling text (keeps them moving at the same rate so their
            loops can be synchronized). This is the single biggest lever
            for reducing transfer time - a bigger step means far fewer
            frames for the same text.
        scroll_frame_ms: Duration of each animation frame, in ms. Also
            the timing unit blink_interval_ms is measured against.
        scroll_gap: Blank pixels between loop passes, shared by every
            scrolling text.
        scroll_pause_ms: How long looping text rests at its starting
            position at the start of each pass. Several looping texts rest
            only when all of them are there together.

    Returns:
        Tuple of (encoded bytes, ".png" or ".gif").
    """
    base_canvas, blinking_icons = _build_base_canvas(
        canvas_width, canvas_height, svgs, bg_color_hex,
        icons, image_bytes, image_x, image_y, image_width, image_height,
    )

    texts = [t for t in (texts or []) if t.get("text")]
    if len(texts) > MAX_TEXT_ELEMENTS:
        _LOGGER.warning(
            "%d text elements given, only the first %d are used", len(texts), MAX_TEXT_ELEMENTS,
        )
        texts = texts[:MAX_TEXT_ELEMENTS]

    prepared = [
        _prepare_text_item(canvas_width, item, scroll_step, scroll_gap, svgs)
        for item in texts
    ]

    # Bouncing texts share one cycle, sized for the one with the furthest
    # to travel, so they all turn around together and the GIF loops cleanly.
    # Shorter travellers simply rest a little longer at each end.
    bouncing = [p for p in prepared if p["mode"] == "bounce"]
    bounce_cycle = 0
    if bouncing:
        bounce_cycle = _fit_bounce_items(bouncing, scroll_step, scroll_frame_ms)
        for p in bouncing:
            p["n_steps"] = bounce_cycle

    scrolling = [p for p in prepared if p["mode"] in ("scroll", "bounce")]
    any_blink_text = any(p["blink"] for p in prepared)
    needs_animation = bool(scrolling) or any_blink_text or bool(blinking_icons)

    if not needs_animation:
        canvas = base_canvas.copy()
        for item in prepared:
            canvas.paste(item["img"], (item["x"], item["y"]), mask=item["img"])
        buf = io.BytesIO()
        canvas.save(buf, format="PNG")
        return buf.getvalue(), ".png"

    total_frames = 1
    for item in scrolling:
        total_frames = _lcm(total_frames, item["n_steps"])
    for item in prepared:
        if item["blink"]:
            total_frames = _lcm(total_frames, _blink_cycle_frames(item["blink_interval_ms"], scroll_frame_ms))
    for item in blinking_icons:
        total_frames = _lcm(total_frames, _blink_cycle_frames(item["blink_interval_ms"], scroll_frame_ms))

    if total_frames > MAX_ANIMATION_FRAMES:
        _LOGGER.warning(
            "Combined animation loop would need %d frames to realign perfectly; "
            "capping at %d (loops may not perfectly resync at the GIF's own loop point)",
            total_frames, MAX_ANIMATION_FRAMES,
        )
        total_frames = MAX_ANIMATION_FRAMES
        if bouncing:
            # Rather end on a full pass of the longest looping text, if that
            # leaves room for at least one back-and-forth.
            longest_loop = max(
                (p["n_steps"] for p in prepared if p["mode"] == "scroll"), default=0,
            )
            if longest_loop:
                whole = MAX_ANIMATION_FRAMES // longest_loop * longest_loop
                if whole >= bounce_cycle:
                    total_frames = whole

    looping = [p for p in prepared if p["mode"] == "scroll"]
    frames = []
    frame_durations: list[int] = []
    for k in range(total_frames):
        frame = base_canvas.copy()
        # All looping texts are at their starting position: the frame to rest
        # on. Anything blinking is shown meanwhile, so that the rest never
        # holds a blank where the text should be.
        resting = bool(scroll_pause_ms and looping) and all(
            k % p["n_steps"] == 0 for p in looping
        )
        frame_durations.append(scroll_frame_ms + (scroll_pause_ms if resting else 0))

        for item in blinking_icons:
            if resting or _is_blink_visible(k, item["blink_interval_ms"], scroll_frame_ms):
                frame.paste(item["img"], (item["x"], item["y"]), mask=item["img"])

        for item in prepared:
            if item["blink"] and not resting and not _is_blink_visible(
                k, item["blink_interval_ms"], scroll_frame_ms
            ):
                continue
            if item["mode"] == "static":
                frame.paste(item["img"], (item["x"], item["y"]), mask=item["img"])
            elif item["mode"] == "bounce":
                offset = _bounce_frame(k, total_frames, bounce_cycle, item)
                window = item["img"].crop((offset, 0, offset + item["avail"], item["h"]))
                frame.paste(window, (item["x"], item["y"]), mask=window)
            else:
                offset = (k % item["n_steps"]) * scroll_step
                window = item["strip"].crop((offset, 0, offset + item["avail"], item["h"]))
                frame.paste(window, (item["x"], item["y"]), mask=window)
        frames.append(frame)

    # Merge consecutive identical frames (common during the blank gap between
    # loop passes) into one longer-duration frame instead of repeating
    # identical image data - shrinks the transferred payload with no visual
    # difference. Note: for a single long scrolling text with a wide
    # available width, this typically finds nothing to merge - scroll_step
    # remains the main lever for reducing size in that case.
    merged_frames: list[Image.Image] = []
    durations: list[int] = []
    for frame, duration in zip(frames, frame_durations):
        if merged_frames and list(frame.getdata()) == list(merged_frames[-1].getdata()):
            durations[-1] += duration
        else:
            merged_frames.append(frame)
            durations.append(duration)

    quantized = [
        f.convert("RGB").quantize(colors=32, method=Image.Quantize.MEDIANCUT)
        for f in merged_frames
    ]

    buf = io.BytesIO()
    quantized[0].save(
        buf, format="GIF", save_all=True, append_images=quantized[1:],
        duration=durations, loop=0, disposal=2, optimize=True,
    )
    return buf.getvalue(), ".gif"
