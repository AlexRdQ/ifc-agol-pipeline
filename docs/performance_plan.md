# Performance and reliability plan — IFC to SLPK pipeline

Measured on 2026-09-02 on the production host (AMD Ryzen 9 3900XT 12C/24T, 64 GB RAM,
NVMe, 2.5 GbE, ArcGIS Pro 3.7, Trend Micro Apex One) from three real runs plus an instrumented
single-IFC benchmark (since replaced by `scripts/perf/bench_worker.py`). Re-run `scripts/perf/analyze_run_logs.py`
after every change to keep this document honest.

## 1. Where the time goes

| Stage | Measured | Run / context |
|---|---|---|
| scan | 12 min cold, 3 s warm | 1575 IFCs (81 GB) on the share; cold = MD5 of every file |
| process-ifcs | **19 h 22 min** | 1575 IFCs, 19 workers (2026-08-27, fresh start) |
| assemble | 0.4 s | |
| build-slpk | 28 min | 38 groups, 8 workers (2026-08-29) |
| publish | 63 min | 38 groups, 3 workers (hard-coded cap) |
| verify | 13 min | AGOL folder/link verification only |
| Full run with no IFC change | 1 h 44 min | 2026-08-29 |

### 1.1 The per-IFC cost is fixed, not proportional to data

From the 2026-08-27 log (1574 IFCs):

| | mean | median | p90 |
|---|---|---|---|
| total per IFC | 824 s | 784 s | 921 s |
| conversion (`BIMFileToGeodatabase`) | 411 s | 394 s | 473 s |
| post-processing (optimize + denylist + prune + stamp) | 410 s | 379 s | 442 s |

| IFC size | n | mean total |
|---|---|---|
| < 10 MB | 914 (58 %) | 779 s |
| 10–50 MB | 409 | 832 s |
| 50–200 MB | 183 | 919 s |
| > 200 MB | 68 | 1121 s |

A 50 KB IFC takes 681 s; the fastest IFC of all took 345 s. Throughput was a flat ~82 IFCs/hour for
19 hours, so there is no long tail: every IFC pays roughly 6 min to convert and 6 min to post-process.

### 1.2 The machine is not busy with useful work

Sampled while 19 workers were running: CPU 62 % (46 % user, 27 % kernel), disk 2 %, network idle,
50 GB RAM free. Trend Micro (`tmbmsrv`, `ntrtscan`) consumed the equivalent of ~9 logical CPUs; most
worker processes used less than 0.3 of a core. The workers spend their time waiting on file-system
operations, not computing.

### 1.3 Instrumented single IFC (34 MB, STR/NO, 54 denylist conditions, run under production load)

| Phase | Seconds | Notes |
|---|---|---|
| import arcpy | 9 | per worker subprocess |
| reset GDB | 3 | |
| BIMFileToGeodatabase | 526 | creates **57 feature classes, 55 of them empty** (~300 files) |
| optimize | 329 | see breakdown below |
| denylist | 16 | 54 × (SelectLayerByAttribute + GetCount): in-memory, cheap |
| prune | 35 | one `DeleteField` (37 fields) = one table rewrite |
| stamp | 19 | 3 `AddField` + 3 `CalculateField` |

Post-processing arcpy calls by cumulative time:

| Tool | Calls | Total | Avg |
|---|---|---|---|
| `management.Delete` | 58 | 175 s | 3.0 s |
| `management.GetCount` | 107 | 77 s | 0.7 s |
| `drop_small_features` (UpdateCursor, 6102 rows) | 1 | 51 s | |
| `management.DeleteField` | 1 | 30 s | |
| `management.CalculateField` | 4 | 13 s | 3.2 s |
| `management.AddField` | 4 | 9 s | 2.2 s |
| `management.RepairGeometry` | 1 | 4 s | |
| `ddd.SimplifyMultipatch` | 1 | 0 s | **tool does not exist in Pro 3.7; silently skipped** |

Conclusion: ~250 of the 329 s of `optimize` are spent deleting 55 empty feature classes one call at a
time. Calls that create or delete files in the FileGDB cost 2–3 s each under the antivirus filter;
in-memory selections cost 0.15 s. The conversion itself creates ~300 files per IFC, which is why it
costs ~6 min regardless of size.

## 2. Reliability findings

1. **Denylist silently disabled (fixed).** `DEFAULT_RULES_PATH` pointed one level above `src/`, so every
   worker in the 2026-08-27 run logged "No denylist rules available" (1577 times) and built unfiltered
   caches. Applying the fix required a `--fresh-start`, i.e. 19 hours. The path is fixed and covered by
   `tests/test_denylist.py`; the pipeline should additionally **fail fast** when a configured rules file
   cannot be loaded.
2. **Multipatch simplification never runs.** `arcpy.ddd.SimplifyMultipatch` is not part of ArcGIS Pro 3.7;
   `simplification.enable_multipatch_simplification` is a no-op. Either remove the option or replace it
   with an available tool.
3. **`DocName` survives pruning.** `_SOURCE_FIELD_PATTERN` does not match `FileName`, so `DocName` is
   selected as the "primary" source column, the rename fails ("Cannot rename DocName to FileName",
   ~1600 warnings per run) and a redundant 255-char column reaches the SLPK.
4. **`--fresh-start` deletes `hash_cache.json`** (12 min of MD5 over the share for nothing).
5. **Duplicate consolidation never runs** in publish: `folder id unresolved` is logged for every group.
6. **Verify runs even when publish is disabled** (13 min of AGOL calls in `process-only`/`build-only`).
7. **`build-only` after `process-only` (separate processes) loses `changed_ifcs`** and degrades to
   delete-then-append of every IFC in each group. The current schedule runs `full`, so this is latent.
8. Secrets (SMTP password, Postgres DSN) were committed in `settings.yaml`; they now come from `.env`
   (`SMTP_PASSWORD`, `PIPELINE_TELEMETRY_DSN`). Rotate both and purge history if the repo is shared.

## 3. Plan

### Phase 0 — instrument and run three cheap experiments (1 day)
- Return per-step timings from the worker (`convert`, `optimize`, `denylist`, `prune`, `stamp`) in the
  result payload and record them in telemetry; add a log line before `Create3DObjectSceneLayerPackage`
  to split merge from packaging time.
- Experiments on small IFCs, machine idle: (a) `bench_one_ifc.py` alone vs. under load;
  (b) 12 vs. 19 vs. 24 workers; (c) `BIMFileToGeodatabase` accepts several IFCs per call — 10 files in
  one call vs. 10 calls tells whether the conversion cost is per call or per file.
- Ask IT for Trend Micro exclusions: `paths.working_root`, `%LOCALAPPDATA%\Temp\ArcGISProTemp*`,
  ArcGIS Pro's `python.exe`. Measure before/after with the new telemetry.

### Phase 1 — worker post-processing (2–3 days) · target: 380 s → < 60 s per IFC
- Delete empty and blacklisted feature classes with **one multi-value `Delete`**; test emptiness with a
  `SearchCursor` instead of `GetCount` (110 calls → ~5).
- Reorder: prune fields first, then denylist, then geometry. Every later rewrite moves ~40 fewer columns
  and fewer rows.
- One `AddFields` + one `CalculateFields` for `FileName` and the three pipeline fields (9 calls → 2).
- Drop the `SimplifyMultipatch` branch (or replace it) and the `Delete` + `CopyFeatures` dance.
- `drop_small_features`: use the `SHAPE@AREA`/`SHAPE@` tokens only when needed and skip feature classes
  below a row threshold; 51 s for 6102 rows is Python-side geometry materialisation.
- Fix the source-field pattern so `DocName` is dropped and the warning noise disappears.
- Fail fast when a configured denylist file cannot be loaded.

### Phase 2 — conversion and concurrency (1–2 days, driven by Phase 0)
- Apply antivirus exclusions; pick the worker count that maximises throughput (workers are I/O-latency
  bound, so the optimum is probably not 19 on 12 cores).
- If Phase 0(c) shows a per-call cost, convert the changed IFCs of a group in one call and split by
  `FileName`/`DocName` afterwards.
- Expected: 30–50 % of the conversion half.

### Phase 3 — AGOL (1–2 days) · publish + verify: 76 min → ~30 min
- Build the **reverse index of Web Maps/Web Scenes once per run** (one `get_data()` per web item) and
  reuse it in every publish and in verify; today each publish and each verification re-downloads every
  web item (`_find_dependent_items` is O(groups × web items)).
- Make the publish worker cap configurable (currently `min(3, …)`); the wait is on AGOL's side.
- Skip verification when publish is disabled; drop the per-item `content.get` (search results already
  carry `ownerFolder`).
- Fix folder-id resolution so consolidation runs (or delete the dead path).

### Phase 4 — build (1 day) · 28 min → 12–15 min
- Submit groups largest-first (the four biggest take 11–12 min each and bound the stage).
- One multi-value `Append` per group keyed on `FileName` (already stamped by the worker) instead of
  `CopyFeatures` → `in_memory` → `AddField` → `CalculateField` → `Append` per source (~6300 calls/run).

### Phase 5 — reliability (1–2 days)
- Split the raw conversion cache from the derived (optimised/filtered) cache; version the derived cache
  by rules hash + code version so a denylist change costs post-processing only, never a fresh start.
- Keep `hash_cache.json` across `--fresh-start`; count the raw IFC total during the scan instead of a
  second walk of the share.
- Persist "changed since last build" per IFC so `build-only` stays incremental.

## 4. Expected outcome

| | today | after phases 1–4 |
|---|---|---|
| Full run from scratch | 19.4 h | 6–9 h (Phase 2 is the uncertain part) |
| Weekly run, no IFC changes | 1 h 44 min | ~45 min |
| Rules change | 19 h (fresh start) | post-processing only (Phase 5) |

Phases 1, 3 and 4 are pure code changes with no external dependency; Phase 2 depends on IT.

## 5. Results of the 4.0 changes (measured 2026-11-30)

Six IFCs from production (0.5, 4, 12, 37, 86, 173 MB; STR, ROA, GEO), copied locally, run one after
another through the worker of the previous release (`9f61633`) and of 4.0 with
`scripts/perf/bench_worker.py`, machine otherwise idle:

| | previous | 4.0 |
|---|---|---|
| conversion (`BIMFileToGeodatabase`), mean | 171 s | 168 s (unchanged, as expected) |
| post-processing, mean | 160 s | **31 s** |
| total per IFC, mean | 331 s | **199 s** |
| geoprocessing calls per IFC, mean | 140 | **14** |

Outputs compared class by class: same feature classes, same row counts, same columns except the
redundant `DocName`. New per-step split (37 MB IFC): select classes 6 s (GDAL counts), denylist 4 s,
prune 15 s, stamp 9 s, repair 2 s, small parts 2 s.

AGOL verification (40 layers, org-wide web maps/scenes): 733–821 s in the last four production runs,
**18.6 s** with the run-wide index, identical counts (expected 40, present 39, missing 1, duplicates 1).

Conversion is now ~85 % of the per-IFC time; the remaining levers there are antivirus exclusions and
the worker count (Phase 2).

## 6. Batched conversion (measured 2026-12-01)

`BIMFileToGeodatabase` is ~145 s of fixed cost per call (0.5 MB IFC: 164 s; 173 MB: 198 s) and accepts
several files, writing each row's source to `DocName`. Same seven IFCs, same machine:

| | one call per IFC | one call |
|---|---|---|
| conversion only, 4 IFCs (0.5-12 MB) | 629 s | 182 s |
| conversion only, 7 IFCs (0.5-173 MB) | 1174 s | 334 s |
| worker incl. post-processing, 7 IFCs | 7 x 199 s (4.0, one per IFC) | 423 s = **60 s per IFC** (22 geoprocessing calls in total) |

Output compared per IFC (GDAL, `FileName`): identical row counts and no missing column. The pipeline
now batches IFCs of the same group (`processing.ifcs_per_conversion` = 8, `max_batch_mb` = 400; IFCs of 50 MB or more are converted on
their own, `solo_above_mb`, after three large IFCs batched together ran single-threaded for 2 h).

Expected effect on a full rebuild of ~1,600 IFCs with 19 workers, if the I/O-bound parallelism holds:
roughly 1,600 x 60 s / 19 = ~1.4 h of conversion, against 19 h 22 min in August and ~4.7 h with 4.0's
per-IFC worker. To be confirmed on the next `--fresh-start`.
