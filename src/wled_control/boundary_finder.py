"""Locally-durable storage for found segment-boundary indices.

Part of wled_control roadmap item 3 (segment-boundary location tooling).
Three exploration approaches (ruler sweep, bisection, live slider) all feed
into the same capture step: once you've spotted where a boundary lives on a
physical string, you record it here as {label: index}, so it survives
Installation re-inits (kernel restarts, reconnects) instead of living only
in notebook memory. Feeds roadmap item 4 (the named-segment config
generator), which consumes exactly this {label: index} shape.

See Installation._identity_for/mark_boundary/get_boundaries/ruler_sweep in
installation.py for the integration point.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DEFAULT_STORE_PATH = Path.home() / ".wled_control" / "boundary_indices.json"


@dataclass(frozen=True)
class DeviceIdentity:
    """Snapshot of a controller's network identity at connect time.

    `mac` is the primary, stable storage key -- survives IP reassignment
    (DHCP lease renewal, static-IP changes) since it's tied to the NIC, not
    the network config. Also survives moving a controller from WiFi to its
    onboard Ethernet: WLED's own firmware always reports the WiFi radio's
    MAC in `info.mac` regardless of which interface is actually carrying
    traffic (confirmed by reading wled.cpp -- `escapedMac = WiFi.macAddress()`
    is set unconditionally at boot), so that migration doesn't look like a
    hardware swap here.

    `ip` is tracked as last-seen metadata (useful for debugging, and as a
    fallback key on firmware/devices where mac isn't available). `name` is
    the human-assigned ctr_name from Installation config -- cross-referenced
    for lookup/warnings, but never used as the storage key, since a config
    label can be retyped, reused, or silently reassigned to different
    hardware in a way MAC/IP can't. `device_id` is WLED's info.deviceId
    (added 16.0.0, derived from mac) -- tracked as metadata only, since it
    rises and falls with mac and doesn't add an independent stability
    signal, and is absent entirely on pre-0.16 firmware.
    """

    mac: Optional[str] = None
    ip: Optional[str] = None
    name: Optional[str] = None
    device_id: Optional[str] = None

    @property
    def key(self) -> str:
        """Storage key: mac if known, else ip. Raises if neither is known --
        there's nothing durable to key on in that case."""
        if self.mac:
            return f"mac:{self.mac}"
        if self.ip:
            return f"ip:{self.ip}"
        raise ValueError(
            "DeviceIdentity has neither mac nor ip; can't derive a durable "
            "storage key. Check that Device exposes device info correctly."
        )


class BoundaryIndexStore:
    """Persists found segment-boundary indices to a local JSON file, keyed
    by hardware identity (MAC, falling back to IP) rather than the
    human-assigned controller name.

    Why not key on name: a config-level label can be retyped, reused across
    installs, or reassigned to a replacement controller, and a boundary
    index found on one physical LED string is actively wrong if silently
    applied to a different one after a hardware swap -- defining segment
    bounds isn't something you want to redo because of a silent mismatch.

    On-disk shape:
        {
          "mac:aabbccddeeff": {
            "ip": "192.0.2.10",
            "name": "t0",
            "device_id": "...",
            "boundaries": {"branch_fork": 47, ...}
          },
          ...
        }

    Migration: if hardware is physically swapped (new board, new MAC) but
    should inherit an existing name's recorded boundaries (e.g. the same
    LED string re-wired into a replacement controller), call `rekey()`
    explicitly. This never happens automatically -- silently merging records
    on a name match alone is exactly the kind of misattribution this keying
    scheme exists to prevent. `mark()` will warn (not silently diverge) if
    it notices a name pointing at a different identity than before, so a
    swap doesn't go unnoticed.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else DEFAULT_STORE_PATH
        self._data: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True))

    def _entry_for(self, identity: DeviceIdentity, *, create: bool = False) -> Optional[dict]:
        key = identity.key
        entry = self._data.get(key)
        if entry is None and create:
            entry = {
                "ip": identity.ip,
                "name": identity.name,
                "device_id": identity.device_id,
                "boundaries": {},
            }
            self._data[key] = entry
        if entry is not None:
            # Keep last-seen ip/name/device_id metadata current -- normal
            # drift (DHCP renewal, a rename), not a hardware swap.
            if identity.ip:
                entry["ip"] = identity.ip
            if identity.name:
                entry["name"] = identity.name
            if identity.device_id:
                entry["device_id"] = identity.device_id
        return entry

    def _warn_if_name_points_elsewhere(self, identity: DeviceIdentity) -> None:
        """If this identity's key is new but some OTHER key on file shares
        this name, that name's hardware identity has changed since it was
        last recorded -- likely a controller swap. Warn instead of silently
        starting a disconnected fresh record with no trace of the old one."""
        if identity.key in self._data or not identity.name:
            return
        matches = [k for k, v in self._data.items() if v.get("name") == identity.name]
        if matches:
            warnings.warn(
                f"Controller '{identity.name}' now answers as {identity.key}, "
                f"but boundary records exist under {matches} for this name -- "
                f"hardware may have been swapped. Starting a fresh, empty "
                f"record under {identity.key}. If the same physical LED "
                f"string is still attached, call "
                f"store.rekey({matches[0]!r}, new_identity=...) to carry "
                f"the old boundaries forward instead of losing them.",
                RuntimeWarning,
            )

    def mark(self, identity: DeviceIdentity, label: str, index: int) -> None:
        """Record (or overwrite) a found boundary index. Saves immediately."""
        self._warn_if_name_points_elsewhere(identity)
        entry = self._entry_for(identity, create=True)
        entry["boundaries"][label] = index
        self.save()

    def forget(self, identity: DeviceIdentity, label: str) -> None:
        entry = self._entry_for(identity)
        if entry:
            entry["boundaries"].pop(label, None)
            self.save()

    def get(self, identity: DeviceIdentity) -> dict[str, int]:
        entry = self._entry_for(identity)
        return dict(entry["boundaries"]) if entry else {}

    def find_by_name(self, name: str) -> dict[str, dict]:
        """All stored keys currently or previously associated with a given
        ctr_name -- useful for spotting stale/duplicate entries after a swap
        that hasn't been rekeyed yet."""
        return {k: v for k, v in self._data.items() if v.get("name") == name}

    def rekey(self, old_key: str, new_identity: DeviceIdentity, *, keep_old: bool = False) -> None:
        """Explicitly port an existing record to a new hardware identity --
        e.g. after physically replacing a controller but re-wiring the same
        LED string into it. Never happens automatically. Existing
        boundaries under the new identity (if any) take precedence on
        label collisions."""
        if old_key not in self._data:
            raise KeyError(f"No boundary record found under {old_key!r}")
        old_entry = self._data[old_key]
        new_key = new_identity.key
        merged = self._data.get(new_key, {"boundaries": {}})
        merged["ip"] = new_identity.ip or merged.get("ip")
        merged["name"] = new_identity.name or old_entry.get("name")
        merged["device_id"] = new_identity.device_id or merged.get("device_id")
        merged["boundaries"] = {**old_entry.get("boundaries", {}), **merged.get("boundaries", {})}
        self._data[new_key] = merged
        if not keep_old:
            del self._data[old_key]
        self.save()

    def all(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self._data.items()}

    def __repr__(self) -> str:
        return f"BoundaryIndexStore({self.path}): {self._data}"
