"""Summarise the last pipeline runs: stage durations, conversion batches and publishes.

    python scripts/perf/analyze_run_logs.py --logs-dir D:/ifc_pipeline/logs [--last 3]

Reads ``run_metrics_<run>.json`` (written after every run) and the worker lines of
``ifc_to_slpk_<run>.log`` ("Processed N IFC(s) in Xs (convert Ys; ...").
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from pathlib import Path

BATCH = re.compile(r"Processed (\d+) IFC\(s\) in (\d+)s \(convert (\d+)s")
PUBLISHED = re.compile(r"Published (\S+) -> \w+ \((\w+), (\d+) dependent\(s\) rewired, (\d+)s\)")


def fmt(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.1f} min" if seconds >= 60 else f"{seconds:.0f} s"


def summarise(metrics_file: Path) -> None:
    run = json.loads(metrics_file.read_text(encoding="utf-8"))
    seconds = run.get("seconds", run.get("total_duration_seconds", 0))  # older files use the long names
    print(f"\n== {run['run_id']} [{run.get('run_type') or run.get('execution_type')}] {fmt(seconds)}")
    for stage, secs in (run.get("stage_seconds") or run.get("stage_durations_seconds") or {}).items():
        detail = ", ".join(f"{k}={v}" for k, v in sorted((run.get("stage_metrics", {}).get(stage) or {}).items()))
        print(f"  {stage:13s} {fmt(secs):>9s}  {detail[:150]}")
    log = metrics_file.with_name(f"ifc_to_slpk_{run['run_id']}.log")
    if not log.exists():
        return
    text = log.read_text(encoding="utf-8", errors="replace")
    batches = [tuple(map(int, m)) for m in BATCH.findall(text)]
    if batches:
        ifcs = sum(b[0] for b in batches)
        per_ifc = [b[1] / b[0] for b in batches]
        print(f"  conversion: {len(batches)} batch(es), {ifcs} IFC(s); worker time per IFC mean {statistics.mean(per_ifc):.0f} s, "
              f"max {max(per_ifc):.0f} s; BIMFileToGeodatabase {sum(b[2] for b in batches) / ifcs:.0f} s per IFC")
    for title, status, deps, secs in PUBLISHED.findall(text):
        print(f"  published {title}: {status}, {deps} dependent(s), {secs} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logs-dir", type=Path, required=True)
    parser.add_argument("--last", type=int, default=3)
    args = parser.parse_args()
    files = sorted(args.logs_dir.glob("run_metrics_*.json"), key=lambda p: p.stat().st_mtime)[-args.last:]
    if not files:
        print(f"no run_metrics_*.json in {args.logs_dir}")
        return 1
    for f in files:
        summarise(f)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
