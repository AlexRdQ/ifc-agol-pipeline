import os
import time

import pytest

from etl.ifc_to_slpk import inventory as inventory_module
from etl.ifc_to_slpk.inventory import IFCInventory
from utils.hashing import file_md5


@pytest.fixture
def input_root(settings):
    root = settings.paths.input_ifc_root
    root.mkdir(parents=True, exist_ok=True)
    for child in root.glob("*"):
        child.unlink()
    yield root
    for child in root.glob("*"):
        child.unlink()


@pytest.fixture
def inventory(settings):
    cache = settings.paths.working_root / "state" / "hash_cache.json"
    if cache.exists():
        cache.unlink()
    return IFCInventory()


@pytest.mark.parametrize(
    "name, excluded",
    [
        ("PRJ_CN_08_3DM_STR_BRG_010405_BridgeRebar.ifc", True),  # substring match, case-insensitive
        ("PRJ_CN_08_3DM_STR_x_tmp.ifc", True),
        ("PRJ_CN_08_3DM_STR_backup_v2.ifc", True),  # glob pattern *_backup*
        ("PRJ_CN_08_3DM_STR_SDR_151303_ConcretePortal.ifc", False),
    ],
)
def test_should_exclude(inventory, name, excluded):
    assert inventory._should_exclude(name) is excluded


def test_scan_groups_hashes_and_caches(inventory, input_root, monkeypatch):
    keep = input_root / "PRJ_CN_08_3DM_STR_SDR_151303_ConcretePortal.ifc"
    keep.write_bytes(b"ISO-10303-21;\nDATA;\n")
    (input_root / "PRJ_CN_08_3DM_STR_BRG_010405_BridgeRebar.ifc").write_bytes(b"ignored")

    descriptors = inventory.scan()
    assert [d.name for d in descriptors] == [keep.name]
    descriptor = descriptors[0]
    assert descriptor.group_id == "STR_CN"
    assert descriptor.designer == "CN" and descriptor.discipline == "STR"
    assert descriptor.file_hash == file_md5(keep)
    assert inventory.hash_cache_path.exists()

    # Second scan: unchanged mtime -> hash served from cache, file never re-read
    calls = {"n": 0}

    def counting_md5(path):
        calls["n"] += 1
        return file_md5(path)

    monkeypatch.setattr(inventory_module, "file_md5", counting_md5)
    again = IFCInventory().scan()
    assert calls["n"] == 0
    assert again[0].file_hash == descriptor.file_hash

    # Touch the file: mtime changes -> hash recomputed
    keep.write_bytes(b"ISO-10303-21;\nDATA;\nchanged\n")
    future = time.time() + 120
    os.utime(keep, (future, future))
    changed = IFCInventory().scan()
    assert calls["n"] == 1
    assert changed[0].file_hash != descriptor.file_hash


def test_scan_with_missing_input_root_returns_empty(inventory, settings, monkeypatch):
    monkeypatch.setattr(settings.paths, "input_ifc_root", settings.paths.working_root / "does-not-exist")
    assert inventory.scan() == []


def test_persistent_excludes_round_trip(inventory, settings):
    exclude_file = settings.filters.persistent_exclude_file
    if exclude_file.exists():
        exclude_file.unlink()
    assert inventory.load_persistent_excludes() == {}

    inventory.save_persistent_excludes({"b.ifc": "beef", "a.ifc": ""})
    assert inventory.load_persistent_excludes() == {"a.ifc": "", "b.ifc": "beef"}
    assert exclude_file.read_text(encoding="utf-8").splitlines()[0].startswith("a.ifc|")  # sorted
    inventory.append_persistent_exclude("c.ifc", "c0ffee")
    assert inventory.load_persistent_excludes()["c.ifc"] == "c0ffee"


def test_manifest_attributes_and_unreadable_manifest(settings, monkeypatch, tmp_path):
    import json

    import pytest

    from etl.ifc_to_slpk.inventory import IFCInventory

    ifc = tmp_path / "PRJ_CN_08_3DM_STR_SDR_151303_Portal.ifc"
    ifc.write_bytes(b"x")
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({"models": [{"file_name": ifc.name, "unc_path": str(ifc), "lifecycle": "as_built_approved",
                                                "forced_exception": True, "aconex_revision": None}]}), encoding="utf-8")
    monkeypatch.setattr(settings.paths, "selection_manifest", manifest)
    monkeypatch.setattr(settings.selection, "enabled", True)
    monkeypatch.setattr(settings.selection, "attribute_fields",
                        {"lifecycle": "Lifecycle", "forced_exception": "ForcedException", "aconex_revision": "AconexRevision"})
    [d] = IFCInventory().scan()
    assert d.attributes == {"Lifecycle": "as_built_approved", "ForcedException": "true", "AconexRevision": None}
    manifest.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not read selection manifest"):
        IFCInventory().scan()  # never "no IFCs": that would retire every layer
