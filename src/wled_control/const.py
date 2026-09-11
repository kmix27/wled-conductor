"""Shared constants."""

MIN_PRESET_ID = -1
"""Lowest preset id value WLED reports (`-1` means no preset)."""
MAX_PRESET_ID = 250
"""Highest preset id WLED supports."""




class ColorConstants:
    """Global configuration constants for color space conversions and hardware mapping."""

    # --- Bounds Verification ---
    MIN_INT_VALUE = 0
    """Minimum allowable integer value for an 8-bit color channel."""
    
    MAX_INT_VALUE = 255
    """Maximum allowable integer value for an 8-bit color channel."""
    
    MIN_FLOAT_VALUE = 0.0
    """Minimum allowable floating-point value for a normalized color channel."""
    
    MAX_FLOAT_VALUE = 1.0
    """Maximum allowable floating-point value for a normalized color channel."""

    # --- Hardware Physical Offsets ---
    WHITE_EFFICIENCY = 1.0
    """Efficiency scalar applied to the dedicated white LED channel to balance it against RGB."""
    
    RGB_HEADROOM = 0.85
    """Headroom scaling factor to prevent overdriving RGB channels when blending with white."""

    GAMMA_EXPONENT = 2.2
    """The standard power exponent used for gamma decoding to linearize sRGB signal inputs."""

    HUE_DEGREE_SCALAR = 360
    """Scale factor for converting colorsys.rgb_to_hls hue to degrees"""

    # --- D65 White Point Reference Coordinates ---
    class D65:
        """CIE standard D65 illuminant coordinates under the 2-degree standard observer."""
        
        X = 0.95047
        """Normalized X tristimulus value for the D65 reference white."""
        
        Y = 1.00000
        """Normalized Y tristimulus value for the D65 reference white (always 1.0)."""
        
        Z = 1.08883
        """Normalized Z tristimulus value for the D65 reference white."""

    # --- CIELAB Mathematical Curve Parameters ---
    class LAB:
        """Scale factors, offsets, and thresholds defined by the CIE for CIELAB transformations."""
        
        SCALE_L = 116.0
        """Multiplication factor used to scale the Lightness (L*) channel."""
        
        OFFSET_L = 16.0
        """Subtractive constant used to shift the Lightness (L*) channel baseline."""
        
        SCALE_A = 500.0
        """Chromaticity multiplier for the a* (green-red) color axis."""
        
        SCALE_B = 200.0
        """Chromaticity multiplier for the b* (blue-yellow) color axis."""
        
        THRESHOLD = 216 / 24389
        """Boundary point (delta^3) separating the cubic root and linear segments of the transform."""
        
        SLOPE = 841 / 108
        """The constant slope multiplier applied to the linear segment for darker values."""
        
        INTERCEPT = 16 / 116
        """The constant offset intercept applied to the linear segment to ensure a smooth transition."""

    # --- Rec. 601 Luminance Coefficients (Luma) ---
    class LUMA_601:
        """Perceptual luma weights conforming to the ITU-R BT.601 standard for RGB and RGBW hardware configurations."""
        
        RGB_R = 0.299
        """Red channel contribution to perceived luminance in a standard RGB setup."""
        
        RGB_G = 0.587
        """Green channel contribution to perceived luminance in a standard RGB setup."""
        
        RGB_B = 0.114
        """Blue channel contribution to perceived luminance in a standard RGB setup."""
        
        RGB_W = 0.114
        """Fallback luminance weight applied to a legacy white channel component."""

        RGBW_R = 0.1645
        """Scaled red channel contribution to perceived luminance adjusted for RGBW systems."""
        
        RGBW_G = 0.3229
        """Scaled green channel contribution to perceived luminance adjusted for RGBW systems."""
        
        RGBW_B = 0.0627
        """Scaled blue channel contribution to perceived luminance adjusted for RGBW systems."""
        
        RGBW_W = 0.0627
        """Scaled white channel contribution to perceived luminance in active RGBW mixing operations."""

    # --- sRGB to XYZ Matrix Row Weights ---
    class SRGB_TO_XYZ:
        """Linear transformation coefficients used to map primary sRGB color channels into CIE 1931 XYZ space."""
        
        R_X = 0.4124564
        """Contribution weight of the linear Red channel to the destination X coordinate."""
        
        R_Y = 0.2126729
        """Contribution weight of the linear Red channel to the destination Y coordinate (sRGB Luminance)."""
        
        R_Z = 0.0193339
        """Contribution weight of the linear Red channel to the destination Z coordinate."""

        G_X = 0.3575761
        """Contribution weight of the linear Green channel to the destination X coordinate."""
        
        G_Y = 0.7151522
        """Contribution weight of the linear Green channel to the destination Y coordinate (sRGB Luminance)."""
        
        G_Z = 0.1191920
        """Contribution weight of the linear Green channel to the destination Z coordinate."""

        B_X = 0.1804375
        """Contribution weight of the linear Blue channel to the destination X coordinate."""
        
        B_Y = 0.0721750
        """Contribution weight of the linear Blue channel to the destination Y coordinate (sRGB Luminance)."""
        
        B_Z = 0.9503041
        """Contribution weight of the linear Blue channel to the destination Z coordinate."""

class PaletteConstants:
    """
    ID space and firmware version constants for palettes
    Id layout validated on 5 controllers (2 pre-16 versions, 2 chip families).
    """
    CUSTOM_PALETTE_ID_CHANGE_VERSION = (16, 0, 0)
    """First WLED version whose custom palette ids count down from 200."""
    WLED_CUSTOM_PALETTE_ID_BASE = 200
    """Highest custom palette id on WLED 16.0.0+ (customs count down)."""
    WLED_CUSTOM_PALETTE_ID_BASE_LEGACY = 255
    """Highest custom palette id before WLED 16.0.0 (no usermod range)."""
    WLED_USERMOD_PALETTE_ID_BASE = 255
    """Highest usermod palette id on WLED 16.0.0+ (usermods count down)."""
    WLED_USERMOD_PALETTE_MAX_COUNT = WLED_USERMOD_PALETTE_ID_BASE - WLED_CUSTOM_PALETTE_ID_BASE  # 55
    """Cap on usermod palettes (255 - 200), matching python-wled's cap."""


class APIRoutes:
    """Valid paths for the wled api."""

    PRESETS = "/presets.json"
    """Device presets"""
    
    FXDATA = "/json/fxdata"
    """[Effect metadata](https://kno.wled.ge/interfaces/json-api/#effect-metadata)"""

    JSON = "/json"
    """State, info, effect names and built-in palette names combined in one object."""

    PALX = "/json/palx"
    """Palette color previews, including custom and usermod palettes. Paginated, use ?page= and the m key in the response (highest page number)."""
    
    CFG = "/json/cfg"
    """The configuration object for the device (not wled_control.Installation cfg)"""
    
    STATE = "/json/state"
    """The [state object](https://kno.wled.ge/interfaces/json-api/#state-object)."""
    
    INFO = "/json/info"
    """The [info object](https://kno.wled.ge/interfaces/json-api/#info-object)."""

    SI = "/json/si"
    """State and info combined. """

    NODES = "/json/nodes"
    """Other WLED devices discovered on the network."""

    PINS = "/json/pins"
    """Pin allocations. (available since 16.0.0)"""

    LIVE = "/json/live"
    """Current colors of the LEDs, for a live preview. Only in builds with the WLED_ENABLE_JSONLIVE flag."""

    EFF = "/json/eff"
    """Array of effect names."""


