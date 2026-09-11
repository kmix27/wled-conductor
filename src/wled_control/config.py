"""The installation config as an owned, structured model -- and as a file
(roadmap item 14, section A's minimal model + section B's persistence).

Before this, the CFG dict was read once by ``Installation.create()`` and
discarded, so a runtime change (``tag()``, ``add_tag_where()``) had nowhere
real to go, a controller that failed to connect vanished from the only
copy, and nothing could write a CFG back out except by re-printing it.
``InstallationConfig`` is that copy: ``Installation.cfg`` keeps it after
``create()``/``load()``, it holds every controller (including offline and
``enabled: false`` ones) and every layout (including ones dropped for
``maxseg``), and it round-trips through both a ``create()``-shaped dict and
a JSON file without losing anything that was authored.

Trust order (item 14 section B): the CFG is authoritative for everything
authored. Device facts (``device_state.py``) never modify it, and
device-side names never flow back into it.

**The file.** One per installation, ``~/.wled_control/installations/
<name>.json`` (``directory=``/``path=`` override it). Under
``"controllers"`` it is today's ``create()`` dict, JSON-encoded; each
layout entry is one flat object on one line -- ``name``, the ``Segment``
fields as authored, and ``tags`` (sorted; omitted when empty):

    {
      "schema": 1,
      "controllers": {
        "t0": {
          "ip": "192.0.2.10",
          "named_segments": {
            "split": [
              {"name": "t0_trunk", "id": 0, "start": 0, "stop": 150, "bm": 0, "tags": ["primary", "trunk"]},
              {"name": "t0_top", "id": 1, "start": 150, "stop": 260, "rev": true}
            ]
          }
        },
        "h0": {"ip": "192.0.2.20", "enabled": false, "named_segments": {}}
      }
    }

Hand-editable. Unknown keys on an entry are an error (a typo like
``"strat"`` would otherwise silently become a missing field); unknown
keys on a controller or at the top level are preserved untouched.
``"enabled": false`` keeps a controller in the file without ``load()``
ever connecting to it (the inactive house controllers).

**Tool writes** (``save()``, and ``Installation``'s ``persist=True``
paths) are atomic, copy the version being replaced into
``installations/.history/<name>/<UTC timestamp>.json`` (the newest
``HISTORY_DEPTH`` kept), and are refused with ``ConfigChangedOnDisk`` if
the file's content changed since it was loaded or last written by this
object -- a hand edit is never clobbered. ``"schema"`` newer than
``SCHEMA_VERSION`` is refused for reading and writing.

**Offline import** (no controller contacted): ``InstallationConfig.
from_dict(CFG).save("tree")``.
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

from wled_control._jsonfile import atomic_write_text, check_schema
from wled_control.models import Segment

DEFAULT_DIR = Path.home() / ".wled_control" / "installations"
SCHEMA_VERSION = 1
HISTORY_DEPTH = 20

_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SEGMENT_FIELDS = tuple(f.name for f in dataclasses.fields(Segment) if not f.name.startswith("_"))
_CONTROLLER_KEYS = ("ip", "maxseg", "enabled", "named_segments")


class ConfigError(ValueError):
    """A config (dict or file) that can't be turned into the model --
    the message names where (file, controller, layout, entry)."""


class ConfigChangedOnDisk(RuntimeError):
    """The file changed on disk since this config was loaded or last
    saved (most likely a hand edit). Nothing was written. Reload with
    ``Installation.load()`` / ``InstallationConfig.load()`` and redo the
    change, or save with ``overwrite=True`` to replace it deliberately
    (the replaced version still goes to history)."""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def check_name(name: str) -> str:
    """An installation name must be a plain file stem: letters, digits,
    ``_``, ``-``, ``.``, not starting with ``.`` or ``-``."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            f"installation name {name!r} must be a plain file name (letters, digits, "
            "'_', '-', '.'; not starting with '.' or '-')"
        )
    return name


def list_names(directory: Optional[Path] = None) -> list[str]:
    """Installation names with a file in ``directory`` (default
    ``~/.wled_control/installations``)."""
    d = Path(directory) if directory else DEFAULT_DIR
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


# --- the model -----------------------------------------------------------------


@dataclass
class LayoutEntry:
    """One layout entry, exactly as authored: the CFG name, the
    ``Segment`` (every field written, kept for round-trip -- what
    ``set_layout()`` actually sends is decided by
    ``segment_diff.layout_command_fields()``), and the CFG-declared tags."""

    name: str
    segment: Segment
    tags: set[str] = field(default_factory=set)

    @classmethod
    def from_tuple(cls, entry: Any, where: str) -> "LayoutEntry":
        if not isinstance(entry, (tuple, list)) or len(entry) not in (2, 3):
            raise ConfigError(f"{where}: an entry must be (name, Segment) or (name, Segment, tags), got {entry!r}")
        name, seg = entry[0], entry[1]
        if not isinstance(name, str) or not isinstance(seg, Segment):
            raise ConfigError(f"{where}: an entry must be (name, Segment[, tags]), got {entry!r}")
        tags = set(entry[2]) if len(entry) == 3 and entry[2] else set()
        return cls(name, seg, tags)

    def as_tuple(self) -> tuple:
        """The ``create()``/``set_layout()`` entry shape: ``(name, Segment)``,
        or ``(name, Segment, tags)`` when there are tags."""
        return (self.name, self.segment, set(self.tags)) if self.tags else (self.name, self.segment)

    def to_json(self) -> dict:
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
    """One controller's config. ``layouts`` holds every authored layout
    (``Installation.layouts`` is the registered subset that fits the
    controller's ``maxseg``). ``extra`` preserves unknown keys."""

    ip: str
    layouts: dict[str, list[LayoutEntry]] = field(default_factory=dict)
    maxseg: Optional[int] = None
    enabled: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, ctrl_name: str, conf: Any) -> "ControllerConfig":
        if not isinstance(conf, dict):
            raise ConfigError(f"controller {ctrl_name!r}: expected a dict, got {type(conf).__name__}")
        named = conf.get("named_segments")
        if named is not None and not isinstance(named, dict):
            raise TypeError(
                f"Installation.create(): {ctrl_name!r} named_segments is a "
                f"{type(named).__name__}; it must be a "
                "{layout_name: [entries]} dict (list form was removed). "
                f"Wrap it, e.g. \"named_segments\": {{\"strings\": [...]}}, "
                "and apply it with set_layout(\"strings\").sync() -- or run "
                "Installation.print_cfg_with_rebuilt_tags(cfg) to print a "
                "converted CFG."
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
        out = {k: v for k, v in self.to_dict().items() if k != "named_segments"}
        out["named_segments"] = {
            lname: [e.to_json() for e in entries] for lname, entries in self.layouts.items()
        }
        return out

    @classmethod
    def from_json(cls, ctrl_name: str, obj: Any, where: str) -> "ControllerConfig":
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
    """The whole installation config. ``name``/``path`` are set once it's
    backed by a file (``load()``/``save()``); ``_disk_sha`` is the file
    content's hash as of that load/save -- the on-disk-change guard."""

    controllers: dict[str, ControllerConfig] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    name: Optional[str] = None
    path: Optional[Path] = None
    _disk_sha: Optional[str] = field(default=None, repr=False)

    # -- dict (create()'s input shape) --

    @classmethod
    def from_dict(cls, cfg: Any) -> "InstallationConfig":
        """Parse a ``create()``-shaped dict (``{ctrl_name: {"ip": ...,
        "named_segments": {layout: [entries]}, ...}}``). No I/O. Keeps the
        caller's ``Segment`` objects (no copies), like ``create()`` always
        has."""
        if isinstance(cfg, InstallationConfig):
            return cfg
        if not isinstance(cfg, dict):
            raise ConfigError(f"a CFG must be a dict of controllers, got {type(cfg).__name__}")
        return cls({n: ControllerConfig.from_dict(n, c) for n, c in cfg.items()})

    def to_dict(self) -> dict:
        """Back to a ``create()``-shaped dict (``Segment`` objects and tag
        sets; ``"enabled": False`` only for disabled controllers)."""
        return {n: c.to_dict() for n, c in self.controllers.items()}

    # -- JSON --

    def to_json(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "controllers": {n: c.to_json() for n, c in self.controllers.items()},
            **self.extra,
        }

    @classmethod
    def from_json(cls, data: Any, where: str = "<config>") -> "InstallationConfig":
        check_schema(data, Path(where), SCHEMA_VERSION)
        controllers = data.get("controllers")
        if not isinstance(controllers, dict):
            raise ConfigError(f"{where}: \"controllers\" must be an object")
        return cls(
            {n: ControllerConfig.from_json(n, c, where) for n, c in controllers.items()},
            extra={k: v for k, v in data.items() if k not in ("schema", "controllers")},
        )

    def dumps(self) -> str:
        """The file text: indented structure, one layout entry per line."""
        return _dumps(self.to_json()) + "\n"

    def to_python(self, var: str = "CFG") -> str:
        """A pasteable Python literal of the ``create()`` dict (needs
        ``Segment`` in scope), in the notebook's ``(name, Segment(...),
        {tags})`` style."""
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
        return (Path(directory) if directory else DEFAULT_DIR) / f"{check_name(name)}.json"

    @classmethod
    def load(
        cls, name: Optional[str] = None, *, path: Optional[Path] = None, directory: Optional[Path] = None
    ) -> "InstallationConfig":
        """Read ``installations/<name>.json`` (or ``path``) into the model
        and remember its hash for the on-disk-change guard."""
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
        """True if the backing file's content differs from what this object
        last loaded or wrote (or the file is gone)."""
        if self.path is None or self._disk_sha is None:
            return False
        try:
            return _sha256(self.path.read_text()) != self._disk_sha
        except FileNotFoundError:
            return True

    def check_unchanged(self) -> None:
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
        """Write the config to ``installations/<name>.json`` (or ``path``;
        default: the file it's already backed by). Atomic; the version
        being replaced is copied to ``.history/<name>/`` first (newest
        ``history`` kept).

        Refused (nothing written) with ``ConfigChangedOnDisk`` if this
        object's own backing file changed on disk since load/last save, and
        with ``FileExistsError`` if the target is some other existing file
        -- ``overwrite=True`` skips both checks (the old content still goes
        to history). Afterwards this object is backed by the target."""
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
        """This config's archived versions, oldest first."""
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
    """JSON with dicts indented, lists of objects one object per line, and
    everything else compact -- so a layout reads one entry per line."""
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
