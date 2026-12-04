# Contributing

Thanks for helping. Bug reports, hardware findings and pull requests are
all welcome.

## Setup

Python 3.11 or newer. From a clone, in a virtual environment:

```bash
pip install -e ".[dev,docs]"
```

If `pytest` fails to collect async tests, check that `which pytest`
resolves inside your virtual environment; another Python on `PATH`
(Anaconda, a system install) can shadow it.

## Tests

```bash
pytest
```

The suite runs against simulated controllers and needs no network or
hardware. It also runs every example in the documentation
(`docs/examples/*.py`) and checks its printed output, so a behavior
change that breaks an example fails the suite.

If your change touches how the package talks to real controllers, say
in the pull request what you confirmed on hardware: the controller,
firmware version and what you saw.

## Documentation

```bash
mkdocs serve           # preview at http://127.0.0.1:8000
mkdocs build --strict  # what CI runs: any warning fails it
```

- A user-visible change updates its Concepts or Guides page and the
  example the page shows, in the same pull request. New public API gets
  a place on its API page; `tests/test_docs_site.py` checks this.
- Docstrings follow [docs/docstring-style.md](docs/docstring-style.md).
- Docs, docstrings and comments describe current behavior. History
  lives in git, so write commit messages that say what changed and why.
- Examples use the generic pergola installation and documentation IP
  addresses (`192.0.2.x`), not a real installation's names or addresses.

[docs/architecture.md](docs/architecture.md) explains how the modules
fit together.

## Generated files

`src/wled_conductor/effect_defs.py` and `palette_defs.py` are generated
from WLED's source by `scripts/gen_effect_defs.py` and
`scripts/gen_palette_defs.py`. Don't edit them by hand: change the
generator and rerun it. `--refresh` re-fetches WLED's sources after a
new WLED release.

## Releasing

For maintainers. Set the new version in both `pyproject.toml` and
`src/wled_conductor/__init__.py`, commit, then publish a GitHub Release
tagged `v<version>` (for example `v0.2.0`). The Release workflow checks
that the tag and both versions agree, builds the package and publishes
it to PyPI. A version on PyPI can't be replaced, so check the tag before
publishing the release.

## License

By contributing you agree that your contributions are licensed under the
project's [MIT license](LICENSE).
