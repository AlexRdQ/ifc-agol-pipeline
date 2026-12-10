"""Convert and post-process a batch of IFCs of one group, in a dedicated subprocess.

``BIMFileToGeodatabase`` costs ~145 s per call whatever the size (0.5 MB IFC: 164 s,
173 MB: 198 s) and accepts several files: 4 IFCs in one call took 182 s instead of 629 s.
The orchestrator therefore sends IFCs of the same group in batches; this worker converts
them into one cache GDB, post-processes it once and stamps every row with its IFC name
(``FileName``), which is what the group merge filters on.

ArcPy is not thread-safe, hence one process per batch:
``python -m etl.ifc_to_slpk.worker --payload job.json --output result.json``.
The result is JSON with per-step timings; the process never raises (errors are reported).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List

from config.config import get_settings
from utils.logger import get_logger, setup_logging
from .denylist import get_denylist
from .optimizer import post_process, sidecar_path

logger = get_logger("etl.ifc_to_slpk.worker")


def _reset_gdb(arcpy, path: Path) -> None:
    sidecar_path(path).unlink(missing_ok=True)
    if path.exists():
        try:
            arcpy.management.Delete(str(path))
        except Exception:
            shutil.rmtree(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    arcpy.management.CreateFileGDB(str(path.parent), path.stem)


def stage_inputs(sources: List[str], folder: Path, prj_name: str, prj_content: str) -> List[str]:
    """Copy the IFCs into ``folder`` next to the project's .prj and return the local paths.

    BIMFileToGeodatabase reads the IFC's coordinate system from a .prj beside the file; without it the
    coordinates are taken as they are and, with a target WKID, end up thousands of km away (measured:
    283 of 1,570 production IFCs converted from manifest folders that had no .prj).
    """
    folder.mkdir(parents=True, exist_ok=True)
    (folder / prj_name).write_text(prj_content, encoding="utf-8")
    local = []
    for src in sources:
        dst = folder / Path(src).name
        shutil.copyfile(src, dst)
        local.append(str(dst))
    return local


def check_extent(gdb: Path, expected: List[float]) -> None:
    """Fail when a converted feature class lies outside ``[xmin, ymin, xmax, ymax]`` (GDAL, no arcpy)."""
    from osgeo import ogr

    ogr.UseExceptions()
    ds = ogr.Open(str(gdb))
    xmin, ymin, xmax, ymax = expected
    for i in range(ds.GetLayerCount()):
        layer = ds.GetLayer(i)
        if not layer.GetFeatureCount():
            continue
        x0, x1, y0, y1 = layer.GetExtent()
        if x1 < xmin or x0 > xmax or y1 < ymin or y0 > ymax:
            raise RuntimeError(f"{layer.GetName()} lies at x {x0:.0f}..{x1:.0f}, y {y0:.0f}..{y1:.0f}, outside "
                               f"processing.expected_extent {expected} (missing or wrong .prj?)")


def drop_misplaced(arcpy: Any, gdb: Path, dataset: str, expected: List[float]) -> Dict[str, int]:
    """Delete rows whose centre lies outside ``[xmin, ymin, xmax, ymax]``; return {IFC name: rows dropped}.

    A badly georeferenced IFC converted in a batch with good ones leaves the batch extent inside the project
    area, so ``check_extent`` cannot see it; its rows would be published thousands of km away."""
    xmin, ymin, xmax, ymax = expected
    dropped: Dict[str, int] = {}
    root = str(gdb / dataset)
    arcpy.env.workspace = root
    try:
        feature_classes = arcpy.ListFeatureClasses() or []
    finally:
        arcpy.env.workspace = None
    for feature_class in feature_classes:
        path = f"{root}/{feature_class}"
        if "FileName" not in {f.name for f in arcpy.ListFields(path)}:
            continue
        with arcpy.da.UpdateCursor(path, ["FileName", "SHAPE@XY"]) as cursor:
            for name, (x, y) in cursor:
                if x is None or not (xmin <= x <= xmax and ymin <= y <= ymax):
                    cursor.deleteRow()
                    dropped[name or "?"] = dropped.get(name or "?", 0) + 1
    return dropped


def process_batch(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Convert ``payload["jobs"]`` (IFCs of one group) into ``payload["cache_gdb_path"]``."""
    settings = get_settings()
    jobs = payload["jobs"]
    gdb = Path(payload["cache_gdb_path"])
    names = [job["name"] for job in jobs]
    result: Dict[str, Any] = {"names": names, "cache_gdb_path": str(gdb), "status": "error"}
    timings: Dict[str, float] = {}
    step = "import-arcpy"
    started = time.perf_counter()
    staging = gdb.parent / f"_inputs_{gdb.stem}"
    try:
        import arcpy

        arcpy.env.overwriteOutput = True
        step = "load-denylist"
        denylist = get_denylist()
        conditions = denylist.conditions_for(jobs[0].get("discipline") or "UNK", jobs[0].get("designer") or "UNK")

        step = "reset-cache-gdb"
        t = time.perf_counter()
        _reset_gdb(arcpy, gdb)
        timings["reset_gdb"] = time.perf_counter() - t

        cfg = settings.processing
        sources = [job["src_path"] for job in jobs]
        if cfg.prj_content:
            step = "stage-inputs"
            t = time.perf_counter()
            sources = stage_inputs(sources, staging, cfg.prj_file_name, cfg.prj_content)
            timings["stage_inputs"] = time.perf_counter() - t

        step = "convert"
        t = time.perf_counter()
        arcpy.conversion.BIMFileToGeodatabase(sources, str(gdb), cfg.dataset_name,
                                              arcpy.SpatialReference(cfg.target_wkid) if cfg.target_wkid > 0 else None)
        timings["convert"] = time.perf_counter() - t
        if cfg.expected_extent and len(jobs) > 1:  # a whole batch outside = missing .prj: fail, retry one by one
            step = "check-extent"
            check_extent(gdb, cfg.expected_extent)

        step = "post-process"
        report = post_process(
            gdb, settings.processing.dataset_name, {Path(job["src_path"]).stem: job["name"] for job in jobs}, settings,
            denylist_conditions=conditions, denylist_fields_of=denylist.fields_in,
            run_id=payload.get("run_id"), run_type=payload.get("run_type"), run_started_at=payload.get("run_started_at"),
        )
        timings.update(report.timings)
        if cfg.expected_extent:
            step = "drop-misplaced"
            result["misplaced"] = drop_misplaced(arcpy, gdb, cfg.dataset_name, cfg.expected_extent)
            if result["misplaced"]:
                logger.warning("Rows outside processing.expected_extent dropped (IFC badly georeferenced?): %s",
                               result["misplaced"])
        logger.info("Processed %s IFC(s) in %.0fs (convert %.0fs; %s/%s feature classes kept, %s denylisted rows): %s",
                    len(jobs), time.perf_counter() - started, timings["convert"], report.feature_classes_kept,
                    report.feature_classes_in, report.denylist_deleted_rows, ", ".join(names))
        result.update(status="success", report=report.as_dict())
    except Exception:
        logger.exception("Failed processing %s during %s", ", ".join(names), step)
        result.update(error=traceback.format_exc(), error_step=step)
    finally:
        timings["total"] = time.perf_counter() - started
        result["timings"] = {k: round(v, 2) for k, v in timings.items()}
        try:
            import arcpy

            arcpy.management.ClearWorkspaceCache(str(gdb))
        except Exception:
            pass
        shutil.rmtree(staging, ignore_errors=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a batch of IFCs (internal; launched by the pipeline)")
    parser.add_argument("--payload", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    setup_logging()
    try:
        result = process_batch(json.loads(Path(args.payload).read_text(encoding="utf-8")))
    except Exception:
        result = {"status": "error", "error_step": "load-payload", "error": traceback.format_exc()}
    Path(args.output).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
