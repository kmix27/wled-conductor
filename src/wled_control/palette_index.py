"""Locally-durable storage for a device's built-in WLED palette gradient
data (and, optionally, precomputed built-in x built-in distance data) --
mirrors boundary_finder.py's BoundaryIndexStore pattern for the same
reason it exists there: built-in palettes are stable, low-churn data that
this package would otherwise keep re-fetching, re-parsing, and (for
distance data) re-computing on every single call, even though the
built-in majority of that work almost never changes. This persists the
stable part locally so Device only ever has to fetch/compute the small,
actually-mutable (custom/usermod) part live.

See the Claude Project "LED installations" doc
claude/wled-journal-2026-08-25-palette-index-store-plan.md for the full
design rationale (the user's own problem statement, the confirmed
id/page-layout facts, and the reasoning behind every field below) -- this
module is a mechanical implementation of that design, not a new
derivation. See device.py's setup_palette_index()/update_palettes()/
build_distance_data() for the two "slow setup" / "fast index" entry
points and the distance-caching entry point that actually use this store.

On-disk location: ``Path.home() / ".wled_control" / "palette_index.json"``
-- same directory, same one-JSON-file-per-store convention as
``boundary_finder.py``'s ``boundary_indices.json``.

On-disk shape:

    {
      "mac:aabbccddeeff": {
        "ip": "192.0.2.10",
        "name": null,
        "device_id": "...",
        "ver": "16.0.1",
        "static_count": 72,
        "first_mutable_page": 9,
        "palcount": 78,
        "builtin_data": {"6": [...], "7": [...], ..., "71": [...]},
        "bb_distance": {"6": [...top bb_top_n neighbor entries...], ...},
        "bb_top_n": 10
      },
      ...
    }

``bb_distance`` holds only each built-in id's `bb_top_n` nearest OTHER
built-in neighbors (sorted, trimmed) -- never the full built-in x built-in
distance matrix. Storing every pairwise distance would be pure waste: a
built-in ranked outside its own top `bb_top_n` among built-ins can never
rank inside the *global* top-N once mutable palettes are merged in (any
built-in that beats it is already among the cached entries), so nothing
beyond `bb_top_n` per id is ever useful to keep. `bb_top_n` records which
`top_n` the cache was built at, so a later request for a larger `top_n`
than what's cached is detected as insufficient (see
``Device.build_distance_data()``) and correctly triggers a full recompute
instead of silently returning too few neighbors.

``builtin_data``/``bb_distance`` are keyed by the actual palette id, ids 6
through ``static_count - 1``. The real built-in count varies by firmware
(66 on WLED 0.16+, 65 pre-0.16 -- confirmed different firmware ships a
different number of built-in palettes, see the design doc's STATUS
section) so this range is NEVER hardcoded; every place in this module and
in device.py that needs it derives it from a live ``static_count``.
State-defined ids (0-5) are never stored here -- their content is unused
by this package regardless of firmware, see models.py's
``StateDefinedPalette``.

JSON object keys are always strings, so palette ids round-trip through
``str(id)`` on write and ``int(k)`` on read -- ``get()`` below does this
conversion so callers never see string-keyed ids.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from wled_control.boundary_finder import DeviceIdentity

DEFAULT_STORE_PATH = Path.home() / ".wled_control" / "palette_index.json"


class PaletteIndexStore:
    """Persists one device's built-in palette gradient data (and,
    optionally, its built-in x built-in distance-neighbor block) to a
    local JSON file, keyed by ``DeviceIdentity`` (see
    ``boundary_finder.py`` -- reused directly rather than inventing a
    second identity concept for "which controller is this"; there's no
    reason palette caching needs a different notion of device identity
    than boundary caching does).

    Whole-file load on construction, in-memory mutation, whole-file
    ``save()`` after each write -- same convention as
    ``BoundaryIndexStore``, fine at this scale (see that class's
    docstring for why this doesn't need partial writes or locking).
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

    def get(self, identity: DeviceIdentity) -> Optional[dict]:
        """This device's cached index entry, with ``builtin_data``/
        ``bb_distance`` keys converted back to int palette ids -- or
        ``None`` if this device has never had ``setup_palette_index()``
        run for it (or it was found stale and hasn't been rebuilt yet)."""
        raw = self._data.get(identity.key)
        if raw is None:
            return None
        entry = dict(raw)
        entry["builtin_data"] = {int(k): v for k, v in raw.get("builtin_data", {}).items()}
        if "bb_distance" in raw:
            entry["bb_distance"] = {int(k): v for k, v in raw["bb_distance"].items()}
        return entry

    def is_stale(self, identity: DeviceIdentity, live_static_count: int) -> bool:
        """True if there's no cached index for this device yet, or its
        cached ``static_count`` no longer matches the live one -- the
        static block itself shifted (a firmware upgrade, possibly
        crossing the 16.0.0 custom-palette id-base boundary too, see
        models.py's version-aware classification), meaning the cached
        ``builtin_data``/``first_mutable_page``/``bb_distance`` can no
        longer be trusted and a full ``setup_palette_index()`` is needed.

        A *matching* ``static_count`` does NOT by itself mean any cached
        mutable-palette data is current -- there is no cached mutable
        data. The fast path (``Device.update_palettes()``) always
        re-fetches the live mutable range regardless of this check; this
        only gates whether the STATIC (built-in) cache is still
        trustworthy. See the design doc's "known blind spot" note for why
        an unconditional re-fetch of the mutable range, every time, is
        the deliberately conservative choice here."""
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
        """Persist a freshly-built slow-path ("setup local index") result.
        Wholesale replace -- there's no incremental update to a device's
        built-in block, only full replace, mirroring
        ``BoundaryIndexStore``'s own "don't over-engineer" convention.

        Deliberately drops any previously-cached ``bb_distance`` for this
        device: it was computed against the OLD ``builtin_data``/ids, so a
        fresh setup pass invalidates it. Call ``set_bb_distance()`` again
        afterward (``Device.build_distance_data()`` does this
        automatically) if you want it re-cached."""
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
        """Cache the built-in x built-in distance-neighbor block --
        separate from ``set_index()`` since computing this is a distinct,
        heavier, still-opt-in step (``Device.build_distance_data()``), not
        something every ``setup_palette_index()`` call should be forced to
        pay for (that would cost every first-ever ``Device.create()`` a
        full O(n^2) distance computation it might never need). Raises if
        this identity has no palette index entry yet -- ``set_index()``
        (i.e. ``setup_palette_index()``) must run first, there's nothing
        to attach this to.

        ``bb_distance`` must already be trimmed to each id's `top_n`
        nearest neighbors before calling this -- this method does not
        trim on your behalf, it just persists what it's given plus the
        ``top_n`` it was trimmed to (see the module docstring's "on-disk
        shape" note for why storing more than `top_n` per id would be
        pure waste). ``top_n`` is recorded as ``bb_top_n`` so a later
        caller can tell whether this cache is still sufficient for a
        larger request (``Device.build_distance_data()`` does this
        check and recaches at the new, larger `top_n` when it isn't)."""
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
        return {k: dict(v) for k, v in self._data.items()}

    def __repr__(self) -> str:
        return f"PaletteIndexStore({self.path}): {self._data}"
