import warnings

import pytest

from wled_conductor.boundary_finder import BoundaryIndexStore, BusIdentity, DeviceIdentity


BUS_A = BusIdentity(pin=(16,))
BUS_B = BusIdentity(pin=(17,))


def test_identity_keys_on_mac_when_present():
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")
    assert ident.key == "mac:aabbcc112233"


def test_identity_falls_back_to_ip_when_mac_missing():
    ident = DeviceIdentity(ip="10.0.0.5", name="t0")
    assert ident.key == "ip:10.0.0.5"


def test_identity_raises_when_neither_mac_nor_ip_known():
    with pytest.raises(ValueError):
        DeviceIdentity(name="t0").key


def test_bus_identity_key_derived_from_pin():
    assert BusIdentity(pin=(16,)).key == "pin:16"
    assert BusIdentity(pin=(2, 3)).key == "pin:2,3"


def test_bus_identity_raises_with_no_pin_data():
    with pytest.raises(ValueError):
        BusIdentity(pin=()).key


def test_mark_and_get_round_trip(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")

    store.mark(ident, BUS_A, "branch_fork", local_index=47, global_index=47)
    store.mark(ident, BUS_A, "trunk_base", local_index=0, global_index=0)

    assert store.get(ident, BUS_A) == {
        "branch_fork": {"local": 47, "global": 47},
        "trunk_base": {"local": 0, "global": 0},
    }


def test_mark_scopes_the_same_label_independently_per_bus(tmp_path):
    # The bug this whole redesign exists to fix: recording "trunk_end" on
    # two different physical strings on the SAME controller used to
    # clobber -- one flat {label: index} per controller, no bus dimension.
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")

    store.mark(ident, BUS_A, "trunk_end", local_index=41, global_index=41)
    store.mark(ident, BUS_B, "trunk_end", local_index=12, global_index=141)

    assert store.get(ident, BUS_A) == {"trunk_end": {"local": 41, "global": 41}}
    assert store.get(ident, BUS_B) == {"trunk_end": {"local": 12, "global": 141}}


def test_get_all_buses_returns_every_bus_at_once(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")
    store.mark(ident, BUS_A, "trunk_end", local_index=41, global_index=41)
    store.mark(ident, BUS_B, "trunk_end", local_index=12, global_index=141)

    assert store.get_all_buses(ident) == {
        "pin:16": {"trunk_end": {"local": 41, "global": 41}},
        "pin:17": {"trunk_end": {"local": 12, "global": 141}},
    }


def test_mark_persists_to_disk_immediately(tmp_path):
    path = tmp_path / "boundaries.json"
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")

    store = BoundaryIndexStore(path)
    store.mark(ident, BUS_A, "branch_fork", local_index=47, global_index=47)

    # A fresh store instance pointed at the same file should see it --
    # this is the "survives Installation re-init" guarantee.
    reloaded = BoundaryIndexStore(path)
    assert reloaded.get(ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}


def test_forget_removes_one_label_from_one_bus_without_touching_others(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")
    store.mark(ident, BUS_A, "branch_fork", local_index=47, global_index=47)
    store.mark(ident, BUS_A, "trunk_base", local_index=0, global_index=0)
    store.mark(ident, BUS_B, "branch_fork", local_index=9, global_index=139)

    store.forget(ident, BUS_A, "branch_fork")

    assert store.get(ident, BUS_A) == {"trunk_base": {"local": 0, "global": 0}}
    assert store.get(ident, BUS_B) == {"branch_fork": {"local": 9, "global": 139}}


def test_get_on_unknown_identity_returns_empty_dict(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="never-seen", name="ghost")
    assert store.get(ident, BUS_A) == {}
    assert store.get_all_buses(ident) == {}


def test_mark_under_new_mac_with_same_name_warns_and_starts_fresh(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", ip="10.0.0.5", name="t0")
    store.mark(old_ident, BUS_A, "branch_fork", local_index=47, global_index=47)

    new_ident = DeviceIdentity(mac="newmac111111", ip="10.0.0.5", name="t0")
    with pytest.warns(RuntimeWarning, match="may have been swapped"):
        store.mark(new_ident, BUS_A, "branch_fork", local_index=99, global_index=99)

    # Old record untouched, new record independent -- no silent merge.
    assert store.get(old_ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}
    assert store.get(new_ident, BUS_A) == {"branch_fork": {"local": 99, "global": 99}}


def test_mark_same_mac_new_ip_does_not_warn(tmp_path):
    # Normal DHCP drift, not a hardware swap -- shouldn't trigger the
    # swap warning, and should just update the tracked ip metadata.
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident_a = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")
    store.mark(ident_a, BUS_A, "branch_fork", local_index=47, global_index=47)

    ident_b = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.99", name="t0")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        store.mark(ident_b, BUS_A, "trunk_base", local_index=0, global_index=0)

    assert store.all()["mac:aabbcc112233"]["ip"] == "10.0.0.99"
    assert store.get(ident_b, BUS_A) == {
        "branch_fork": {"local": 47, "global": 47},
        "trunk_base": {"local": 0, "global": 0},
    }


def test_rekey_ports_boundaries_to_new_identity_and_removes_old(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", ip="10.0.0.5", name="t0")
    store.mark(old_ident, BUS_A, "branch_fork", local_index=47, global_index=47)

    new_ident = DeviceIdentity(mac="newmac111111", ip="10.0.0.6", name="t0")
    store.rekey(old_ident.key, new_ident)

    assert store.get(new_ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}
    assert old_ident.key not in store.all()


def test_rekey_keep_old_leaves_both_records(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", name="t0")
    store.mark(old_ident, BUS_A, "branch_fork", local_index=47, global_index=47)

    new_ident = DeviceIdentity(mac="newmac111111", name="t0")
    store.rekey(old_ident.key, new_ident, keep_old=True)

    assert store.get(old_ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}
    assert store.get(new_ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}


def test_rekey_merges_multiple_buses(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", name="t0")
    store.mark(old_ident, BUS_A, "trunk_end", local_index=41, global_index=41)
    store.mark(old_ident, BUS_B, "trunk_end", local_index=12, global_index=141)

    new_ident = DeviceIdentity(mac="newmac111111", name="t0")
    store.rekey(old_ident.key, new_ident)

    assert store.get_all_buses(new_ident) == {
        "pin:16": {"trunk_end": {"local": 41, "global": 41}},
        "pin:17": {"trunk_end": {"local": 12, "global": 141}},
    }


def test_rekey_raises_on_unknown_old_key(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    with pytest.raises(KeyError):
        store.rekey("mac:doesnotexist", DeviceIdentity(mac="newmac111111"))


def test_find_by_name_returns_all_matching_keys(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    store.mark(
        DeviceIdentity(mac="oldmac000000", name="t0"),
        BUS_A,
        "branch_fork",
        local_index=47,
        global_index=47,
    )
    with pytest.warns(RuntimeWarning, match="may have been swapped"):
        store.mark(
            DeviceIdentity(mac="newmac111111", name="t0"),
            BUS_A,
            "branch_fork",
            local_index=99,
            global_index=99,
        )

    matches = store.find_by_name("t0")
    assert set(matches.keys()) == {"mac:oldmac000000", "mac:newmac111111"}


# --- migration from the pre-bus-scoping flat {label: index} shape ---


def test_legacy_flat_shape_is_preserved_not_discarded(tmp_path):
    path = tmp_path / "boundaries.json"
    path.write_text(
        '{"mac:aabbcc112233": {"ip": "10.0.0.5", "name": "t0", '
        '"device_id": null, "boundaries": {"branch_fork": 47}}}'
    )
    store = BoundaryIndexStore(path)
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")

    with pytest.warns(RuntimeWarning, match="legacy_boundaries"):
        # Any touch of this identity's entry triggers the migration warning.
        result = store.get(ident, BUS_A)

    assert result == {}  # not attributable to a bus -- correctly empty, not lost
    assert store.all()["mac:aabbcc112233"]["legacy_boundaries"] == {"branch_fork": 47}
    assert "boundaries" not in store.all()["mac:aabbcc112233"]


def test_marking_after_legacy_migration_works_normally(tmp_path):
    path = tmp_path / "boundaries.json"
    path.write_text(
        '{"mac:aabbcc112233": {"ip": "10.0.0.5", "name": "t0", '
        '"device_id": null, "boundaries": {"branch_fork": 47}}}'
    )
    store = BoundaryIndexStore(path)
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")

    with pytest.warns(RuntimeWarning, match="legacy_boundaries"):
        store.mark(ident, BUS_A, "branch_fork", local_index=47, global_index=47)

    assert store.get(ident, BUS_A) == {"branch_fork": {"local": 47, "global": 47}}
    assert store.all()["mac:aabbcc112233"]["legacy_boundaries"] == {"branch_fork": 47}
