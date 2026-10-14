"""The docs site covers the public API: pages, nav entries and sections.

`mkdocs build` (strict) catches broken links and pages missing from the
nav; these catch what it can't: a public module with no API page, and a
method missing from the hand-sectioned `Installation`/`Device` pages.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "wled_conductor"
API = ROOT / "docs" / "api"

# Rendered on another page, or deliberately not rendered.
NOT_PAGES = {"__init__", "_jsonfile", "xkcd_colors"}
PAGE_FOR = {"_async": "async"}


def _public_modules():
    return sorted(p.stem for p in SRC.glob("*.py") if p.stem not in NOT_PAGES)


@pytest.mark.parametrize("module", _public_modules())
def test_every_public_module_has_an_api_page_in_the_nav(module):
    page = API / f"{PAGE_FOR.get(module, module)}.md"
    assert page.exists(), f"no API page for {module}"
    assert f"::: wled_conductor.{module}" in page.read_text()
    nav = (ROOT / "mkdocs.yml").read_text()
    assert f"api/{page.name}" in nav, f"{page.name} isn't in mkdocs.yml's nav"


@pytest.mark.parametrize("cls", ["installation.Installation", "device.Device"])
def test_sectioned_pages_list_every_public_member_once(cls):
    griffe = pytest.importorskip("griffe")
    obj = griffe.load("wled_conductor", search_paths=[str(ROOT / "src")])[cls]
    public = {name for name in obj.members if not name.startswith("_")}
    page = (API / f"{cls.split('.')[0]}.md").read_text()
    listed = [m.strip('"') for m in re.findall(r"^        - (\S+)$", page, flags=re.M)]
    duplicates = {m for m in listed if listed.count(m) > 1}
    assert not duplicates, f"listed twice: {duplicates}"
    assert public - set(listed) == set(), f"missing from {cls} page: {public - set(listed)}"
    assert set(listed) - public == set(), f"not public members: {set(listed) - public}"
