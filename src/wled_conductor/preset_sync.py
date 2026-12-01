"""Record of which preset ids are installation-synced.

A synced preset is one `Installation.sync_save()` wrote with the same
content across controllers, as opposed to one saved by hand in the WLED
app. `presets.json` alone can't tell them apart, so this store is the
only place the distinction lives.

Keyed by preset id (a cross-device concept), then by
`DeviceIdentity.key` (not the config's controller name, which can be
reassigned to different hardware). `Installation.identity_by_ctrl` and
`ctrl_by_identity_key` translate between the two.

One file holds every installation's records. An installation reads and
clears only its own controllers' records, by passing their keys as
`identity_keys`. Every write re-reads the file first, so stores open
on the same file (one per installation) keep each other's writes.

A preset saved with segment bounds also records, per device, the layout
the device was on (`"layout"`, a `device_state` `"applied"` record), so
loading the preset later tells `Installation.sync()` which layout is live
again. Stored at `~/.wled_conductor/synced_presets.json`:

```json
{
  "23": {
    "mac:aabbccddeeff": {"name": "strings_overlay:shimmer",
                         "written_at": "2026-08-31T...",
                         "layout": {"layout": "strings_overlay",
                                    "at": "...", "fingerprint": "3f2a9c...",
                                    "entries": [{"id": 0, "start": 0, ...}]}},
    "mac:112233445566": {"name": "strings_overlay:shimmer",
                         "written_at": "2026-08-31T..."}
  }
}
```
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from wled_conductor._jsonfile import DATA_DIR

DEFAULT_STORE_PATH = DATA_DIR / "synced_presets.json"
"""Where the synced preset store lives by default."""


class SyncedPresetStore:
    """Which devices hold which installation-synced presets.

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

    def all_ids(self, identity_keys: Optional[Iterable[str]] = None) -> list[int]:
        """Return the synced preset ids, sorted.

        Args:
            identity_keys: Only ids recorded on at least one of these
                devices. Defaults to every device.

        Returns:
            The preset ids.
        """
        return sorted(int(k) for k in self._data if self.devices_for(int(k), identity_keys))

    def devices_for(
        self, preset_id: int, identity_keys: Optional[Iterable[str]] = None
    ) -> dict[str, dict]:
        """Return the devices recorded as holding a synced preset.

        Args:
            preset_id: The preset id.
            identity_keys: Only these devices' records. Defaults to
                every device.

        Returns:
            `{identity_key: {"name": ..., "written_at": ..., ["layout": ...]}}`,
            or `{}`.
        """
        records = self._data.get(str(preset_id), {})
        if identity_keys is None:
            return dict(records)
        keys = set(identity_keys)
        return {k: v for k, v in records.items() if k in keys}

    def is_synced(self, preset_id: int, identity_keys: Optional[Iterable[str]] = None) -> bool:
        """Return whether any device has a record for a preset id.

        Lets `sync_save()`'s range fill skip ids already claimed, even if
        not every controller has them yet (see
        `Installation.sync_coverage()`).

        Args:
            preset_id: The preset id.
            identity_keys: Only these devices count. Defaults to every
                device.

        Returns:
            `True` if at least one device is recorded.
        """
        return bool(self.devices_for(preset_id, identity_keys))

    def mark_synced(
        self,
        preset_id: int,
        name: str,
        identity_keys: list[str],
        layouts: Optional[dict[str, dict]] = None,
    ) -> None:
        """Record a preset as written to devices, timestamped now.

        Args:
            preset_id: The preset id.
            name: The preset name as written.
            identity_keys: The devices written to. Other devices' records
                for the id are kept.
            layouts: `{identity_key: applied record}` for devices whose
                preset carries a known layout. Devices not in it get no
                `"layout"`.
        """
        self.load()
        entry = self._data.setdefault(str(preset_id), {})
        written_at = datetime.now(timezone.utc).isoformat()
        for key in identity_keys:
            entry[key] = {"name": name, "written_at": written_at}
            if layouts and layouts.get(key):
                entry[key]["layout"] = layouts[key]
        self.save()

    def clear(self, ids: list[int], identity_keys: Optional[Iterable[str]] = None) -> None:
        """Forget the records for the given preset ids.

        Args:
            ids: The preset ids to forget.
            identity_keys: Only these devices' records; other devices'
                records for the ids are kept. Defaults to every device.
        """
        self.load()
        keys = None if identity_keys is None else set(identity_keys)
        for preset_id in ids:
            entry = self._data.get(str(preset_id), {})
            for key in list(entry):
                if keys is None or key in keys:
                    del entry[key]
            if not entry:
                self._data.pop(str(preset_id), None)
        self.save()
