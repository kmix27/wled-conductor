"""Shared plumbing for versioned JSON files under `~/.wled_conductor/`.

Atomic writes and the `"schema"` field check, used by `device_state` and
the installation config files. The other stores (`BoundaryIndexStore`,
`PaletteIndexStore`, `SyncedPresetStore`, `SyncedPaletteStore`) are
unversioned and write with a plain `write_text()`.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

DATA_DIR = Path.home() / ".wled_conductor"
"""The directory every config file and local store lives under."""


class SchemaVersionError(ValueError):
    """A file was written by a newer wled_conductor.

    Its `"schema"` is higher than this version understands. Refused for
    both reading (fields could be misread) and writing (whatever the newer
    version added would be dropped).
    """


def check_schema(data: Any, path: Path, supported: int) -> int:
    """Validate a file's `"schema"` field.

    Args:
        data: The parsed file.
        path: The file, for error messages.
        supported: The newest schema this code understands.

    Returns:
        The schema version; a missing field means 1.

    Raises:
        SchemaVersionError: If the schema is newer than `supported`.
        ValueError: If `data` isn't a JSON object or the schema isn't a
            positive integer.
    """
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(data).__name__}")
    version = data.get("schema", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"{path}: \"schema\" must be a positive integer, got {version!r}")
    if version > supported:
        raise SchemaVersionError(
            f"{path} has schema {version}, but this wled_conductor understands up to "
            f"schema {supported} -- it was written by a newer version. Upgrade "
            "wled_conductor; the file is left untouched."
        )
    return version


def read_json(path: Path) -> Any:
    """Read and parse a JSON file.

    Args:
        path: The file.

    Returns:
        The parsed content.
    """
    return json.loads(Path(path).read_text())


def atomic_write_text(path: Path, text: str) -> None:
    """Write text to a file atomically.

    Writes a temp file in the same directory, fsyncs it, then
    `os.replace()`s it into place, so a crash or full disk never leaves a
    half-written file. Creates parent directories as needed.

    Args:
        path: The destination.
        text: The content.
    """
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
    """Write data as indented JSON, atomically.

    Args:
        path: The destination.
        data: JSON-serializable data.
        sort_keys: Whether to sort object keys.
    """
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=sort_keys) + "\n")
