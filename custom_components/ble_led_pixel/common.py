"""Common utilities for BLE LED Pixel Display integration."""
from __future__ import annotations

import logging
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
from homeassistant.helpers import entity_registry as er
from .fonts import resolve_font_for_library
from .const import (
    DEFAULT_TEXT_EFFECT,
    DEFAULT_TEXT_GRADIENT,
    DOMAIN,
    MODE_CLOCK,
    MODE_TEXT,
    MODE_TEXT_IMAGE,
    TEXT_EFFECTS,
    text_effects,
    TEXT_GRADIENTS,
    text_size_from_font_size,
)
from .exceptions import BleLedPixelConnectionError

_LOGGER = logging.getLogger(__name__)

# Last line spacing warned about, per panel. Text mode refreshes as often
# as an automation writes to it, so the warning is emitted when the value
# changes rather than on every update.
_LINE_SPACING_NOTED: dict[str, int] = {}


def _failure_level(api=None, err: Exception | None = None) -> int:
    """How loudly to report a display update that did not work.

    A panel that is out of reach is already reported by the Bluetooth client,
    so the updates that fail because of it are debug output.
    """
    unreachable = isinstance(err, BleLedPixelConnectionError) or (
        api is not None and not api.is_connected
    )
    return logging.DEBUG if unreachable else logging.ERROR


def rgb_to_hex(r: int, g: int, b: int) -> str:
    """Convert RGB tuple to hex color string."""
    return f"{r:02x}{g:02x}{b:02x}"


def get_color_from_light_entity(hass: HomeAssistant, address: str, entity_suffix: str, default: str | None = None) -> str | None:
    """Get hex color from a light entity.

    Args:
        hass: Home Assistant instance
        address: Device address
        entity_suffix: Entity suffix (e.g., 'text_color', 'background_color')
        default: Default color if entity not found or off (None means no color/transparent)

    Returns:
        Hex color string (e.g., 'ffffff') or None if light is off/not found
    """
    entity_id = get_entity_id_by_unique_id(hass, address, entity_suffix, "light")
    state = hass.states.get(entity_id) if entity_id else None

    if not state:
        return default

    # If light is off, return black
    if state.state == "off":
        return "000000"

    if state.attributes.get("rgb_color"):
        r, g, b = state.attributes["rgb_color"]
        # Apply brightness
        brightness = state.attributes.get("brightness", 255)
        factor = brightness / 255.0
        return rgb_to_hex(int(r * factor), int(g * factor), int(b * factor))

    return default


def get_entity_id_by_unique_id(hass: HomeAssistant, address: str, entity_suffix: str, platform: str = None) -> str | None:
    """Get entity_id from unique_id using the entity registry.

    Args:
        hass: Home Assistant instance
        address: Device address (e.g., '5c1592bd')
        entity_suffix: Entity suffix (e.g., 'text_color', 'background_color', 'mode_select')
        platform: Optional platform filter (e.g., 'light', 'select', 'switch')

    Returns:
        Entity ID if found, None otherwise
    """
    registry = er.async_get(hass)
    unique_id = f"{address}_{entity_suffix}"

    # Look up entity by unique_id
    for entity_id, entry in registry.entities.items():
        if entry.unique_id == unique_id and entry.platform == DOMAIN:
            # If platform specified, verify it matches
            if platform and not entity_id.startswith(f"{platform}."):
                continue
            return entity_id

    return None


async def resolve_template_variables(hass: HomeAssistant, text: str) -> str:
    """Resolve Home Assistant template variables in text.
    
    Supports all Jinja2 patterns:
        {{ states('sensor.temperature') }}
        {% if condition %}text{% endif %}
        {# comments #}
    
    Args:
        hass: Home Assistant instance
        text: Text containing template variables
        
    Returns:
        Text with variables resolved
    """
    if not text or not any(pattern in text for pattern in ['{%', '{{', '{#']):
        return text
    
    try:
        template = Template(text, hass)
        result = template.async_render()
        return str(result)
    except Exception as e:
        _LOGGER.warning("Template error in '%s': %s", text, e)
        return text


# The restore is tried again once when it fails: right after a restart the
# panel is often reachable but does not acknowledge its first transfer.
RESTORE_ATTEMPTS = 2
RESTORE_RETRY_DELAY = 15.0


def restore_wanted(hass: HomeAssistant, api) -> bool:
    """Whether the panel should get Home Assistant's saved settings at all.

    Only when Auto Update is on (with it off, nothing reaches the panel until
    Update Display is pressed) and the power switch is not off.
    """
    auto_id = get_entity_id_by_unique_id(hass, api._address, "auto_update", "switch")
    auto_state = hass.states.get(auto_id) if auto_id else None
    if not auto_state or auto_state.state != "on":
        _LOGGER.debug("Auto Update off; not restoring the panel display")
        return False
    power_id = get_entity_id_by_unique_id(hass, api._address, "power", "switch")
    power_state = hass.states.get(power_id) if power_id else None
    if power_state is not None and power_state.state == "off":
        _LOGGER.debug("Panel switched off; not restoring the panel display")
        return False
    return True


async def restore_panel_display(hass: HomeAssistant, device_name: str, api) -> bool:
    """Send Home Assistant's restored settings to the panel.

    The panel keeps showing whatever it last stored -- a message from the
    phone app, say -- until something is sent, so after a restart Home
    Assistant's entities and the panel disagree. Returns False when nothing
    was sent, because it was not wanted (see restore_wanted) or because the
    send failed.
    """
    if not restore_wanted(hass, api):
        return False
    _LOGGER.info("Restoring the panel display from Home Assistant's saved settings")
    # Anything sent meanwhile -- a start-up automation, a send_text action --
    # is newer than the saved settings and must stay on the panel.
    with api.restoring():
        return await update_panel_display(hass, device_name, api)


async def restore_panel_display_with_retry(
    hass: HomeAssistant, device_name: str, api, schedule, attempt: int = 1
) -> None:
    """Restore the panel, and try again later if the send failed.

    `schedule(delay, attempt)` arranges for this to run again with the given
    attempt number once the link is up. A restore that was not wanted is not a
    failure and is not retried.
    """
    if not restore_wanted(hass, api):
        return
    if await restore_panel_display(hass, device_name, api):
        return
    if attempt >= RESTORE_ATTEMPTS:
        _LOGGER.warning(
            "Could not restore the display of %s after %d attempts; it keeps "
            "its old content until something is sent",
            api._address, attempt,
        )
        return
    _LOGGER.info(
        "Restoring the display of %s failed; trying again in %.0fs",
        api._address, RESTORE_RETRY_DELAY,
    )
    schedule(RESTORE_RETRY_DELAY, attempt + 1)


async def update_panel_display(hass: HomeAssistant, device_name: str, api, text: str = None, save_slot: int = 0) -> bool:
    """Update LED panel with current settings - can be called from anywhere.
    
    Args:
        hass: Home Assistant instance
        device_name: Device name for entity ID lookups
        api: LED panel API instance
        text: Text to display, or None to get from text entity
        save_slot: If >= 1, also store what is shown in that panel slot.
            Clock mode is drawn by the panel itself and cannot be stored.

    Returns:
        True if update was successful
    """
    try:
        # Get current mode
        # The API holds the mode the Mode select just chose. Its state in
        # hass.states is only written after the select's handler returns,
        # which is after this update when Auto Update triggered it.
        mode = getattr(api, "current_mode", None) or await _get_entity_setting(
            hass, device_name, "select", "mode_select", str, api._address
        )
        if not mode:
            mode = MODE_TEXT_IMAGE  # Default to textimage mode

        _LOGGER.debug("Updating display in mode: %s", mode)

        # Route to appropriate mode handler
        if mode == MODE_TEXT_IMAGE:
            return await _update_textimage_mode(hass, device_name, api, text, save_slot)
        elif mode == MODE_TEXT:
            return await _update_text_mode(hass, device_name, api, text, save_slot)
        elif mode == MODE_CLOCK:
            if save_slot >= 1:
                _LOGGER.error("Clock mode cannot be saved to a slot")
                return False
            return await _update_clock_mode(hass, device_name, api)
        else:
            _LOGGER.warning("Unknown mode: %s, falling back to textimage", mode)
            return await _update_textimage_mode(hass, device_name, api, text, save_slot)

    except Exception as err:
        _LOGGER.log(_failure_level(err=err), "Error during display update: %s", err)
        return False


try:
    from pypixelcolor.commands.send_text.color_utils import (
        has_color_tags,
        strip_color_tags,
    )
except ImportError:  # pypixelcolor missing -- text will not render either way
    has_color_tags = None
    strip_color_tags = None


def strip_inline_color_tags(text: str, where: str) -> str:
    """Remove inline colour tags from text that cannot honour them.

    The stripping uses pypixelcolor's own helpers so the two agree on what a
    tag is. Malformed tags are left alone on purpose: they are literal text
    the user mistyped, and silently eating them would hide the mistake.
    """
    if not text or has_color_tags is None or not has_color_tags(text):
        return text
    stripped = strip_color_tags(text)
    _LOGGER.debug(
        "Inline colour tags are not supported in %s; showing %r without them",
        where,
        stripped,
    )
    return stripped


async def _update_textimage_mode(hass: HomeAssistant, device_name: str, api, text: str = None, save_slot: int = 0) -> bool:
    """Update display in text/image mode.

    Args:
        hass: Home Assistant instance
        device_name: Device name for entity ID lookups
        api: LED panel API instance
        text: Text to display, or None to get from text entity

    Returns:
        True if update was successful
    """
    try:
        # Get current text if not provided
        if text is None:
            text_entity_id = get_entity_id_by_unique_id(hass, api._address, "text_display", "text")
            text_state = hass.states.get(text_entity_id) if text_entity_id else None
            if not text_state or text_state.state in ("unknown", "unavailable", ""):
                _LOGGER.warning("No text to display - skipping update")
                return False
            text = text_state.state
        
        # Get all current settings
        font_name = await _get_entity_setting(hass, device_name, "select", "font_select", str, api._address)
        font_size = await _get_entity_setting(hass, device_name, "number", "font_size", float, api._address)
        line_spacing = await _get_entity_setting(hass, device_name, "number", "line_spacing", int, api._address)
        antialias = await _get_entity_setting(hass, device_name, "switch", "antialiasing", bool, api._address)

        # Get color settings from light entities
        text_color = get_color_from_light_entity(hass, api._address, "text_color", default="ffffff")
        _LOGGER.debug("Text color: #%s", text_color)

        bg_color = get_color_from_light_entity(hass, api._address, "background_color", default="000000")
        _LOGGER.debug("Background color: #%s", bg_color)

        # Connect if needed
        if not api.is_connected:
            _LOGGER.debug("Reconnecting to device for display update")
            await api.ensure_connected()  # respects the connect cooldown

        # Resolve templates and process escape sequences
        template_resolved = await resolve_template_variables(hass, text)
        processed_text = template_resolved.replace('\\n', '\n').replace('\\t', '\t')

        # This mode renders through our own renderer, which paints a whole
        # line into one greyscale mask and tints it afterwards -- it has no
        # per-character colour to give. Inline colour tags only work in text
        # mode and in the send_text action. Strip them rather than let the
        # panel display the markup verbatim.
        processed_text = strip_inline_color_tags(processed_text, where="textimage mode")

        # Send text to display with current settings
        success = await api.display_text(processed_text, antialias, font_size, font_name, line_spacing, text_color, bg_color, save_slot=save_slot)
        
        if success:
            _LOGGER.info("Display update successful: %s (font: %s, size: %s, antialias: %s, spacing: %spx, text: #%s, bg: #%s)",
                       processed_text, font_name or "OpenSans-Light.ttf",
                       f"{font_size:.1f}px" if font_size else "Auto", antialias, line_spacing, text_color, bg_color)
        else:
            _LOGGER.log(_failure_level(api=api), "Display update failed")
            
        return success
        
    except Exception as err:
        _LOGGER.log(_failure_level(err=err), "Error in textimage mode update: %s", err)
        return False


async def _update_clock_mode(hass: HomeAssistant, device_name: str, api) -> bool:
    """Update display in clock mode.

    Args:
        hass: Home Assistant instance
        device_name: Device name for entity ID lookups
        api: LED panel API instance

    Returns:
        True if update was successful
    """
    try:
        # Get clock settings from entities
        clock_style = await _get_entity_setting(hass, device_name, "select", "clock_style_select", int, api._address)
        if clock_style is None:
            clock_style = 1  # Default style

        format_24 = await _get_entity_setting(hass, device_name, "switch", "clock_24h", bool, api._address)
        if format_24 is None:
            format_24 = True  # Default to 24h

        show_date = await _get_entity_setting(hass, device_name, "switch", "clock_show_date", bool, api._address)
        if show_date is None:
            show_date = True  # Default to showing date

        # Connect if needed
        if not api.is_connected:
            _LOGGER.debug("Reconnecting to device for clock mode update")
            await api.ensure_connected()  # respects the connect cooldown

        # Send clock mode command
        success = await api.set_clock_mode(
            style=clock_style,
            date="",  # Use current date
            show_date=show_date,
            format_24=format_24
        )

        if success:
            _LOGGER.info("Clock mode activated: style=%d, 24h=%s, show_date=%s",
                       clock_style, format_24, show_date)
        else:
            _LOGGER.log(_failure_level(api=api), "Failed to activate clock mode")

        return success

    except Exception as err:
        _LOGGER.log(_failure_level(err=err), "Error in clock mode update: %s", err)
        return False


async def _update_text_mode(hass: HomeAssistant, device_name: str, api, text: str = None, save_slot: int = 0) -> bool:
    """Update display in text mode using pypixelcolor.

    Args:
        hass: Home Assistant instance
        device_name: Device name for entity ID lookups
        api: LED panel API instance
        text: Text to display, or None to get from text entity

    Returns:
        True if update was successful
    """
    try:
        # Get current text if not provided
        if text is None:
            text_entity_id = get_entity_id_by_unique_id(hass, api._address, "text_display", "text")
            text_state = hass.states.get(text_entity_id) if text_entity_id else None
            if not text_state or text_state.state in ("unknown", "unavailable", ""):
                _LOGGER.warning("No text to display - skipping update")
                return False
            text = text_state.state

        # Get pypixelcolor text settings (reusing existing entities where possible)

        # Reuse existing font selector - convert TTF filename to full path
        font_name = await _get_entity_setting(hass, device_name, "select", "font_select", str, api._address)
        # Resolve through the same search locations the font selector is built
        # from. Previously only the integration's own fonts/ folder was checked
        # here, so picking a font offered by the selector but living in the
        # pypixelcolor package or a system path silently fell back to CUSONG.
        font = resolve_font_for_library(font_name)

        # Get background color from light entity
        bg_color = get_color_from_light_entity(hass, api._address, "background_color", default=None)
        _LOGGER.debug("Text mode - background color: %s", f"#{bg_color}" if bg_color else "none")

        # Get text color from light entity
        color = get_color_from_light_entity(hass, api._address, "text_color", default="ffffff")
        if color == "000000":
            # WORKAROUND the dispaly does not show black text.
            # We weight the channels since not each color appears as bright as the others.
            # In this way we choose the channel which should be less obvious.
            bg = bg_color or "000000"
            r, g, b = int(bg[0:2], 16)*333, int(bg[2:4], 16)*169, int(bg[4:6], 16)*909 
            if g >= r and g >= b:
                color = "000100"
            elif b >= r:
                color = "000001"
            else:
                color = "010000"
        _LOGGER.debug("Text mode - text color: #%s", color)

        # Text effect, chosen by name in the select entity. The panel wants a
        # code, and the two are mapped here rather than in the entity so an
        # unknown or stale selection cannot reach the wire.
        effect_name = await _get_entity_setting(
            hass, device_name, "select", "text_effect_select", str, api._address
        )
        animation = text_effects(await api.async_vertical_scroll_allowed()).get(
            effect_name, TEXT_EFFECTS[DEFAULT_TEXT_EFFECT]
        )

        # Speed - need new number entity
        speed = await _get_entity_setting(hass, device_name, "number", "text_speed", int, api._address)
        if speed is None:
            speed = 80  # Default speed

        # Character height, from the Text Size select. Missing when the entity
        # has not been created yet or is unavailable (a panel that is offline),
        # and then the Image Font Size number decides, as it did before the
        # select existed. The API rounds whatever it gets to what text mode
        # can draw.
        text_size = await _get_entity_setting(
            hass, device_name, "select", "text_size_select", int, api._address
        )
        if text_size:
            font_size = text_size
        else:
            font_size = await _get_entity_setting(
                hass, device_name, "number", "font_size", float, api._address
            )
            font_size = text_size_from_font_size(font_size)

        # Line spacing is a property of the picture this integration renders
        # itself, and text mode does not render one: the panel receives a
        # bitmask plus properties and lays the text out in firmware. There is
        # no field for it, so a value set here cannot be honoured. Say so
        # instead of letting the entity look effective.
        line_spacing = await _get_entity_setting(
            hass, device_name, "number", "line_spacing", int, api._address
        )
        if line_spacing and _LINE_SPACING_NOTED.get(api._address) != line_spacing:
            _LINE_SPACING_NOTED[api._address] = line_spacing
            _LOGGER.warning(
                "Line spacing is set to %spx but has no effect in text mode - "
                "the panel lays text out itself. Switch the mode to textimage "
                "to control spacing.", line_spacing,
            )
        elif not line_spacing:
            _LINE_SPACING_NOTED.pop(api._address, None)

        # Gradient, chosen by label in the select entity and mapped to the
        # code the panel expects. An unknown or stale label falls back to off
        # rather than reaching the wire as something arbitrary.
        gradient_label = await _get_entity_setting(
            hass, device_name, "select", "text_gradient_select", str, api._address
        )
        rainbow_mode = TEXT_GRADIENTS.get(
            gradient_label, TEXT_GRADIENTS[DEFAULT_TEXT_GRADIENT]
        )

        # Connect if needed
        if not api.is_connected:
            _LOGGER.debug("Reconnecting to device for text mode update")
            await api.ensure_connected()  # respects the connect cooldown

        # Resolve templates and process escape sequences
        template_resolved = await resolve_template_variables(hass, text)
        processed_text = template_resolved.replace('\\n', '\n').replace('\\t', '\t')

        # Send text using pypixelcolor
        success = await api.display_text_pypixelcolor(
            text=processed_text,
            color=color,
            bg_color=bg_color,
            font=font,
            animation=animation,
            speed=speed,
            rainbow_mode=rainbow_mode,
            font_size=font_size,
            save_slot=save_slot,
        )

        if success:
            _LOGGER.info("Text mode update successful: %s (color=#%s, bg=%s, font=%s, anim=%d, speed=%d)",
                       processed_text, color, f"#{bg_color}" if bg_color else "none", font, animation, speed)
        else:
            _LOGGER.log(_failure_level(api=api), "Text mode update failed")

        return success

    except Exception as err:
        _LOGGER.log(_failure_level(err=err), "Error in text mode update: %s", err)
        return False


async def _get_entity_setting(hass: HomeAssistant, device_name: str, platform: str, setting: str, value_type=str, address: str = None):
    """Get setting from Home Assistant entity.

    Args:
        hass: Home Assistant instance
        device_name: Device name for entity ID (fallback if address not provided)
        platform: Platform type (select, number, switch)
        setting: Setting name (font, font_size, etc.)
        value_type: Type to convert value to
        address: Device address for entity registry lookup (preferred)

    Returns:
        Entity value or appropriate default
    """
    try:
        # Try entity registry lookup first if address provided
        entity_id = None
        if address:
            entity_id = get_entity_id_by_unique_id(hass, address, setting, platform)

        # Fallback to manual construction if not found
        if not entity_id:
            entity_id = f"{platform}.{device_name.lower().replace(' ', '_')}_{setting}"

        state = hass.states.get(entity_id)
        
        if not state or state.state in ("unknown", "unavailable", ""):
            return _get_default_value(setting, value_type)
        
        if value_type == bool:
            return state.state == "on"
        elif value_type == float:
            value = float(state.state)
            # Return None for 0 font size (auto-sizing)
            return None if setting == "font_size" and value == 0 else value
        elif value_type == int:
            return int(float(state.state))
        else:
            # String value - return the font filename directly
            return state.state
            
    except Exception as err:
        _LOGGER.debug("Could not get %s setting: %s", setting, err)
        return _get_default_value(setting, value_type)


def _get_default_value(setting: str, value_type):
    """Get default value for a setting."""
    defaults = {
        "font": "OpenSans-Light.ttf",
        "font_size": None,
        "line_spacing": 0,
        "antialiasing": True
    }
    default = defaults.get(setting)
    
    if value_type == bool and default is None:
        return True
    elif value_type in (int, float) and default is None:
        return 0 if setting == "line_spacing" else None
    
    return default
