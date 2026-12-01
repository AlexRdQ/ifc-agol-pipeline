# scripts/

Operational tools. They run with the ArcGIS Pro interpreter from the repository root, find `src/` on
their own and read the same settings (`PIPELINE_SETTINGS`) and `.env` as the pipeline.

| Script | Purpose |
|---|---|
| `admin.py` | Operator CLI: `status`, `retry`, `publish`, `verify`, `consolidate`, `share`, `fields` (see `--help`). |
| `scheduler/run_pipeline.ps1` | Task Scheduler entry point: preflight with remedies, one retry, alert e-mails. |
| `scheduler/notify.py` | Alert e-mails without arcpy (used by the wrapper). |
| `perf/bench_worker.py` | Same IFCs through the worker of any checkout, optionally batched; one JSON line per call. |
| `perf/analyze_run_logs.py` | Stage, per-IFC and per-group timings from run logs. |

## Scheduler

```powershell
# what Task Scheduler runs
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\scheduler\run_pipeline.ps1 -SettingsFile D:\pipeline\settings.yaml -ExtraPythonPath D:\pipeline\pylibs

# after fixing a reported problem: run every check, not the pipeline
... run_pipeline.ps1 -SettingsFile D:\pipeline\settings.yaml -PreflightOnly
```

Create `<working_root>\maintenance.lock` to make scheduled runs exit immediately.

## Benchmarks

```powershell
# copy a few representative IFCs locally first
python scripts\perf\bench_worker.py --src C:\old\src --out D:\bench\old a.ifc b.ifc > old.jsonl
python scripts\perf\bench_worker.py --src C:\new\src --out D:\bench\new --batch 8 a.ifc b.ifc > new.jsonl
python scripts\perf\analyze_run_logs.py --logs-dir D:\ifc_pipeline\logs
```
