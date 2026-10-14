"""Local cache of each device's built-in palette data.

Built-in palettes almost never change, but fetching them means paging
through all of `/json/palx`, and their blend distances are an O(n^2)
computation. This store keeps both, so `Device.update_palettes()` only
fetches and computes the small mutable (custom/usermod) part live. See
`Device.setup_palette_index()` (slow path), `Device.update_palettes()`
(fast path) and `Device.build_distance_data()`.

Stored at `~/.wled_conductor/palette_index.json`, keyed by
`DeviceIdentity.key`:

```json
{
  "mac:aabbccddeeff": {
    "ip": "192.0.2.10",
    "name": null,
    "device_id": "...",
    "ver": "16.0.1",
    "static_count": 72,
    "first_mutable_page": 9,
    "palcount": 78,
    "builtin_data": {"6": [...], "7": [...], "71": [...]},
    "bb_distance": {"6": [...], "7": [...]},
    "bb_top_n": 10
  }
}
```

`builtin_data` and `bb_distance` are keyed by palette id, 6 through
`static_count - 1`. The built-in count varies by firmware (66 on 0.16+, 65
before), so the range is always derived from a live `static_count`, never
hardcoded. State-defined ids 0-5 are never stored. `bb_distance` holds
only each built-in's `bb_top_n` nearest built-in neighbors: one ranked
lower can never make the global top N, and `bb_top_n` lets a larger
request detect the cache is insufficient. Ids are strings on disk;
`get()` converts them back to ints.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from wled_conductor.boundary_finder import DeviceIdentity
from wled_conductor._jsonfile import DATA_DIR

DEFAULT_STORE_PATH = DATA_DIR / "palette_index.json"
"""Where the palette index store lives by default."""


class PaletteIndexStore:
    """Per-device cache of built-in palette data and blend distances.

    Keyed by `DeviceIdentity`, like `BoundaryIndexStore`. Loads the whole
    file on construction and rewrites it after each change.
    """

    def __init__(self, path: Optional[Path] = None):
        """Open a store, loading the file if it exists.

        Args:
            path: The store file. Defaults to `DEFAULT_STORE_PATH`.
        """
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self._data: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        """(Re)load the store from disk; empty if the file doesn't exist."""
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self) -> None:
        """Write the whole store to disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True))

    def get(self, identity: DeviceIdentity) -> Optional[dict]:
        """Return a device's cached index entry.

        Args:
            identity: The device's identity.

        Returns:
            The entry, with `builtin_data`/`bb_distance` keyed by int
            palette id, or `None` if the device was never indexed.
        """
        raw = self._data.get(identity.key)
        if raw is None:
            return None
        entry = dict(raw)
        entry["builtin_data"] = {int(k): v for k, v in raw.get("builtin_data", {}).items()}
        if "bb_distance" in raw:
            entry["bb_distance"] = {int(k): v for k, v in raw["bb_distance"].items()}
        return entry

    def is_stale(self, identity: DeviceIdentity, live_static_count: int) -> bool:
        """Return whether a device's cached built-in block can't be trusted.

        Stale means never indexed, or the cached `static_count` differs
        from the live one (the static block shifted, e.g. after a firmware
        upgrade), so a full `setup_palette_index()` is needed. This only
        covers the built-in cache: mutable palettes are never cached and
        are always re-fetched.

        Args:
            identity: The device's identity.
            live_static_count: The device's current `static_count`.

        Returns:
            `True` if stale.
        """
        entry = self.get(identity)
        return entry is None or entry["static_count"] != live_static_count

    def set_index(
        self,
        identity: DeviceIdentity,
        *,
        static_count: int,
        builtin_data: dict[int, list],
        first_mutable_page: int,
        palcount: Optional[int],
        ver: Optional[str] = None,
    ) -> None:
        """Store a full slow-path index for a device, replacing any entry.

        Drops any cached `bb_distance`, since it was computed against the
        old built-in data; `Device.build_distance_data()` re-caches it.

        Args:
            identity: The device's identity.
            static_count: State-defined plus built-in palette count.
            builtin_data: `{palette_id: raw_gradient_stops}` for ids 6 to
                `static_count - 1`.
            first_mutable_page: The first `/json/palx` page holding a
                custom/usermod palette (past the last page if none).
            palcount: The device's `info.palcount`.
            ver: The device's firmware version.
        """
        self._data[identity.key] = {
            "ip": identity.ip,
            "name": identity.name,
            "device_id": identity.device_id,
            "ver": ver,
            "static_count": static_count,
            "first_mutable_page": first_mutable_page,
            "palcount": palcount,
            "builtin_data": {str(k): v for k, v in builtin_data.items()},
        }
        self.save()

    def set_bb_distance(
        self, identity: DeviceIdentity, bb_distance: dict[int, list], top_n: int
    ) -> None:
        """Cache a device's built-in x built-in blend-neighbor block.

        Args:
            identity: The device's identity.
            bb_distance: `{palette_id: [neighbor entries]}`, already
                trimmed to each id's `top_n` nearest (not trimmed here).
            top_n: The trim size, recorded as `bb_top_n` so a later,
                larger request can tell the cache is insufficient.

        Raises:
            KeyError: If the device has no index entry yet (run
                `setup_palette_index()` first).
        """
        key = identity.key
        if key not in self._data:
            raise KeyError(
                f"PaletteIndexStore has no palette index entry for {key!r} yet "
                "-- call Device.setup_palette_index() (or let "
                "update_palettes()/create() do it) before caching "
                "distance data."
            )
        self._data[key]["bb_distance"] = {str(k): v for k, v in bb_distance.items()}
        self._data[key]["bb_top_n"] = top_n
        self.save()

    def all(self) -> dict[str, dict]:
        """Return a shallow copy of every raw entry, by identity key.

        Returns:
            `{identity_key: entry}` with string-keyed ids, as on disk.
        """
        return {k: dict(v) for k, v in self._data.items()}

    def __repr__(self) -> str:
        return f"PaletteIndexStore({self.path}): {self._data}"
