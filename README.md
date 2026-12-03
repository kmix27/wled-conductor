# wled-conductor

**Turn every WLED controller in an installation into one instrument.**

[WLED](https://kno.wled.ge/) runs one controller beautifully, but real
installations span several, and even one controller driving many strings
turns creative ideas into bookkeeping: counting pixels to find where a
part begins, remembering which segment id is which part on which board,
saving the same preset and palette device by device.

wled-conductor takes care of that. Describe your hardware once (which
controllers you have, and where each physical part starts and ends) and
address the whole installation by name and tag:

```python
from wled_conductor import Colors, Installation

inst = await Installation.load("pergola")
await inst.set_layout("boundary").sync()
breathe = inst.fx.Breathe()

await (
    inst.seg(where_tags="beam", col=[Colors.Amber], fx=breathe)  # every beam, every controller
    .offsets("global_stagger", where_tags="beam")  # one wave, end to end
    .seg(where_tags="post & street", bri=255)
    .sync()  # one concurrent push
)
await inst.sync_save("amber wave")  # the same preset id everywhere
```

- **Boundaries and layouts:** find physical landmarks once with a sweep,
  a bisection or a notebook slider; generate named segment layouts from
  them; switch layouts across every controller in one call.
- **Selectors and tags:** pick segments by name, tag, or a boolean tag
  query like `"(post | beam) & !street"`.
- **Queue, then sync:** chain changes; each controller gets one request
  with only what changed, all at once. Undo with `revert()`.
- **Drift:** compare live hardware against what you applied, field by
  field.
- **Presets and custom palettes,** under one id on every controller.

## Install

Python 3.11+, and controllers running WLED on your network.

```bash
pip install wled-conductor              # the library
pip install "wled-conductor[widgets]"   # + the notebook slider and palette builder
```

From a clone, to work on the package itself:

```bash
pip install -e ".[dev]"    # + the test suite
pip install -e ".[docs]"   # + the docs site
```

## Documentation

The full documentation is at **<https://kmix27.github.io/wled-conductor/>**. Start with
[Getting started](https://kmix27.github.io/wled-conductor/getting-started/), which goes from controllers
on the network to a whole-installation look.

It's an MkDocs site built from `docs/`; preview it locally with
`mkdocs serve`.

## Tests

```bash
pytest
```

Tests run against simulated controllers, with no network access needed.
That includes every example in the documentation, run from
`docs/examples/` with their printed output checked.

## Contributing

See [CONTRIBUTING.md](https://github.com/kmix27/wled-conductor/blob/main/CONTRIBUTING.md).

## License

MIT; see [LICENSE](https://github.com/kmix27/wled-conductor/blob/main/LICENSE). The package includes data from other
projects, credited where it is used:

- The named colors (`xkcd_colors.py`) are the
  [xkcd color survey](https://xkcd.com/color/rgb/), released under
  CC0 1.0.
- The effect and palette names and effect control labels in
  `effect_defs.py`, `palette_defs.py` and `scripts/*.json` are read from
  [WLED](https://github.com/wled/WLED)'s source (EUPL-1.2).
- The effect descriptions in `effect_defs.py` are from the
  [WLED documentation](https://kno.wled.ge/features/effects/) (MIT).
