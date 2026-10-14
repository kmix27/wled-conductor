"""Persistent storage for found segment-boundary indices.

`Installation.ruler_sweep()`, `bisect_boundary()` and `boundary_slider()`
help find where a boundary lives on a physical string;
`Installation.mark_boundary()` records it here, so it survives restarts.
`Installation.generate_layouts()` and `LayoutPlan` build layouts from
these records.

Boundaries are keyed by hardware identity (which controller,
`DeviceIdentity`) and physical bus (which GPIO output, `BusIdentity`),
never by segment: segments are rewritten by every `set_layout()`, while
physical strings don't move. So the same label (e.g. `"trunk_end"`) on
different strings never collides.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from wled_conductor._jsonfile import DATA_DIR

DEFAULT_STORE_PATH = DATA_DIR / "boundary_indices.json"
"""Where the boundary index store lives by default."""


@dataclass(frozen=True)
class DeviceIdentity:
    """A controller's identity as of connect time; keys every local store.

    The MAC is the durable key: it survives IP changes, and even a switch
    from WiFi to onboard Ethernet, since WLED always reports the WiFi
    radio's MAC in `info.mac`. The config name is never used as a key,
    since a label can be retyped or reassigned to different hardware.
    """

    mac: Optional[str] = None
    """`info.mac`: the primary storage key."""
    ip: Optional[str] = None
    """Last-seen IP; the fallback key when no MAC is available."""
    name: Optional[str] = None
    """The config's controller name; for lookups and warnings only."""
    device_id: Optional[str] = None
    """WLED's `info.deviceId` (16.0+, derived from the MAC); metadata only."""

    @property
    def key(self) -> str:
        """Storage key: `"mac:<mac>"`, else `"ip:<ip>"`.

        Raises `ValueError` if neither is known.
        """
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
    """The identity of one physical LED output on a controller.

    Keyed on the GPIO pin(s) wired to the string, not on its position in
    `hw.led.ins[]` (which shifts if outputs are reordered in the UI) or on
    anything segment-related (segments are rewritten by every layout
    switch and needn't map 1:1 onto strings).
    """

    pin: tuple
    """The GPIO pin(s), from `Bus.pin`."""

    @classmethod
    def from_bus(cls, bus) -> "BusIdentity":
        """Build the identity of a `Bus`.

        Args:
            bus: The bus.

        Returns:
            Its identity.
        """
        return cls(pin=tuple(bus.pin))

    @property
    def key(self) -> str:
        """Storage key, e.g. `"pin:16"`; raises `ValueError` without pins."""
        if not self.pin:
            raise ValueError(
                "BusIdentity has no pin data; can't derive a durable "
                "storage key. Check that Device.fetch_buses() was called "
                "and the controller's cfg.json actually reports pins."
            )
        return "pin:" + ",".join(str(p) for p in self.pin)


class BoundaryIndexStore:
    """Found segment-boundary indices, per controller and physical bus.

    Stored at `~/.wled_conductor/boundary_indices.json`, keyed by
    `DeviceIdentity` then `BusIdentity`. Each boundary keeps both its
    bus-local index (offset from the bus's own start) and its global
    index (the space `Segment.start`/`stop` use):

    ```json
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
      }
    }
    ```

    Records from before bus scoping (a flat `"boundaries"` map) can't be
    attributed to a bus; the first time that controller is touched they
    move to `"legacy_boundaries"` with a warning to re-mark them.

    After a hardware swap (new board, same strings), carry records over
    with `rekey()`; this never happens automatically, and `mark()` warns
    when a name starts answering from a different identity.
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

    def _entry_for(self, identity: DeviceIdentity, *, create: bool = False) -> Optional[dict]:
        """Return (optionally create) a device's entry, refreshing metadata."""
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
        """Move a pre-bus-scoping entry's records to `legacy_boundaries`."""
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
        """Return (optionally create) one bus's entry within a device entry."""
        buses = entry.setdefault("buses", {})
        bus_key = bus.key
        bus_entry = buses.get(bus_key)
        if bus_entry is None and create:
            bus_entry = {"boundaries": {}}
            buses[bus_key] = bus_entry
        return bus_entry

    def _warn_if_name_points_elsewhere(self, identity: DeviceIdentity) -> None:
        """Warn if a known name answers from a new identity (likely a swap)."""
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
        """Record (or overwrite) a boundary on one physical bus; saves now.

        Args:
            identity: The controller.
            bus: The physical bus.
            label: The boundary label.
            local_index: The bus-local index.
            global_index: The device-wide index.

        Warns:
            RuntimeWarning: If the controller's name has records under a
                different identity (see `rekey()`).
        """
        self._warn_if_name_points_elsewhere(identity)
        entry = self._entry_for(identity, create=True)
        bus_entry = self._bus_entry_for(entry, bus, create=True)
        bus_entry["boundaries"][label] = {"local": local_index, "global": global_index}
        self.save()

    def forget(self, identity: DeviceIdentity, bus: BusIdentity, label: str) -> None:
        """Delete one recorded boundary, if present; saves if anything changed.

        Args:
            identity: The controller.
            bus: The physical bus.
            label: The boundary label.
        """
        entry = self._entry_for(identity)
        if not entry:
            return
        bus_entry = self._bus_entry_for(entry, bus)
        if bus_entry:
            bus_entry["boundaries"].pop(label, None)
            self.save()

    def get(self, identity: DeviceIdentity, bus: BusIdentity) -> dict[str, dict]:
        """Return the boundaries recorded on one physical bus.

        Args:
            identity: The controller.
            bus: The physical bus.

        Returns:
            `{label: {"local": index, "global": index}}`, or `{}`.
        """
        entry = self._entry_for(identity)
        if not entry:
            return {}
        bus_entry = self._bus_entry_for(entry, bus)
        return {k: dict(v) for k, v in bus_entry["boundaries"].items()} if bus_entry else {}

    def get_all_buses(self, identity: DeviceIdentity) -> dict[str, dict[str, dict]]:
        """Return every boundary recorded on a controller, by bus.

        Args:
            identity: The controller.

        Returns:
            `{bus_key: {label: {"local": index, "global": index}}}`.
        """
        entry = self._entry_for(identity)
        if not entry:
            return {}
        return {
            bus_key: dict(bus_entry.get("boundaries", {}))
            for bus_key, bus_entry in entry.get("buses", {}).items()
        }

    def find_by_name(self, name: str) -> dict[str, dict]:
        """Return every entry recorded under a controller name.

        Useful for spotting stale entries after a swap that hasn't been
        rekeyed.

        Args:
            name: The config's controller name.

        Returns:
            `{identity_key: entry}`.
        """
        return {k: v for k, v in self._data.items() if v.get("name") == name}

    def rekey(self, old_key: str, new_identity: DeviceIdentity, *, keep_old: bool = False) -> None:
        """Move a controller's records to a new hardware identity.

        For a replacement controller wired to the same strings. Records
        already under the new identity win on label collisions within a
        bus. Saves immediately.

        Args:
            old_key: The old identity's storage key.
            new_identity: The new controller's identity.
            keep_old: Whether to keep the old entry too.

        Raises:
            KeyError: If there's no record under `old_key`.
        """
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
        """Return a shallow copy of every raw entry, by identity key."""
        return {k: dict(v) for k, v in self._data.items()}

    def __repr__(self) -> str:
        return f"BoundaryIndexStore({self.path}): {self._data}"
