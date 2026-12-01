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
from typing import Any, Dict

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

        step = "convert"
        wkid = settings.processing.target_wkid
        t = time.perf_counter()
        arcpy.conversion.BIMFileToGeodatabase([job["src_path"] for job in jobs], str(gdb),
                                              settings.processing.dataset_name,
                                              arcpy.SpatialReference(wkid) if wkid and wkid > 0 else None)
        timings["convert"] = time.perf_counter() - t

        step = "post-process"
        report = post_process(
            gdb, settings.processing.dataset_name, {Path(job["src_path"]).stem: job["name"] for job in jobs}, settings,
            denylist_conditions=conditions, denylist_fields_of=denylist.fields_in,
            run_id=payload.get("run_id"), run_type=payload.get("run_type"), run_started_at=payload.get("run_started_at"),
        )
        timings.update(report.timings)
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
