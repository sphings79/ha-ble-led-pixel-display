# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.1] - 2026-09-05

### Fixed

- **The integration still called itself iPIXEL throughout the interface.** The
  1.0.0 rename only changed the domain string, so the discovery dialog read
  "Confirm iPIXEL Device", the options flow "iPIXEL Color options", and every
  device appeared as "LED Matrix Display von iPIXEL". Config flow, options flow
  and both translations are rewritten.
- **Device info claimed a manufacturer that does not exist.** These panels are
  sold under several brands and the protocol reports none, so the field is gone
  rather than guessed. Model is now "LED Pixel Panel".
- The "no devices found" message now names the actual cause: a panel connected
  to a phone app stops advertising and cannot be discovered.
- 118 internal identifiers renamed from the `iPIXEL*` prefix to `BleLedPixel*`.
  The emoji cache moved to `.storage/ble_led_pixel_emoji_cache`.

## [1.0.2] - 2026-09-05

### Fixed

- **Blocking filesystem calls on the event loop.** Home Assistant flagged
  `get_available_fonts()` for scanning font directories synchronously while
  building the font selector — including a recursive walk of the system font
  paths. The 1.0.1 font rework made it worse, because `resolve_font_for_library()`
  now runs on every text change. Font locations are scanned once during
  `async_setup` in an executor thread and cached in an index; lookups afterwards
  take about a microsecond instead of touching the disk.
- **Device registration still said "von iPIXEL".** 1.0.1 dropped the field
  rather than overwriting it, and Home Assistant keeps the previous value when
  a field is omitted. Devices now report `LED_BLE` — what the panels actually
  call themselves in their advertising — instead of an invented manufacturer.

## [1.1.0] - 2026-09-05

### Added

- **Automatic reconnect after the Bluetooth link drops.** Until now a lost
  connection stayed lost until the config entry was reloaded by hand, which is
  what happened after every Home Assistant restart when the panel was not in
  the Bluetooth cache at setup time. Adapted from the work of arcdrake22 in
  upstream PR #44, rebuilt on this fork's client architecture:
  - `ensure_connected()` restores the link and never raises, serialized through
    a connect lock so several entities updating at once cannot stampede the radio
  - when the panel has fallen out of Home Assistant's Bluetooth cache,
    `async_rediscover_address()` is triggered and the lookup retried
  - a watcher subscribes to the panel's advertisements and reconnects the moment
    it reappears, backed by a retry loop with growing delay (5s to 30s)
  - commands retry once after a successful reconnect instead of failing silently

### Changed

- **Setup no longer aborts when the panel is unreachable.** A BLE panel that is
  briefly out of range would fail the whole config entry with
  `ConfigEntryNotReady`, leaving no entities and nothing watching for its
  return. Setup now completes, the entities exist immediately, and the watcher
  connects as soon as the panel advertises.

## [1.1.1] - 2026-09-05

### Fixed

- **The reconnect loop delayed Home Assistant's start-up.** 1.1.0 scheduled it
  with `async_create_task()`, which Home Assistant counts towards the start-up
  phase and waits for — while the loop is meant to run indefinitely. Start-up
  ran into its timeout and logged "Something is blocking Home Assistant from
  wrapping up the start up phase". It now runs as a background task.

## [1.2.0] - 2026-09-05

### Added

- **Full device type table**, recovered from the vendor app. pypixelcolor
  resolves device types 128-147 to 20 LED types; the app carries types up to
  159 and 36 LED types, so twelve models -- every 64-pixel-tall one -- had no
  dimensions at all. Also brings the per-type frame buffer size, which matters:
  32x32 panels take 12288 bytes, not the 4096 default or the 1024 go-ipxl
  assumes.
- **Product ID and Brand sensors.** cid and pid are read from the panel's
  advertisement. They identify the model, and for device types 129, 130 and 137
  the pid decides which hardware generation it is -- same resolution, different
  buffers. Known brands are named: HYPERLITE and EZYEVY.

### Fixed

- Panels whose firmware reports the wrong dimensions now get them from the
  device type instead. An unknown device type is logged with a request to
  report it, and the panel's own numbers are kept rather than guessed at.

## [1.3.0] - 2026-09-05

### Added

- **`show_slot` and `delete_slot` actions.** Panels store pictures internally,
  and displaying a stored one costs seven bytes instead of a full frame buffer
  -- 12288 bytes on a 32x32 panel. Writing was already possible through the
  `save_slot` argument of `send_image_file` and `send_mdi_icon`; the commands to
  recall and erase existed in pypixelcolor but no integration exposed them.
  Showing an empty slot makes the panel cycle through the slots that do hold
  something.

## [1.3.1] - 2026-09-05

### Fixed

- **Product ID and Brand stayed empty.** Two wrong assumptions: Home Assistant
  reports the company id byte-swapped compared to the vendor app (`0x5254`
  against `0x5452`, because it reads the field little-endian per the BLE spec),
  and the `TR` signature lives in the company id rather than in the payload,
  which starts one byte further in. Verified against a real panel:
  `{0x5254: 00720007020081}` resolves to cid 0007, pid 02, device type 129.
- The advertisement also carries the **device type**, so it is now available
  before a connection is made rather than only after the device-info query.

## [1.3.2] - 2026-09-05

### Added

- **B.K. Light recognised as a brand.** cidpid `000702` is the "LED pixel
  board" sold by Action, 13x13 cm and 32x32 pixels. The vendor's own brand
  grouping does not list the `0007` group at all, so this came from hardware.

## [2.3.8] - 2026-11-05

### Changed

- **Ready for HACS and the Home Assistant Marketplace.** The brand icons are
  bundled, `pillow` is no longer listed as a requirement (Home Assistant ships
  it, and hassfest refuses it), the integration declares that it is set up
  from the UI only, and the repository validates itself with the HACS and
  hassfest checks. No behaviour changes.

## [2.3.7] - 2026-11-01

### Fixed

- **Longer scrolling texts (about 25 characters and up) were not shown; the
  previous text kept scrolling.** `send_text` wrote each window of the text as
  a single BLE packet, which only fits short texts. It now goes through the
  same chunked, acknowledged transport as images and layouts. Reported and
  diagnosed in issue #1 by ServerSystem70.

## [2.4.0-beta.5] - 2026-10-06

### Fixed

- Carries everything from 2.3.5: `beta.4` could not set up any panel, because
  an import in `__init__.py` was silently replaced by this package's own
  `bluetooth` subpackage. **Skip `beta.4`.** Nothing in the gallery itself
  changed.

## [2.4.0-beta.4] - 2026-10-06

### Fixed

- Carries everything from 2.3.4: a panel that is out of range no longer holds
  up Home Assistant's start-up. Nothing in the gallery itself changed.

## [2.4.0-beta.3] - 2026-09-10

### Changed

- Carries everything from 2.3.2: pypixelcolor pinned to `>=0.5.0,<0.6`, and
  `make_text_command` requiring its font argument instead of defaulting to a
  name the library dropped. Nothing in the gallery itself changed.

## [2.4.0-beta.2] - 2026-09-07

### Added

- **Forty-one more pictures**, taking the gallery from 118 to 159 and the
  animations from 20 to 24.

- **Road signs**: stop, no entry, give way, speed limit, pedestrian crossing,
  no parking, roadworks, and a traffic light animating the German sequence
  with realistic dwell times.

- **Home office**: in a meeting, do not disturb, free, a blinking on-air sign,
  headset, video call, muted microphone, desk.

- **Valentine's Day**: two hearts, Cupid's arrow, a rose, a love letter, a box
  of chocolates, a kiss, a ring, and falling hearts as an animation.

- **Post**: a delivered letter, carrying a stamp so it does not read as the
  plain e-mail envelope, and a parcel with packing tape and an address label.
  The gallery had only a mailbox, which says post is waiting rather than what
  arrived.

- **Christmas, Easter and Halloween grew into proper sets**: Santa, a Santa
  hat, reindeer, candy cane, bauble and stocking; bunny, chick, basket and
  lamb; bat, spider, witch hat, gravestone and sweets.

### Technical Details

- A sign needs a word on it, and nothing taller than five pixels fits inside a
  shape while leaving the shape readable, so `pixelart.py` gained a 3x5
  uppercase face defined pixel by pixel rather than an imported font file.
  Several glyphs are squarer than their real counterparts on purpose: a
  diagonal drawn in three columns reads as noise at this size.
- The heart curve was written out inline in two motifs and would have been in
  eight, so it moved into `_heart()`, with `_outline()` alongside it for the
  one-pixel rim several motifs each computed for themselves.

## [2.4.0-beta.1] - 2026-09-07

### Added

- **A gallery of 118 pictures ships with the integration**, 20 of them
  animated. Getting a picture onto a panel used to mean finding a file,
  putting it somewhere Home Assistant can read and typing its absolute path
  into an action. There is now a **Gallery** select entity on the device page:
  pick a motif, it appears. Categories are status, energy, weather, occasion,
  notification, decoration and symbol, weighted towards smart home -- doors,
  locks, leaks, presence, appliances, battery levels, grid flow, weather,
  bin day, doorbell.

- **`show_gallery_image`** action, for the same list from an automation. It
  takes the motif id, its plain name or the label the select entity shows, so
  an automation keeps working whichever of the three was written down.

- **`preload_gallery`** action, storing up to ten pictures in the panel's own
  slots. A stored picture is recalled with seven bytes instead of a whole
  frame buffer -- on a 32x32 panel, 7 rather than 12288. Ten is the panel's
  limit, not a chosen one: every write path stops there, while `show_slot`
  reads up to 255.

### Technical Details

- The artwork is generated by `tools/build_gallery.py` from rectangles, lines,
  circles and polygons rather than checked in as opaque files. Nothing is
  traced and no third-party image set is used, so the gallery carries this
  repository's licence. The same run writes the pictures, `index.json` and the
  action's dropdown, so the three cannot drift apart.
- Pictures are drawn for 32x32. Pixel art does not scale the way vector art
  does, and the supported panels come in thirty geometries, so
  `show_gallery_image` defaults to `fit` -- the whole picture scaled down and
  padded with black -- rather than cropping a narrow slice out of the middle
  of a wide panel.
- `gallery.py` reads the index once per Home Assistant run, in the executor.

### Fixed

- **Every action is described in English.** `send_image_file`, `send_layout`
  and `send_test_pattern` still carried the Italian descriptions they were
  written with, so the action dialog mixed two languages.
## [2.3.6] - 2026-10-06

### Fixed

- **2.3.5 shipped an empty `manifest.json`**, so Home Assistant could not load
  the integration at all. The manifest is restored. Nothing else changed from
  2.3.5, which carries the fix for 2.3.4. **Skip 2.3.4 and 2.3.5.**

## [2.3.5] - 2026-10-06

### Fixed

- **2.3.4 could not set up any panel.** The start-up fix looked the panel up
  through Home Assistant's `bluetooth` component, but this package has a
  `bluetooth` subpackage of its own, and importing that replaced the name in
  `__init__.py`. Setup then failed with `AttributeError ... has no attribute
  'async_ble_device_from_address'` and every entry ended in "Setup error".
  The component is now imported under a different name. **Skip 2.3.4.**

## [2.3.4] - 2026-10-06

### Fixed

- **A panel that was out of range no longer holds up Home Assistant's
  start-up.** Setup tried to connect before anything else, and for a panel
  missing from the Bluetooth cache that meant waiting out the rediscovery
  (three lookups, two seconds apart) and then the connection attempts --
  around sixteen seconds per panel, with Home Assistant waiting for each.
  A panel the Bluetooth manager has not seen is now left to the reconnect
  watcher, which already tries at once and again whenever the panel
  advertises. A panel that is known is still connected during setup, so its
  geometry is available when the entities are created, but that attempt is
  capped at fifteen seconds.

## [2.3.3] - 2026-09-10

### Added

- **Inline colour tags are documented and safe to use.** pypixelcolor 0.5.0
  understands `[#ff0000]ALARM[/] Kitchen` in `send_text`, painting single
  characters. The tags win where they apply and the colour parameter fills in
  everywhere else. Nothing had to be built for this to work in `text` mode and
  in the `send_text` action -- the text was already handed over untouched --
  but nothing said so either. The README now shows it in both languages, and
  the action describes it in the field where it is typed.

### Fixed

- **`textimage` mode no longer shows colour tags as markup.** That mode
  renders a whole line into one greyscale mask and tints it afterwards, so it
  has no per-character colour to give; a tag reached the panel written out in
  full. Tags are now stripped there using pypixelcolor's own helpers, so the
  two agree on what a tag is. The text still shows, in one colour.
  Malformed tags are left alone on purpose -- they are literal text somebody
  mistyped, and eating them silently would hide the mistake.

### Notes

- Only six-digit hex is recognised. `[#f00]` is not a tag to the library and
  reaches the panel as written.
- With a text gradient active the panel colours the text itself. How that
  interacts with per-character colours has not been tested on hardware.

## [2.3.2] - 2026-09-10

### Changed

- **pypixelcolor is now pinned to `>=0.5.0,<0.6`.** 0.5.0 landed on 2026-09-08
  and its release notes call `send_text` a breaking change, but the arguments
  it consolidated -- `font_size`, `font_offset`, `pixel_threshold`,
  `var_width` -- are ones this integration never passed. Every call site was
  exercised against 0.5.0 before the pin moved: `send_text` with all nine
  arguments, `send_image_hex` for PNG and GIF in both resize modes and with a
  save slot, `show_slot`, `delete`, `set_clock_mode`, `set_time`,
  `DeviceInfo`, `parse_device_info` and `build_get_device_info_command`.
  `resize_method` still accepts plain strings, so `"fit"` and `"crop"` are
  unchanged.

- Two fixes in 0.5.0 land directly on this integration: transparent areas of a
  PNG or GIF now flatten to black instead of producing artefacts, and the
  framing of large text payloads was corrected.

### Fixed

- **`make_text_command` no longer defaults its font to `VCR_OSD_MONO`**, a
  name pypixelcolor dropped in 0.5.0. The argument is required now. The only
  caller in this integration always passed a resolved absolute path, so
  nothing changes in practice, but a default naming a font that no longer
  exists is a trap for the next caller.

- **The font warning carried since 0.4.0 is settled.** 0.5.0 does drop
  `CUSONG`, `SIMSUN` and `VCR_OSD_MONO`, leaving only `unifont.otf`. Nothing
  breaks, because every font offered in the interface ships inside this
  integration and is handed to the library as an absolute path. `unifont.otf`
  simply joins the list.

## [2.3.1] - 2026-09-06

### Fixed

- **Product ID and Brand no longer sit at "unavailable" on a panel that has
  none.** Not every model broadcasts a product id: a 64x16 B.K. Light
  advertises its name and nothing else, while the 32x32 of the same brand
  reports `000702`. Once the panel has answered at all, the sensors now read
  `not advertised`, which is the difference between a fault that may pass and
  a value that does not exist.

- **The reconnect watcher slept through the very advertisements it waits
  for.** It promised to reconnect as soon as a panel was seen, but the backoff
  used a plain sleep, and the advertisement callback bails out while a
  reconnect loop is running -- so every sighting during a wait of up to 30
  seconds was dropped. The loop now waits on the advertisement instead of
  ignoring it, and tries at once when the panel shows up. The backoff still
  grows on a failed attempt, so a panel that advertises but refuses
  connections cannot spin this into a busy loop.

### Added

- **A panel brought back by an ordinary write now says so.** That path
  recovers the link silently, which made the watcher look worse than it is:
  the log showed a string of failures and never the recovery that followed.
- Advertisements that carry no identity are logged at debug, and separately
  from ones that carry manufacturer data this parser cannot read -- only the
  second kind is something the parser could be taught.

## [2.2.1] - 2026-09-05

### Fixed

- **Text mode `textimage` never reached the panel.** `make_image_command`
  returns a `SendPlan`, which has to go through `send_plan()` so each window
  is chunked and acknowledged. `display_text` still iterated it as if it were
  a list of frames, so every update raised `'SendPlan' object is not
  iterable` and nothing was displayed. Every other caller already did it
  correctly; this one had been missed.
- The same mistake in `display_emoji`, which the `show_emoji` action uses.

## [2.2.0] - 2026-09-05

### Added

- **`set_password` action**, to set or remove a panel's password without the
  vendor app. Left out until now because locking yourself out is easy, but the
  app is unmaintained: if it disappears, so does the only way to set one at
  all. The frame is `08 00 04 02 <flag> p1 p2 p3`, flag 1 to set and 0 to
  remove, with the current password carried on removal -- the app checks it
  against its own copy first, and the panel is expected to as well.
- The action stores the password in the integration options in the same step,
  which is what keeps the integration able to reach the panel afterwards, and
  corrects the cached password flag so the diagnostic sensor is right
  immediately rather than after the next reconnect.

## [2.1.2] - 2026-09-05

### Fixed

- **The font size could be set higher than the panel is tall.** The maximum
  was a fixed 64 regardless of hardware, so a 16px panel offered sizes it
  cannot render. It is now the panel's own height.

## [2.1.1] - 2026-09-05

### Fixed

- **Font size and line spacing silently meant different things per mode, and
  said nothing about it.** In text mode the panel lays the text out itself:
  line spacing has no field in the protocol and is ignored outright, and the
  font size is capped at the panel height, raised to at least 16 and rounded
  down to a multiple of 16 -- so a 32px panel really only offers 16 and 32,
  and a `0` meaning auto-fit becomes 16. Both settings stay visible, but the
  log now says when a value cannot be used as given, once per change rather
  than on every refresh. The behaviour is documented in both READMEs.
- **Removed 14 dead `_attr_entity_description` assignments.** Home Assistant
  expects `entity_description` to be an `EntityDescription` object and never
  reads an `_attr_` variant, so those strings were shown nowhere and only
  looked like documentation.

## [2.1.0] - 2026-09-05

### Breaking

- **`number.<panel>_text_rainbow` is gone, replaced by
  `select.<panel>_text_gradient`.** It was a slider from 0 to 9 with no
  indication of what any value did -- and two of those ten values did nothing
  at all. The eight real gradients are now described rather than numbered, and
  Off is an option instead of a magic zero. An existing numeric selection is
  migrated on first start; automations writing the old entity need updating.

### Added

- **Panels are discovered the way the vendor app discovers them.** The app
  looks for `LED_BLE` anywhere in the name, and accepts a panel with no such
  name at all when its advertisement carries the vendor manufacturer data.
  Discovery here required the name to *start* with `LED_BLE_`, so a panel
  named `LED_BLE1234`, or one rebranded entirely, was invisible to Home
  Assistant while the app found it. Both paths are now matched.

## [2.0.2] - 2026-09-05

### Fixed

- **The retired `text_animation` number was left behind in the entity
  registry**, showing up as permanently unavailable after the 2.0.0 upgrade.
  Dropping an entity from the code does not drop it from the registry, so
  setup now removes entries for entities this version no longer provides.

## [2.0.1] - 2026-09-05

### Fixed


- **Text mode crashed when the font size entity was unavailable.** Two
  mistakes in three lines: the fallback was written to `speed` instead of
  `font_size`, silently resetting the scroll speed to 16, and the following
  `int(font_size)` then raised a `TypeError` on `None`. It triggered exactly
  when a panel was offline, which is when its entities report unavailable --
  so the code meant to handle a missing value was the code that broke.

## [2.0.0] - 2026-09-05

### Breaking

- **`number.<panel>_text_animation` is gone, replaced by
  `select.<panel>_text_effect`.** The effect was only ever settable as a bare
  number with no indication of what any of the codes did. It is now a named
  choice: Fixed, Scroll left, Scroll right, Blinking, Breathing, Snowflake,
  Laser. The new entity migrates an existing numeric selection on first start,
  but **automations and scripts that set the old number entity need updating**
  to select the effect by name.

### Added

- The effect list now includes **Laser** (code 8), which was unreachable while
  the entity capped at 7.

## [1.6.0] - 2026-09-05

### Added

- **Real firmware versions.** The device-info response carries none, so MCU
  Version and WiFi Version had always read "unknown". They now come from a
  second read, opcode `0x8005`, recovered from the vendor app. Traffic-derived
  implementations missed it because nothing visible happens when it is sent --
  it looks like a no-op unless you read the reply.
- **An "MCU build" sensor** giving the same version as the plain integer the
  vendor's own firmware lookup is keyed on: `4.06` becomes `406`.

### Fixed

- **The clock style selector offered nine faces to every panel.** How many
  there are depends on the resolution: eight on most, nine on a 32x32, ten on
  a 32x16, six on a 144x16. Picking one a panel does not have was another
  command it accepts and then ignores. The list now matches the hardware.

## [1.5.0] - 2026-09-05

### Added

- **Password-protected panels can be used again.** A panel locked from the
  vendor app connects normally and then discards everything sent to it without
  an error, which is close to impossible to diagnose. Put the password in the
  integration options and it is sent after every connect -- the panel forgets
  it whenever the link drops. Six digits for most models, four for the two
  that use four, picked from the product id.
- **A "Password protection" diagnostic sensor**, reading `none`,
  `locked, password set` or `locked, no password set`.

Setting or clearing a password is deliberately not offered: locking yourself
out is easy and undoing it needs physical access to the power supply.

### Fixed

- **`docs/password_reset.md` claimed that a `password_flag` of 255 means no
  password is set.** It does not. 255 is the value pypixelcolor substitutes
  when the device-info response was too short to contain the flag, so it means
  "not reported"; the flag itself is `1` for protected. A panel reporting `0`
  would have been read as locked and sent through a pointless reset.
- The same page now says which parts of the reset procedure are actually
  confirmed. The reset happens in firmware, so the vendor app cannot
  corroborate it -- its only text on the subject is "If you forget your
  password, reset your device", with no procedure and no number of cycles.

## [1.4.0] - 2026-09-05

### Added

- **Four actions for features built into the panel firmware**: `show_preset`
  shows one of twenty stored animations for six bytes on the wire,
  `set_scoreboard` puts two scores up, `set_countdown` and `set_stopwatch`
  drive timers the panel runs by itself.
- **A feature table, so those actions are only offered where they work.** Not
  every panel has them, and two panels of the same resolution can differ. The
  table is transcribed from the vendor app's own screen dispatcher, keyed by
  LED type and product id. A **Supported features** diagnostic sensor shows
  what a given panel accepts, and calling an unsupported action fails with an
  explanation instead of doing nothing -- these panels acknowledge unknown
  commands without complaint, so a silent no-op looks exactly like success.
- **An options switch to offer the four anyway**, for hardware newer than the
  table.
- German translations for the options dialog, which previously fell back to
  English.

## [1.3.4] - 2026-09-05

### Fixed

- **The identity cache added in 1.3.3 had nothing to fill it.** cid and pid are
  read from the advertisement, but a panel stops advertising the moment it is
  connected -- and the only place that read them ran right after connecting. So
  Product ID and Brand stayed unknown no matter how often the panel was seen.
  The advertisement is now watched directly, which catches the identity in the
  window it is actually broadcast: while the panel is disconnected.
- **Bluetooth discovery threw away the identity it already had.** The config
  flow stored only address and name, although the discovery advertisement is
  the most reliable source there is -- the panel is disconnected by definition
  at that point. It is now kept with the entry.
- **Product ID and Brand no longer require a connection.** They come from the
  advertisement, not from the device-info query, so they stayed unavailable
  whenever the panel was offline even though the values were known.
- **An entry data change no longer reloads the integration.** The options
  listener fires on any change to the config entry, so writing the identity
  would have restarted the whole entry. It now reloads only when the options
  actually changed.

## [1.3.3] - 2026-09-05

### Added

- **Animated proof in the README** that the panels really do render images: a
  64x16 panel cycling through live values beside a 32x32 panel showing a heart,
  a sun, a battery and a lightning bolt.
- **Named text effects.** `send_text` offered a bare number 0-7; the effects are
  now selectable by name -- Fixed, Scroll left, Scroll right, Blinking,
  Breathing, Snowflake, Laser. The range also runs to **8**, not 7: every
  traffic-derived table stopped one short, so the Laser effect was unreachable.
- **Action article numbers** in the supported-devices table: ACT1026 for the
  32x32 panel, ACT1025 for the 64x16 one.
- `docs/protocol.md` Appendix B: a cross-check against Bk-Light-AppBypass,
  covering the connect handshake, the undocumented opcode `0x8005`, the effect
  code names, and a fourth independent confirmation that no read command for
  device state exists.

### Fixed

- **Product ID and Brand went unknown after a reconnect.** A connected panel
  stops advertising, so there was often no advertisement left to parse. The
  identity is a property of the hardware and does not change, so it is now
  stored on the config entry the first time it is seen and reused when the
  panel is quiet.

## [2.7.0-beta.4] - 2027-01-01

### Changed

- **A panel that is out of reach no longer floods the log.** It is warned about
  once; further failed connects and display updates are logged at debug level
  until it is back. Switching it on or off by hand still reports an error.

## [2.7.0-beta.3] - 2027-01-01

### Fixed

- **No more deprecation warning for `async_get_device`.** Home Assistant would
  have removed the call in 2027.8. Reported by cmarqu (#25).

## [2.7.0-beta.2] - 2026-12-31

### Added

- **Curear panels are recognised** (product id `000104`), so they no longer
  raise the unknown-panel notice. Reported by voidnonymous (#24).

### Changed

- **A panel whose link keeps failing is given a pause.** A connect that fails,
  or a link that drops within 60 s, blocks further automatic connects for 10 s,
  doubling up to 300 s. A panel that is not found gets no pause, and buttons
  and switches connect right away. Contributed by cmarqu (#25).

## [2.7.0-beta.1] - 2026-12-26

### Added

- **`scroll_pause_ms` for `send_layout`.** Looping text rests at its beginning
  on each pass. Based on a patch by Reneke43 (#23).

### Fixed

- **A looping text no longer jumps in longer animations.** With a `scroll_step`
  that did not divide the text's width, combined with blinking or a second
  text, later passes started a few pixels off and the text jumped when the
  animation restarted.

## [2.6.0] - 2026-12-20

Final release of the 2.6.0 betas; the details are under 2.6.0-beta.1 to
2.6.0-beta.3 below.

### Added

- **MDI icons and colour tags in any font for `send_text` and `text` mode.**
  The panel still scrolls the text itself, so uploads stay small. Contributed
  by toineenzo (#18).
- **Play lists in `show_slot`.** The action also takes a list of slots (YAML);
  the panel plays them in turn by itself and loops. Contributed by meeowgler
  (#21).

### Fixed

- **A link BlueZ had silently dropped is reconnected** instead of failing with
  `Not connected` until the integration is reloaded. Contributed by cmarqu
  (#19).
- **A panel that stops answering is reconnected** after three unanswered sends,
  at most three times in a row. Contributed by cmarqu (#20).
- **`y` in `send_layout` texts and icons works when written unquoted in the
  Home Assistant UI editor.** Reported by jezicek (#22).

## [2.6.0-beta.3] - 2026-12-20

### Fixed

- **`y` in `send_layout` texts and icons failed in the Home Assistant UI
  editor.** The editor rewrites an unquoted `y:` key to the string `"true"`
  (YAML 1.1 reads it as a boolean), which beta.2 did not accept, so
  `y: 8` still failed with `not a valid option at 'texts[2].true'`. Both the
  boolean and the string `"true"` are now taken as `y`. Reported by jezicek
  (#22).

## [2.6.0-beta.2] - 2026-12-20

### Fixed

- **`y` in `send_layout` texts and icons no longer fails validation.** An
  unquoted `y:` key is read as the boolean `true` by YAML 1.1 parsers, so
  `y: 8` failed with `not a valid option at 'texts[2].true'`. The key is now
  taken as `y`. Reported by jezicek (#22).

## [2.6.0-beta.1] - 2026-12-10

### Added

- **MDI icons and colour tags in any font for `send_text` and `text` mode.**
  `[mdi:name]` now works in scrolling device text, and `[#rrggbb]...[/]`
  works in variable-width fonts, where pypixelcolor dropped it. Such text is
  rendered by the integration (the `send_layout` renderer) and sent as the
  panel's own one-colour text blocks, so the panel still scrolls it itself and
  the upload stays at one or two kilobytes instead of a tens-of-kilobytes
  animation. Colour changes start on an 8-pixel block boundary; the gap before
  them is resized by a few pixels to get there. Plain text and colour tags in
  fixed-width fonts are sent through pypixelcolor as before. Contributed by
  toineenzo (#18).
- **Play lists in `show_slot`.** The action also takes a list of slots (YAML);
  the panel then plays them in turn by itself, each once round, and loops,
  with nothing more sent from Home Assistant. Contributed by meeowgler (#21).

### Fixed

- **A link BlueZ had silently dropped is reconnected.** Sends failing with
  `Not connected` now drop the stale link and start reconnecting, instead of
  failing until the integration is reloaded. Contributed by cmarqu (#19).
- **A panel that stops answering is reconnected.** After three unanswered
  sends in a row the link is dropped and reconnected, at most three times
  until a send succeeds again. Whether a reconnect always clears this state
  is not yet confirmed. Contributed by cmarqu (#20).

## [2.5.2] - 2026-11-29

### Added

- **Back-and-forth scrolling in `send_layout`.** A text entry with
  `scroll: true` can now take `scroll_mode: bounce`: when it does not fit, it
  slides to its end, rests for a second and slides back, instead of looping
  round. Bouncing entries share one cycle and turn around together, so the GIF
  loops cleanly. `scroll_mode` defaults to `loop`, the existing behaviour.
  A text too long for the 240-frame limit moves in bigger steps instead of
  being cut off mid-way; combined with looping or blinking entries the rests
  are stretched so the bounce still ends where it started.
- **Inline colours and MDI icons in `send_layout` texts.** A text can colour
  parts with `[#rrggbb]...[/]` (tags nest) and hold icons as `[mdi:name]`,
  drawn as tall as the line in the colour active there, with a one-pixel gap
  after them. Works for static, looping and bouncing text. `send_text` keeps
  its own tags, but pypixelcolor drops them for variable-width fonts (most
  bundled fonts) and it has no MDI icons; this gives coloured, scrolling
  text with icons in any bundled font. Inline icons are fetched
  like the layout's own icons; one that cannot be found is left out with a
  warning. Text with inline markup is not word-wrapped. The markup is also
  read in the single `text` field.

### Fixed

- **A timed-out icon download** is reported like any other failed download,
  so a slow inline icon no longer fails the whole layout.
- Characters taller or lower than "Hg" in inline-markup text are drawn in
  full, and long or combined bounce animations no longer jump back mid-way
  (both found in review, before this release).

## [2.5.1] - 2026-11-22

### Fixed

- **A half-open Bluetooth link no longer counts as connected.** When
  `start_notify` failed after the link was up (BlueZ errors such as
  `StartNotify ... doesn't exist` or `GATT Protocol Error: Unlikely Error`),
  `is_connected` still reported the link as up. The reconnect loop and the
  advertisement watcher stopped and every send failed until the entry was
  reloaded. The link is now dropped and the reconnect loop keeps trying.
  `disconnect()` no longer skips `client.disconnect()` when `stop_notify`
  fails. Reported and fixed by cmarqu (#15).

### Changed

- The device now carries its Bluetooth address as a connection, which fills the
  empty `Device` column in Settings > Devices & services > Bluetooth >
  Connections and in the Bluetooth network map. Contributed by dfsx1 (#13).

## [2.5.0] - 2026-11-19

First stable release of the 2.5.0 line: everything from the five betas below.
Every panel gets a `Preview` image entity and a dashboard card that shows what
the panel displays, drawn as LEDs, with animated text effects.

### Added

- **Brand VAETTLO** for product id `003401` (32x32, device type 129, sold on
  Amazon US). Reported by meeowgler (#14).

## [2.5.0-beta.5] - 2026-11-16

### Fixed

- **The Preview picture was far too small outside the card.** The image entity
  served the panel's own pixels (32x32 on a square panel), so an ordinary
  picture card showed a thumbnail. It now serves the picture enlarged by a whole
  factor to about 256 pixels on its long side, without smoothing, so the pixels
  stay sharp (32x32 becomes 256x256, 64x16 becomes 256x64). The dashboard card
  reads the exact panel pixels back out of it, so it looks the same as before.
  Reported by cmarqu (#12).

## [2.5.0-beta.4] - 2026-11-16

### Added

- **The card's frame width is configurable** (`frame_width`, in px, 0 for no
  frame; default 6). It replaces the on/off switch `frame`; a card that still
  has `frame: false` keeps showing no frame.

### Fixed

- **The frame looked cut off with a name above it.** The dark frame was the
  card's whole lower half, so it ran square into the title and round into the
  card's corners. It is now a rounded bezel around the panel alone, with the
  title above it.

## [2.5.0-beta.3] - 2026-11-16

### Added

- **The card animates text effects.** Scroll left, scroll right, scroll up,
  scroll down, blinking and breathing now move on the card. For the scrolls the
  integration sends the whole line of text, laid out character by character in
  the half- and full-width cells that text mode sends to the panel, with inline
  colour tags honoured. The card also starts an effect over whenever new
  content arrives, as the panel does.

### Known limits

- The panel's firmware does the real animation and does not document it, so
  these are imitations. Scroll speed, the blink rate and the breathing rhythm
  are estimates; snowflake and the rainbow setting are not shown. The values sit
  in one place at the top of the card file, so they can be tuned once they have
  been compared with a real panel.
- A GIF (an animated layout or image file) shows its first frame only.

## [2.5.0-beta.2] - 2026-11-16

### Fixed

- **The dashboard card file was missing from beta.1.** A `.gitignore` rule for
  Home Assistant's own `www/` folder also swallowed the card's folder inside the
  integration, so the card never reached the release. It is included now; use
  this beta rather than beta.1.

## [2.5.0-beta.1] - 2026-11-16

### Added

- **Dashboard card that shows what the panel displays.** Every panel gets a
  `Preview` image entity holding the last content Home Assistant sent to it
  successfully, and the integration ships the matching `ble-led-pixel-card`
  itself: nothing to install, no resource to add. Pick it in the card picker,
  choose the panel's preview entity, and it draws the content as LEDs (round or
  square, pixel size, gap and frame are options). Text, text rendered as a
  picture, icons, emoji, layouts, bundled pictures and image files are all
  covered, including whatever an automation sends.
- The clock, stored slots, presets, scoreboard, countdown and stopwatch are drawn
  by the panel itself and have no picture, so the card shows a label instead.
- A panel that is offline is marked as such; the picture stays dimmed.
- The last picture is kept across restarts.

### Known limits

- The card shows what Home Assistant sent. A change made with the vendor app
  or a remote is not visible, because the panel does not report its content.
- Text effects (scrolling and the like) are not animated yet; the card shows
  the still picture. Animation follows in a later beta.
- Text mode lays its text out in the panel firmware, so its preview is this
  integration's own rendering of the same words: close, not identical.

## [2.4.2] - 2026-11-16

First stable release of the 2.4.2 line: everything from the two betas below.
Panels at the edge of Bluetooth range reconnect much more reliably, and there is
a new Orientation select and a new event.

### Added

- **Orientation select** to turn the picture by 0, 90, 180 or 270 degrees. The
  panel does the turning, so its own clock faces and effects follow. Square
  panels offer all four, other shapes 0 and 180, as the vendor app does.
- **`ble_led_pixel_connected` event**, fired with the panel's `address` whenever
  a link comes up (also at start-up), so an automation can send its frame the
  moment a panel is back instead of polling. By cmarqu.

### Fixed

- **A panel that was never connected is connected by the reconnect watcher**
  instead of failing every few minutes until a reload. By cmarqu.
- **Reconnecting starts as soon as the link drops**, not with the next
  advertisement that reaches Home Assistant. By cmarqu.
- **No guessed 64x16 size any more.** A panel that did not report its size is
  asked again instead of being stuck on a wrong default. A size entered under
  *Override panel dimensions* is still used when the panel does not answer. By
  cmarqu.

## [2.4.2-beta.2] - 2026-11-13

### Added

- **`ble_led_pixel_connected` event.** Fired with the panel's `address` whenever
  a link comes up (also at start-up), after the unlock and the waiting jobs, so
  an automation can send its frame the moment a panel is back instead of
  polling. By cmarqu.

### Fixed

- **A panel that was never connected is connected by the reconnect watcher.**
  `ensure_connected()` gave up when no connection had been made since setup
  (e.g. the panel was not in the Bluetooth cache at boot), so the watcher
  logged a failed reconnect every few minutes until a reload. By cmarqu.
- **Reconnecting starts as soon as the link drops**, not with the next
  advertisement that reaches Home Assistant, which from the edge of range could
  take minutes or never come. By cmarqu.
- **No guessed 64x16 size any more.** A panel that did not report its size got
  64x16 frames for good, so a 32x32 panel that was offline at first stayed on
  its default screen until a restart. Now the send fails, is retried, and the
  panel is asked again. A size entered under *Override panel dimensions* is
  still used when the panel does not answer. By cmarqu.

## [2.4.2-beta.1] - 2026-11-10

### Added

- **Orientation select** to turn the picture by 0, 90, 180 or 270 degrees. The
  panel does the turning, so its own clock faces and effects follow. It uses the
  same command as the vendor app's rotate buttons (`0x8006`, values 0 to 3).
  Square panels offer all four, other shapes 0 and 180, as the vendor app does.
  Checked on a 64x16 panel (values 1 to 3 all turned it upside down) and on a
  square one (four distinct turns); the direction was judged by eye.

## [2.4.1] - 2026-11-09

### Fixed

- **Rendering no longer blocks Home Assistant.** Rendering text, composing
  layouts, rasterizing icons, building image commands and the emoji cache
  check ran on the event loop, so every display update stalled Home Assistant
  for as long as the rendering took. They now run in worker threads.
- **`send_image_file` and `send_layout` (with `image_path`) only read allowed
  paths.** The path has to be in the configuration directory or in
  `allowlist_external_dirs`; anything else is refused. Before, any user who
  could call the action could make Home Assistant read any file it could reach.
- **`set_password` is administrators only**, like `send_raw_command`. It writes
  the password into the stored configuration and can lock the panel. It still
  takes the panel as its target; it is now registered as an administrator
  action and no longer as an entity action.
- **The panel password no longer appears in the debug log.** The frames that
  verify or set a password carry the digits, and every sent frame was logged
  in full. Those frames are now logged with the header only.
- **The Laser text effect is no longer offered.** pypixelcolor 0.5 rejects
  effect code 8, so choosing Laser failed instead of showing the effect. It
  returns once the library accepts it (lucagoc/pypixelcolor#81). A saved
  selection of Laser falls back to Fixed.

### Added

- **New panel models are recognised without waiting for a release.** The
  integration fetches `data/brands.json` from the project repository once a day and
  uses it for product ids the built-in table does not know. The built-in table
  always wins, the last good copy is cached in `.storage`, and every failure
  (no connection, a broken or oversized file) is silent. Entries are validated
  before use, because the brand ends up in the device registry. When a brand
  becomes known this way, the manufacturer of the device is updated and the
  "Unknown panel" notice goes away without a restart. Can be turned off with
  *Look up brand names for new panels online* in the panel's options.
- `tools/sync_brands.py` lists models that are only in `brands.json`, to be
  added to the built-in table at the next release; a test fails when the two
  disagree about an entry.

## [2.4.0] - 2026-11-08

First stable release of the 2.4 line. It contains everything from the
2.4.0 betas below (restore after a restart, slots, text size, user fonts,
pixel fonts, the new setup picker and more).

### Added

- **B.K. Light panels `000701` ("Led Fun Screen") and `000704` are recognised
  as B.K. Light**, so they no longer raise an "Unknown panel" notice. Both are
  64x16 panels sold by Action.

## [2.4.0-beta.10] - 2026-11-06

### Added

- **Seven pixel fonts under the SIL Open Font License:** `Silkscreen` (capitals
  only), `Tiny5`, `Micro5`, `Jersey10`, `PixelifySans`, `VT323` and
  `PressStart2P`, with their licence texts and size settings for 16, 24 and 32
  pixel panels. They are offered in the `send_text` and layout actions. The
  settings were derived from a rendering check, not tuned on a panel, so a font
  may need a nudge on your panel size; put an adjusted `<font>.json` into
  `<config>/fonts/`.

## [2.4.0-beta.9] - 2026-11-06

### Removed

- **The fonts `5x5` and `7x5` are no longer bundled.** `7x5` was published under
  the FontStruct Non-Commercial Licence, which does not allow redistribution in
  a GPL project; for `5x5` neither the author nor a licence could be found. A
  saved selection of either font falls back to `VCR_OSD_MONO`. They still work
  from `<config>/fonts/` if you add the files yourself.

### Added

- **Font sources and licences are listed in `NOTICE`**, and the Open Sans licence
  text ships next to the font. `VCR_OSD_MONO` and `WP7xn` are marked as not
  confirmed; they stay until a licence question is settled.

## [2.4.0-beta.8] - 2026-11-05

### Fixed

- **The restore after a restart is tried again once when it fails.** Right after
  a restart a panel is often reachable but does not acknowledge its first
  transfer; the display then kept its old content until something else was sent.
  The restore now repeats once after 15 seconds, and logs a warning if that fails
  too.

## [2.4.0-beta.7] - 2026-11-05

### Added

- **Logos for HACS and Home Assistant** (`logo.png`, `logo@2x.png`) next to the
  icons.

### Fixed

- The German and French translations are complete (setup, options, entity and
  repair texts); a test keeps all languages in step with `strings.json`. The
  English file no longer carries a stale, unused action description.

## [2.4.0-beta.6] - 2026-11-05

### Added

- **The panel is restored after a Home Assistant restart.** Once Home Assistant
  has started, the saved settings are sent to the panel, so it no longer keeps
  showing old stored content. Only when Auto Update is on and the panel is not
  switched off. Anything sent in the meantime wins over the restore.
- **The power switch starts on and remembers the last state commanded through
  Home Assistant.** The panel cannot report power, so the switch used to show
  off for a lit panel after every restart.
- **Slots:** `send_text` takes `save_slot`, `delete_all_slots` erases the panel's
  stored content, and the device page has a Slot number with Save Slot, Show
  Slot and Clear Slot buttons.
- **Text Size select** for `text` mode (16/32/48/64px, only sizes that fit the
  panel), migrated from the old Font Size on first start.
- **Scroll up and Scroll down** text effects on 32x32 panels, or on others when
  turned on in the options.
- **User fonts in `<config>/fonts`**, which survive HACS updates, and the
  fonts' sidecar metrics are applied in `text` mode again (pypixelcolor 0.5
  stopped reading them).
- **The setup picker lists only panels**, with *Show all Bluetooth devices* and
  manual entry as fallbacks. Panels already set up are left out.
- Unbranded 64x20 panels (product 000105) are listed as Generic.
- Unit tests and CI: HACS and hassfest validation, byte-compilation and pytest.
- **Settings sit under Configuration on the device page**, and entity names
  follow Home Assistant's `has_entity_name` convention, so two panels no longer
  compete for the same entity ids. Names are unchanged apart from the device
  name in front; entity ids of existing entities do not change, but entities
  created from now on take the panel's name in their id. Everyday controls
  (power, mode, message, brightness, Update Display, gallery) stay at the top.
  Settings in Configuration are left out of automatically generated dashboards
  and of voice assistants' default exposure.
- **`send_raw_command`** (administrators only): sends hex frames to a panel
  exactly as given and returns every reply, for working out commands on new
  hardware. Not an ordinary entity action, because the frames are not checked.
- Bundled a new font, `Lepidos` (3x7 pixel font, CC0/public domain, by SurrealEmber -
  https://surrealember.itch.io/lepidos), designed to be rendered at multiples of 16px for
  crisp, correctly-proportioned glyphs.
- New service `ble_led_pixel.send_mdi_icon`: renders any Material Design Icon (fetched on
  demand from the jsDelivr mirror of `@mdi/svg`, no bundling required) and displays it
  centered on the panel, with configurable color, background color, size, and save slot.
- New service `ble_led_pixel.send_text`: sends text via pypixelcolor's native renderer
  (device animation/scroll/speed/rainbow), independent of the `text.{device}_display`
  entity's stored state - safe to call repeatedly from automations.
- New service `ble_led_pixel.send_layout`: composes up to 4 independent MDI icons, a static
  image/GIF-first-frame, and/or up to 4 independent text elements, each at independent (x, y)
  positions, onto a single canvas:
  - Up to 4 icons can be given via the new `icons` list field (YAML-only); the original flat
    `icon`/`icon_x`/... fields remain for a single icon and are ignored if `icons` is given.
    Icons never scroll, but can blink.
  - Text supports dynamic font sizing (any pixel size, including fractional), bundled pixel
    fonts (`3x5-de`, `5x5`, `7x5`, `Lepidos`, plus `OpenSans-Light` and `WP7xn`), automatic
    word-wrap at the panel's edge, forced line breaks via `\n` (works both as a real newline
    from YAML and as a literal backslash-n typed into a plain GUI text field), and
    left/right/center alignment (`align`/`text_align`) within the text's own block.
  - Text width is now measured via the font's advance metrics rather than its ink bounding
    box, so leading/trailing/internal spaces are preserved (useful for manual alignment via
    code) instead of being invisibly trimmed away. Word-wrapping still reflows text and does
    not preserve exact spacing - disable wrap if exact spacing matters.
  - Text too wide to fit can scroll continuously (looping marquee GIF, `scroll: true`)
    instead of being clipped, with configurable shared speed and loop gap.
  - Any icon or text can blink on/off (`blink: true`, `blink_interval_ms`), independent of and
    combinable with scrolling. Multiple scrolling and/or blinking elements are kept in sync
    with each other (their cycles realign together, via the least common multiple of their
    individual cycle lengths, capped to avoid runaway frame counts).
  - Up to 4 texts can be given via the new `texts` list field (YAML-only); the original flat
    `text`/`text_x`/... fields remain for a single text and are ignored if `texts` is given.
  - An existing image or GIF file (its first frame, if animated) can be inserted alongside
    the icons/text via `image_path`, with optional resizing.
  - Templates in `text`/`icon` resolve when the service is called from an automation/script
    (Home Assistant's own engine renders them before the call); they do not resolve if typed
    literally into the Developer Tools → Actions test field, and these services are one-shot
    (no auto-update on sensor changes) - see the README for details.
  - Native device-side text scrolling (`ble_led_pixel.send_text`, below) remains lighter/faster
    but always takes over the whole panel as a single string - it cannot be combined with an
    icon/image/other text, since the device protocol has no sub-region concept; scrolling
    *within* a layout composition is only achievable via generated GIF frames, which is
    inherently heavier to transfer than the native path. Measured: `scroll_step` is the one
    parameter that reliably reduces transfer size/time (doubling it roughly halves both frame
    count and bytes); frame deduplication and palette quantization were also added, though
    they mainly help short text with long pauses rather than a single long scrolling word.
  - The BLE ACK timeout for image/GIF sends (`send_mdi_icon`, `send_layout`,
    `send_test_pattern`, `send_image_file`) was raised from pypixelcolor's 8s default to 25s -
    a complex multi-frame GIF (e.g. several simultaneously-scrolling texts) can need more time
    for the device to process before it acknowledges, and would otherwise fail with
    `cur12k_no_answer: no ack from device` even though the transfer itself was fine.
- New service `ble_led_pixel.send_image_file`: sends an existing image or GIF file (read from
  disk, e.g. under `/config/www/`) as-is - PNG, GIF (including animated, frame-by-frame with
  original durations), JPEG, BMP, TIFF, WEBP, HEIC/HEIF.
- New diagnostic service `ble_led_pixel.send_test_pattern`: sends a 4-quadrant colored test
  image sized to the panel, to help verify how the device's reported width/height maps onto
  the physical panel.

### Changed

- `send_layout` text rendering now thresholds to pure black/white instead of using FreeType's
  default anti-aliasing, which was blurring the crisp square edges pixel-style fonts are
  meant to have on an LED matrix. Applies regardless of font or size.
- `bluetooth/client.py`: replaced the previous per-call `stop_notify`/`start_notify` churn
  with a single persistent Bluetooth notification subscription and a persistent `AckManager`
  for the whole connection lifetime, matching pypixelcolor's own reference
  `DeviceSession`/`Client`. The previous pattern (tearing down and re-enabling the ACK
  listener around every single command) was a likely source of dropped ACKs on real
  hardware, and caused a hard failure in `get_device_info()`
  (`Notifications are already enabled`).
- `get_device_info()` now goes through `BluetoothClient` instead of touching the raw `bleak`
  client/characteristics directly.
- `device/image.py`: `make_image_command()` now forwards `save_slot` through to
  pypixelcolor's `send_image_hex` (previously silently dropped), and returns the raw
  `SendPlan` object so callers can use the new chunked+ACK transport correctly for
  multi-byte image payloads.

### Fixed

- **Show Slot did nothing after unsaved content.** The panel ignores the select
  frame until DIY mode is turned off; the integration now does that first.
- **Writes to the panel are serialised.** Two sends at once could interleave
  chunks or take each other's ACKs.
- **An older text or image that finished rendering late no longer replaces
  newer content.**
- The chosen font is used in `text` mode instead of falling back to
  `VCR_OSD_MONO`.
- The Text Speed refresh finds its Mode and Auto Update entities by unique id
  instead of building ids from the panel name.
- `pillow` is no longer a requirement (Home Assistant ships it, and hassfest
  refuses it).
- All `ble_led_pixel.*` actions (`send_mdi_icon`, `send_text`, `send_layout`, `send_test_pattern`,
  `send_image_file`) are now registered once at integration setup (`async_setup` in
  `__init__.py`, via the new `services.py`) instead of per-config-entry inside `text.py`'s
  `async_setup_entry`, per Home Assistant's own guidance
  (https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/action-setup/).
  Previously, an action only existed in Home Assistant's service registry once a specific
  device's config entry had finished loading - automations validated before that (typically
  during Home Assistant startup) could be briefly flagged with "unknown action", even though
  the action worked correctly moments later once setup completed. The entity methods
  themselves (`async_send_mdi_icon`, etc.) are unchanged; only where and how they're
  registered changed, using `homeassistant.helpers.service.async_register_platform_entity_service`.
- `send_layout`'s word-wrap now falls back to splitting character-by-character when a single
  space-free "word" (e.g. a long digit string or ID with no natural spaces) is wider than the
  available width on its own. Previously such text was kept whole and allowed to overflow
  past the panel edge instead of wrapping to a new line.
- `send_layout`'s text `align` ('right'/'center') now actually anchors the corresponding edge
  or center of the text block at `x` (e.g. `align: right` makes the text's right edge land at
  `x`, extending leftward). Previously `align` only affected how multiple `\n`-separated lines
  aligned relative to each other within the block, leaving single-line text always anchored by
  its left edge regardless of `align` - so e.g. a right-aligned single line at `x=32` could run
  off the panel's edge instead of ending at `x=32` as expected.

### Dependencies

- Added `resvg_py` for SVG-to-PNG rasterization of MDI icons (self-contained wheel, no
  system-level SVG library dependency).

### Notes

- Tested against a real device (64x16 reported / 32x32 physical panel): `send_mdi_icon`,
  `send_text`, `send_layout` (static and scrolling), `send_image_file`, and
  `send_test_pattern` all confirmed working, including automatic text wrapping and forced
  line breaks. Large/complex GIFs may need a longer device-side processing time; see the
  README's troubleshooting section for `cur12k_no_answer` errors.

Based on the work of scyto in
[scyto/ha-ble-led-pixel-display](https://github.com/scyto/ha-ble-led-pixel-display),
taken over selectively; the mode-dependent greying out and renaming of entities
were left out.

## [0.1.0] - 2024-11-19

### Added

- Initial release of iPIXEL Color Home Assistant integration
- Bluetooth auto-discovery of iPIXEL devices (`LED_BLE_*` pattern)
- Basic power on/off control via switch entity
- Manual device configuration as fallback
- Proper Home Assistant device registry integration
- Connection management with error handling
- Configuration flow with discovery and manual entry options
- English translations and UI strings

### Technical Details

- Implements core Bluetooth protocol commands based on reverse-engineered documentation
- Uses `bleak` library for cross-platform Bluetooth Low Energy communication
- Follows Home Assistant integration best practices
- Power commands: `[5, 0, 7, 1, 1]` (on) / `[5, 0, 7, 1, 0]` (off)
- Bluetooth UUIDs:
  - Write: `0000fa02-0000-1000-8000-00805f9b34fb`
  - Notify: `0000fa03-0000-1000-8000-00805f9b34fb`

### Limitations

- Only basic power control in this version
- No brightness, color, or image upload features yet
- Single switch entity per device

### Coming in Future Versions

- v0.2.0: Brightness control and basic light entity
- v0.3.0: RGB color control and display modes
- v0.4.0: Image/GIF upload and media player entity
- v1.0.0: Complete feature set and HACS submission
