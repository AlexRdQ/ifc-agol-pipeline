import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import arcpy
import pytest

from etl.ifc_to_slpk import optimizer
from etl.ifc_to_slpk.optimizer import (
    PostProcessReport,
    applicable_conditions,
    geometry_measure,
    matches_any,
    plan_field_pruning,
    stamp_expressions,
)

CODED = re.compile(r"^[A-Z]{3}[-_][A-Z]\d{2}")
KEEP = {"GLOBALID", "NAME"} | optimizer.ALWAYS_KEEP


@pytest.mark.parametrize(
    "value, patterns, expected",
    [
        ("ExteriorShell_IFC_Dataset", ["ExteriorShell"], True),  # exact name or name + "_" prefix
        ("ExteriorShell", ["ExteriorShell"], True),
        ("ExteriorShellX", ["ExteriorShell"], False),
        ("TEMP_scratch", ["TEMP_*"], True),  # glob
        ("temp_scratch", ["TEMP_*"], True),  # case-insensitive
        ("Walls_IFC_Dataset", ["Wall"], False),
        ("Anything", [], False),
    ],
)
def test_matches_any(value, patterns, expected):
    assert matches_any(value, patterns) is expected


def test_geometry_measure_prefers_volume_for_multipatch():
    assert geometry_measure(SimpleNamespace(volume=2.0, area=1.0), "multipatch") == 2.0
    assert geometry_measure(SimpleNamespace(volume=0.0, area=1.0), "multipatch") == 1.0
    assert geometry_measure(SimpleNamespace(volume=None, area=None), "multipatch") is None
    assert geometry_measure(SimpleNamespace(area=3.0), "polygon") == 3.0
    assert geometry_measure(SimpleNamespace(length=4.0), "polyline") == 4.0
    assert geometry_measure(SimpleNamespace(), "point") is None
    assert geometry_measure(None, "multipatch") is None


def test_plan_field_pruning_keeps_required_coded_and_preserved():
    names = ["OBJECTID_1", "Shape", "GlobalId", "Name", "REF_B02_Document_URL", "GEN_B01_Elementnavn",
             "RandomAttr", "Shape_Area", "FileName"]
    drop, rename = plan_field_pruning(names, {"SHAPE"}, KEEP, CODED)
    assert drop == ["RandomAttr"]
    assert rename is None


def test_plan_field_pruning_without_coded_fields_drops_them():
    drop, _ = plan_field_pruning(["REF_B02_Document_URL", "Name"], set(), KEEP, None)
    assert drop == ["REF_B02_Document_URL"]


def test_docname_is_dropped_not_renamed():
    # Regression: DocName won the "source field" election, the rename to FileName failed
    # (~1600 warnings per run) and a redundant 255-char column reached the SLPK.
    drop, rename = plan_field_pruning(["DocName", "FileName", "Name"], set(), KEEP, CODED)
    assert drop == ["DocName"]
    assert rename is None


@pytest.mark.parametrize(
    "fields, expected_drop, expected_rename",
    [
        (["tColor", "Color"], ["tColor"], None),
        (["tColor", "Colour"], ["Colour"], "tColor"),
        (["Colour"], [], "Colour"),
        (["Color"], [], None),
    ],
)
def test_single_colour_field_survives_as_color(fields, expected_drop, expected_rename):
    drop, rename = plan_field_pruning(fields, set(), KEEP, CODED)
    assert drop == expected_drop
    assert rename == expected_rename


def test_applicable_conditions_skip_missing_fields():
    fields_of = {"A = 1": {"A"}, "B LIKE 'x%'": {"B"}, "A = 2 AND c = 3": {"A", "c"}}.get
    assert applicable_conditions(list(fields_of.__self__), {"A", "C"}, fields_of) == ["A = 1", "A = 2 AND c = 3"]


def test_stamp_expressions_single_ifc_is_a_constant():
    expressions, code = stamp_expressions({"it_s": "it's.ifc"}, None, "run-1", "Full", "2026-01-02T03:04:05Z")
    expressions = dict(expressions)
    assert eval(expressions["FileName"]) == "it's.ifc"  # repr() quoting survives apostrophes
    assert eval(expressions["PipelineRunId"]) == "run-1"
    assert "2026-01-02T03:04:05Z" in expressions["PipelineUpdatedAt"]
    assert [name for name, _ in stamp_expressions({"a": "a.ifc"}, None, None, None, None)[0]] == ["FileName"]


def test_stamp_expressions_batch_maps_docname_to_ifc_name():
    names = {"A_1": "A_1.ifc", "B's": "B's.IFC"}
    expressions, code = stamp_expressions(names, "DocName", None, None, None)
    assert expressions == [["FileName", "_ifc(!DocName!)"]]
    scope = {}
    exec(code, scope)
    assert scope["_ifc"]("B's") == "B's.IFC" and scope["_ifc"]("unknown") is None
    with pytest.raises(ValueError):
        stamp_expressions(names, None, None, None, None)


NAMES = ["Walls", "Doors", "ExteriorShell_IFC_Dataset", "Empty1", "Empty2"]
COUNTS = {"Walls": 3, "Doors": 1, "ExteriorShell_IFC_Dataset": 5, "Empty1": 0, "Empty2": 0}


def test_select_feature_classes(settings):
    kept, excluded = optimizer.select_feature_classes(NAMES, COUNTS, settings)
    assert kept == ["Walls", "Doors"]
    assert excluded == ["ExteriorShell_IFC_Dataset", "Empty1", "Empty2"]


def test_excluded_feature_classes_go_to_the_sidecar_not_to_delete(settings, monkeypatch, tmp_path):
    monkeypatch.setattr(arcpy, "ListFeatureClasses", MagicMock(return_value=NAMES))
    monkeypatch.setattr(optimizer, "_row_counts", lambda gdb, ds, names: COUNTS)
    delete = MagicMock()
    monkeypatch.setattr(arcpy.management, "Delete", delete)
    gdb = tmp_path / "x.gdb"
    report = PostProcessReport()
    kept = optimizer.drop_unwanted_feature_classes(str(gdb / "IFC_Dataset"), settings, report)
    assert kept == ["Walls", "Doors"]
    delete.assert_not_called()
    assert optimizer.read_sidecar(gdb)["keep"] == ["Walls", "Doors"]
    assert report.feature_classes_in == 5 and report.feature_classes_kept == 2

    monkeypatch.setattr(settings.filters, "physically_delete_excluded", True)
    optimizer.drop_unwanted_feature_classes(str(gdb / "IFC_Dataset"), settings, PostProcessReport())
    assert delete.call_count == 1 and len(delete.call_args.args[0]) == 3


def test_apply_denylist_combines_conditions_into_one_selection(monkeypatch):
    monkeypatch.setattr(arcpy, "ListFields", MagicMock(return_value=[SimpleNamespace(name="A"), SimpleNamespace(name="B")]))
    monkeypatch.setattr(arcpy, "Exists", MagicMock(return_value=False))
    select = MagicMock()
    monkeypatch.setattr(arcpy.management, "SelectLayerByAttribute", select)
    monkeypatch.setattr(arcpy.management, "GetCount", MagicMock(return_value=SimpleNamespace(getOutput=lambda i: "7")))
    delete_features = MagicMock()
    monkeypatch.setattr(arcpy.management, "DeleteFeatures", delete_features)
    report = PostProcessReport()
    fields_of = {"A = 1": {"A"}, "B = 2": {"B"}, "Z = 3": {"Z"}}.get
    optimizer.apply_denylist("C:/x.gdb/IFC_Dataset/Walls", ["A = 1", "B = 2", "Z = 3"], fields_of, report)
    assert select.call_count == 1
    assert select.call_args.args[2] == "(A = 1) OR (B = 2)"
    assert delete_features.call_count == 1
    assert report.denylist_deleted_rows == 7
