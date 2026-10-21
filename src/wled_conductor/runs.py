"""Physical runs: named boundary-to-boundary LED ranges on one bus.

A run is the stretch of LEDs between two recorded boundaries on one
physical bus (see `BoundaryIndexStore`), named after the boundary labels'
stem: a bus marked `trunk_end` at 39 and `mid_branch_start`/`_end` at
40/79 has the runs `trunk`, `mid_branch` and the unnamed rest. Runs are
derived from the boundary records, never stored, and they don't depend
on segments, so they stay put across every layout switch. That makes
them the anchor for anything physical: a live view binds its strokes to
runs (see `live_view`).

`Installation.runs()` lists them.
"""

from __future__ import annotations

from dataclasses import dataclass

from wled_conductor.boundary_finder import BusIdentity


@dataclass(frozen=True)
class Run:
    """One named LED range between recorded boundaries on one bus."""

    ctrl: str
    """The controller's config name."""
    bus: BusIdentity
    """The physical bus the run is on."""
    stem: str
    """The run's name on its bus, from the boundary labels' stem.

    `"unnamed"` for a stretch no label names. When a name repeats on one
    bus, later runs get `_2`, `_3`, ... in index order.
    """
    start: int
    """First global LED index, as in `Segment.start`."""
    stop: int
    """One past the last global LED index, as in `Segment.stop`."""
    bus_start: int
    """The bus's first global LED index."""

    @property
    def id(self) -> str:
        """The run's id, `"<ctrl>.<pin>.<stem>"`, e.g. `"t0.pin0.trunk"`.

        Multi-pin buses join their pins with `-` (`"t0.pin12-13.trunk"`).
        """
        return f"{self.ctrl}.{bus_label(self.bus)}.{self.stem}"

    @property
    def len(self) -> int:
        """Number of LEDs in the run."""
        return self.stop - self.start

    @property
    def local_start(self) -> int:
        """First LED index counted from the bus's own start."""
        return self.start - self.bus_start

    def __contains__(self, index: int) -> bool:
        """Return whether a global LED index is in the run."""
        return self.start <= index < self.stop


def bus_label(bus: BusIdentity) -> str:
    """Return the bus part of a run id, e.g. `"pin0"` or `"pin12-13"`.

    Args:
        bus: The bus.

    Returns:
        `"pin"` followed by its pins joined with `-`.
    """
    return "pin" + "-".join(str(p) for p in bus.pin)


def runs_for_bus(
    ctrl: str, bus_identity: BusIdentity, bus_start: int, regions: list[tuple[str, int, int]]
) -> list[Run]:
    """Build one bus's runs from its partition into named regions.

    Args:
        ctrl: The controller's config name.
        bus_identity: The bus.
        bus_start: The bus's first global LED index.
        regions: `[(name, local_start, local_end), ...]` with inclusive
            ends, as `Installation._partition_bus_into_regions()` returns.

    Returns:
        The runs, in index order, with repeated names suffixed.
    """
    seen: dict[str, int] = {}
    runs = []
    for name, local_start, local_end in regions:
        seen[name] = seen.get(name, 0) + 1
        stem = name if seen[name] == 1 else f"{name}_{seen[name]}"
        runs.append(
            Run(
                ctrl=ctrl,
                bus=bus_identity,
                stem=stem,
                start=bus_start + local_start,
                stop=bus_start + local_end + 1,
                bus_start=bus_start,
            )
        )
    return runs
