#!/usr/bin/env python
"""Benchmark the worker of any checkout of this repository.

Runs the worker entry point a pipeline run uses (``process_batch``, or ``process_ifc_job``
in releases before 4.0) on the given IFCs, wrapping every arcpy geoprocessing tool with a
counter/timer. Prints one JSON line per call, so checkouts and batch sizes can be compared:

    python bench_worker.py --src C:/old/src --out D:/b/old a.ifc b.ifc            # one call per IFC
    python bench_worker.py --src C:/new/src --out D:/b/new --batch 8 a.ifc b.ifc  # IFCs per call

Settings come from PIPELINE_SETTINGS as usual; only the cache GDB
location is overridden (``--out``), so pipeline state is never touched.
"""
from __future__ import annotations

import argparse
import collections
import functools
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", required=True, type=Path, help="src/ folder of the checkout to benchmark")
    parser.add_argument("--out", required=True, type=Path, help="scratch folder for the cache GDBs")
    parser.add_argument("--label", default="")
    parser.add_argument("--batch", type=int, default=1, help="IFCs per conversion call (4.0+)")
    parser.add_argument("ifcs", nargs="+", type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.src.resolve()))
    os.environ.pop("PIPELINE_RUN_ID", None)  # keep the logger away from production run logs
    args.out.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    import arcpy  # noqa: E402

    import_s = time.perf_counter() - t0
    stats: dict = collections.defaultdict(lambda: [0, 0.0])

    def wrap(module, name: str, label: str) -> None:
        fn = getattr(module, name, None)
        if not callable(fn):
            return

        @functools.wraps(fn)
        def timed(*a, **k):
            start = time.perf_counter()
            try:
                return fn(*a, **k)
            finally:
                stats[label][0] += 1
                stats[label][1] += time.perf_counter() - start

        setattr(module, name, timed)

    for module_name in ("management", "conversion", "ddd"):
        module = getattr(arcpy, module_name, None)
        for name in dir(module) if module else []:
            if name[:1].isupper():
                try:
                    wrap(module, name, f"{module_name}.{name}")
                except Exception:
                    pass

    from config.config import get_settings  # noqa: E402
    from etl.ifc_to_slpk import worker  # noqa: E402
    from etl.ifc_to_slpk.naming import parse_ifc_name  # noqa: E402

    settings = get_settings()
    naming = getattr(settings, "naming", None)
    ifcs = list(args.ifcs)
    for i in range(0, len(ifcs), max(1, args.batch)):
        chunk = ifcs[i:i + max(1, args.batch)]
        stats.clear()
        jobs = []
        for ifc in chunk:
            tokens = parse_ifc_name(ifc.name, naming) if naming else parse_ifc_name(ifc.name)
            jobs.append({"src_path": str(ifc), "name": ifc.name, "designer": tokens.designer, "discipline": tokens.discipline})
        stamp = {"run_id": "bench-run", "run_started_at": "2026-01-01T00:00:00Z"}
        start = time.perf_counter()
        if hasattr(worker, "process_batch"):
            gdb = args.out / (f"{chunk[0].stem}.gdb" if len(chunk) == 1 else f"batch_{i}.gdb")
            result = worker.process_batch({"jobs": jobs, "cache_gdb_path": str(gdb), "run_type": "Bench", **stamp})
        else:
            if len(chunk) > 1:
                parser.error("--batch needs a checkout with worker.process_batch (4.0+)")
            result = worker.process_ifc_job({**jobs[0], "group_id": "BENCH", "file_hash": "bench", "execution_type": "Bench",
                                             "cache_gdb_path": str(args.out / f"{chunk[0].stem}.gdb"), **stamp})
        wall = time.perf_counter() - start
        convert = stats.get("conversion.BIMFileToGeodatabase", [0, 0.0])[1]
        print(json.dumps({
            "label": args.label,
            "ifcs": [ifc.name for ifc in chunk],
            "size_mb": round(sum(ifc.stat().st_size for ifc in chunk) / 1e6, 2),
            "status": result.get("status"),
            "error_step": result.get("error_step"),
            "wall_s": round(wall, 1),
            "wall_per_ifc_s": round(wall / len(chunk), 1),
            "convert_s": round(convert, 1),
            "post_s": round(wall - convert, 1),
            "gp_calls": sum(c for c, _ in stats.values()),
            "import_arcpy_s": round(import_s, 1),
            "top_calls": {k: [c, round(t, 1)] for k, (c, t) in sorted(stats.items(), key=lambda kv: -kv[1][1])[:8]},
            "worker_timings": result.get("timings"),
            "report": result.get("report"),
        }), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
