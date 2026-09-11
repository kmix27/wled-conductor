"""wled_control: a multi-device control layer on top of the WLED JSON API.

WLED's own UI (and its underlying API) is scoped to one controller. Real
installations are often driven by several controllers at once -- e.g. a large
structure wired across two or more boards to stay under per-channel pixel/
current limits. This package's ``Installation`` class merges named segments
from multiple ``Device`` objects into a single flat namespace, so you can
address a fixture by its physical name/location and have it resolve to the
right controller + segment automatically.

    from wled_control import Installation, Segment

    MY_INSTALL = {
        "c0": {"ip": "192.0.2.10", "named_segments": {"strings": [...]}},
        "c1": {"ip": "192.0.2.11", "named_segments": {"strings": [...]}},
    }
    install = await Installation.create(MY_INSTALL)
    await install.set_layout("strings").sync()
    await install.seg(seg_kwd="string", bri=120).sync()
"""

from ._async import gather_await
from .boundary_finder import BoundaryIndexStore, DeviceIdentity
from .config import ConfigChangedOnDisk, ConfigError, ControllerConfig, InstallationConfig, LayoutEntry
from .colors import CTemp, CVal, Color, Colors, LEDUtils, ColorUtils, PaletteColor, ColorComponent, ColorConstants
from .device import Device
from .device_state import AppliedLayout, DeviceStateStore
from .installation import Installation
from .models import Segment, State, Palette, StateDefinedPalette, DevicePalettes
from .segment_diff import (
    DiffContext,
    DiffKind,
    FieldDiff,
    LayoutDriftReport,
    SegmentDiff,
    StateDiff,
    Verdict,
    diff_segments,
    diff_states,
)

__all__ = [
    "gather_await",
    "BoundaryIndexStore",
    "DeviceIdentity",
    "CTemp",
    "CVal",
    "Color",
    "Colors",
    "LEDUtils",
    "Device",
    "AppliedLayout",
    "DeviceStateStore",
    "Installation",
    "InstallationConfig",
    "ControllerConfig",
    "LayoutEntry",
    "ConfigError",
    "ConfigChangedOnDisk",
    "Segment",
    "State",
    "ColorUtils",
    "PaletteColor",
    "ColorComponent",
    "Palette",
    "StateDefinedPalette",
    "DevicePalettes",
    "ColorConstants",
    "DiffContext",
    "DiffKind",
    "FieldDiff",
    "LayoutDriftReport",
    "SegmentDiff",
    "StateDiff",
    "Verdict",
    "diff_segments",
    "diff_states",
]

__version__ = "0.1.2"
