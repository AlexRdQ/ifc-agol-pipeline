"""Post-processing of a converted batch of IFCs (runs inside the worker subprocess).

``BIMFileToGeodatabase`` writes one feature class per IFC category (~57, most of them
empty) with every IFC property as a column, and the source document of each row in
``DocName``. This module trims that to what the scene layer needs and stamps every row
with the name of its IFC (``FileName``), the key the group merge works with. Every geoprocessing call that creates or deletes files in a FileGDB costs
2-3 s (more under antivirus scanning), so work is batched into as few tool calls as
possible:

* one ``Delete`` for all empty / filtered-out feature classes (emptiness is tested with
  a cursor, not ``GetCount``);
* one selection + ``DeleteFeatures`` per feature class for the whole denylist
  (conditions on fields the class does not have are skipped, not fatal);
* one ``DeleteField`` per feature class for attribute pruning;
* one ``AddFields`` + one ``CalculateFields`` for ``FileName`` and the run stamp, for
  every IFC of the batch at once.

See docs/performance_plan.md for the measurements behind these choices.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

import arcpy

from config.config import Settings
from utils.logger import get_logger

logger = get_logger("etl.ifc_to_slpk.optimizer")

# Fields every feature class keeps regardless of configuration.
ALWAYS_KEEP = {"FID", "SHAPE_AREA", "SHAPE_LENGTH", "SHAPE_VOLUME", "COLOR", "FILENAME",
               "PIPELINERUNID", "PIPELINERUNTYPE", "PIPELINEUPDATEDAT"}
# Candidate colour columns, in order of preference; the winner is renamed to "Color".
COLOR_PRIORITY = ("COLOR", "TCOLOR", "COLOUR")
_COLOR_PATTERN = re.compile(r"COLOU?R", re.IGNORECASE)
# Columns that only repeat the source file name. "FileName" is stamped by the pipeline,
# so these are redundant (DocName used to survive pruning and reach the SLPK).
SOURCE_NAME_FIELDS = {"DOCNAME", "SOURCEIFC", "__IFC_NAME", "SOURCEFILE", "IFCFILE"}

STAMP_FIELDS: Tuple[Tuple[str, str, Optional[int]], ...] = (
    ("FileName", "TEXT", 255),
    ("PipelineRunId", "TEXT", 48),
    ("PipelineRunType", "TEXT", 32),
    ("PipelineUpdatedAt", "DATE", None),
)


@dataclass
class PostProcessReport:
    """What post-processing did; returned to the orchestrator in the worker result."""

    feature_classes_in: int = 0
    feature_classes_kept: int = 0
    deleted_feature_classes: List[str] = field(default_factory=list)
    denylist_deleted_rows: int = 0
    small_parts_deleted: int = 0
    fields_dropped: int = 0
    timings: Dict[str, float] = field(default_factory=dict)

    @contextmanager
    def step(self, label: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self.timings[label] = self.timings.get(label, 0.0) + time.perf_counter() - start

    def as_dict(self) -> Dict[str, object]:
        return {
            "feature_classes_in": self.feature_classes_in,
            "feature_classes_kept": self.feature_classes_kept,
            "deleted_feature_classes": len(self.deleted_feature_classes),
            "denylist_deleted_rows": self.denylist_deleted_rows,
            "small_parts_deleted": self.small_parts_deleted,
            "fields_dropped": self.fields_dropped,
            "timings": {k: round(v, 2) for k, v in self.timings.items()},
        }


def matches_any(value: str, patterns: Iterable[str]) -> bool:
    """Glob match, or exact / ``<pattern>_`` prefix match for plain names (case-insensitive)."""
    value_lower = value.lower()
    for pattern in patterns:
        pattern_lower = pattern.lower()
        if any(ch in pattern_lower for ch in "*?["):
            if fnmatch.fnmatch(value_lower, pattern_lower):
                return True
        elif value_lower == pattern_lower or value_lower.startswith(pattern_lower + "_"):
            return True
    return False


def sidecar_path(gdb_path) -> Path:
    """``<cache>.gdb.layers.json``: which feature classes of a cache GDB belong in the scene."""
    return Path(str(gdb_path) + ".layers.json")


def read_sidecar(gdb_path) -> Optional[Dict[str, object]]:
    """``{"keep": [feature classes], "files": [IFC names]}`` or None for caches without one."""
    try:
        return json.loads(sidecar_path(gdb_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _row_counts(gdb_path: str, dataset_path: str, names: Sequence[str]) -> Dict[str, int]:
    """Row count of every feature class.

    GDAL (shipped with ArcGIS Pro) reads them from the .gdbtable headers in ~0.1 s for a
    whole GDB; opening each table with an arcpy cursor costs ~0.5 s per class.
    """
    try:
        from osgeo import ogr

        ogr.UseExceptions()
        ds = ogr.Open(gdb_path)
        try:
            counts = {ds.GetLayer(i).GetName(): ds.GetLayer(i).GetFeatureCount() for i in range(ds.GetLayerCount())}
        finally:
            ds = None  # noqa: F841 - releases the file handles
        if all(name in counts for name in names):
            return counts
    except Exception as exc:  # pragma: no cover - depends on the GDAL build
        logger.debug("GDAL row count unavailable (%s); using cursors", exc)
    counts: Dict[str, int] = {}
    for name in names:
        counts[name] = 0
        with arcpy.da.SearchCursor(os.path.join(dataset_path, name), ["OID@"]) as cursor:
            for _ in cursor:
                counts[name] = 1
                break
    return counts


def select_feature_classes(names: Sequence[str], counts: Dict[str, int], settings: Settings) -> Tuple[List[str], List[str]]:
    """Split feature classes into (kept, excluded) by whitelist, blacklist and emptiness. Pure."""
    whitelist = settings.filters.feature_class_whitelist or []
    blacklist = settings.filters.feature_class_blacklist or []
    kept: List[str] = []
    excluded: List[str] = []
    for name in names:
        if (whitelist and not matches_any(name, whitelist)) or (blacklist and matches_any(name, blacklist)):
            excluded.append(name)
        elif settings.filters.drop_empty_feature_classes and counts.get(name, 1) == 0:
            excluded.append(name)
        else:
            kept.append(name)
    return kept, excluded


def drop_unwanted_feature_classes(dataset_path: str, settings: Settings, report: PostProcessReport,
                                  files: Sequence[str] = ()) -> List[str]:
    """Decide which feature classes belong in the scene; return the kept ones.

    Excluded classes (empty, or filtered by white/blacklist) are not deleted by default:
    deleting a FileGDB feature class costs ~1.4 s even in one batched ``Delete`` (77 s per
    IFC for the ~56 empty IFC categories). They are listed in ``<gdb>.layers.json`` and
    the group merge only reads the kept classes. ``filters.physically_delete_excluded``
    restores the old behaviour (smaller cache GDBs, slower).
    """
    arcpy.env.workspace = dataset_path
    try:
        feature_classes = list(arcpy.ListFeatureClasses() or [])
    finally:
        arcpy.env.workspace = None
    report.feature_classes_in = len(feature_classes)
    gdb_path = os.path.dirname(dataset_path)
    counts = _row_counts(gdb_path, dataset_path, feature_classes)
    kept, excluded = select_feature_classes(feature_classes, counts, settings)

    if excluded and settings.filters.physically_delete_excluded:
        arcpy.management.Delete([os.path.join(dataset_path, name) for name in excluded])
    sidecar_path(gdb_path).write_text(
        json.dumps({"keep": kept, "files": sorted(files), "excluded": excluded,
                    "rows": {k: counts.get(k) for k in kept}}, indent=1),
        encoding="utf-8",
    )
    report.deleted_feature_classes.extend(excluded)
    report.feature_classes_kept = len(kept)
    logger.info("Kept %s of %s feature classes (%s excluded)", len(kept), len(feature_classes), len(excluded))
    return kept


def applicable_conditions(conditions: Sequence[str], existing_fields: Set[str], fields_of: Callable[[str], Iterable[str]]) -> List[str]:
    """Conditions whose referenced fields all exist (upper-cased names). Pure, unit-tested."""
    return [c for c in conditions if all(name.upper() in existing_fields for name in fields_of(c))]


def apply_denylist(
    feature_class_path: str,
    conditions: Sequence[str],
    fields_of: Callable[[str], Iterable[str]],
    report: PostProcessReport,
) -> None:
    """Delete the rows matching any denylist condition, using one combined selection."""
    if not conditions:
        return
    existing = {f.name.upper() for f in arcpy.ListFields(feature_class_path)}
    applicable = applicable_conditions(conditions, existing, fields_of)
    if not applicable:
        return
    layer = f"deny_{os.getpid()}"
    try:
        arcpy.management.MakeFeatureLayer(feature_class_path, layer)
        try:
            arcpy.management.SelectLayerByAttribute(layer, "NEW_SELECTION", " OR ".join(f"({c})" for c in applicable))
        except Exception as exc:  # a malformed condition: fall back to one selection per condition
            logger.warning("Combined denylist query failed on %s (%s); evaluating conditions one by one", feature_class_path, exc)
            arcpy.management.SelectLayerByAttribute(layer, "CLEAR_SELECTION")
            for condition in applicable:
                try:
                    arcpy.management.SelectLayerByAttribute(layer, "ADD_TO_SELECTION", condition)
                except Exception as cond_exc:
                    logger.warning("Skipping invalid denylist condition %r on %s: %s", condition, feature_class_path, cond_exc)
        count = int(arcpy.management.GetCount(layer).getOutput(0))
        if count:
            arcpy.management.DeleteFeatures(layer)
            report.denylist_deleted_rows += count
            logger.info("Denylist removed %s feature(s) from %s (%s condition(s))", count, os.path.basename(feature_class_path), len(applicable))
    finally:
        if arcpy.Exists(layer):
            arcpy.management.Delete(layer)


def plan_field_pruning(
    field_names: Sequence[str],
    required: Set[str],
    keep: Set[str],
    coded_pattern: Optional[re.Pattern],
) -> Tuple[List[str], Optional[str]]:
    """Return (fields to drop, colour field to rename to "Color"). Pure function, unit-tested."""
    drop: List[str] = []
    colors: List[str] = []
    for name in field_names:
        upper = name.upper()
        if upper in required or upper.startswith("OBJECTID") or upper.startswith("GLOBALID"):
            continue
        if upper in SOURCE_NAME_FIELDS:
            drop.append(name)
            continue
        if _COLOR_PATTERN.search(name):
            colors.append(name)
            continue
        if upper in keep or (coded_pattern is not None and coded_pattern.match(upper)):
            continue
        drop.append(name)
    primary_color = None
    if colors:
        lookup = {c.upper(): c for c in colors}
        primary_color = next((lookup[p] for p in COLOR_PRIORITY if p in lookup), colors[0])
        drop.extend(c for c in colors if c != primary_color)
    if primary_color and primary_color.upper() == "COLOR":
        primary_color = None  # already has the canonical name
    return drop, primary_color


def prune_fields(feature_class_path: str, keep: Set[str], coded_pattern: Optional[re.Pattern], report: PostProcessReport) -> None:
    fields = arcpy.ListFields(feature_class_path)
    required = {f.name.upper() for f in fields if getattr(f, "required", False) or f.type in ("OID", "Geometry")}
    drop, rename_color = plan_field_pruning([f.name for f in fields], required, keep, coded_pattern)
    if drop:
        arcpy.management.DeleteField(feature_class_path, drop)
        report.fields_dropped += len(drop)
    if rename_color:
        try:
            arcpy.management.AlterField(feature_class_path, rename_color, "Color", "Color")
        except Exception as exc:
            logger.warning("Could not rename %s to Color on %s: %s", rename_color, feature_class_path, exc)


def stamp_expressions(names_by_doc: Dict[str, str], doc_field: Optional[str], run_id: Optional[str],
                      run_type: Optional[str], run_started_at: Optional[str]) -> Tuple[List[List[str]], str]:
    """(CalculateFields expressions, code block) for FileName and the run stamp. Pure, unit-tested.

    With one IFC, FileName is a constant. With several, it is looked up from the row's
    ``DocName`` (the IFC file stem, written by BIMFileToGeodatabase).
    """
    if len(names_by_doc) == 1:
        expressions = [["FileName", repr(next(iter(names_by_doc.values())))]]
        code = "import datetime"
    else:
        if not doc_field:
            raise ValueError("several IFCs in one GDB but no DocName column to tell their rows apart")
        expressions = [["FileName", f"_ifc(!{doc_field}!)"]]
        code = f"import datetime\nNAMES = {json.dumps(names_by_doc)}\ndef _ifc(doc):\n    return NAMES.get(doc)"
    if run_id:
        timestamp = run_started_at or datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
        expressions += [
            ["PipelineRunId", repr(str(run_id))],
            ["PipelineRunType", repr(str(run_type or "Custom"))],
            ["PipelineUpdatedAt", f"datetime.datetime.strptime({timestamp!r}, '%Y-%m-%dT%H:%M:%SZ')"],
        ]
    return expressions, code


def stamp_fields(feature_class_path: str, names_by_doc: Dict[str, str], run_id: Optional[str],
                 run_type: Optional[str], run_started_at: Optional[str]) -> None:
    """Add FileName + run stamp columns with one AddFields and fill them with one CalculateFields.

    Raises if any row cannot be attributed to an IFC of the batch (the orchestrator then
    converts those IFCs one by one).
    """
    fields = {f.name.upper(): f.name for f in arcpy.ListFields(feature_class_path)}
    doc_field = fields.get("DOCNAME")
    expressions, code = stamp_expressions(names_by_doc, doc_field, run_id, run_type, run_started_at)
    wanted = {name for name, _ in expressions}
    missing = [
        [name, ftype, "", length] if length else [name, ftype]
        for name, ftype, length in STAMP_FIELDS
        if name in wanted and name.upper() not in fields
    ]
    if missing:
        arcpy.management.AddFields(feature_class_path, missing)
    arcpy.management.CalculateFields(feature_class_path, "PYTHON3", expressions, code)
    if len(names_by_doc) > 1:
        with arcpy.da.SearchCursor(feature_class_path, ["OID@"], "FileName IS NULL") as cursor:
            if next(cursor, None) is not None:
                raise RuntimeError(f"rows of {os.path.basename(feature_class_path)} match no IFC of the batch")


def geometry_measure(geometry, shape_type: str) -> Optional[float]:
    """Volume (multipatch, falling back to area), area (polygon) or length (polyline)."""
    if geometry is None:
        return None
    if shape_type == "multipatch":
        volume = getattr(geometry, "volume", None)
        return volume if volume else getattr(geometry, "area", None)
    if shape_type == "polygon":
        return getattr(geometry, "area", None)
    if shape_type in {"polyline", "line"}:
        return getattr(geometry, "length", None)
    return None


def drop_small_features(feature_class_path: str, threshold: float, report: PostProcessReport) -> None:
    """Delete features whose volume / area / length is below ``threshold``."""
    if threshold <= 0:
        return
    shape_type = getattr(arcpy.Describe(feature_class_path), "shapeType", "").lower()
    if shape_type not in {"multipatch", "polygon", "polyline", "line"}:
        return
    removed = 0
    with arcpy.da.UpdateCursor(feature_class_path, ["SHAPE@"]) as cursor:
        for (geometry,) in cursor:
            measure = geometry_measure(geometry, shape_type)
            if measure is not None and measure < threshold:
                cursor.deleteRow()
                removed += 1
    if removed:
        report.small_parts_deleted += removed
        logger.info("Removed %s %s feature(s) below %s from %s", removed, shape_type, threshold, os.path.basename(feature_class_path))


def post_process(
    gdb_path: Path,
    dataset_name: str,
    names_by_doc: Dict[str, str],
    settings: Settings,
    *,
    denylist_conditions: Sequence[str] = (),
    denylist_fields_of: Callable[[str], Iterable[str]] = lambda condition: (),
    run_id: Optional[str] = None,
    run_type: Optional[str] = None,
    run_started_at: Optional[str] = None,
) -> PostProcessReport:
    """Run every post-processing step on ``<gdb>/<dataset>`` and report what was done.

    ``names_by_doc`` maps each IFC's ``DocName`` (file stem) to its name. Order matters:
    rows are filtered and stamped while all attributes still exist (the denylist and the
    stamp need them), then columns are pruned.
    """
    report = PostProcessReport()
    dataset_path = os.path.join(str(gdb_path), dataset_name)
    if not arcpy.Exists(dataset_path):
        return report

    keep = {name.upper() for name in settings.simplification.preserve_fields or []} | ALWAYS_KEEP
    coded = (
        re.compile(settings.processing.coded_field_pattern)
        if settings.processing.keep_coded_fields and settings.processing.coded_field_pattern
        else None
    )

    with report.step("drop_feature_classes"):
        kept = drop_unwanted_feature_classes(dataset_path, settings, report, names_by_doc.values())

    for name in kept:
        path = os.path.join(dataset_path, name)
        with report.step("denylist"):
            apply_denylist(path, denylist_conditions, denylist_fields_of, report)
        with report.step("stamp"):
            stamp_fields(path, names_by_doc, run_id, run_type, run_started_at)
        with report.step("prune_fields"):
            prune_fields(path, keep, coded, report)
        if settings.simplification.enable_geometry_repair:
            with report.step("repair_geometry"):
                try:
                    arcpy.management.RepairGeometry(path, "DELETE_NULL")
                except Exception as exc:
                    logger.warning("RepairGeometry failed for %s: %s", name, exc)
        with report.step("drop_small_parts"):
            try:
                drop_small_features(path, settings.simplification.drop_small_parts_threshold, report)
            except Exception as exc:
                logger.warning("Small-part removal failed for %s: %s", name, exc)
    return report
