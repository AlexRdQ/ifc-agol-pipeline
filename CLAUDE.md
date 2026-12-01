# Guide for AI assistants and new contributors

## What this repo is
An incremental **IFC -> FileGDB -> 3D Object Scene Layer -> ArcGIS Online** pipeline built on ArcGIS
Pro (`main_ifc_to_slpk.py` -> `src/etl/ifc_to_slpk/pipeline.py`). Everything project-specific is
configuration (`src/config/settings.example.yaml`).

Read `docs/architecture.md` before changing pipeline logic and `docs/performance_plan.md` before
working on performance.

## Layout
- `main_ifc_to_slpk.py`: CLI (`--run-mode full|process-only|build-only|build-and-publish|publish-only`, `--fresh-start`).
- `src/config/`: `config.py` (strict typed loader), `settings.example.yaml`, `denylist_rules.example.yaml`.
- `src/etl/ifc_to_slpk/`: `inventory` (scan/hash), `naming` (file name -> group), `worker` (subprocess converting
  a batch of IFCs of one group), `optimizer` (batched post-processing), `denylist`, `group_builder`,
  `slpk_builder`, `state_store` (SQLite), `pipeline` (orchestrator), `report` (summary e-mail).
- `src/utils/`: `agol_publisher` (blue/green publish), `agol_index` (run-wide web map/scene index),
  `agol_verifier`, `telemetry`, `emailer`, `logger`, `hashing`.
- `scripts/`: `admin.py` (operator CLI), `scheduler/` (wrapper with preflight, retry and alerts), `perf/`.
- `tests/`: pytest suite that runs **without ArcGIS** (arcpy/arcgis stubbed in `tests/conftest.py`).

## Commands
```bash
# tests and lint (any Python >= 3.11 with requirements-dev.txt; no arcpy needed)
python -m pytest
ruff check .

# run the pipeline (ArcGIS Pro python, repository root)
"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" main_ifc_to_slpk.py --run-mode full

# benchmark the worker of a checkout on the same IFCs (optionally batched)
python scripts/perf/bench_worker.py --src <checkout>/src --out D:/bench/x --batch 8 a.ifc b.ifc
```

## Rules of the road
- `arcpy` only inside worker subprocesses, builder processes and the orchestrator; never from threads.
- Every geoprocessing call costs seconds, and `BIMFileToGeodatabase` ~145 s per call whatever the input:
  batch (one `Delete`, `AddFields`, `CalculateFields`, `Append`/`Merge`, one conversion per batch) and
  prove the gain with `bench_worker.py`.
- Never destroy the last good artefact before its replacement exists (caches get a new path per content,
  SLPKs are written to `.partial` first, the old AGOL layer is deleted last).
- No project-specific values in code: add a setting (with a default and an entry in `settings.example.yaml`).
  The loader rejects unknown keys; obsolete keys go in `_DEPRECATED_OPTIONS`.
- Secrets only in `.env` (`AGOL_USERNAME`, `AGOL_PASSWORD`, `SMTP_PASSWORD`, `PIPELINE_TELEMETRY_DSN`).
- Settings file: `PIPELINE_SETTINGS=<path>`.
- Run modes must stay idempotent: all decisions come from `working_root/state/pipeline_state.db`.
- Never switch branches in a checkout that a scheduled run uses: worker subprocesses import the code
  from disk on every spawn. Use `git worktree`.
- Entry points call `utils.logger.setup_logging()`; modules use `get_logger(__name__)`.
- Docs are in English; update `docs/operations.md` for anything an operator must know and `CHANGELOG.md`.
