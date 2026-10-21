"""Shared constants.

Fixed values that don't belong to one call site get defined once here
and imported everywhere they're used, instead of being redefined near
each module (or, worse, restated as bare literals) -- one place to look
a value up, one place to change it. Grouped as nested classes by
concern (`ColorConstants`, `PaletteConstants`, `APIRoutes`) rather than
one flat namespace, so an import brings in only what it needs (e.g.
`from .const import ColorConstants as CC`) while call sites stay
namespaced (`CC.LAB.SCALE_L`).

`ColorConstants` moved from `colors.py`, `PaletteConstants` from
`models.py`, `APIRoutes` from `device.py`. Each module's own docstrings
still explain how the values are used in context; this module documents
what each value is, and -- for `APIRoutes` -- how and why (or why not)
the package calls each route.
"""

MIN_PRESET_ID = -1
"""WLED's "no preset active" sentinel for `State.ps`/`State.pl`.

Not referenced elsewhere in the package -- `State.from_json()` already
normalizes this sentinel to `None` on the parse path (see `models.py`).
Recorded here as the definitive value for future preset-id validation.
"""

MAX_PRESET_ID = 250
"""Highest preset id WLED supports.

Not referenced elsewhere by name; `Device._set_presets_values()` derives
the same bound with a literal `range(1, 251)` for
`_available_preset_slots`. Recorded here as the source of truth if that
call site is ever pointed at this constant instead.
"""


class ColorConstants:
    """Constants for color-space conversion and LED hardware mapping.

    Used throughout `colors.py`'s `CVal`/`Color`/`ColorUtils` gamma,
    luma, XYZ/CIELAB and white-blending math.
    """

    # --- Bounds Verification ---
    MIN_INT_VALUE = 0
    """Minimum allowable 8-bit color channel value."""

    MAX_INT_VALUE = 255
    """Maximum allowable 8-bit color channel value."""

    MIN_FLOAT_VALUE = 0.0
    """Minimum allowable normalized (0-1) color channel value."""

    MAX_FLOAT_VALUE = 1.0
    """Maximum allowable normalized (0-1) color channel value."""

    # --- Hardware Physical Offsets ---
    WHITE_EFFICIENCY = 1.0
    """Efficiency scalar for the dedicated white channel vs. RGB."""

    RGB_HEADROOM = 0.85
    """RGB headroom scalar, applied so blending with white doesn't
    overdrive the RGB channels."""

    GAMMA_EXPONENT = 2.2
    """Power exponent for sRGB gamma decoding (linearization)."""

    HUE_DEGREE_SCALAR = 360
    """Scalar converting `colorsys.rgb_to_hls` hue (0-1) to degrees."""

    # --- D65 White Point Reference Coordinates ---
    class D65:
        """CIE D65 illuminant coordinates (2-degree observer)."""

        X = 0.95047
        """Normalized X tristimulus value for the D65 reference white."""

        Y = 1.00000
        """Normalized Y tristimulus value for D65 white (always 1.0)."""

        Z = 1.08883
        """Normalized Z tristimulus value for the D65 reference white."""

    # --- CIELAB Mathematical Curve Parameters ---
    class LAB:
        """CIE-defined scale/offset/threshold constants for CIELAB."""

        SCALE_L = 116.0
        """Scale factor for the Lightness (L*) channel."""

        OFFSET_L = 16.0
        """Subtractive offset for the Lightness (L*) channel."""

        SCALE_A = 500.0
        """Chromaticity multiplier for the a* (green-red) axis."""

        SCALE_B = 200.0
        """Chromaticity multiplier for the b* (blue-yellow) axis."""

        THRESHOLD = 216 / 24389
        """Cutoff (delta^3) between the cubic-root and linear segments
        of the CIELAB transform."""

        SLOPE = 841 / 108
        """Slope of the linear segment used below `THRESHOLD`."""

        INTERCEPT = 16 / 116
        """Offset of the linear segment used below `THRESHOLD`, chosen
        so it meets the cubic-root segment exactly at `THRESHOLD`."""

    # --- Rec. 601 Luminance Coefficients (Luma) ---
    class LUMA_601:
        """ITU-R BT.601 perceptual luma weights, RGB and RGBW."""

        RGB_R = 0.299
        """Red channel weight for standard RGB luminance."""

        RGB_G = 0.587
        """Green channel weight for standard RGB luminance."""

        RGB_B = 0.114
        """Blue channel weight for standard RGB luminance."""

        RGB_W = 0.114
        """Fallback luminance weight for a legacy white channel."""

        RGBW_R = 0.1645
        """Red channel weight for RGBW luminance."""

        RGBW_G = 0.3229
        """Green channel weight for RGBW luminance."""

        RGBW_B = 0.0627
        """Blue channel weight for RGBW luminance."""

        RGBW_W = 0.0627
        """White channel weight for RGBW luminance."""

    # --- sRGB to XYZ Matrix Row Weights ---
    class SRGB_TO_XYZ:
        """Linear sRGB -> CIE 1931 XYZ transform coefficients."""

        R_X = 0.4124564
        """Red channel's contribution to the destination X coordinate."""

        R_Y = 0.2126729
        """Red channel's contribution to Y (sRGB luminance)."""

        R_Z = 0.0193339
        """Red channel's contribution to the destination Z coordinate."""

        G_X = 0.3575761
        """Green channel's contribution to the destination X coordinate."""

        G_Y = 0.7151522
        """Green channel's contribution to Y (sRGB luminance)."""

        G_Z = 0.1191920
        """Green channel's contribution to the destination Z coordinate."""

        B_X = 0.1804375
        """Blue channel's contribution to the destination X coordinate."""

        B_Y = 0.0721750
        """Blue channel's contribution to Y (sRGB luminance)."""

        B_Z = 0.9503041
        """Blue channel's contribution to the destination Z coordinate."""


class PaletteConstants:
    """Palette-id layout, and the firmware version that changed it.

    WLED's custom/usermod palette id ranges moved at firmware 16.0.0 --
    see `models.py`'s `_classify_mutable_palette_ids()`. Id layout
    validated against 5 real controllers spanning 2 pre-16 firmware
    versions and 2 chip families.
    """

    CUSTOM_PALETTE_ID_CHANGE_VERSION = (16, 0, 0)
    """First WLED version whose custom palette ids count down from 200."""

    WLED_CUSTOM_PALETTE_ID_BASE = 200
    """Highest custom palette id on WLED 16.0.0+ (customs count down)."""

    WLED_CUSTOM_PALETTE_ID_BASE_LEGACY = 255
    """Highest custom palette id before WLED 16.0.0 (no usermod range)."""

    WLED_USERMOD_PALETTE_ID_BASE = 255
    """Highest usermod palette id on WLED 16.0.0+ (usermods count down,
    separately from customs)."""

    WLED_USERMOD_PALETTE_MAX_COUNT = (
        WLED_USERMOD_PALETTE_ID_BASE - WLED_CUSTOM_PALETTE_ID_BASE
    )
    """Cap on usermod palettes (255 - 200 = 55), matching python-wled's
    own cap regardless of what `info.umpalcount` reports."""

    CUSTOM_PALETTE_MAX_ESP8266 = 10
    """Hard custom-palette slot cap on ESP8266 (`const.h`:
    `WLED_MAX_CUSTOM_PALETTES` is hardcoded to 10 on that platform,
    regardless of flash/heap). Detected via `info.arch`; see
    `Installation.push_palette()`."""

    CUSTOM_PALETTE_MAX_DEFAULT = 129
    """Custom-palette slot cap on every other platform (`const.h`:
    `WLED_CUSTOM_PALETTE_ID_BASE(200) - FIXED_PALETTE_COUNT(72) + 1`)."""


class APIRoutes:
    """WLED HTTP JSON API paths -- both used and merely documented.

    All paths are relative to `http://<device-ip>` and, unless noted,
    both accept and return JSON. Every route WLED documents is listed
    here even when wled_conductor doesn't call it, so the choice not to
    is visible and the constant is ready if a future tool needs it. See
    https://kno.wled.ge/interfaces/json-api/ for the full reference.
    """

    PRESETS = "/presets.json"
    """Every saved preset, keyed by preset id (string keys in JSON).

    `GET` shape: `{"<id>": {<state fields>, "n": "<name>", ...}, ...}`.
    Fetched in `Device.create()` and again by `Device._update_presets()`,
    both parsed into typed `State` objects via `State.presets_from_json()`.
    """

    FXDATA = "/json/fxdata"
    """[Effect metadata](https://kno.wled.ge/interfaces/json-api/#effect-metadata).

    `GET` shape: an array of compact, semicolon-delimited strings,
    index-aligned to effect id (e.g. `"!,!;;!;1;sx=24,pal=50"`); empty
    for an undeclared effect (e.g. Solid). Fetched once in
    `Device.create()` and handed to `parse_effect_metadata.
    parse_effects()`, which turns each entry into per-parameter
    labels/kinds/defaults.
    """

    JSON = "/json"
    """State, info, effect names and built-in palette names, combined.

    `GET` shape: `{"state": {...}, "info": {...}, "effects": [...],
    "palettes": [...]}`. The package's main read path --
    `Device.create()`, `status_update()` and `fetch_live()` all fetch
    this instead of the narrower `STATE`/`INFO`/`EFF` routes below,
    since one request covers everything a `Device` needs.
    `status_update()` applies the response to `self.state`/`info`/
    `effects`/`palette_names`; `fetch_live()` returns it unapplied, so
    a staged-but-unsynced layout survives.
    """

    PALX = "/json/palx"
    """Palette color-stop previews, including custom/usermod palettes.

    Paginated: `GET ...?page=<n>` returns `{"m": <max_page>,
    "p": {"<id>": [<stops>], ...}}`. `python-wled` has no paging
    support for this route (frenck/python-wled#2097), so
    `Device._fetch_palx_page()` calls it directly with `aiohttp`
    rather than through the `wled` client, walking pages until
    `page > m`. Used by `fetch_custom_palette_data()`/
    `setup_palette_index()` to build the palette distance index.
    """

    CFG = "/json/cfg"
    """The device's own hardware/network config.

    Not to be confused with `wled_conductor.InstallationConfig` --
    same name, unrelated object. `GET` shape (relevant part):
    `{"hw": {"led": {"ins": [{"pin": [...], "order": ..., "len": ...,
    "start": ...}, ...]}}, ...}`. Used by `Device.fetch_buses()` to
    build `Bus` objects -- the only source for physical GPIO/bus
    boundaries, since segments don't carry that mapping. Fetched
    lazily (not in `create()`), since most tools never need it.
    """

    STATE = "/json/state"
    """The state object alone (`bri`, `on`, `seg[]`, ...).

    Used as the `POST` target for `Device.post_state()`: sends a
    partial state command and replaces `self.state` with WLED's
    response. Not used for reading -- `JSON` covers that.
    """

    INFO = "/json/info"
    """The info object alone (version, LED count, `cpalcount`, ...).

    Not used -- `self.info` is already populated from the `info` key
    `JSON` returns on every connect/refresh, so a dedicated fetch would
    be redundant. Recorded for a future tool that wants only this.
    """

    SI = "/json/si"
    """State and info combined, without effects/palettes.

    Not used -- `JSON` already returns both, plus effects/palettes,
    and nothing in the package needs to trim that difference off a
    request.
    """

    NODES = "/json/nodes"
    """Other WLED devices this controller has discovered on the network.

    Not used -- controllers are addressed by IP from
    `InstallationConfig`/`ControllerConfig`, never discovered, so this
    route has no consumer.
    """

    PINS = "/json/pins"
    """Pin allocations. Available since WLED 16.0.0.

    Not used -- the package doesn't manage GPIO pins directly; bus
    wiring is read from `CFG`'s `hw.led.ins[].pin` instead.
    """

    LIVE = "/json/live"
    """Current LED colors, for a live preview.

    Only present in builds with the `WLED_ENABLE_JSONLIVE` flag. Not
    used -- the live view reads `WS`'s live feed, which every build has.
    """

    WS = "/ws"
    """The WebSocket: state pushes, and the binary live feed.

    `Device.fetch_live_frame()` sends `{"lv": true}` here for one frame
    of the feed the WLED UI's Peek shows.
    """

    EFF = "/json/eff"
    """Array of effect names, index-aligned to effect id.

    Not used -- `self.effects` already comes from `JSON`'s `effects`
    key on every connect/refresh.
    """

    UPLOAD = "/upload"
    """Raw filesystem file upload -- not part of the `/json/*` dispatcher.

    `POST`, multipart, PIN-gated the same as `CFG`. Confirmed against
    firmware source (`wled_server.cpp: handleUpload()`, registered via
    ESPAsyncWebServer's `onFileUpload` callback at `/upload`, so the
    multipart field name is irrelevant -- it fires per uploaded file
    regardless): the upload's filename becomes the exact path written
    (a leading `/` is added if missing), and if that filename contains
    both `"palette"` and `".json"`, WLED reloads custom palettes live, no
    reboot. Used by `Device._post_upload()`/`write_custom_palette()` to
    write a specific `/paletteN.json`, the mechanism behind
    `Installation.push_palette()`/`propagate_palette()`.
    """
