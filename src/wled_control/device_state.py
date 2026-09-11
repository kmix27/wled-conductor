"""Device facts: which layout was last pushed to each controller.

Which layout a controller is on is lost when a Python session ends.
`layout_drift()` can infer it from live geometry, but that's ambiguous
for layouts sharing geometry, and a diff against the current config
can't tell "the device drifted" from "the config was edited since". This
store remembers exactly what was pushed, so both questions have an answer
in a fresh session.

The config stays authoritative for everything authored: this store only
describes what was pushed and when, and nothing is ever pushed from it.
It's written by `Device.update()` after a successful layout push and read
by `Device.create()` to seed `active_layout`/`applied_layout` (source
`"stored"`).

Stored at `~/.wled_control/device_state.json`, keyed by
`DeviceIdentity.key` (MAC, else IP) rather than the config's controller
name. Every call re-reads the file and every write is an atomic
read-modify-write, so two devices or notebook kernels never overwrite
each other with a stale copy.

```json
{
  "schema": 1,
  "devices": {
    "mac:aabbccddeeff": {
      "ip": "192.0.2.10",
      "name": "t0",
      "applied": {
        "layout": "split",
        "at": "2026-09-11T02:14:05.123456+00:00",
        "fingerprint": "3f2a9c...",
        "entries": [
          {"id": 0, "start": 0, "stop": 150, "n": "t0_trunk",
           "rev": false, "mi": false, "grp": 1, "spc": 0, "of": 0, "bm": 0}
        ]
      },
      "log": [
        {"at": "...", "layout": "split", "fingerprint": "3f2a9c...",
         "segments": 6}
      ]
    }
  }
}
```

`entries` are `{"id": ..., **segment_diff.layout_command_fields()}` per
layout entry: exactly the structure `set_layout()` sends. Appearance
seeded onto new ids is not recorded, since a layout is structure only.
`log` keeps the last `LOG_LIMIT` pushes, oldest first; `ip`/`name` are
last-seen metadata only. A newer `"schema"` is refused.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from wled_control._jsonfile import atomic_write_json, check_schema, read_json
from wled_control.boundary_finder import DeviceIdentity
from wled_control.models import Segment

DEFAULT_STORE_PATH = Path.home() / ".wled_control" / "device_state.json"
"""Where the device-facts store lives by default."""
SCHEMA_VERSION = 1
"""The store file schema this version reads and writes."""
LOG_LIMIT = 20
"""How many pushes each controller's log keeps."""


def fingerprint(entries: Sequence[dict]) -> str:
    """Return a stable short hash of pushed layout entries.

    Key order doesn't matter. Equal fingerprints mean `set_layout()` would
    send exactly the same structure.

    Args:
        entries: The pushed entries.

    Returns:
        A 16-character hex digest.
    """
    blob = json.dumps(list(entries), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class AppliedLayout:
    """What `set_layout()` last pushed to one controller."""

    layout: Optional[str]
    """The layout name; `None` for a `stage_layout()` push without one."""
    entries: tuple[dict, ...]
    """The pushed entries, `{"id": ..., **layout_command_fields()}` each."""
    at: str
    """When it was pushed, as a UTC ISO 8601 timestamp."""
    fingerprint: str
    """`fingerprint()` of `entries`."""
    source: str = "session"
    """`"session"` if pushed by this `Device`, `"stored"` if read from disk."""

    def as_layout_entries(self) -> list[tuple[str, Segment]]:
        """Return the pushed entries as `(name, Segment)` layout entries.

        Lets them go through the same `LAYOUT` comparison as a config
        layout (`segment_diff.compare_layout()`).

        Returns:
            The entries, named by their pushed `n`.
        """
        out = []
        for e in self.entries:
            fields = {k: v for k, v in e.items() if k != "id"}
            out.append((e.get("n") or "", Segment(id=e["id"], **fields)))
        return out

    def to_record(self) -> dict:
        """Return the store's `"applied"` record for this layout.

        Returns:
            `{"layout", "at", "fingerprint", "entries"}`.
        """
        return {
            "layout": self.layout,
            "at": self.at,
            "fingerprint": self.fingerprint,
            "entries": [dict(e) for e in self.entries],
        }

    @classmethod
    def from_record(cls, rec: dict, source: str = "stored") -> "AppliedLayout":
        """Build from a store `"applied"` record.

        Args:
            rec: The record.
            source: The `source` to set.

        Returns:
            The applied layout (fingerprint recomputed if missing).
        """
        entries = tuple(dict(e) for e in rec.get("entries") or [])
        return cls(
            layout=rec.get("layout"),
            entries=entries,
            at=rec.get("at", ""),
            fingerprint=rec.get("fingerprint") or fingerprint(entries),
            source=source,
        )

    @classmethod
    def new(cls, layout: Optional[str], entries: Sequence[dict]) -> "AppliedLayout":
        """Build a record for a push made now, in this session.

        Args:
            layout: The layout name.
            entries: The pushed entries.

        Returns:
            The applied layout, timestamped now.
        """
        entries = tuple(dict(e) for e in entries)
        return cls(
            layout=layout,
            entries=entries,
            at=datetime.now(timezone.utc).isoformat(),
            fingerprint=fingerprint(entries),
            source="session",
        )


class DeviceStateStore:
    """The device-facts store (see the module docstring).

    Re-reads the file on every call and writes atomically, never trusting
    an in-memory copy.
    """

    def __init__(self, path: Optional[Path] = None, log_limit: int = LOG_LIMIT):
        """Open (or lazily create) a store file.

        Args:
            path: The store file. Defaults to `DEFAULT_STORE_PATH`.
            log_limit: How many pushes each controller's log keeps.
        """
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self.log_limit = log_limit

    def __repr__(self) -> str:
        return f"DeviceStateStore({self.path})"

    def _load(self) -> dict:
        """Read and validate the store (empty if the file doesn't exist)."""
        if not self.path.exists():
            return {"schema": SCHEMA_VERSION, "devices": {}}
        data = read_json(self.path)
        check_schema(data, self.path, SCHEMA_VERSION)
        devices = data.get("devices")
        if not isinstance(devices, dict):
            raise ValueError(f"{self.path}: \"devices\" must be an object")
        return data

    def applied(self, identity: DeviceIdentity) -> Optional[AppliedLayout]:
        """Return the last layout recorded for a controller.

        Args:
            identity: The controller's identity.

        Returns:
            The applied layout (source `"stored"`), or `None`.

        Raises:
            ValueError: If the store file is malformed.
            SchemaVersionError: If the store's schema is too new.
        """
        rec = (self._load()["devices"].get(identity.key) or {}).get("applied")
        return AppliedLayout.from_record(rec, source="stored") if rec else None

    def log(self, identity: DeviceIdentity) -> list[dict]:
        """Return a controller's push log.

        Args:
            identity: The controller's identity.

        Returns:
            `{"at", "layout", "fingerprint", "segments"}` records, oldest
            first, at most `log_limit`.
        """
        return list((self._load()["devices"].get(identity.key) or {}).get("log") or [])

    def record_applied(self, identity: DeviceIdentity, applied: AppliedLayout) -> None:
        """Record a successful layout push.

        Replaces the controller's `applied` record and appends to its
        bounded log.

        Args:
            identity: The controller's identity.
            applied: The pushed layout.

        Raises:
            OSError: If the file can't be written.
            ValueError: If the existing store file is malformed.
        """
        data = self._load()
        data["schema"] = SCHEMA_VERSION
        dev = data["devices"].setdefault(identity.key, {})
        dev["ip"] = identity.ip
        dev["name"] = identity.name
        dev["applied"] = applied.to_record()
        log = list(dev.get("log") or [])
        log.append(
            {
                "at": applied.at,
                "layout": applied.layout,
                "fingerprint": applied.fingerprint,
                "segments": len(applied.entries),
            }
        )
        dev["log"] = log[-self.log_limit:] if self.log_limit > 0 else []
        atomic_write_json(self.path, data, sort_keys=True)

    def forget(self, identity: DeviceIdentity) -> None:
        """Drop everything recorded for one controller (e.g. retired hardware).

        Args:
            identity: The controller's identity.
        """
        data = self._load()
        if data["devices"].pop(identity.key, None) is not None:
            atomic_write_json(self.path, data, sort_keys=True)
