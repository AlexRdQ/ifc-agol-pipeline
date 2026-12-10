"""Maintain ``groups/<group>.gdb/Merged_<group>``: one multipatch feature class per group.

Every cached row carries ``FileName`` (stamped by the worker), the key used to replace
the rows of changed or removed IFCs. A cache GDB can hold several IFCs (they are
converted in batches); when it also holds IFCs that now live in a newer cache, its
classes are read through a ``FileName IN (...)`` layer. The merge is incremental and
batched:

* new group / full rebuild: one ``Merge`` of all sources (union of their schemas);
* update: one ``DeleteFeatures`` for every changed/removed IFC (``FileName IN (...)``),
  one ``AddFields`` for columns the new sources bring, one ``Append`` of all sources.

The previous version copied each source to ``in_memory``, added and calculated a key
column and appended it (5 tool calls per source, ~6300 calls per run), and kept only
the columns of the first IFC of each group.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import arcpy

from config.config import Settings, get_settings
from utils.logger import get_logger
from .optimizer import read_sidecar

logger = get_logger("etl.ifc_to_slpk.group_builder")

IFC_KEY_FIELD = "FileName"
LEGACY_KEY_FIELD = "__ifc_name"  # written by builds before 2026-12; still honoured when deleting
_IN_CHUNK = 200
_FIELD_TYPES = {"String": "TEXT", "Integer": "LONG", "SmallInteger": "SHORT", "Double": "DOUBLE",
                "Single": "FLOAT", "Date": "DATE", "BigInteger": "BIGINTEGER", "GUID": "GUID"}


def _state_attr(state: Any, attr: str) -> Optional[str]:
    return state.get(attr) if isinstance(state, dict) else getattr(state, attr, None)


def _layer_name(prefix: str) -> str:
    """Unique per call: build processes are reused, and layer names live as long as the process."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _collect_multipatch_sources(ifc_states: Iterable[Any], dataset_name: str) -> List[Tuple[str, List[str]]]:
    """(feature class path or filtered layer, IFC names it contributes) for the members' caches."""
    by_gdb: Dict[str, List[str]] = {}
    for state in ifc_states:
        gdb_path, ifc_name = _state_attr(state, "gdb_path"), _state_attr(state, "name")
        if gdb_path and ifc_name:
            by_gdb.setdefault(gdb_path, []).append(ifc_name)
    sources: List[Tuple[str, List[str]]] = []
    for gdb_path, names in by_gdb.items():
        dataset_path = os.path.join(gdb_path, dataset_name)
        if not arcpy.Exists(dataset_path):
            continue
        sidecar = read_sidecar(gdb_path) or {}
        listed = sidecar.get("keep")
        stale = bool(set(sidecar.get("files") or names) - set(names))  # holds IFCs reconverted elsewhere
        arcpy.env.workspace = dataset_path
        try:
            multipatch = arcpy.ListFeatureClasses(feature_type="Multipatch") or []
        finally:
            arcpy.env.workspace = None
        for feature_class in multipatch:
            if listed is not None and feature_class not in listed:
                continue
            path = os.path.join(dataset_path, feature_class)
            if stale:
                layer = _layer_name("src")
                arcpy.management.MakeFeatureLayer(path, layer, " OR ".join(in_clauses(IFC_KEY_FIELD, names)))
                path = layer
            sources.append((path, names))
    return sources


def in_clauses(field: str, values: Sequence[str], chunk: int = _IN_CHUNK) -> List[str]:
    """``field IN ('a','b')`` clauses, chunked, with quotes escaped. Pure, unit-tested."""
    clauses = []
    ordered = sorted(set(values))
    for start in range(0, len(ordered), chunk):
        quoted = ",".join("'" + value.replace("'", "''") + "'" for value in ordered[start:start + chunk])
        clauses.append(f"{field} IN ({quoted})")
    return clauses


def _delete_ifc_rows(target_fc: str, ifc_names: Sequence[str]) -> int:
    if not ifc_names:
        return 0
    existing = {f.name.upper(): f.name for f in arcpy.ListFields(target_fc)}
    keys = [existing[k.upper()] for k in (IFC_KEY_FIELD, LEGACY_KEY_FIELD) if k.upper() in existing]
    if not keys:
        logger.warning("%s has no %s column; cannot remove rows of changed IFCs", target_fc, IFC_KEY_FIELD)
        return 0
    where = " OR ".join(f"({clause})" for key in keys for clause in in_clauses(key, ifc_names))
    layer = f"del_{os.getpid()}"
    try:
        arcpy.management.MakeFeatureLayer(target_fc, layer, where)
        count = int(arcpy.management.GetCount(layer).getOutput(0))
        if count:
            arcpy.management.DeleteFeatures(layer)
        return count
    finally:
        if arcpy.Exists(layer):
            arcpy.management.Delete(layer)


def _add_missing_fields(target_fc: str, sources: Sequence[str]) -> int:
    """Add to ``target_fc`` the attribute columns any source has and it lacks (one AddFields call)."""
    existing = {f.name.upper() for f in arcpy.ListFields(target_fc)}
    to_add: Dict[str, List[Any]] = {}
    for source in sources:
        for f in arcpy.ListFields(source):
            upper = f.name.upper()
            if upper in existing or upper in to_add or f.type not in _FIELD_TYPES or getattr(f, "required", False):
                continue
            spec: List[Any] = [f.name, _FIELD_TYPES[f.type]]
            if f.type == "String":
                spec += ["", f.length or 255]
            to_add[upper] = spec
    if to_add:
        arcpy.management.AddFields(target_fc, list(to_add.values()))
    return len(to_add)


def conflicting_fields(types_by_source: Sequence[Dict[str, str]]) -> Set[str]:
    """Upper-cased attribute names whose type differs between sources. Pure, unit-tested.

    IFC properties are not typed consistently across models (a "DesignGUID" is a number in one
    model and a GUID string in another). Merge/Append take the type from the first source and
    silently DROP every row whose value does not fit (WARNING 001156): a whole bridge girder once.
    """
    seen: Dict[str, Set[str]] = {}
    for types in types_by_source:
        for name, kind in types.items():
            seen.setdefault(name, set()).add(kind)
    return {name for name, kinds in seen.items() if len(kinds) > 1}


def _attribute_types(path: str) -> Dict[str, str]:
    return {f.name.upper(): f.type for f in arcpy.ListFields(path)
            if f.type in _FIELD_TYPES and not getattr(f, "required", False)}


def _count(path: str) -> int:
    return int(arcpy.management.GetCount(path).getOutput(0))


def _merge(sources: Sequence[str], out: str) -> None:
    """One Merge; fields with conflicting types become text so no row is dropped. Verifies the row count."""
    conflicts = conflicting_fields([_attribute_types(p) for p in sources])
    mappings = arcpy.FieldMappings()
    for path in sources:
        mappings.addTable(path)
    for i in range(mappings.fieldCount):
        field_map = mappings.getFieldMap(i)
        output = field_map.outputField
        if output.name.upper() in conflicts:
            output.type, output.length = "String", max(int(output.length or 0), 255)
            field_map.outputField = output
            mappings.replaceFieldMap(i, field_map)
    if conflicts:
        logger.info("%s: %s field(s) with mixed types stored as text: %s", os.path.basename(out), len(conflicts),
                    ", ".join(sorted(conflicts)[:10]))
    expected = sum(_count(p) for p in sources)
    arcpy.management.Merge(list(sources), out, mappings)
    _check_rows(out, expected, "Merge")
    _check_keys(out)


def _materialise_layers(sources: Sequence[str], gdb: str) -> Tuple[List[str], List[str]]:
    """Copy filtered layers to temporary feature classes in ``gdb``: Merge does not apply its field mappings to
    layer inputs (their rows lost ``FileName``). Returns (paths, temporaries to delete)."""
    paths, temporaries = [], []
    for i, source in enumerate(sources):
        if arcpy.Exists(source) and arcpy.Describe(source).dataType == "FeatureLayer":
            copy = os.path.join(gdb, _layer_name("tmp_src"))
            arcpy.management.CopyFeatures(source, copy)
            paths.append(copy)
            temporaries.append(copy)
        else:
            paths.append(source)
    return paths, temporaries


def _check_keys(path: str) -> None:
    """Every row must carry the IFC it came from: incremental updates and attributes are keyed on it."""
    layer = _layer_name("nokey")
    arcpy.management.MakeFeatureLayer(path, layer, f"{IFC_KEY_FIELD} IS NULL OR {IFC_KEY_FIELD} = ''")
    try:
        missing = int(arcpy.management.GetCount(layer).getOutput(0))
    finally:
        arcpy.management.Delete(layer)
    if missing:
        raise RuntimeError(f"{missing} row(s) of {os.path.basename(path)} have no {IFC_KEY_FIELD}; not publishing")


def _check_rows(path: str, expected: int, step: str) -> None:
    got = _count(path)
    if got != expected:
        raise RuntimeError(f"{step} into {os.path.basename(path)} wrote {got} rows, expected {expected}: rows were "
                           "dropped (see the geoprocessing warnings); not publishing an incomplete layer")


def attribute_expressions(attributes: Dict[str, Dict[str, Optional[str]]]) -> Tuple[List[List[str]], str]:
    """CalculateFields expressions + code block that set per-IFC manifest attributes by FileName. Pure."""
    names = sorted({f for values in attributes.values() for f in values})
    code = f"A = {attributes!r}\ndef _a(n, f):\n    return (A.get(n) or {{}}).get(f)"
    return [[name, f"_a(!{IFC_KEY_FIELD}!, {name!r})"] for name in names], code


def stamp_attributes(target_fc: str, attributes: Dict[str, Dict[str, Optional[str]]]) -> None:
    """Write the manifest attributes (lifecycle, approval...) of every IFC onto its rows: one AddFields for
    missing columns, one CalculateFields for all of them."""
    expressions, code = attribute_expressions(attributes)
    if not expressions:
        return
    existing = {f.name.upper() for f in arcpy.ListFields(target_fc)}
    missing = [[name, "TEXT", "", 255] for name, _ in expressions if name.upper() not in existing]
    if missing:
        arcpy.management.AddFields(target_fc, missing)
    arcpy.management.CalculateFields(target_fc, "PYTHON3", expressions, code)


def build_group_multipatch(
    group_id: str,
    ifc_states: Iterable[Any],
    settings: Optional[Settings] = None,
    *,
    changed_ifcs: Optional[Iterable[str]] = None,
    removed_ifcs: Optional[Iterable[str]] = None,
    group_gdb_override: Optional[Path] = None,
    attributes: Optional[Dict[str, Dict[str, Optional[str]]]] = None,
) -> Optional[str]:
    """Bring ``Merged_<group_id>`` up to date; return its path, or None when the group is empty."""
    settings = settings or get_settings()
    changed = set(changed_ifcs or [])
    removed = set(removed_ifcs or [])

    group_gdb = Path(group_gdb_override) if group_gdb_override else settings.paths.group_workspace / f"{group_id}.gdb"
    group_gdb.parent.mkdir(parents=True, exist_ok=True)
    if not arcpy.Exists(str(group_gdb)):
        arcpy.management.CreateFileGDB(str(group_gdb.parent), group_gdb.name)
    merged_path = os.path.join(str(group_gdb), f"Merged_{group_id}")

    sources = _collect_multipatch_sources(list(ifc_states), settings.processing.dataset_name)
    merged_exists = arcpy.Exists(merged_path)
    # Nothing known to have changed but a rebuild was requested (e.g. build-only after a
    # separate process-only run): rebuild from scratch rather than guess.
    full_rebuild = not merged_exists or (not changed and not removed)
    if not full_rebuild:
        incoming = [path for path, names in sources if changed & set(names)]
        if incoming and conflicting_fields([_attribute_types(merged_path)] + [_attribute_types(p) for p in incoming]):
            logger.info("Changed IFCs of %s bring fields with another type; rebuilding the group", group_id)
            full_rebuild = True

    if full_rebuild:
        if merged_exists:
            arcpy.management.Delete(merged_path)
        if not sources:
            logger.warning("No multipatch sources available for group %s", group_id)
            return None
        logger.info("Building %s from %s feature class(es) in one Merge", os.path.basename(merged_path), len(sources))
        paths, temporaries = _materialise_layers([path for path, _ in sources], str(group_gdb))
        try:
            _merge(paths, merged_path)
        finally:
            for temporary in temporaries:
                arcpy.management.Delete(temporary)
    else:
        deleted = _delete_ifc_rows(merged_path, sorted(changed | removed))
        before = _count(merged_path)
        new_sources = []
        for path, names in sources:
            hit = sorted(changed & set(names))
            if hit and len(hit) < len(names):  # never re-append the unchanged IFCs of a shared cache
                layer = _layer_name("new")
                arcpy.management.MakeFeatureLayer(path, layer, " OR ".join(in_clauses(IFC_KEY_FIELD, hit)))
                path = layer
            if hit:
                new_sources.append(path)
        added_fields = _add_missing_fields(merged_path, new_sources) if new_sources else 0
        if new_sources:
            expected = before + sum(_count(p) for p in new_sources)
            arcpy.management.Append(new_sources, merged_path, "NO_TEST")
            _check_rows(merged_path, expected, "Append")
            _check_keys(merged_path)
        logger.info(
            "Updated %s: -%s row(s) of %s IFC(s), +%s source(s) in one Append, %s new column(s)",
            os.path.basename(merged_path), deleted, len(changed | removed), len(new_sources), added_fields,
        )

    for layer in [path for path, _ in sources] + (new_sources if not full_rebuild else []):
        if not os.path.isabs(layer) and arcpy.Exists(layer):  # in-process filter layers, not datasets
            arcpy.management.Delete(layer)
    count = int(arcpy.management.GetCount(merged_path).getOutput(0))
    if count and attributes:
        stamp_attributes(merged_path, attributes)
    if count and not full_rebuild:  # deletes never shrink the stored extent ("zoom to layer" went far away)
        arcpy.management.RecalculateFeatureClassExtent(merged_path)
    if count == 0:
        logger.info("Merged dataset for group %s is empty; deleting it", group_id)
        arcpy.management.Delete(merged_path)
        return None
    target_wkid = settings.processing.target_wkid
    if target_wkid and target_wkid > 0:
        try:
            arcpy.management.DefineProjection(merged_path, arcpy.SpatialReference(target_wkid))
        except Exception as exc:
            logger.warning("Could not define projection for group %s: %s", group_id, exc)
    return merged_path
