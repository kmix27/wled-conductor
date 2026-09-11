"""Device facts: which layout was last pushed to each controller, and
exactly what was sent (roadmap item 14 section B, decision 5).

The first fact that dies with a Python session is which layout each
controller is on. ``layout_drift()`` can infer it from live geometry, but
inference is ambiguous for layouts that share geometry and blind after a
reboot without a boot preset -- and a ``LAYOUT`` diff against the *current*
CFG can't tell "the device drifted" from "the CFG was edited since the
layout was applied". This store remembers what was actually pushed, so
both questions have an answer in a fresh session.

Trust order: the CFG (dict or file) stays authoritative for everything
authored. This store only describes what was pushed and when -- it never
modifies the CFG, device-side names never flow back into it, and nothing
is ever pushed from it automatically.

Written only by ``Device.update()`` after a push that applied a staged
layout succeeded (``Installation.set_layout(...).sync()``); read by
``Device.create()`` to seed ``active_layout``/``applied_layout``
(source ``"stored"``).

On-disk location: ``~/.wled_control/device_state.json`` (overridable per
store). Keyed by ``DeviceIdentity.key`` (mac, else ip) -- not the CFG's
``ctrl_name`` label, same reasoning as the other stores. Unlike
``BoundaryIndexStore``/``SyncedPresetStore`` it re-reads the file on every
call and writes read-modify-write atomically, so two ``Device`` objects
(or two notebook kernels) recording pushes never overwrite each other's
entries with a stale in-memory copy.

On-disk shape (``"schema"`` = ``SCHEMA_VERSION``; a newer schema is
refused, see ``_jsonfile.check_schema()``):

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
               "rev": false, "mi": false, "grp": 1, "spc": 0, "of": 0, "bm": 0},
              ...
            ]
          },
          "log": [
            {"at": "...", "layout": "split", "fingerprint": "3f2a9c...", "segments": 6},
            ...
          ]
        }
      }
    }

``entries`` are ``{"id": ..., **segment_diff.layout_command_fields()}``
per layout entry -- the structure ``set_layout()`` sends (geometry, the
CFG name as ``n``, the structural fields with firmware defaults filled in,
2D fields when set). Appearance seeded onto brand-new ids
(``inherit_appearance``) is deliberately not recorded: a layout is
structure only. ``log`` keeps the last ``LOG_LIMIT`` pushes (oldest first);
``ip``/``name`` are last-seen metadata only.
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
SCHEMA_VERSION = 1
LOG_LIMIT = 20


def fingerprint(entries: Sequence[dict]) -> str:
    """Stable short hash of a list of pushed entries (key order doesn't
    matter). Equal fingerprints mean ``set_layout()`` would send exactly
    the same structure."""
    blob = json.dumps(list(entries), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class AppliedLayout:
    """What was last pushed to one controller by ``set_layout()``.

    ``source`` is ``"session"`` when this ``Device`` pushed it itself,
    ``"stored"`` when it was read from ``device_state.json`` at
    ``create()`` time. ``layout`` can be ``None`` for a push made through
    ``Device.stage_layout()`` without a layout name."""

    layout: Optional[str]
    entries: tuple[dict, ...]
    at: str
    fingerprint: str
    source: str = "session"

    def as_layout_entries(self) -> list[tuple[str, Segment]]:
        """The pushed entries as ``(name, Segment)`` layout entries, so
        they can go through the same ``LAYOUT`` comparison as a CFG layout
        (``segment_diff.compare_layout()``)."""
        out = []
        for e in self.entries:
            fields = {k: v for k, v in e.items() if k != "id"}
            out.append((e.get("n") or "", Segment(id=e["id"], **fields)))
        return out

    def to_record(self) -> dict:
        return {
            "layout": self.layout,
            "at": self.at,
            "fingerprint": self.fingerprint,
            "entries": [dict(e) for e in self.entries],
        }

    @classmethod
    def from_record(cls, rec: dict, source: str = "stored") -> "AppliedLayout":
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
        entries = tuple(dict(e) for e in entries)
        return cls(
            layout=layout,
            entries=entries,
            at=datetime.now(timezone.utc).isoformat(),
            fingerprint=fingerprint(entries),
            source="session",
        )


class DeviceStateStore:
    """Read-on-every-call, atomic read-modify-write on every record -- see
    the module docstring for why this store (unlike the older ones) never
    trusts an in-memory copy."""

    def __init__(self, path: Optional[Path] = None, log_limit: int = LOG_LIMIT):
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self.log_limit = log_limit

    def __repr__(self) -> str:
        return f"DeviceStateStore({self.path})"

    def _load(self) -> dict:
        if not self.path.exists():
            return {"schema": SCHEMA_VERSION, "devices": {}}
        data = read_json(self.path)
        check_schema(data, self.path, SCHEMA_VERSION)
        devices = data.get("devices")
        if not isinstance(devices, dict):
            raise ValueError(f"{self.path}: \"devices\" must be an object")
        return data

    def applied(self, identity: DeviceIdentity) -> Optional[AppliedLayout]:
        """The last layout recorded for this controller, or ``None``."""
        rec = (self._load()["devices"].get(identity.key) or {}).get("applied")
        return AppliedLayout.from_record(rec, source="stored") if rec else None

    def log(self, identity: DeviceIdentity) -> list[dict]:
        """This controller's push log, oldest first (at most ``log_limit``)."""
        return list((self._load()["devices"].get(identity.key) or {}).get("log") or [])

    def record_applied(self, identity: DeviceIdentity, applied: AppliedLayout) -> None:
        """Record a successful layout push: replaces the controller's
        ``applied`` record and appends to its bounded log."""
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
        """Drop everything recorded for one controller (e.g. hardware
        retired). Nothing else calls this."""
        data = self._load()
        if data["devices"].pop(identity.key, None) is not None:
            atomic_write_json(self.path, data, sort_keys=True)
