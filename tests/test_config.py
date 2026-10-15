"""Installation config model (InstallationConfig/ControllerConfig/
LayoutEntry) and its file persistence."""

import json

import pytest

import wled_conductor.config as config_mod
from wled_conductor._jsonfile import SchemaVersionError
from wled_conductor.config import (
    ConfigChangedOnDisk,
    ConfigError,
    InstallationConfig,
    LayoutEntry,
    list_names,
)
from wled_conductor.installation import Installation
from wled_conductor.models import Segment

CFG = {
    "c0": {
        "ip": "10.0.4.10",
        "named_segments": {
            "halves": [
                ("c0_left", Segment(id=0, start=0, stop=130), {"primary"}),
                ("c0_right", Segment(id=1, start=130, stop=260, rev=True)),
            ],
            "whole": [("c0_left", Segment(id=0, start=0, stop=260), {"primary"})],
        },
    },
    "c1": {
        "ip": "10.0.4.11",
        "maxseg": 16,
        "uniform_len_segs": True,  # an unknown key: preserved
        "named_segments": {"halves": [("c1_all", Segment(id=0, start=0, stop=260, bm=0))]},
    },
    "h0": {"ip": "10.0.4.20", "enabled": False, "named_segments": {"off": []}},
}


def _entry_view(cfg):
    return {
        c: {l: [(e.name, e.segment.todict(), sorted(e.tags)) for e in es] for l, es in cc.layouts.items()}
        for c, cc in cfg.controllers.items()
    }


# --- the model ------------------------------------------------------------------


def test_from_dict_to_dict_round_trip_keeps_everything():
    cfg = InstallationConfig.from_dict(CFG)
    back = cfg.to_dict()
    assert back["c0"]["named_segments"]["halves"][0] == ("c0_left", CFG["c0"]["named_segments"]["halves"][0][1], {"primary"})
    assert back["c0"]["named_segments"]["halves"][1] == CFG["c0"]["named_segments"]["halves"][1]  # 2-tuple stays
    assert back["c1"]["maxseg"] == 16 and back["c1"]["uniform_len_segs"] is True
    assert back["h0"]["enabled"] is False and "enabled" not in back["c0"]
    assert _entry_view(InstallationConfig.from_dict(back)) == _entry_view(cfg)


def test_json_entries_are_flat_objects_one_per_line():
    text = InstallationConfig.from_dict(CFG).dumps()
    data = json.loads(text)
    assert data["schema"] == 1
    assert data["controllers"]["c0"]["named_segments"]["halves"] == [
        {"name": "c0_left", "id": 0, "start": 0, "stop": 130, "tags": ["primary"]},
        {"name": "c0_right", "id": 1, "start": 130, "stop": 260, "rev": True},
    ]
    lines = [l.strip().rstrip(",") for l in text.splitlines()]
    assert '{"name": "c0_right", "id": 1, "start": 130, "stop": 260, "rev": true}' in lines
    assert data["controllers"]["h0"] == {"ip": "10.0.4.20", "enabled": False, "named_segments": {"off": []}}


def test_json_round_trip_through_a_file(tmp_path):
    cfg = InstallationConfig.from_dict(CFG)
    path = cfg.save("tree", directory=tmp_path)
    assert path == tmp_path / "tree.json"
    loaded = InstallationConfig.load("tree", directory=tmp_path)
    assert _entry_view(loaded) == _entry_view(cfg)
    assert loaded.controllers["c1"].extra == {"uniform_len_segs": True}
    assert (loaded.name, loaded.path) == ("tree", path)
    assert list_names(tmp_path) == ["tree"]


@pytest.mark.parametrize(
    "entry, match",
    [
        ({"name": "a", "id": 0, "strat": 3}, r"unknown key\(s\) \['strat'\]"),
        ({"id": 0, "start": 0}, "\"name\" must be"),
        ({"name": "a", "start": 0}, "\"id\" must be an integer"),
        ({"name": "a", "id": 0, "tags": "trunk"}, "\"tags\" must be a list"),
        (["a", {"id": 0}], "must be an object"),
    ],
)
def test_bad_entries_name_where_they_are(tmp_path, entry, match):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": 1, "controllers": {"t0": {"ip": "x", "named_segments": {"L": [entry]}}}}))
    with pytest.raises(ConfigError, match=match) as exc:
        InstallationConfig.load(path=path)
    assert "t0/L[0]" in str(exc.value)


def test_newer_schema_refused_missing_schema_is_1(tmp_path):
    (tmp_path / "new.json").write_text(json.dumps({"schema": 2, "controllers": {}}))
    with pytest.raises(SchemaVersionError):
        InstallationConfig.load("new", directory=tmp_path)
    (tmp_path / "old.json").write_text(json.dumps({"controllers": {"t0": {"ip": "x"}}}))
    assert InstallationConfig.load("old", directory=tmp_path).controllers["t0"].ip == "x"


def test_non_dict_named_segments_is_a_config_error():
    with pytest.raises(ConfigError, match="named_segments must be a"):
        InstallationConfig.from_dict({"t0": {"ip": "x", "named_segments": [("a", Segment(id=0))]}})


@pytest.mark.parametrize("name", ["../evil", ".hidden", "a/b", "", "-x"])
def test_unsafe_names_are_refused(name, tmp_path):
    with pytest.raises(ValueError):
        InstallationConfig.from_dict({}).save(name, directory=tmp_path)


def test_to_python_is_pasteable_and_round_trips():
    cfg = InstallationConfig.from_dict(CFG)
    scope = {"Segment": Segment}
    exec(cfg.to_python("X"), scope)
    assert _entry_view(InstallationConfig.from_dict(scope["X"])) == _entry_view(cfg)
    assert scope["X"]["h0"]["enabled"] is False


# --- tool writes: atomic, history, on-disk guard --------------------------------


def test_history_keeps_previous_versions_newest_n(tmp_path):
    cfg = InstallationConfig.from_dict(CFG)
    cfg.save("tree", directory=tmp_path)
    versions = []
    for i in range(5):
        cfg.controllers["c0"].layouts["halves"][0].tags = {f"v{i}"}
        versions.append((tmp_path / "tree.json").read_text())
        cfg.save(history=3)
    hist = cfg.history()
    assert len(hist) == 3
    assert [h.read_text() for h in hist] == versions[-3:]  # oldest first, previous versions only
    assert hist[0].parent == tmp_path / ".history" / "tree"


def test_hand_edit_since_load_is_never_clobbered(tmp_path):
    InstallationConfig.from_dict(CFG).save("tree", directory=tmp_path)
    cfg = InstallationConfig.load("tree", directory=tmp_path)
    path = tmp_path / "tree.json"
    edited = path.read_text().replace('"10.0.4.10"', '"10.0.4.99"')
    path.write_text(edited)

    with pytest.raises(ConfigChangedOnDisk):
        cfg.save()
    assert path.read_text() == edited
    assert cfg.history() == []

    cfg.save(overwrite=True)  # deliberate: allowed, and the hand edit goes to history
    assert [h.read_text() for h in cfg.history()] == [edited]


def test_saving_over_a_different_existing_file_needs_overwrite(tmp_path):
    InstallationConfig.from_dict(CFG).save("tree", directory=tmp_path)
    other = InstallationConfig.from_dict({"z": {"ip": "1.2.3.4"}})
    with pytest.raises(FileExistsError):
        other.save("tree", directory=tmp_path)
    other.save("tree", directory=tmp_path, overwrite=True)
    assert list(InstallationConfig.load("tree", directory=tmp_path).controllers) == ["z"]


def test_failed_write_leaves_the_file_and_history_consistent(tmp_path, monkeypatch):
    cfg = InstallationConfig.from_dict(CFG)
    cfg.save("tree", directory=tmp_path)
    before = (tmp_path / "tree.json").read_text()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("wled_conductor._jsonfile.os.replace", boom)
    cfg.controllers["c0"].ip = "changed"
    with pytest.raises(OSError):
        cfg.save()
    assert (tmp_path / "tree.json").read_text() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [".history", "tree.json"]  # no temp file left


# --- Installation: create() keeps its config; load()/save_cfg() -----------------


async def test_create_keeps_cfg_including_failed_disabled_and_oversized(fake_wled):
    from wled import WLEDConnectionError

    fake_wled("10.0.4.11")._blobs["10.0.4.11"]["_fail_with"] = {"/json": WLEDConnectionError("down")}
    with pytest.warns(RuntimeWarning, match="unreachable"):
        install = await Installation.create(CFG, retries=0)

    assert set(install.cfg.controllers) == {"c0", "c1", "h0"}  # failed c1 and disabled h0 kept
    assert "c1" in install.failed and "h0" not in install.failed
    assert "10.0.4.20" not in fake_wled._blobs  # disabled: never contacted
    assert install.layouts["c0"]["halves"] == [
        ("c0_left", CFG["c0"]["named_segments"]["halves"][0][1], {"primary"}),
        CFG["c0"]["named_segments"]["halves"][1],
    ]


async def test_oversized_layout_is_not_registered_but_stays_in_cfg(fake_wled):
    fake_wled("10.0.4.12")._blobs["10.0.4.12"]["info"]["leds"]["maxseg"] = 1
    cfg = {"c0": {"ip": "10.0.4.12", "named_segments": CFG["c0"]["named_segments"]}}
    with pytest.warns(RuntimeWarning, match="dropped"):
        install = await Installation.create(cfg)
    assert list(install.layouts["c0"]) == ["whole"]
    assert list(install.cfg.controllers["c0"].layouts) == ["halves", "whole"]


async def test_save_cfg_then_load_round_trips(fake_wled, tmp_path):
    install = await Installation.create(CFG)
    path = install.save_cfg("tree")
    assert path == config_mod.DEFAULT_DIR / "tree.json"
    assert install.cfg.path == path

    loaded = await Installation.load("tree")
    assert loaded.layouts == {k: v for k, v in install.layouts.items()}
    assert loaded.cfg.controllers["h0"].enabled is False
    await loaded.set_layout("halves").sync()
    assert loaded.seg_tags["c0_left"] == {"primary"}


async def test_load_seeds_the_stored_layout_and_reports_a_stale_one(fake_wled):
    InstallationConfig.from_dict(CFG).save("tree")
    first = await Installation.load("tree")
    await first.set_layout("halves").sync()

    # hand-edit the file between sessions: c0_right loses rev
    path = config_mod.DEFAULT_DIR / "tree.json"
    path.write_text(path.read_text().replace('"rev": true', '"rev": false'))
    fresh = await Installation.load("tree")

    # The live segments are still the applied ones, so the layout loads;
    # the config edit is a drift-report matter, not a reason to refuse.
    assert fresh.c0.active_layout == "halves" and fresh.c0.active_layout_source == "verified"
    assert fresh.c0.post_history == []  # nothing pushed
    report = (await fresh.layout_drift("c0"))["c0"]
    assert report.cfg_edited and not report.device_drift
    assert [(r.field, r.a, r.b) for r in report.cfg_changes["c0_right"]] == [("rev", True, False)]


def test_offline_import_contacts_nothing(fake_wled):
    path = InstallationConfig.from_dict(CFG).save("tree")
    assert path.exists() and fake_wled._blobs == {}


async def test_save_cfg_saves_the_config_not_runtime_tags(fake_wled):
    install = await Installation.create(CFG)
    await install.set_layout("halves").sync()
    install.tag("c0_left", "session_only")
    install.save_cfg("tree")
    saved = InstallationConfig.load("tree")
    assert saved.controllers["c0"].layouts["halves"][0].tags == {"primary"}


# --- persist=True -----------------------------------------------------------------


async def _loaded(layout="halves"):
    InstallationConfig.from_dict(CFG).save("tree")
    install = await Installation.load("tree")
    await install.set_layout(layout).sync()
    return install


async def test_tag_persist_writes_the_active_layout_entry_only(fake_wled):
    install = await _loaded()
    install.tag("c0_left", "canopy", persist=True)

    saved = InstallationConfig.load("tree")
    assert saved.controllers["c0"].layouts["halves"][0].tags == {"primary", "canopy"}
    assert saved.controllers["c0"].layouts["whole"][0].tags == {"primary"}  # same name, other layout: untouched
    assert "canopy" in install.seg_tags["c0_left"] and "c0_left" in install.tag_idx["canopy"]
    assert len(install.cfg.history()) == 1

    fresh = await Installation.load("tree")
    await fresh.set_layout("halves").sync()
    assert fresh.tags_for("c0_left") == {"primary", "canopy"}


async def test_persist_needs_a_file_and_changes_nothing_without_one(fake_wled):
    install = await Installation.create(CFG)
    await install.set_layout("halves").sync()
    with pytest.raises(ValueError, match="file-backed"):
        install.tag("c0_left", "x", persist=True)
    assert "x" not in install.tags_for("c0_left")
    assert install.cfg.controllers["c0"].layouts["halves"][0].tags == {"primary"}


async def test_persist_refused_after_a_hand_edit_changes_nothing(fake_wled):
    install = await _loaded()
    path = install.cfg.path
    edited = path.read_text().replace('"primary"', '"primary", "hand"', 1)
    path.write_text(edited)

    with pytest.raises(ConfigChangedOnDisk):
        install.tag("c0_left", "x", persist=True)
    assert path.read_text() == edited
    assert "x" not in install.tags_for("c0_left")
    assert "x" not in install.cfg.controllers["c0"].layouts["halves"][0].tags


async def test_untag_persist_removes_a_declared_tag_for_good(fake_wled):
    install = await _loaded()
    install.untag("c0_left", "primary")  # session-only: comes back on the next rebuild
    await install.sync()
    assert "primary" in install.tags_for("c0_left")

    install.untag("c0_left", "primary", persist=True)
    await install.sync()  # rebuild
    assert "primary" not in install.tags_for("c0_left")
    assert InstallationConfig.load("tree").controllers["c0"].layouts["halves"][0].tags == set()
    assert install.layouts["c0"]["halves"][0] == ("c0_left", install.cfg.controllers["c0"].layouts["halves"][0].segment)


async def test_persist_write_failure_restores_the_entry(fake_wled, monkeypatch):
    install = await _loaded()
    before = install.cfg.path.read_text()

    def boom(path, text):
        raise OSError("read-only")

    monkeypatch.setattr(config_mod, "atomic_write_text", boom)
    with pytest.raises(OSError):
        install.tag("c0_left", "x", persist=True)
    assert install.cfg.controllers["c0"].layouts["halves"][0].tags == {"primary"}
    assert "x" not in install.tags_for("c0_left")
    assert install.cfg.path.read_text() == before


async def test_add_tag_where_session_only_and_persisted(fake_wled):
    install = await _loaded()
    install.add_tag_where("left_side", seg_kwd="left")
    assert install.names_with_tag("left_side") == {"c0_left"}
    assert "left_side" not in InstallationConfig.load("tree").controllers["c0"].layouts["halves"][0].tags

    install.add_tag_where("prim", where_tags="primary | !primary", exclude_kwd="right", persist=True)
    assert install.names_with_tag("prim") == {"c0_left", "c1_all"}
    saved = InstallationConfig.load("tree")
    assert "prim" in saved.controllers["c0"].layouts["halves"][0].tags
    assert "prim" in saved.controllers["c1"].layouts["halves"][0].tags
    assert "prim" not in saved.controllers["c0"].layouts["halves"][1].tags
    assert len(install.cfg.history()) == 1  # one write for every matched entry


async def test_add_tag_where_needs_tags_and_a_selector(fake_wled):
    install = await _loaded()
    with pytest.raises(ValueError, match="at least one tag"):
        install.add_tag_where(seg_kwd="left")
    with pytest.raises(ValueError, match="needs a selector"):
        install.add_tag_where("x")
    install.add_tag_where("x", seg_kwd="no_such_name", persist=True)  # no match: no-op, no write
    assert install.cfg.history() == []


async def test_persist_on_a_layout_set_by_hand_is_refused(fake_wled):
    install = await _loaded()
    install.layouts["c0"]["adhoc"] = [("adhoc_seg", Segment(id=0, start=0, stop=260))]
    await install.set_layout("adhoc", "c0").sync()
    with pytest.raises(ValueError, match="no config entry"):
        install.tag("adhoc_seg", "x", persist=True)


async def test_print_cfg_includes_persisted_tags(fake_wled, capsys):
    install = await _loaded()
    install.tag("c0_left", "canopy", persist=True)
    capsys.readouterr()  # drop the sync logging
    text = install.print_cfg()
    assert "('c0_left', Segment(id=0, start=0, stop=130), {'canopy', 'primary'})" in text
    assert capsys.readouterr().out.strip() == text
