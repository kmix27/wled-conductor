# wled_conductor — Docstring & Code-Documentation Style Guide

> The standing convention for every docstring and code comment in
> `src/wled_conductor/`. Current state only, same editing convention as
> `docs/architecture.md`/`docs/roadmap.md`: when a rule changes, edit it
> here in place.
>
> **Apply this to every future code change**, not just docs passes: a new
> or changed function, field or module ships with docstrings in this style
> in the same commit.

## The one principle

**Docstrings say how to use the code as it is now. Project docs say how it
got that way.** The package's docstrings are its public API reference —
rendered by MkDocs + `mkdocstrings` (Griffe, Google style) and, one day,
read by people who've never seen this project. Anything that only makes
sense with the project history in hand belongs in a git commit message,
not in the code.

| Content | Where it goes |
|---|---|
| What it does, arguments, return value, exceptions, how to call it | The docstring |
| The operative "why" a caller needs (e.g. why `set_layout()` never reads live state first) | A short paragraph after the summary, or a `Note:` / `Warning:` block |
| A non-obvious implementation reason tied to one line of code | A single-line `#` comment directly above that line |
| What was tried and rejected, bug hunts, dates, "confirmed on real hardware", who asked for it | A git commit message |
| Full firmware research per field (source files, line numbers, version diffs) | The project's Claude archive (ask the user), or a comment if load-bearing |
| Status, roadmap position, open questions | `docs/roadmap.md` |

## Docstring structure (Google style)

```python
def set_speed(self, sx: int, seg_id=None) -> "Device":
    """Queue an effect speed change.

    Optional paragraph: the "why", or operational context a caller needs.
    Keep it to what affects how the method is used.

    Args:
        sx: Effect speed, 0-255.
        seg_id: Segment selector (see `Device`). Defaults to all
            segments.

    Returns:
        This device, for chaining.

    Raises:
        ValueError: If a named segment is used before any layout is set.
    """
```

- **Triple double quotes** always. Summary on the first line, right after
  the opening quotes.
- **Summary line:** one line, ends with a period, fits in 79 columns
  including indentation and quotes. Functions/methods use the imperative
  ("Return…", "Queue…", "Build…"); classes, properties, fields, constants
  and attributes use a noun phrase ("The controller's IP address.").
- **Section order:** `Args`, `Returns` (or `Yields`), `Raises`, `Warns`,
  then admonitions `Note:` / `Warning:` / `Example:`, then `See Also:`
  last. Omit empty sections.
- **Say when to reach for it.** Where a caller could plausibly pick the
  wrong one of several similar methods (`seg()` vs `eff()` vs `state()`,
  `sync()` vs `demo_sync()` vs `sync_save()`, `revert()` vs
  `Device.snapshot()`/`restore()`, `status_update()` vs `layout_drift()`
  vs `Device.changes_since()`, `push_palette()` vs `propagate_palette()`),
  add a paragraph after the summary that names the scenario it's for and
  the alternative, e.g. "Use it when you have the gradient in code. For
  a palette made in WLED's own editor, use `propagate_palette()`." Not
  every method needs one; ambiguity is the test.
- **`See Also:`** is a bulleted list of cross-references to the
  alternatives and the concept or guide page that explains the idea,
  each with a few words on why you'd go there:

  ```text
  See Also:
      - [`demo_sync()`][demo_sync]: push, hold, then revert.
      - [`Device.changes_since()`][Device.changes_since]: one controller.
      - [Queue, sync and history](../concepts/sync.md#history)
  ```
- **No types in the text.** Types come from annotations; Griffe renders
  them. Write `sx: Effect speed, 0-255.`, never `sx (int): …`. If a
  parameter is unannotated, still don't add a type in the docstring —
  describe the accepted shapes in words.
- **`Returns:`** describes the value, not its type. Omit for `-> None`.
  Chainable builders say `This device, for chaining.` /
  `This installation, for chaining.` **Properties** get a summary (plus an
  optional paragraph) and no `Returns:`.
- **`Raises:`** lists the exception classes a caller can meaningfully
  catch, each with when. A re-raised network failure is `WLEDError`.
- **`Warns:`** for `RuntimeWarning`s a caller will see.
- **Constructors:** document parameters in the `__init__` docstring (the
  class docstring stays summary + why). mkdocstrings'
  `merge_init_into_class` shows them on the class page.
- **Private helpers** (`_name`): at least a one-line summary; full sections
  when the helper is non-trivial. They're hidden from the rendered site by
  default but still read by maintainers.
- **Markdown, not reST.** Single backticks for code (`` `seg_idx` ``), `name()`
  for callables, `Class.attr` for members. No double-backtick literals, no
  `:class:`/`:meth:` roles, no `::` literal blocks — use fenced blocks
  with a language (```` ```python ````, ```` ```json ````, ```` ```text ````).
  Usage examples go under an `Example:` section as a fenced block.
- **Cross-references** link to another object's rendered entry:
  `` [`sync()`][sync] ``. Identifiers resolve by scope
  (`scoped_crossrefs`): a sibling method's bare name works, and so does
  any name the module imports (`[Device.changes_since]` from
  `installation.py`). Use the full path
  (`wled_conductor.palette_sync.build_custom_palette_stops`) for anything
  else. Docs pages are linked relative to the API page, which is one
  level below `docs/`: `[Drift](../concepts/drift.md)`. Use links in
  `See Also:` and where following the reference matters; plain backticks
  are fine for passing mentions. A broken reference fails the strict
  build.

## `**kwargs` — never leave it unexplained

List each accepted keyword under `Args:`, in this exact form:

```text
Args:
    seg_id: Segment selector (see `Device`). Defaults to all segments.
    fx (optional): Effect id. Defaults to unchanged.
    bri (optional): Segment brightness, 0-255. Defaults to unchanged.
```

- `name (optional): Description. Defaults to X.` — state the default
  explicitly ("unchanged", "none", "WLED's default", a path, a value).
- A kwargs-only constructor's mandatory keys use `name (required):`
  (`Device.__init__`, `Installation.__init__`).
- Pass-through kwargs list what the callee accepts, with the callee's
  defaults (`Installation.load()` → `create()`).
- The segment-field list is duplicated in `Device.set_seg_kwargs()` and
  `Installation.seg()`; the state-field list in
  `Device.set_state_kwargs()` and `Installation.state()`. **Keep each pair
  identical**, and add a line to both when a commonly used `Segment`/`State`
  field is added.

## Dataclass fields, attributes, constants, enum members

Every field gets a **trailing docstring**: a bare string literal on the
line(s) immediately after the annotated assignment. Never restate the
type. No field tables in class docstrings — the class docstring is summary
+ optional why only.

```python
bri: Optional[Union[int, str]] = field(default=None)
"""Individual segment brightness (0-255), or `"~"`/`"~-"`/`"w~N"` to step.

Since WLED 0.10.0. Writing 0 turns the segment off and leaves the
stored opacity untouched. Diff: appearance; layout n/a, look per-device,
live drift.
"""
```

The same trailing-docstring form is used for:

- **public instance attributes** set in `__init__` (`self.ip = …` then a
  docstring line) — Griffe picks these up as documented attributes;
- **module-level constants** (`DEFAULT_STORE_PATH`, `FIELD_RULES`, …);
- **enum members** (`Verdict.DRIFT`, `DiffKind.LAYOUT`, …).

### `Segment` / `State` field docstrings (the WLED wire model)

These are reference material, not discovery log — keep all of it:

1. **Summary:** what the field does, with its valid range in parentheses
   and the step/random sentinels where accepted.
2. **Body:** `Since WLED X.Y.` version notes; firmware-validated behavior
   that affects callers (clamping, normalization on read-back, what clears
   or resets it, "only serialized on a matrix"); wire-key meaning where the
   key is cryptic; "Write-only: not included in the state response." for
   commands WLED never reports.
3. **Final `Diff:` sentence** — the field's `segment_diff` classification,
   always in this form:
   - `Diff: <category>; layout <verdict>, look <verdict>, live <verdict>.`
     with `n/a` for a context the field isn't compared in, and gating
     noted after the category (`Diff: appearance, gated on CCT capability;
     layout n/a, look drift, live drift.`);
   - `Diff: never compared (…).` for derived/read-only fields;
   - write-only commands just say `Write-only.` (never compared);
   - `State` fields: `Diff: look drift, live drift.` /
     `Diff: live info.` / `Diff: not compared.`

   **This sentence must match `segment_diff.FIELD_RULES` / `STATE_RULES`.**
   Change a verdict in the code, the field docstring, and the field-audit
   source together.
4. **Field names stay the wire keys.** Renaming to readable attributes with
   serialization aliases (`bri` → `brightness`) is a separate, open design
   decision — never bundle it into a docs change.

## Cleaning discovery-log artifacts

When touching code that still carries development-trail text:

| Text reads like… | Do this |
|---|---|
| Architectural reasoning that changes how a caller uses it | Condense into the summary's why-paragraph or a `Note:` block (1–4 lines) |
| "Confirmed on real hardware 2026-08-15", "per explicit user request", "the pre-2026-08-27 design…", "Bugfix: this used to…", journal file names, roadmap item numbers, "audit decision N", "Phase 0", "the design doc" | Strip from the docstring. If the fact justifies a specific line of code, keep a **single-line** `#` comment above that line; otherwise delete it (git history already has it) |
| A backward-compat alias's history | One line: "Alias for `x()`, kept for existing callers." |
| A stale claim (behavior has since changed) | Fix it to current behavior |

Firmware facts that *are* the reason for the code stay, phrased as facts
("WLED treats deleting a missing id as a no-op"), without the date or the
story of how it was found.

**Runtime strings are code.** Warning/exception message text is not edited
in a docs pass (tests may match it); change it in a code change.

## Line length and layout

- Docstring and comment prose wraps at **79 columns** (aim for 72–79),
  counting indentation.
- Fenced code / JSON examples may run longer only when wrapping would
  change what the example shows (e.g. a one-entry-per-line config file);
  keep them under ~88.
- A cross-reference whose identifier can't be shortened may run past 79
  on its own line; prefer a scoped name when one resolves.
- Blank line after the summary and between sections; section bodies
  indented 4 spaces under the header, continuation lines of an entry
  indented 4 more.

## MkDocs configuration

The site is configured in `mkdocs.yml` at the repo root (Material theme).
Build it with the `docs` extra:

```bash
pip install -e ".[docs]"
mkdocs serve   # live preview at http://127.0.0.1:8000
mkdocs build   # strict: any warning, broken link or anchor fails it
```

The docstrings are written for this handler config (excerpt):

```yaml
options:
  docstring_style: google
  docstring_options:
    warn_unknown_params: false
    warn_missing_types: false
  merge_init_into_class: true
  filters: ["!^_"]
  members_order: source
  show_signature_annotations: true
  signature_crossrefs: true
  separate_signature: true
  scoped_crossrefs: true
  summary: true
  backlinks: tree
```

`warn_unknown_params: false` is required: Griffe otherwise warns (and the
strict build fails) on every kwargs key listed under `Args:` because it
isn't a named parameter. `warn_missing_types: false` is required because
unannotated parameters stay untyped rather than gaining a type in the
docstring (see "No types in the text" above). Griffe also reads
`(optional)` / `(required)` as the entry's type text, so those keys show
"optional" / "required" in the type column — intended.

### Site structure

- **Pages:** Home, Getting started, Concepts, Guides, API reference,
  Glossary, Contributing. `docs/roadmap.md` stays in the repo but out of
  the site.
- **API pages:** one `docs/api/<module>.md` per public module, each a
  `::: wled_conductor.<module>` directive, listed in `mkdocs.yml`'s nav.
  `xkcd_colors` is deliberately not rendered (a ~950-entry data dict).
  `installation.md` and `device.md` are split into task sections, each a
  `:::` block with an explicit `members:` list; a new public method or
  attribute must be added to one section. Quote `"on"`/`"off"` in those
  lists, or YAML reads them as booleans.
  `tests/test_docs_site.py` enforces both rules.
- **Examples:** code on Getting started, Concepts and Guides pages comes
  from `docs/examples/*.py` through snippet sections
  (`# --8<-- [start:name]` ... `[end:name]`, included with
  `--8<-- "docs/examples/file.py:name"`). `tests/test_docs_examples.py`
  runs them against simulated controllers (a two-controller pergola) and
  checks printed output: comment lines after a `print()` (or a trailing
  comment, up to ` -- `) and lines starting `# prints:` are the expected
  output, with `...` matching anything. A new example needs a function
  in an example file and a call in that test.
- **History markers:** `tests/test_docs_hygiene.py` fails on journal
  references, roadmap labels, dates and compatibility notes in `src/`,
  `tests/`, the docs pages, examples and the README.

## Verifying a docs-only change

A documentation change must be provably behavior-neutral:

1. **AST equivalence.** Parse the old and new file, drop every bare string
   statement (docstrings, field/attribute docstrings), compare
   `ast.dump()`. Zero differing files, or it isn't docs-only. Comments
   aren't in the AST, so review comment edits by eye.

   ```python
   import ast
   def strip(n):
       for f in ("body", "orelse", "finalbody", "handlers"):
           b = getattr(n, f, None)
           if isinstance(b, list):
               kept = [s for s in b if not (isinstance(s, ast.Expr)
                       and isinstance(s.value, ast.Constant)
                       and isinstance(s.value.value, str))]
               setattr(n, f, kept or ([ast.Pass()] if f == "body" and b else kept))
       for c in ast.iter_child_nodes(n):
           strip(c)
       return n
   same = ast.dump(strip(ast.parse(old))) == ast.dump(strip(ast.parse(new)))
   ```
2. **`compile()` with `-W error`** to catch invalid escape sequences in new
   docstrings.
3. **Full test suite** against the edited tree (count must match the
   baseline exactly) — run `pytest` in the real venv.
4. **Lint:** docstring lines ≤ 79; every `Args:` entry names a real
   parameter (or is a `(optional)`/`(required)` kwargs key); every public
   parameter documented; `Returns:` present for public functions that
   return a value; every dataclass field has a trailing docstring; no
   discovery-log markers (dates, "wled-journal", "roadmap item").
