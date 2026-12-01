"""Record of which custom palettes are installation-synced, and their names.

A synced custom palette is one `Installation.push_palette()` (or
`propagate_palette()`) wrote with the same gradient data across
controllers, as opposed to one created by hand through WLED's own
`/cpal.htm` UI and never propagated. `/json/palx` alone can't tell them
apart, and WLED doesn't name custom palettes, so this store is where
both the distinction and the name live. Device catalogs read it, so a
synced palette is `inst.palettes.<Name>` on every controller that has
it (see `palettes`).

Keyed by slot, then by `DeviceIdentity.key` (not the config's controller
name, which can be reassigned to different hardware). A slot is the
custom palette's file, `/palette<slot>.json`, which is the same on every
firmware: it's id `200 - slot` on WLED 16.0+ and `255 - slot` before.
One file holds every installation's records; everything that reads it
asks about one device at a time (`names_for()`). Every write re-reads
the file first, so stores open on the same file (one per installation)
keep each other's writes. Stored at `~/.wled_conductor/synced_palettes.json`:

```json
{
  "2": {
    "mac:aabbccddeeff": {"name": "dusk", "written_at": "2026-10-12T..."},
    "mac:112233445566": {"name": "dusk", "written_at": "2026-10-12T..."}
  }
}
```

Like `SyncedPresetStore` (`preset_sync.py`), it only checks its own
records: a palette edited in WLED's UI afterwards still counts as synced.

Also holds `build_custom_palette_stops()`/`_ensure_terminal_stop()`, the
two pure helpers that build/repair WLED's gradient-stop shape before any
write -- kept alongside the store since both the push path and the
store exist for the same feature (`Installation.push_palette()`/
`propagate_palette()`).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

from wled_conductor.colors import Color
from wled_conductor._jsonfile import DATA_DIR

DEFAULT_STORE_PATH = DATA_DIR / "synced_palettes.json"
"""Where the synced palette store lives by default."""

MAX_GRADIENT_STOPS = 18
"""WLED's hard cap on gradient stops per custom palette (`byte tcp[72]`,
18 `[index, r, g, b]` groups -- `colors.cpp: loadCustomPalettes()`)."""


class SyncedPaletteStore:
    """Which devices hold which installation-synced custom palettes.

    Loads the whole file on construction. Each change re-reads it,
    applies the change and rewrites it.
    """

    def __init__(self, path: Optional[Path] = None):
        """Open a store, loading the file if it exists.

        Args:
            path: The store file. Defaults to `DEFAULT_STORE_PATH`.
        """
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self._data: dict[str, dict[str, dict]] = {}
        self.load()

    def load(self) -> None:
        """(Re)load the store from disk; empty if the file doesn't exist."""
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self) -> None:
        """Write the whole store to disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True))

    def all_slots(self) -> list[int]:
        """Return every synced custom-palette slot, sorted."""
        return sorted(int(k) for k in self._data)

    def devices_for(self, slot: int) -> dict[str, dict]:
        """Return the devices recorded as holding a synced palette.

        Args:
            slot: The custom-palette slot.

        Returns:
            `{identity_key: {"name": ..., "written_at": ...}}`, or `{}`.
        """
        return dict(self._data.get(str(slot), {}))

    def is_synced(self, slot: int) -> bool:
        """Return whether any device has a record for a slot.

        Args:
            slot: The custom-palette slot.

        Returns:
            `True` if at least one device is recorded.
        """
        return bool(self._data.get(str(slot)))

    def names_for(self, identity_key: str) -> dict[int, str]:
        """Return one device's synced palettes, by slot.

        What a device's palette catalog names its custom palettes from.

        Args:
            identity_key: The device's `DeviceIdentity.key`.

        Returns:
            `{slot: name}`; the name is `""` for a palette pushed without
            one.
        """
        return {
            int(slot): devices[identity_key]["name"]
            for slot, devices in self._data.items()
            if identity_key in devices
        }

    def mark_synced(self, slot: int, name: str, identity_keys: list[str]) -> None:
        """Record a palette as written to devices, timestamped now.

        Args:
            slot: The custom-palette slot.
            name: The palette's name (`""` for none).
            identity_keys: The devices written to. Other devices'
                records for the slot are kept.
        """
        self.load()
        entry = self._data.setdefault(str(slot), {})
        written_at = datetime.now(timezone.utc).isoformat()
        for key in identity_keys:
            entry[key] = {"name": name, "written_at": written_at}
        self.save()

    def forget(self, slot: int, identity_keys: list[str]) -> None:
        """Forget some devices' records for a slot, keeping the others'.

        Args:
            slot: The custom-palette slot.
            identity_keys: The devices to forget it on.
        """
        self.load()
        entry = self._data.get(str(slot), {})
        for key in identity_keys:
            entry.pop(key, None)
        if not entry:
            self._data.pop(str(slot), None)
        self.save()

    def clear(self, slots: list[int]) -> None:
        """Forget every record for the given slots.

        Args:
            slots: The custom-palette slots to forget.
        """
        self.load()
        for slot in slots:
            self._data.pop(str(slot), None)
        self.save()


def _ensure_terminal_stop(raw: list[list]) -> list[list]:
    """Append a terminal 255 stop if one isn't already present.

    WLED's gradient parser (`fastled_slim.h:
    loadDynamicGradientPalette()`) counts entries with `do {...} while
    (u.index != 255)`; its parse buffer is pre-filled with `0xFF`
    (`colors.cpp`), so without an explicit `index=255` entry, everything
    past the last real stop silently fades to white. Every custom
    palette this package writes must end in one, whether it was authored
    here (`build_custom_palette_stops()`) or read back from a device
    that already had a complete one.

    Args:
        raw: Gradient stops, `[[pos, r, g, b], ...]`, sorted by `pos`.

    Returns:
        `raw` unchanged if it already ends at 255, else `raw` plus one
        more stop at 255 duplicating the last stop's color.

    Raises:
        ValueError: If `raw` is empty.
    """
    if not raw:
        raise ValueError("Can't write an empty custom palette -- no gradient stops given.")
    if raw[-1][0] == 255:
        return raw
    last = raw[-1]
    return raw + [[255, *last[1:]]]


def build_custom_palette_stops(stops: list[tuple[int, Union[Color, "Colors"]]]) -> list[list]:
    """Build WLED's gradient-stop shape from `(position, color)` pairs.

    Positions don't need to be pre-sorted or unique -- WLED supports
    duplicate-position stops as deliberate hard edges. Always appends a
    terminal stop at 255 (see `_ensure_terminal_stop()`) unless the
    highest-position stop given is already at 255, so the result is
    always ready to write with `Device.write_custom_palette()`.

    Args:
        stops: `(position, color)` pairs; `position` is 0-255, `color` a
            `Color` or a `named_colors.Colors` member (unwrapped via
            `.value`).

    Returns:
        Gradient stops, `[[pos, r, g, b], ...]`, sorted by position
        (ties keep input order), terminated at 255.

    Raises:
        ValueError: If `stops` is empty, a position is out of 0-255, or
            too many stops are given to leave room for the terminal stop
            (`MAX_GRADIENT_STOPS` total, including it).
    """
    from wled_conductor.named_colors import Colors  # local import: avoids a cycle, mirrors Colors' own usage elsewhere

    if not stops:
        raise ValueError("build_custom_palette_stops() needs at least one (position, color) pair.")

    resolved: list[tuple[int, Color]] = []
    for pos, color in stops:
        if not (0 <= pos <= 255):
            raise ValueError(f"Gradient stop position must be 0-255, got {pos}.")
        resolved.append((pos, color.value if isinstance(color, Colors) else color))

    resolved.sort(key=lambda s: s[0])
    needs_terminator = resolved[-1][0] != 255
    max_explicit = MAX_GRADIENT_STOPS - (1 if needs_terminator else 0)
    if len(resolved) > max_explicit:
        raise ValueError(
            f"{len(resolved)} gradient stops given, but WLED allows at most "
            f"{MAX_GRADIENT_STOPS} per custom palette"
            + ("" if not needs_terminator else f" ({max_explicit} plus the terminal 255 stop)")
            + f" -- got {len(resolved)}."
        )

    raw = [[pos, color.red, color.green, color.blue] for pos, color in resolved]
    return _ensure_terminal_stop(raw)
