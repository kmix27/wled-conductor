import warnings

import pytest

from wled_control.boundary_finder import BoundaryIndexStore, DeviceIdentity


def test_identity_keys_on_mac_when_present():
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")
    assert ident.key == "mac:aabbcc112233"


def test_identity_falls_back_to_ip_when_mac_missing():
    ident = DeviceIdentity(ip="10.0.0.5", name="t0")
    assert ident.key == "ip:10.0.0.5"


def test_identity_raises_when_neither_mac_nor_ip_known():
    with pytest.raises(ValueError):
        DeviceIdentity(name="t0").key


def test_mark_and_get_round_trip(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")

    store.mark(ident, "branch_fork", 47)
    store.mark(ident, "trunk_base", 0)

    assert store.get(ident) == {"branch_fork": 47, "trunk_base": 0}


def test_mark_persists_to_disk_immediately(tmp_path):
    path = tmp_path / "boundaries.json"
    ident = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")

    store = BoundaryIndexStore(path)
    store.mark(ident, "branch_fork", 47)

    # A fresh store instance pointed at the same file should see it --
    # this is the "survives Installation re-init" guarantee.
    reloaded = BoundaryIndexStore(path)
    assert reloaded.get(ident) == {"branch_fork": 47}


def test_forget_removes_one_label_without_touching_others(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="aabbcc112233", name="t0")
    store.mark(ident, "branch_fork", 47)
    store.mark(ident, "trunk_base", 0)

    store.forget(ident, "branch_fork")

    assert store.get(ident) == {"trunk_base": 0}


def test_get_on_unknown_identity_returns_empty_dict(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident = DeviceIdentity(mac="never-seen", name="ghost")
    assert store.get(ident) == {}


def test_mark_under_new_mac_with_same_name_warns_and_starts_fresh(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", ip="10.0.0.5", name="t0")
    store.mark(old_ident, "branch_fork", 47)

    new_ident = DeviceIdentity(mac="newmac111111", ip="10.0.0.5", name="t0")
    with pytest.warns(RuntimeWarning, match="may have been swapped"):
        store.mark(new_ident, "branch_fork", 99)

    # Old record untouched, new record independent -- no silent merge.
    assert store.get(old_ident) == {"branch_fork": 47}
    assert store.get(new_ident) == {"branch_fork": 99}


def test_mark_same_mac_new_ip_does_not_warn(tmp_path):
    # Normal DHCP drift, not a hardware swap -- shouldn't trigger the
    # swap warning, and should just update the tracked ip metadata.
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    ident_a = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")
    store.mark(ident_a, "branch_fork", 47)

    ident_b = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.99", name="t0")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        store.mark(ident_b, "trunk_base", 0)

    assert store.all()["mac:aabbcc112233"]["ip"] == "10.0.0.99"
    assert store.get(ident_b) == {"branch_fork": 47, "trunk_base": 0}


def test_rekey_ports_boundaries_to_new_identity_and_removes_old(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", ip="10.0.0.5", name="t0")
    store.mark(old_ident, "branch_fork", 47)

    new_ident = DeviceIdentity(mac="newmac111111", ip="10.0.0.6", name="t0")
    store.rekey(old_ident.key, new_ident)

    assert store.get(new_ident) == {"branch_fork": 47}
    assert old_ident.key not in store.all()


def test_rekey_keep_old_leaves_both_records(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    old_ident = DeviceIdentity(mac="oldmac000000", name="t0")
    store.mark(old_ident, "branch_fork", 47)

    new_ident = DeviceIdentity(mac="newmac111111", name="t0")
    store.rekey(old_ident.key, new_ident, keep_old=True)

    assert store.get(old_ident) == {"branch_fork": 47}
    assert store.get(new_ident) == {"branch_fork": 47}


def test_rekey_raises_on_unknown_old_key(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    with pytest.raises(KeyError):
        store.rekey("mac:doesnotexist", DeviceIdentity(mac="newmac111111"))


def test_find_by_name_returns_all_matching_keys(tmp_path):
    store = BoundaryIndexStore(tmp_path / "boundaries.json")
    store.mark(DeviceIdentity(mac="oldmac000000", name="t0"), "branch_fork", 47)
    with pytest.warns(RuntimeWarning, match="may have been swapped"):
        store.mark(DeviceIdentity(mac="newmac111111", name="t0"), "branch_fork", 99)

    matches = store.find_by_name("t0")
    assert set(matches.keys()) == {"mac:oldmac000000", "mac:newmac111111"}
