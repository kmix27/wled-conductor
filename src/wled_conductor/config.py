"""The installation config as a structured model, and as a file.

`InstallationConfig` is the authored config, kept as `Installation.cfg`
after `create()`/`load()`. It holds every controller (including offline
and disabled ones) and every layout (including ones too big for a
controller's `maxseg`), and round-trips through a `create()`-shaped dict
and a JSON file without losing anything authored. The config is
authoritative for everything authored: device facts (`device_state`)
never modify it, and device-side names never flow back into it.

The file: one per installation, `~/.wled_conductor/installations/<name>.json`.
Under `"controllers"` it's the `create()` dict, JSON-encoded, with each
layout entry as one flat object on one line: `name`, the `Segment` fields
as authored, and `tags` (sorted; omitted when empty).

```json
{
  "schema": 1,
  "controllers": {
    "t0": {
      "ip": "192.0.2.10",
      "named_segments": {
        "split": [
          {"name": "t0_trunk", "id": 0, "start": 0, "stop": 150, "rev": true},
          {"name": "t0_top", "id": 1, "start": 150, "stop": 260, "tags": ["x"]}
        ]
      }
    },
    "h0": {"ip": "192.0.2.20", "enabled": false, "named_segments": {}}
  }
}
```

A top-level `"views"` object holds live views by name (see `live_view`):
drawings of the installation, bound to physical runs rather than to any
layout.

The file is hand-editable. Unknown keys on an entry are an error (so a
typo like `"strat"` can't silently become a missing field); unknown keys
on a controller or at the top level are preserved. `"enabled": false`
keeps a controller in the file without `load()` connecting to it.

Tool writes (`save()` and `Installation`'s `persist=True` paths) are
atomic, archive the replaced version under
`installations/.history/<name>/` (newest `HISTORY_DEPTH` kept), and are
refused with `ConfigChangedOnDisk` if the file changed since it was
loaded or last written, so a hand edit is never clobbered. A `"schema"`
newer than `SCHEMA_VERSION` is refused.

Example:
    Import a config dict without contacting any controller:

    ```python
    InstallationConfig.from_dict(CFG).save("tree")
    ```
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from wled_conductor._jsonfile import DATA_DIR, atomic_write_text, check_schema
from wled_conductor.live_view import View
from wled_conductor.models import Segment

DEFAULT_DIR = DATA_DIR / "installations"
"""Where installation config files live by default."""
SCHEMA_VERSION = 1
"""The config file schema this version reads and writes."""
HISTORY_DEPTH = 20
"""How many archived versions of each config file are kept."""

_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SEGMENT_FIELDS = tuple(f.name for f in dataclasses.fields(Segment) if not f.name.startswith("_"))
_CONTROLLER_KEYS = ("ip", "maxseg", "enabled", "named_segments")


class ConfigError(ValueError):
    """A config dict or file that can't be turned into the model.

    The message names where: file, controller, layout and entry.
    """


class ConfigChangedOnDisk(RuntimeError):
    """The config file changed on disk since it was loaded or last saved.

    Most likely a hand edit. Nothing was written. Reload with
    `Installation.load()` or `InstallationConfig.load()` and redo the
    change, or save with `overwrite=True` to replace it deliberately (the
    replaced version still goes to history).
    """


def _sha256(text: str) -> str:
    """Return the hex SHA-256 of a string (UTF-8)."""
    return hashlib.sha256(text.encode()).hexdigest()


def check_name(name: str) -> str:
    """Validate an installation name as a plain file stem.

    Args:
        name: Letters, digits, `_`, `-` and `.`, not starting with `.` or
            `-`.

    Returns:
        The name, unchanged.

    Raises:
        ValueError: If the name isn't a plain file stem.
    """
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            f"installation name {name!r} must be a plain file name (letters, digits, "
            "'_', '-', '.'; not starting with '.' or '-')"
        )
    return name


def list_names(directory: Optional[Path] = None) -> list[str]:
    """List the installation names that have a config file.

    Args:
        directory: Where to look. Defaults to
            `~/.wled_conductor/installations/`.

    Returns:
        The names, sorted.
    """
    d = Path(directory) if directory else DEFAULT_DIR
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


# The string-index stem, e.g. "s2": literal "s" followed by a digit run.
# Controller/house stems ("t0", "h1", ...) look the same shape but must
# not contribute parity -- see stem_tags().
_STEM_INDEX_RE = re.compile(r"^s(\d+)$")


def stem_tags(name: str) -> set[str]:
    """Derive auto-tags from a segment name's underscore-separated stems.

    Every stem becomes a tag (`"t0_s2_upper_branch"` gives `{"t0", "s2",
    "upper", "branch"}`), and the `"s<N>"` string-index stem also adds
    `"even"` or `"odd"` from its digits. Other `<letters><digits>` stems
    (controller names like `"t0"`/`"h1"`) become plain tags only: a
    controller's own trailing digit says nothing about a segment's string
    index. Every layout entry the package authors carries these tags
    (`Installation.generate_layouts()`, `LayoutPlan`), and
    `InstallationConfig.rebuild_stem_tags()` re-applies them.

    Args:
        name: The segment name.

    Returns:
        The derived tags.
    """
    tags: set[str] = set()
    for stem in name.split("_"):
        if not stem:
            continue
        tags.add(stem)
        m = _STEM_INDEX_RE.match(stem)
        if m:
            tags.add("even" if int(m.group(1)) % 2 == 0 else "odd")
    return tags


# --- the model -----------------------------------------------------------------


@dataclass
class LayoutEntry:
    """One layout entry, exactly as authored."""

    name: str
    """The segment's config name (also sent as `n`)."""
    segment: Segment
    """The segment, with every authored field kept for round-trips.

    What `set_layout()` actually sends is decided by
    `segment_diff.layout_command_fields()`.
    """
    tags: set[str] = field(default_factory=set)
    """Tags declared in the config."""

    @classmethod
    def from_tuple(cls, entry: Any, where: str) -> "LayoutEntry":
        """Build an entry from the `create()` tuple shape.

        Args:
            entry: `(name, Segment)` or `(name, Segment, tags)`.
            where: Location for error messages.

        Returns:
            The entry.

        Raises:
            ConfigError: If `entry` isn't one of those shapes.
        """
        if not isinstance(entry, (tuple, list)) or len(entry) not in (2, 3):
            raise ConfigError(f"{where}: an entry must be (name, Segment) or (name, Segment, tags), got {entry!r}")
        name, seg = entry[0], entry[1]
        if not isinstance(name, str) or not isinstance(seg, Segment):
            raise ConfigError(f"{where}: an entry must be (name, Segment[, tags]), got {entry!r}")
        tags = set(entry[2]) if len(entry) == 3 and entry[2] else set()
        return cls(name, seg, tags)

    def as_tuple(self) -> tuple:
        """Return the `create()`/`set_layout()` entry shape.

        Returns:
            `(name, Segment)`, or `(name, Segment, tags)` with tags.
        """
        return (self.name, self.segment, set(self.tags)) if self.tags else (self.name, self.segment)

    def to_json(self) -> dict:
        """Return the file shape: one flat object.

        Returns:
            `{"name": ..., "id": ..., "start": ..., "stop": ..., <other
            fields>, "tags": [...]}`, with `tags` omitted when empty.
        """
        seg = self.segment.todict()
        out: dict[str, Any] = {"name": self.name}
        for k in ("id", "start", "stop"):
            if k in seg:
                out[k] = seg.pop(k)
        out.update(seg)
        if self.tags:
            out["tags"] = sorted(self.tags)
        return out

    @classmethod
    def from_json(cls, obj: Any, where: str) -> "LayoutEntry":
        """Build an entry from its file shape.

        Args:
            obj: The entry object.
            where: Location for error messages.

        Returns:
            The entry.

        Raises:
            ConfigError: If the object has unknown keys, or `name`, `id`
                or `tags` are missing or the wrong type.
        """
        if not isinstance(obj, dict):
            raise ConfigError(f"{where}: an entry must be an object, got {type(obj).__name__}")
        unknown = sorted(k for k in obj if k not in ("name", "tags") and k not in _SEGMENT_FIELDS)
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {unknown} (segment fields, \"name\" and \"tags\" only)")
        name = obj.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{where}: \"name\" must be a non-empty string")
        if not isinstance(obj.get("id"), int):
            raise ConfigError(f"{where} ({name!r}): \"id\" must be an integer")
        tags = obj.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ConfigError(f"{where} ({name!r}): \"tags\" must be a list of strings")
        seg = Segment(**{k: v for k, v in obj.items() if k in _SEGMENT_FIELDS})
        return cls(name, seg, set(tags))


@dataclass
class ControllerConfig:
    """One controller's config."""

    ip: str
    """The controller's IP address or hostname."""
    layouts: dict[str, list[LayoutEntry]] = field(default_factory=dict)
    """Every authored layout, by name.

    `Installation.layouts` holds the registered subset that fits the
    controller's `maxseg`.
    """
    maxseg: Optional[int] = None
    """Segment cap override for firmware that doesn't report `maxseg`."""
    enabled: bool = True
    """`False` keeps the controller in the config without connecting."""
    extra: dict[str, Any] = field(default_factory=dict)
    """Unknown keys, preserved as-is."""

    @classmethod
    def from_dict(cls, ctrl_name: str, conf: Any) -> "ControllerConfig":
        """Parse one controller from a `create()`-shaped dict.

        Args:
            ctrl_name: The controller's name.
            conf: Its config dict.

        Returns:
            The controller config.

        Raises:
            ConfigError: If `conf` isn't a dict, lacks `ip`, has a
                `named_segments` that isn't a dict, or has a malformed
                entry.
        """
        if not isinstance(conf, dict):
            raise ConfigError(f"controller {ctrl_name!r}: expected a dict, got {type(conf).__name__}")
        named = conf.get("named_segments")
        if named is not None and not isinstance(named, dict):
            raise ConfigError(
                f"controller {ctrl_name!r}: named_segments must be a "
                f"{{layout_name: [entries]}} dict, got {type(named).__name__}"
            )
        if "ip" not in conf:
            raise ConfigError(f"controller {ctrl_name!r}: missing \"ip\"")
        layouts = {
            lname: [LayoutEntry.from_tuple(e, f"{ctrl_name}/{lname}[{i}]") for i, e in enumerate(entries)]
            for lname, entries in (named or {}).items()
        }
        return cls(
            ip=conf["ip"],
            layouts=layouts,
            maxseg=conf.get("maxseg"),
            enabled=bool(conf.get("enabled", True)),
            extra={k: v for k, v in conf.items() if k not in _CONTROLLER_KEYS},
        )

    def to_dict(self) -> dict:
        """Return the `create()` dict shape, with `Segment` objects.

        Returns:
            The controller's config dict.
        """
        out: dict[str, Any] = {"ip": self.ip}
        if self.maxseg is not None:
            out["maxseg"] = self.maxseg
        if not self.enabled:
            out["enabled"] = False
        out["named_segments"] = {
            lname: [e.as_tuple() for e in entries] for lname, entries in self.layouts.items()
        }
        out.update(self.extra)
        return out

    def to_json(self) -> dict:
        """Return the file shape, with entries as flat objects.

        Returns:
            The controller's JSON object.
        """
        out = {k: v for k, v in self.to_dict().items() if k != "named_segments"}
        out["named_segments"] = {
            lname: [e.to_json() for e in entries] for lname, entries in self.layouts.items()
        }
        return out

    @classmethod
    def from_json(cls, ctrl_name: str, obj: Any, where: str) -> "ControllerConfig":
        """Parse one controller from its file shape.

        Args:
            ctrl_name: The controller's name.
            obj: Its JSON object.
            where: Location for error messages.

        Returns:
            The controller config.

        Raises:
            ConfigError: If the object is malformed.
        """
        if not isinstance(obj, dict):
            raise ConfigError(f"{where}: controller {ctrl_name!r} must be an object")
        if not isinstance(obj.get("ip"), str):
            raise ConfigError(f"{where}: controller {ctrl_name!r} needs an \"ip\" string")
        named = obj.get("named_segments", {})
        if not isinstance(named, dict):
            raise ConfigError(f"{where}: {ctrl_name}.named_segments must be an object of layouts")
        layouts = {}
        for lname, entries in named.items():
            if not isinstance(entries, list):
                raise ConfigError(f"{where}: {ctrl_name}/{lname} must be a list of entries")
            layouts[lname] = [
                LayoutEntry.from_json(e, f"{where}: {ctrl_name}/{lname}[{i}]") for i, e in enumerate(entries)
            ]
        enabled = obj.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{where}: {ctrl_name}.enabled must be true or false")
        return cls(
            ip=obj["ip"],
            layouts=layouts,
            maxseg=obj.get("maxseg"),
            enabled=enabled,
            extra={k: v for k, v in obj.items() if k not in _CONTROLLER_KEYS},
        )


@dataclass
class InstallationConfig:
    """The whole installation config, optionally backed by a file."""

    controllers: dict[str, ControllerConfig] = field(default_factory=dict)
    """Every controller, by name."""
    views: dict[str, View] = field(default_factory=dict)
    """Live views, by name (see `Installation.capture_view()`)."""
    extra: dict[str, Any] = field(default_factory=dict)
    """Unknown top-level file keys, preserved as-is."""
    name: Optional[str] = None
    """The installation name, once backed by a file."""
    path: Optional[Path] = None
    """The backing file, once `load()` or `save()` has run."""
    _disk_sha: Optional[str] = field(default=None, repr=False)
    """Hash of the file as last loaded or saved (the on-disk-change guard)."""

    # -- dict (create()'s input shape) --

    @classmethod
    def from_dict(cls, cfg: Any) -> "InstallationConfig":
        """Parse a `create()`-shaped dict. No I/O.

        Keeps the caller's `Segment` objects rather than copying them.

        Args:
            cfg: `{ctrl_name: {"ip": ..., "named_segments": {layout:
                [entries]}, ...}}`, or an `InstallationConfig` (returned
                as-is).

        Returns:
            The config.

        Raises:
            ConfigError: If `cfg` or a controller is malformed.
        """
        if isinstance(cfg, InstallationConfig):
            return cfg
        if not isinstance(cfg, dict):
            raise ConfigError(f"a CFG must be a dict of controllers, got {type(cfg).__name__}")
        return cls({n: ControllerConfig.from_dict(n, c) for n, c in cfg.items()})

    def to_dict(self) -> dict:
        """Return a `create()`-shaped dict.

        Returns:
            `{ctrl_name: {...}}` with `Segment` objects and tag sets;
            `"enabled": False` only for disabled controllers.
        """
        return {n: c.to_dict() for n, c in self.controllers.items()}

    def rebuild_stem_tags(self) -> int:
        """Add each entry's `stem_tags()` to its declared tags, in place.

        Every layout on every controller, including disabled ones. Tags
        are only ever added, so explicit tags (`"primary"`, `"overlay"`,
        anything from `tag(..., persist=True)`) survive, and geometry is
        untouched. Use it after the auto-tagging rules change; persist
        with `save()`. No I/O.

        Returns:
            The number of entries that gained a tag.

        Example:
            ```python
            cfg = InstallationConfig.load("tree")
            cfg.rebuild_stem_tags()
            cfg.save()
            ```
        """
        changed = 0
        for cc in self.controllers.values():
            for entries in cc.layouts.values():
                for e in entries:
                    missing = stem_tags(e.name) - e.tags
                    if missing:
                        e.tags |= missing
                        changed += 1
        return changed

    # -- JSON --

    def to_json(self) -> dict:
        """Return the file's JSON object.

        Returns:
            `{"schema": ..., "controllers": {...}, <extra keys>}`, plus
            `"views"` when there are any.
        """
        out: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "controllers": {n: c.to_json() for n, c in self.controllers.items()},
        }
        if self.views:
            out["views"] = {n: v.to_json() for n, v in self.views.items()}
        out.update(self.extra)
        return out

    @classmethod
    def from_json(cls, data: Any, where: str = "<config>") -> "InstallationConfig":
        """Parse a config file's JSON object.

        Args:
            data: The parsed file.
            where: Location for error messages.

        Returns:
            The config (not yet backed by a file).

        Raises:
            ConfigError: If the object is malformed.
            SchemaVersionError: If the schema is newer than supported.
            ValueError: If `data` isn't an object or `"schema"` is invalid.
        """
        check_schema(data, Path(where), SCHEMA_VERSION)
        controllers = data.get("controllers")
        if not isinstance(controllers, dict):
            raise ConfigError(f"{where}: \"controllers\" must be an object")
        raw_views = data.get("views", {})
        if not isinstance(raw_views, dict):
            raise ConfigError(f"{where}: \"views\" must be an object")
        try:
            views = {n: View.from_json(v, f"{where}: views.{n}") for n, v in raw_views.items()}
        except ValueError as e:
            raise ConfigError(str(e)) from None
        return cls(
            {n: ControllerConfig.from_json(n, c, where) for n, c in controllers.items()},
            views=views,
            extra={k: v for k, v in data.items() if k not in ("schema", "controllers", "views")},
        )

    def dumps(self) -> str:
        """Return the file text: indented, one layout entry per line."""
        return _dumps(self.to_json()) + "\n"

    def to_python(self, var: str = "CFG") -> str:
        """Render the `create()` dict as a pasteable Python literal.

        In `(name, Segment(...), {tags})` style; evaluating it needs
        `Segment` in scope.

        Args:
            var: The variable name to assign.

        Returns:
            The source text.
        """
        lines = [f"{var} = {{"]
        for cname, c in self.controllers.items():
            lines.append(f"    {cname!r}: {{")
            lines.append(f"        'ip': {c.ip!r},")
            if c.maxseg is not None:
                lines.append(f"        'maxseg': {c.maxseg!r},")
            if not c.enabled:
                lines.append("        'enabled': False,")
            for k, v in c.extra.items():
                lines.append(f"        {k!r}: {v!r},")
            lines.append("        'named_segments': {")
            for lname, entries in c.layouts.items():
                lines.append(f"            {lname!r}: [")
                for e in entries:
                    args = ", ".join(f"{k}={v!r}" for k, v in e.segment.todict().items())
                    tags = f", {{{', '.join(repr(t) for t in sorted(e.tags))}}}" if e.tags else ""
                    lines.append(f"                ({e.name!r}, Segment({args}){tags}),")
                lines.append("            ],")
            lines.append("        },")
            lines.append("    },")
        lines.append("}")
        return "\n".join(lines)

    # -- files --

    @staticmethod
    def path_for(name: str, directory: Optional[Path] = None) -> Path:
        """Return the config file path for an installation name.

        Args:
            name: The installation name (validated by `check_name()`).
            directory: The config directory. Defaults to
                `~/.wled_conductor/installations/`.

        Returns:
            `<directory>/<name>.json`.
        """
        return (Path(directory) if directory else DEFAULT_DIR) / f"{check_name(name)}.json"

    @classmethod
    def load(
        cls, name: Optional[str] = None, *, path: Optional[Path] = None, directory: Optional[Path] = None
    ) -> "InstallationConfig":
        """Read a config file and back the config with it.

        Args:
            name: The installation name.
            path: An explicit file path, instead of `name`.
            directory: The directory to look up `name` in. Defaults to
                `~/.wled_conductor/installations/`.

        Returns:
            The config, backed by the file.

        Raises:
            ValueError: If neither `name` nor `path` is given.
            ConfigError: If the file isn't valid JSON or is malformed.
            SchemaVersionError: If the file's schema is newer than
                supported.
            FileNotFoundError: If the file doesn't exist.
        """
        if path is None:
            if name is None:
                raise ValueError("load() needs a name or a path")
            path = cls.path_for(name, directory)
        path = Path(path)
        text = path.read_text()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ConfigError(f"{path}: not valid JSON ({e})") from e
        cfg = cls.from_json(data, str(path))
        cfg.name = name if name is not None else path.stem
        cfg.path = path
        cfg._disk_sha = _sha256(text)
        return cfg

    def changed_on_disk(self) -> bool:
        """Return whether the backing file changed since last load or save.

        Returns:
            `True` if its content differs or it's gone; `False` if it's
            unchanged or the config isn't file-backed.
        """
        if self.path is None or self._disk_sha is None:
            return False
        try:
            return _sha256(self.path.read_text()) != self._disk_sha
        except FileNotFoundError:
            return True

    def check_unchanged(self) -> None:
        """Refuse to continue if the backing file changed on disk.

        Raises:
            ConfigChangedOnDisk: If `changed_on_disk()` is true.
        """
        if self.changed_on_disk():
            raise ConfigChangedOnDisk(
                f"{self.path} changed on disk since it was loaded (a hand edit?) -- "
                "nothing was written. Reload it (Installation.load()) and redo the "
                "change, or save(..., overwrite=True) to replace it deliberately."
            )

    def save(
        self,
        name: Optional[str] = None,
        *,
        path: Optional[Path] = None,
        directory: Optional[Path] = None,
        overwrite: bool = False,
        history: int = HISTORY_DEPTH,
    ) -> Path:
        """Write the config atomically and back the config with the file.

        The replaced version is archived under `.history/<name>/` first.

        Args:
            name: The installation name. Defaults to the backing file.
            path: An explicit file path, instead of `name`.
            directory: The directory to write `name` into. Defaults to
                `~/.wled_conductor/installations/`.
            overwrite: Skip both refusal checks below (the old content is
                still archived).
            history: How many archived versions to keep.

        Returns:
            The path written.

        Raises:
            ConfigChangedOnDisk: If the backing file changed on disk since
                load or last save.
            FileExistsError: If the target is a different existing file.
            ValueError: If no name is given and the config isn't
                file-backed, or the name is invalid.
        """
        if path is None:
            if name is None:
                if self.path is None:
                    raise ValueError("save() needs a name (this config isn't backed by a file yet)")
                path, name = self.path, self.name
            else:
                path = self.path_for(name, directory)
        path = Path(path)
        name = check_name(name if name is not None else path.stem)
        text = self.dumps()
        if path.exists() and not overwrite:
            if self.path is not None and path.resolve() == Path(self.path).resolve():
                self.check_unchanged()
            else:
                raise FileExistsError(
                    f"{path} already exists and isn't the file this config was loaded "
                    "from -- pass overwrite=True to replace it (the old version is kept "
                    "in history)."
                )
        if path.exists():
            _archive(path, name, history)
        atomic_write_text(path, text)
        self.name, self.path, self._disk_sha = name, path, _sha256(text)
        return path

    def history(self, name: Optional[str] = None, directory: Optional[Path] = None) -> list[Path]:
        """List this config's archived versions.

        Args:
            name: The installation name. Defaults to this config's name.
            directory: The config directory. Defaults to the backing
                file's directory.

        Returns:
            Archived file paths, oldest first.
        """
        name = name or self.name
        if name is None:
            return []
        if directory is not None:
            base = Path(directory)
        else:
            base = Path(self.path).parent if self.path is not None else DEFAULT_DIR
        d = base / ".history" / check_name(name)
        return sorted(d.glob("*.json")) if d.is_dir() else []


def _archive(path: Path, name: str, keep: int) -> None:
    """Copy a config file into its history directory, pruning to `keep`."""
    hist = path.parent / ".history" / name
    hist.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    n = 0
    target = hist / f"{stamp}-{n:03d}.json"
    while target.exists():  # same microsecond: a fixed-width counter keeps names sortable
        n += 1
        target = hist / f"{stamp}-{n:03d}.json"
    shutil.copy2(path, target)
    versions = sorted(hist.glob("*.json"))
    for old in versions[: max(0, len(versions) - max(keep, 0))]:
        old.unlink()


def _dumps(value: Any, indent: int = 0) -> str:
    """Serialize JSON so each layout entry reads on one line.

    Dicts are indented, lists of objects get one object per line, and
    everything else is compact.
    """
    pad, inner = "  " * indent, "  " * (indent + 1)
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = [f"{inner}{json.dumps(k)}: {_dumps(v, indent + 1)}" for k, v in value.items()]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        items = [f"{inner}{json.dumps(v, separators=(', ', ': '))}" for v in value]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(value, separators=(", ", ": "))
