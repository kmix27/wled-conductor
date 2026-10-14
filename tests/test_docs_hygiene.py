"""Docs describe what *is*: no development-history markers in the tree.

Covers `src/`, `tests/`, the docs pages and examples, and the README.

The package is pre-release, so docstrings, comments and tests describe
current behavior only (see CLAUDE.md and docs/docstring-style.md). This
catches the unambiguous markers; phrasing like "used to" still needs a
human read.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# docs/docstring-style.md quotes the markers as examples of what to avoid.
EXEMPT = {Path(__file__).name, "docstring-style.md"}

CHECKED = sorted(
    p
    for p in [
        *(ROOT / "src").rglob("*.py"),
        *(ROOT / "tests").rglob("*.py"),
        *(ROOT / "docs").rglob("*.md"),
        *(ROOT / "docs" / "examples").rglob("*.py"),
        ROOT / "README.md",
    ]
    if p.name not in EXEMPT
    and ".ipynb_checkpoints" not in p.parts
    and "project_archive_ref" not in p.parts
)

MARKERS = {
    "journal reference": re.compile(r"journal", re.I),
    "roadmap label": re.compile(r"roadmap item|\bitem \d+\b|\bPhase \d\b|\bsection [A-E]\b|\bbatch [AB]\b", re.I),
    # ISO dates, except timestamps in example data ("2026-10-12T...").
    "date": re.compile(r"\b20\d\d-\d\d-\d\d\b(?!T)"),
    "compat-for-callers note": re.compile(r"kept for existing callers|backward[- ]compat", re.I),
    "bug-hunt narrative": re.compile(r"regression test for|pre-fix|must FAIL|per explicit request", re.I),
}


@pytest.mark.parametrize("path", CHECKED, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_history_markers(path):
    hits = [
        f"{path.relative_to(ROOT)}:{n}: {label}: {line.strip()}"
        for n, line in enumerate(path.read_text().splitlines(), 1)
        for label, pattern in MARKERS.items()
        if pattern.search(line)
    ]
    assert not hits, "\n".join(hits)
