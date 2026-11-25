"""wled_conductor: a multi-device control layer on top of the WLED JSON API.

WLED's UI and API are scoped to one controller, but real installations are
often driven by several (e.g. a large structure wired across boards to
stay under per-channel pixel and current limits). `Installation` merges
the named segments of several `Device` objects into one namespace, so a
fixture is addressed by name and resolves to the right controller and
segment automatically.

Example:
    ```python
    from wled_conductor import Installation, Segment

    MY_INSTALL = {
        "c0": {"ip": "192.0.2.10", "named_segments": {"strings": [...]}},
        "c1": {"ip": "192.0.2.11", "named_segments": {"strings": [...]}},
    }
    inst = await Installation.create(MY_INSTALL)
    await inst.set_layout("strings").sync()
    await inst.seg(seg_kwd="string", bri=120).sync()
    ```
"""

from ._async import gather_await
from .boundary_finder import BoundaryIndexStore, DeviceIdentity
from .config import ConfigChangedOnDisk, ConfigError, ControllerConfig, InstallationConfig, LayoutEntry
from .colors import CTemp, CVal, Color, LEDUtils, ColorUtils, PaletteColor, ColorComponent
from .named_colors import Colors
from .const import (ColorConstants, PaletteConstants, APIRoutes)
from .device import Device
from .device_state import AppliedLayout, DeviceStateStore
from .effects import Effect, EffectCatalog, EffectParam
from .installation import Installation
from .live_stream import LiveFeed, ViewStream
from .live_view import (
    DraftLine,
    Drawing,
    EditChanged,
    LiveFeedTimeout,
    LiveFrame,
    Stroke,
    View,
    ViewBinding,
    ViewCapture,
    ViewEdit,
)
from .log import show_log
from .models import Segment, State
from .push_log import PushedController, PushLog, PushRecord, PushRecords
from .recording import Recorder, Recording, Recordings
from .runs import Run
from .view_server import ViewServer
from .palettes import Palette, PaletteCatalog, PaletteGradient, PaletteRow
from .segment_diff import (
    DiffContext,
    DiffKind,
    FieldDiff,
    LayoutDriftReport,
    LayoutDriftReports,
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
    "PushLog",
    "PushRecord",
    "PushRecords",
    "PushedController",
    "Recorder",
    "Recording",
    "Recordings",
    "Effect",
    "EffectCatalog",
    "EffectParam",
    "Installation",
    "DraftLine",
    "Drawing",
    "EditChanged",
    "LiveFeed",
    "LiveFeedTimeout",
    "LiveFrame",
    "Run",
    "Stroke",
    "View",
    "ViewBinding",
    "ViewCapture",
    "ViewEdit",
    "ViewStream",
    "ViewServer",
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
    "PaletteCatalog",
    "PaletteGradient",
    "PaletteRow",
    "PaletteConstants",
    "ColorConstants",
    "DiffContext",
    "DiffKind",
    "FieldDiff",
    "LayoutDriftReport",
    "LayoutDriftReports",
    "SegmentDiff",
    "StateDiff",
    "Verdict",
    "diff_segments",
    "diff_states",
    "show_log",
    "APIRoutes"
]

__version__ = "0.1.2"
