"""The push log: every look an installation pushed, replayable.

`Installation.sync()` (and so `sync_save()` and `demo_sync()`) and
`Installation.revert()` append one row per push: when, what kind of
push, a one-line summary of the look, and for each controller that took
it, the command sent and the full state that resulted. The full state is
what makes a row replayable on its own (`Installation.replay()`); the
command alone is only the change from the state before it.

Stored under `~/.wled_conductor/push_log/<installation>/`, one JSON Lines
file per local day (`<YYYY-MM-DD>.jsonl`), appended to and never
rewritten. Rows are keyed by `DeviceIdentity.key` (MAC, else IP), so a
replay finds the same hardware whatever it's called in the config.
Nothing reads the log except `Installation.push_log()` and `replay()`,
so old files are safe to delete.

```json
{"schema": 1, "at": "2026-10-22T18:53:06.569894+00:00", "kind": "sync_save",
 "layout": "string", "save": {"id": 63, "name": "ps_rain_01"},
 "summary": "fx=PSSpray1D(speed=100, ...), pal=Icefire",
 "controllers": {"t0": {"key": "mac:aabbccddeeff", "ver": "16.0.1",
   "layout": "string", "command": {...}, "state": {...}}}}
```

`command` is exactly what was sent and `state` is `State.todict()` after
the push. A row with a newer `"schema"` is skipped with a warning.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from wled_conductor._jsonfile import DATA_DIR

DEFAULT_DIR = DATA_DIR / "push_log"
"""Where push logs live by default, one subdirectory per installation."""
SCHEMA_VERSION = 1
"""The row schema this version reads and writes."""


@dataclass
class PushedController:
    """One controller's part of a logged push."""

    key: str
    """The controller's `DeviceIdentity.key`."""
    ver: Optional[str]
    """Its firmware version at the time (`info.ver`)."""
    layout: Optional[str]
    """Its `Device.active_layout` after the push."""
    command: dict
    """The command sent."""
    state: dict
    """The full state after the push, as `State.todict()`."""

    def to_json(self) -> dict:
        """Return the row's JSON form for this controller."""
        return {
            "key": self.key,
            "ver": self.ver,
            "layout": self.layout,
            "command": self.command,
            "state": self.state,
        }

    @classmethod
    def from_json(cls, obj: dict) -> "PushedController":
        """Build one from its JSON form.

        Args:
            obj: A row's per-controller object.

        Returns:
            The controller's part of the push.
        """
        return cls(
            key=obj["key"],
            ver=obj.get("ver"),
            layout=obj.get("layout"),
            command=obj.get("command") or {},
            state=obj.get("state") or {},
        )


@dataclass
class PushRecord:
    """One logged push across the controllers that took it.

    Get them from `Installation.push_log()`; hand one to
    `Installation.replay()` to queue its look again.
    """

    at: str
    """When the push finished, as a UTC ISO timestamp."""
    kind: str
    """`"sync"`, `"sync_save"` or `"revert"`.

    `"recording"` for the look at a recording's start
    (`Recording.push`), which isn't logged.
    """
    layout: Optional[str]
    """The installation's `curr_layout` after the push."""
    summary: str
    """The look in one line: each distinct effect and palette, by name."""
    controllers: dict[str, PushedController] = field(default_factory=dict)
    """`{ctrl_name: PushedController}` for every controller that took it."""
    save: Optional[dict] = None
    """`{"id": ..., "name": ...}` for a `sync_save()`, else `None`."""

    @classmethod
    def new(
        cls,
        kind: str,
        layout: Optional[str],
        summary: str,
        controllers: dict[str, PushedController],
        save: Optional[dict] = None,
    ) -> "PushRecord":
        """Build a record stamped with the current time.

        Args:
            kind: The kind of push.
            layout: The installation's layout after it.
            summary: The look in one line.
            controllers: Each controller's part.
            save: The saved preset's id and name, for a `sync_save()`.

        Returns:
            The record.
        """
        return cls(
            at=datetime.now(timezone.utc).isoformat(),
            kind=kind,
            layout=layout,
            summary=summary,
            controllers=controllers,
            save=save,
        )

    def to_json(self) -> dict:
        """Return the record as one log row."""
        return {
            "schema": SCHEMA_VERSION,
            "at": self.at,
            "kind": self.kind,
            "layout": self.layout,
            "save": self.save,
            "summary": self.summary,
            "controllers": {n: c.to_json() for n, c in self.controllers.items()},
        }

    @classmethod
    def from_json(cls, obj: dict) -> "PushRecord":
        """Build a record from one log row.

        Args:
            obj: The parsed row.

        Returns:
            The record.
        """
        return cls(
            at=obj["at"],
            kind=obj["kind"],
            layout=obj.get("layout"),
            summary=obj.get("summary", ""),
            controllers={
                n: PushedController.from_json(c) for n, c in (obj.get("controllers") or {}).items()
            },
            save=obj.get("save"),
        )

    @property
    def local_time(self) -> datetime:
        """When the push finished, in local time."""
        return datetime.fromisoformat(self.at).astimezone()

    def __str__(self) -> str:
        kind = self.kind
        if self.save:
            kind += f" {self.save['name']!r} -> {self.save['id']}"
        layout = f"[{self.layout}]  " if self.layout else ""
        return f"{self.local_time:%m-%d %H:%M:%S}  {kind}  {layout}{self.summary}"


class PushRecords(list):
    """Logged pushes, oldest first, that print one numbered line each.

    A plain list of `PushRecord`s. Each line is numbered the way
    `Installation.replay()` counts: `-1` is the newest.
    """

    def __str__(self) -> str:
        if not self:
            return "(no pushes logged)"
        n = len(self)
        return "\n".join(f"{i - n:>4}  {rec}" for i, rec in enumerate(self))

    def __repr__(self) -> str:
        return str(self)

    def _repr_pretty_(self, p, cycle) -> None:
        p.text(str(self))


class PushLog:
    """One installation's push log on disk.

    Appends rows; reads back the newest. Written by `Installation`; read
    it through `Installation.push_log()`.
    """

    def __init__(self, installation: str, directory: Optional[Path] = None):
        """Open (without creating) an installation's push log.

        Args:
            installation: The installation's name; its rows go in a
                subdirectory of that name.
            directory: The push-log root. Defaults to
                `~/.wled_conductor/push_log/`.
        """
        root = Path(directory) if directory is not None else DEFAULT_DIR
        self.path = root / installation
        """The directory holding this installation's daily files."""

    def append(self, record: PushRecord) -> None:
        """Append one record to today's file.

        Args:
            record: The push to log.

        Raises:
            OSError: If the file can't be written.
        """
        self.path.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record.to_json(), separators=(",", ":"))
        with open(self.path / f"{record.local_time:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def read(self, last: Optional[int] = None) -> PushRecords:
        """Return the newest logged pushes, oldest first.

        Unreadable rows are skipped with one warning per file.

        Args:
            last: How many to return. Defaults to every logged push.

        Returns:
            The records.

        Warns:
            RuntimeWarning: If rows were skipped.
        """
        if not self.path.is_dir():
            return PushRecords()
        newest_first: list[PushRecord] = []
        for path in sorted(self.path.glob("*.jsonl"), reverse=True):
            rows = self._read_file(path)
            newest_first.extend(reversed(rows))
            if last is not None and len(newest_first) >= last:
                break
        if last is not None:
            newest_first = newest_first[:last]
        return PushRecords(reversed(newest_first))

    @staticmethod
    def _read_file(path: Path) -> list[PushRecord]:
        """Parse one daily file, skipping rows that can't be read."""
        rows, skipped = [], 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj: Any = json.loads(line)
                if obj.get("schema", 1) > SCHEMA_VERSION:
                    skipped += 1
                    continue
                rows.append(PushRecord.from_json(obj))
            except (ValueError, KeyError, TypeError, AttributeError):
                skipped += 1
        if skipped:
            warnings.warn(
                f"{path}: skipped {skipped} row(s) that are malformed or from a "
                "newer wled_conductor.",
                RuntimeWarning,
                stacklevel=3,
            )
        return rows
