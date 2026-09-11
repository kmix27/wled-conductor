"""Shared plumbing for wled_control's versioned JSON files under
``~/.wled_control/``: atomic writes and the ``"schema"`` field check.

Used by ``device_state.py`` (tool-owned device facts) and the installation
config files (roadmap item 14 section B). The older stores
(``BoundaryIndexStore``/``PaletteIndexStore``/``SyncedPresetStore``) predate
this and still use a plain ``write_text()``; they're unversioned.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class SchemaVersionError(ValueError):
    """A file was written by a newer wled_control (its ``"schema"`` is
    higher than this version understands). Refused for both reading and
    writing: reading could misinterpret fields, and writing would drop
    whatever the newer version added."""


def check_schema(data: Any, path: Path, supported: int) -> int:
    """Return ``data``'s schema version (a missing field means 1) and raise
    ``SchemaVersionError`` if it's newer than ``supported``, or
    ``ValueError`` if the file isn't a JSON object with an integer schema."""
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(data).__name__}")
    version = data.get("schema", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"{path}: \"schema\" must be a positive integer, got {version!r}")
    if version > supported:
        raise SchemaVersionError(
            f"{path} has schema {version}, but this wled_control understands up to "
            f"schema {supported} -- it was written by a newer version. Upgrade "
            "wled_control; the file is left untouched."
        )
    return version


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text())


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically: a temp file in the same
    directory, fsynced, then ``os.replace()`` -- so a crash or a full disk
    never leaves a half-written file behind (readers see the old file or
    the new one, nothing in between)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, sort_keys: bool = False) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=sort_keys) + "\n")
