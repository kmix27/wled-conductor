"""Locally-durable storage for found segment-boundary indices.

Part of wled_control roadmap item 3 (segment-boundary location tooling).
Three exploration approaches (ruler sweep, bisection, live slider) all feed
into the same capture step: once you've spotted where a boundary lives on a
physical string, you record it here, so it survives Installation re-inits
(kernel restarts, reconnects) instead of living only in notebook memory.
Feeds roadmap item 4 (the named-segment config generator).

Boundaries are scoped by BOTH hardware identity (which controller) and
physical bus identity (which GPIO/output on that controller) -- see
BusIdentity below for why this second dimension exists. Physical strings
are the stable, durable fact; segments (named or split) are deliberately
mutable (Device.split_segs()/unsplit_segs() exist specifically to rewrite
them) and are NOT part of a boundary's identity, so the same label (e.g.
"trunk_end") recorded on different physical strings never clobbers, no
matter how the pixel space is currently sliced into segments.

See Installation._identity_for/_bus_identity_for/mark_boundary/
get_boundaries/ruler_sweep in installation.py for the integration point.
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


@dataclass(frozen=True)
class BusIdentity:
    """Identity of one physical LED output/bus on a controller --
    independent of how the global pixel space it drives is currently
    sliced into segments.

    Keyed on `pin` (the actual GPIO(s) wired to this string, from
    `Bus.pin` / `hw.led.ins[].pin` -- see models.py's `Bus` docstring for
    how that's confirmed authoritative) rather than:

    - array position in `hw.led.ins[]` -- could silently shift identity if
      buses are ever reordered in the WLED UI, with no hardware change at
      all.
    - anything segment-related (`seg_id`, `Device.named_offsets`) --
      segment offsets are deliberately dynamic (`Device.split_segs()`/
      `unsplit_segs()` exist specifically to rewrite them), and named
      segments don't reliably correspond 1:1 with physical strings across
      different installs (confirmed: true on the tree install only by
      coincidence of routing constraints, not true on the house install,
      which intentionally has more named segments than physical strings).

    A physical data line into a GPIO is the actual fact "the trunk ends at
    string 1's pixel 41" is anchored to, regardless of how the software
    currently fragments string 1 (or any other string) into segments.
    """

    pin: tuple

    @classmethod
    def from_bus(cls, bus) -> "BusIdentity":
        return cls(pin=tuple(bus.pin))

    @property
    def key(self) -> str:
        if not self.pin:
            raise ValueError(
                "BusIdentity has no pin data; can't derive a durable "
                "storage key. Check that Device.fetch_buses() was called "
                "and the controller's cfg.json actually reports pins."
            )
        return "pin:" + ",".join(str(p) for p in self.pin)


class BoundaryIndexStore:
    """Persists found segment-boundary indices to a local JSON file, keyed
    by hardware identity (MAC, falling back to IP) AND physical bus
    identity (GPIO pin) rather than the human-assigned controller name or
    anything segment-related.

    Why not key on name: a config-level label can be retyped, reused
    across installs, or reassigned to a replacement controller, and a
    boundary index found on one physical LED string is actively wrong if
    silently applied to a different one after a hardware swap -- defining
    segment bounds isn't something you want to redo because of a silent
    mismatch.

    Why also key on physical bus (added 2026-08-15, see BusIdentity's
    docstring): a controller can drive more than one physical string, and
    the *same* label (e.g. "trunk_end") is a legitimately different
    physical fact on each one. The original shape recorded boundaries as a
    flat {label: index} per controller with no notion of which physical
    string a label belonged to at all -- marking "trunk_end" on string 3
    silently clobbered whatever had been marked "trunk_end" on string 1.
    Bus-scoping fixes that without requiring segments to stay put, since
    segments are deliberately re-splittable
    (Device.split_segs()/unsplit_segs()) and were never a safe thing to
    key a physical fact on.

    On-disk shape:
        {
          "mac:aabbccddeeff": {
            "ip": "192.0.2.10",
            "name": "t0",
            "device_id": "...",
            "buses": {
              "pin:16": {
                "boundaries": {"trunk_end": {"local": 41, "global": 41}}
              },
              "pin:17": {
                "boundaries": {"trunk_end": {"local": 12, "global": 141}}
              }
            }
          },
          ...
        }

    Each recorded boundary stores both the bus-LOCAL index (offset from
    that bus's own start -- what illuminate_index/ruler_sweep/
    bisect_boundary/boundary_slider all work in) and the derived GLOBAL
    index (bus.start + local -- the same space Segment.start/stop uses),
    so either is available without re-deriving it later.

    Migration: a file written before bus-scoping existed has a flat
    {label: index} "boundaries" key with no "buses" dimension at all --
    exactly the shape that caused the clobbering bug, so those records
    can't be safely attributed to a physical bus after the fact. They're
    preserved untouched under "legacy_boundaries" (never silently
    discarded) the first time that controller's entry is touched, with a
    warning explaining they need to be re-marked.

    Migration (hardware swap): if hardware is physically swapped (new
    board, new MAC) but should inherit an existing name's recorded
    boundaries (e.g. the same LED strings re-wired into a replacement
    controller), call `rekey()` explicitly. This never happens
    automatically -- silently merging records on a name match alone is
    exactly the kind of misattribution this keying scheme exists to
    prevent. `mark()` will warn (not silently diverge) if it notices a
    name pointing at a different identity than before, so a swap doesn't
    go unnoticed.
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
                "buses": {},
            }
            self._data[key] = entry
        if entry is not None:
            self._migrate_legacy_shape(key, entry)
            # Keep last-seen ip/name/device_id metadata current -- normal
            # drift (DHCP renewal, a rename), not a hardware swap.
            if identity.ip:
                entry["ip"] = identity.ip
            if identity.name:
                entry["name"] = identity.name
            if identity.device_id:
                entry["device_id"] = identity.device_id
        return entry

    def _migrate_legacy_shape(self, key: str, entry: dict) -> None:
        """In-place migration for an entry written before bus-scoping
        existed (a flat {label: index} "boundaries" key, no "buses" at
        all). Preserves the old data under "legacy_boundaries" rather than
        discarding it -- see class docstring."""
        if "buses" in entry:
            return
        old = entry.pop("boundaries", None)
        entry["buses"] = {}
        if old:
            entry["legacy_boundaries"] = old
            warnings.warn(
                f"BoundaryIndexStore: {key} has boundary record(s) from "
                f"before physical-bus scoping was added ({sorted(old)}) -- "
                "preserved under 'legacy_boundaries' but not usable via "
                "mark()/get(), since which physical bus/string they "
                "belong to isn't known. Re-mark them.",
                RuntimeWarning,
            )

    def _bus_entry_for(
        self, entry: dict, bus: BusIdentity, *, create: bool = False
    ) -> Optional[dict]:
        buses = entry.setdefault("buses", {})
        bus_key = bus.key
        bus_entry = buses.get(bus_key)
        if bus_entry is None and create:
            bus_entry = {"boundaries": {}}
            buses[bus_key] = bus_entry
        return bus_entry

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

    def mark(
        self,
        identity: DeviceIdentity,
        bus: BusIdentity,
        label: str,
        local_index: int,
        global_index: int,
    ) -> None:
        """Record (or overwrite) a found boundary index for one physical
        bus/string. Saves immediately."""
        self._warn_if_name_points_elsewhere(identity)
        entry = self._entry_for(identity, create=True)
        bus_entry = self._bus_entry_for(entry, bus, create=True)
        bus_entry["boundaries"][label] = {"local": local_index, "global": global_index}
        self.save()

    def forget(self, identity: DeviceIdentity, bus: BusIdentity, label: str) -> None:
        entry = self._entry_for(identity)
        if not entry:
            return
        bus_entry = self._bus_entry_for(entry, bus)
        if bus_entry:
            bus_entry["boundaries"].pop(label, None)
            self.save()

    def get(self, identity: DeviceIdentity, bus: BusIdentity) -> dict[str, dict]:
        """{label: {"local": idx, "global": idx}} recorded for one
        physical bus on this controller."""
        entry = self._entry_for(identity)
        if not entry:
            return {}
        bus_entry = self._bus_entry_for(entry, bus)
        return {k: dict(v) for k, v in bus_entry["boundaries"].items()} if bus_entry else {}

    def get_all_buses(self, identity: DeviceIdentity) -> dict[str, dict[str, dict]]:
        """{bus_key: {label: {"local":, "global":}}} across every physical
        bus recorded for this controller -- for inspecting everything
        found on a controller without needing a specific BusIdentity up
        front."""
        entry = self._entry_for(identity)
        if not entry:
            return {}
        return {
            bus_key: dict(bus_entry.get("boundaries", {}))
            for bus_key, bus_entry in entry.get("buses", {}).items()
        }

    def find_by_name(self, name: str) -> dict[str, dict]:
        """All stored keys currently or previously associated with a given
        ctr_name -- useful for spotting stale/duplicate entries after a swap
        that hasn't been rekeyed yet."""
        return {k: v for k, v in self._data.items() if v.get("name") == name}

    def rekey(self, old_key: str, new_identity: DeviceIdentity, *, keep_old: bool = False) -> None:
        """Explicitly port an existing record to a new hardware identity --
        e.g. after physically replacing a controller but re-wiring the same
        LED string(s) into it. Never happens automatically. Existing
        per-bus boundaries under the new identity (if any) take precedence
        on label collisions within the same bus."""
        if old_key not in self._data:
            raise KeyError(f"No boundary record found under {old_key!r}")
        old_entry = self._data[old_key]
        self._migrate_legacy_shape(old_key, old_entry)
        new_key = new_identity.key
        merged = self._data.get(new_key, {"buses": {}})
        if new_key in self._data:
            self._migrate_legacy_shape(new_key, merged)
        merged["ip"] = new_identity.ip or merged.get("ip")
        merged["name"] = new_identity.name or old_entry.get("name")
        merged["device_id"] = new_identity.device_id or merged.get("device_id")

        merged_buses = {k: dict(v) for k, v in old_entry.get("buses", {}).items()}
        for bus_key, bus_entry in merged.get("buses", {}).items():
            if bus_key in merged_buses:
                merged_buses[bus_key] = {
                    "boundaries": {
                        **merged_buses[bus_key].get("boundaries", {}),
                        **bus_entry.get("boundaries", {}),
                    }
                }
            else:
                merged_buses[bus_key] = bus_entry
        merged["buses"] = merged_buses

        legacy = {**old_entry.get("legacy_boundaries", {}), **merged.get("legacy_boundaries", {})}
        if legacy:
            merged["legacy_boundaries"] = legacy

        self._data[new_key] = merged
        if not keep_old:
            del self._data[old_key]
        self.save()

    def all(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self._data.items()}

    def __repr__(self) -> str:
        return f"BoundaryIndexStore({self.path}): {self._data}"
