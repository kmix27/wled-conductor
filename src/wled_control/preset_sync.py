"""Locally-durable bookkeeping for which WLED preset ids are
"Installation-synced" -- i.e. written by Installation.sync_save() with
matching content intended across every controller in an Installation,
as opposed to a preset a device happens to hold from being saved by hand
in the WLED app, or from an unrelated wled_control call.

This is deliberately NOT derivable from presets.json alone: a populated
preset slot doesn't say who put it there or why, so this store is the
only place the "installation-synced" distinction lives at all -- same
reasoning as BoundaryIndexStore/PaletteIndexStore existing for their own
dimensions (see boundary_finder.py, palette_index.py).

Keyed at the top level by preset id (a cross-device concept -- id 23
either is or isn't the Installation's synced "shimmer" preset,
independent of which controller you're looking at), with a per-device
inner map keyed by DeviceIdentity.key (see boundary_finder.py -- NOT the
config-level ctr_name label, which can be retyped or reassigned to
different hardware in a way mac/ip can't). Installation.identity_by_ctrl/
ctrl_by_identity_key (built from each Device's own device_identity) are
the translation surface between ctr_name and identity.key that this
store's callers use.

On-disk location: ~/.wled_control/synced_presets.json -- same
one-JSON-file-per-store, whole-file-load/whole-file-save convention as
BoundaryIndexStore/PaletteIndexStore.

On-disk shape:

    {
      "23": {
        "mac:aabbccddeeff": {"name": "strings_overlay:shimmer", "written_at": "2026-08-31T..."},
        "mac:112233445566": {"name": "strings_overlay:shimmer", "written_at": "2026-08-31T..."}
      },
      ...
    }
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DEFAULT_STORE_PATH = Path.home() / ".wled_control" / "synced_presets.json"


class SyncedPresetStore:
    """Whole-file load on construction, in-memory mutation, whole-file
    save() after each write -- same convention as BoundaryIndexStore/
    PaletteIndexStore."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self._data: dict[str, dict[str, dict]] = {}
        self.load()

    def load(self) -> None:
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True))

    def all_ids(self) -> list[int]:
        return sorted(int(k) for k in self._data)

    def devices_for(self, preset_id: int) -> dict[str, dict]:
        """{identity_key: {"name":..., "written_at":...}} currently
        recorded as holding this synced preset id -- {} if none."""
        return dict(self._data.get(str(preset_id), {}))

    def is_synced(self, preset_id: int) -> bool:
        """True if ANY device has a recorded entry for this id -- used by
        sync_save()'s range-fill to skip ids that are already spoken for,
        even if not every current controller has caught up yet (see
        Installation.sync_coverage() for finding those gaps)."""
        return bool(self._data.get(str(preset_id)))

    def mark_synced(self, preset_id: int, name: str, identity_keys: list[str]) -> None:
        entry = self._data.setdefault(str(preset_id), {})
        written_at = datetime.now(timezone.utc).isoformat()
        for key in identity_keys:
            entry[key] = {"name": name, "written_at": written_at}
        self.save()

    def clear(self, ids: list[int]) -> None:
        for preset_id in ids:
            self._data.pop(str(preset_id), None)
        self.save()
