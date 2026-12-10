"""Shared pytest configuration.

The pipeline modules import ``arcpy`` and ``arcgis`` at import time. Neither exists outside an
ArcGIS Pro environment, so lightweight stubs are installed *before* any ``src`` module is imported.
Settings are redirected to a temporary YAML through ``PIPELINE_SETTINGS`` so the suite never touches
the production working root or the network share.

Set ``PIPELINE_TESTS_REAL_ARCPY=1`` to run against a real ArcGIS Pro interpreter instead of the stubs.
"""
from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _install_module(name: str, **attributes) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module
    return module


if os.environ.get("PIPELINE_TESTS_REAL_ARCPY") != "1" and "arcpy" not in sys.modules:
    arcpy_stub = _install_module("arcpy")
    for namespace in ("management", "conversion", "ddd", "da", "env"):
        setattr(arcpy_stub, namespace, MagicMock(name=f"arcpy.{namespace}"))
    # Newer pytest checks attributes statically, so a MagicMock's on-demand children do not count as
    # existing for monkeypatch.setattr: create every tool the code and the tests refer to up front.
    import re as _re

    _tools = {("management", t) for t in ("Merge", "Append", "AddFields", "Delete", "DeleteFeatures", "MakeFeatureLayer",
                                           "DefineProjection", "CreateFileGDB", "SelectLayerByAttribute", "GetCount", "RecalculateFeatureClassExtent",
                                           "CopyFeatures")}
    for _source in list((ROOT / "src").rglob("*.py")) + list((ROOT / "tests").rglob("*.py")):
        _tools |= set(_re.findall(r"arcpy\.(management|conversion|ddd|da)\.(\w+)", _source.read_text(encoding="utf-8")))
    for _ns, _tool in _tools:
        setattr(getattr(arcpy_stub, _ns), _tool, MagicMock(name=f"arcpy.{_ns}.{_tool}"))
    arcpy_stub.ExecuteError = type("ExecuteError", (Exception,), {})
    arcpy_stub.Field = type("Field", (), {})
    arcpy_stub.Exists = MagicMock(name="arcpy.Exists", return_value=False)
    arcpy_stub.Describe = MagicMock(name="arcpy.Describe")
    arcpy_stub.ListFields = MagicMock(name="arcpy.ListFields", return_value=[])
    arcpy_stub.ListFeatureClasses = MagicMock(name="arcpy.ListFeatureClasses", return_value=[])
    arcpy_stub.SpatialReference = MagicMock(name="arcpy.SpatialReference")
    arcpy_stub.FieldMappings = MagicMock(name="arcpy.FieldMappings")
    arcpy_stub.CheckExtension = MagicMock(return_value="Available")
    arcpy_stub.CheckOutExtension = MagicMock(return_value="CheckedOut")
    arcpy_stub.CheckInExtension = MagicMock(return_value="CheckedIn")

if "arcgis" not in sys.modules:
    gis_module = _install_module("arcgis.gis", GIS=MagicMock(name="GIS"))
    features_module = _install_module("arcgis.features", FeatureLayerCollection=MagicMock(name="FeatureLayerCollection"))
    _install_module("arcgis", gis=gis_module, features=features_module)


# --- isolated settings -------------------------------------------------------------------------
TEST_ROOT = Path(tempfile.mkdtemp(prefix="pipeline_tests_"))


def write_settings_yaml(root: Path, **overrides: str) -> Path:
    """Write a minimal but complete settings file rooted at ``root`` and return its path."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "input").mkdir(exist_ok=True)
    text = textwrap.dedent(
        f"""
        paths:
          input_ifc_root: {root / 'input'}
          working_root: {root / 'work'}
          cache_root: {root / 'work' / 'cache'}
          group_workspace: {root / 'work' / 'groups'}
          staging_root: {root / 'work' / 'staging'}
          logs_root: {root / 'work' / 'logs'}
        processing:
          max_workers: 2
          retry_limit: 1
          target_wkid: 25833
          keep_coded_fields: true
        filters:
          exclude_name_patterns: ["rebar", "_tmp", "*_backup*"]
          persistent_exclude_file: {root / 'work' / 'config' / 'exclude_list.txt'}
          denylist_rules_file: {root / 'work' / 'config' / 'denylist_rules.yaml'}
          feature_class_blacklist: ["ExteriorShell", "TEMP_*"]
        simplification:
          preserve_fields: ["GlobalID", "Color", "FileName"]
          drop_small_parts_threshold: 0.05
        publishing:
          max_publish_workers: 2
          agol:
            org_url: https://www.arcgis.com
            target_folder: 3d_scene_slpk
            folder_prefix: IFC_
            item_title_prefix: IFC_
          policy:
            publish_when: hash-changed
        telemetry:
          metrics_store: null
          postgres_dsn: null
        notifications:
          enabled: false
        {overrides.get('extra', '')}
        """
    )
    path = root / "settings.yaml"
    path.write_text(text, encoding="utf-8")
    return path


os.environ["PIPELINE_SETTINGS"] = str(write_settings_yaml(TEST_ROOT))


@pytest.fixture(scope="session")
def test_root() -> Path:
    return TEST_ROOT


@pytest.fixture
def settings():
    from config.config import get_settings

    return get_settings()


@pytest.fixture
def state_store(tmp_path):
    from etl.ifc_to_slpk.state_store import IFCStateStore

    return IFCStateStore(tmp_path / "pipeline_state.db")
