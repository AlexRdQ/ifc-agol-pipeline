from types import SimpleNamespace
from unittest.mock import MagicMock

import arcpy
import pytest

from etl.ifc_to_slpk import group_builder
from etl.ifc_to_slpk.group_builder import in_clauses


def test_in_clauses_escape_and_chunk():
    assert in_clauses("FileName", ["b.ifc", "it's.ifc", "b.ifc"]) == ["FileName IN ('b.ifc','it''s.ifc')"]
    chunks = in_clauses("FileName", [f"{i}.ifc" for i in range(5)], chunk=2)
    assert len(chunks) == 3 and all(c.startswith("FileName IN (") for c in chunks)


@pytest.fixture
def fake_arcpy(monkeypatch, tmp_path):
    calls = {}
    for name in ("Merge", "Append", "AddFields", "Delete", "DeleteFeatures", "MakeFeatureLayer", "DefineProjection", "CreateFileGDB"):
        mock = MagicMock(name=name)
        monkeypatch.setattr(arcpy.management, name, mock)
        calls[name] = mock
    monkeypatch.setattr(arcpy.management, "GetCount", MagicMock(return_value=SimpleNamespace(getOutput=lambda i: "5")))
    monkeypatch.setattr(group_builder, "_check_rows", lambda path, expected, step: None)
    monkeypatch.setattr(group_builder, "_check_keys", lambda path: None)
    monkeypatch.setattr(group_builder, "_collect_multipatch_sources",
                        lambda states, dataset: [(f"C:/c/{s['name']}.gdb/D/Walls", [s["name"]]) for s in states])
    return calls


def _states(*names):
    return [{"name": n, "gdb_path": f"C:/c/{n}.gdb"} for n in names]


def test_new_group_is_built_with_one_merge(fake_arcpy, monkeypatch, settings, tmp_path):
    monkeypatch.setattr(arcpy, "Exists", MagicMock(side_effect=lambda p: str(p).endswith(".gdb")))
    out = group_builder.build_group_multipatch("G", _states("a.ifc", "b.ifc", "c.ifc"), settings, group_gdb_override=tmp_path / "G.gdb")
    assert out.endswith("Merged_G")
    assert fake_arcpy["Merge"].call_count == 1
    assert len(fake_arcpy["Merge"].call_args.args[0]) == 3
    fake_arcpy["Append"].assert_not_called()


def test_update_deletes_once_and_appends_once(fake_arcpy, monkeypatch, settings, tmp_path):
    monkeypatch.setattr(arcpy, "Exists", MagicMock(return_value=True))
    monkeypatch.setattr(arcpy, "ListFields", MagicMock(return_value=[SimpleNamespace(name="FileName", type="String", length=255, required=False)]))
    group_builder.build_group_multipatch(
        "G", _states("a.ifc", "b.ifc", "c.ifc"), settings,
        changed_ifcs=["b.ifc", "c.ifc"], removed_ifcs=["gone.ifc"], group_gdb_override=tmp_path / "G.gdb",
    )
    where = fake_arcpy["MakeFeatureLayer"].call_args.args[2]
    assert where == "(FileName IN ('b.ifc','c.ifc','gone.ifc'))"
    assert fake_arcpy["DeleteFeatures"].call_count == 1
    assert fake_arcpy["Append"].call_count == 1
    assert [p.split("/")[2] for p in fake_arcpy["Append"].call_args.args[0]] == ["b.ifc.gdb", "c.ifc.gdb"]
    fake_arcpy["Merge"].assert_not_called()


def test_shared_cache_is_filtered_only_when_it_holds_ifcs_living_elsewhere(monkeypatch, tmp_path):
    import json

    batch, single = tmp_path / "batch_1.gdb", tmp_path / "c_2.gdb"
    (tmp_path / "batch_1.gdb.layers.json").write_text(json.dumps({"keep": ["Walls"], "files": ["a.ifc", "b.ifc", "c.ifc"]}))
    (tmp_path / "c_2.gdb.layers.json").write_text(json.dumps({"keep": ["Walls"], "files": ["c.ifc"]}))
    monkeypatch.setattr(arcpy, "Exists", MagicMock(return_value=True))
    monkeypatch.setattr(arcpy, "ListFeatureClasses", MagicMock(return_value=["Walls", "Doors"]))
    layer = MagicMock()
    monkeypatch.setattr(arcpy.management, "MakeFeatureLayer", layer)
    states = [{"name": "a.ifc", "gdb_path": str(batch)}, {"name": "b.ifc", "gdb_path": str(batch)},
              {"name": "c.ifc", "gdb_path": str(single)}]  # c.ifc was reconverted on its own later
    sources = group_builder._collect_multipatch_sources(states, "D")
    assert len(sources) == 2  # "Doors" is not in the sidecars' keep lists
    (batch_src, batch_names), (single_src, single_names) = sources
    assert batch_names == ["a.ifc", "b.ifc"] and single_names == ["c.ifc"]
    assert single_src.endswith("Walls") and not batch_src.endswith("Walls")  # only the stale cache is filtered
    assert layer.call_count == 1 and layer.call_args.args[2] == "FileName IN ('a.ifc','b.ifc')"


def test_conflicting_fields_detects_mixed_types():
    from etl.ifc_to_slpk.group_builder import conflicting_fields

    assert conflicting_fields([{"GUID": "Double", "NAME": "String"}, {"GUID": "String", "NAME": "String"}, {}]) == {"GUID"}
    assert conflicting_fields([{"A": "Integer"}, {"B": "String"}]) == set()


def test_attribute_expressions_look_up_by_file_name():
    from etl.ifc_to_slpk.group_builder import attribute_expressions

    attrs = {"a.ifc": {"Lifecycle": "as_built_approved", "ForcedException": "true"}, "b.ifc": {"Lifecycle": "design", "AconexRevision": None}}
    expressions, code = attribute_expressions(attrs)
    assert expressions[1:] == [["ForcedException", "_a(!FileName!, 'ForcedException')"], ["Lifecycle", "_a(!FileName!, 'Lifecycle')"]]
    scope = {}
    exec(code, scope)
    assert scope["_a"]("a.ifc", "Lifecycle") == "as_built_approved"
    assert scope["_a"]("b.ifc", "ForcedException") is None and scope["_a"]("zz.ifc", "Lifecycle") is None


def test_filtered_layers_are_copied_before_merge(monkeypatch):
    """Merge ignores its field mappings for layer inputs (rows lost FileName); layers become feature classes."""
    from types import SimpleNamespace

    from etl.ifc_to_slpk import group_builder as gb

    copied = []
    monkeypatch.setattr(gb.arcpy, "Exists", lambda p: True)
    monkeypatch.setattr(gb.arcpy, "Describe", lambda p: SimpleNamespace(dataType="FeatureLayer" if p.startswith("src_") else "FeatureClass"))
    monkeypatch.setattr(gb.arcpy.management, "CopyFeatures", lambda src, dst: copied.append((src, dst)))
    paths, temporaries = gb._materialise_layers(["C:/a.gdb/fc", "src_1"], "C:/g.gdb")
    assert paths[0] == "C:/a.gdb/fc" and paths[1] == temporaries[0] and copied == [("src_1", temporaries[0])]
    assert gb._layer_name("src") != gb._layer_name("src")
