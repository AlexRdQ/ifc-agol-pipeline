# Architecture

## Goals
- Process thousands of IFC exports incrementally: only changed files are reconverted, only changed
  groups are rebuilt and republished.
- Groups (by discipline/designer, building, folder... see `naming.group_template`) are the unit of
  publication: one 3D Object Scene Layer each.
- Reduce geometry and attributes before packaging.
- Publish without downtime (blue/green) and keep every Web Map / Web Scene linked.
- Never lose data on failure; be observable (stage metrics, run log, summary e-mail).

## Data flow

```
IFCs ──scan──▶ descriptors (hash, group) ──plan──▶ changed IFCs ──batches of one group──▶ worker subprocesses
                                                                                              │
                                cache/<group>/<stem|batch>_<hash>.gdb (converted, filtered, stamped with FileName)
                                                                                              │
             assemble (group version = hash of member hashes) ──▶ groups/<group>.gdb ──build──▶ staging/<title>.slpk
                                                                                              │
                                              publish (blue/green) ──▶ Scene Layer + re-pointed Web Maps/Scenes
```

![Overview](diagrams/ifc_to_slpk_pipeline_overview.svg)

## Components

| Module | Responsibility |
|---|---|
| `main_ifc_to_slpk.py` | CLI: run mode → stages, run id, logging. |
| `config/config.py` | Strict typed settings (`PIPELINE_SETTINGS`; unknown keys are errors); secrets from `.env`. |
| `etl/ifc_to_slpk/inventory.py` | Folder walk or JSON selection manifest, name filters, MD5 with an mtime cache, persistent exclude list. |
| `etl/ifc_to_slpk/naming.py` | File name → tokens → group id (regex or token positions, `group_template`). |
| `etl/ifc_to_slpk/worker.py` | Subprocess: `BIMFileToGeodatabase` of a batch of IFCs into one cache GDB, then `optimizer.post_process`. |
| `etl/ifc_to_slpk/optimizer.py` | Batched post-processing: feature-class selection (GDAL row counts, `<gdb>.layers.json`), denylist, `FileName` + run stamp, attribute pruning, `RepairGeometry`, small parts. |
| `etl/ifc_to_slpk/denylist.py` | YAML rules → SQL conditions per discipline/designer and the fields they reference. |
| `etl/ifc_to_slpk/group_builder.py` | `groups/<group>.gdb/Merged_<group>`: one `Merge`, or one `DeleteFeatures` + one `Append` per update. |
| `etl/ifc_to_slpk/slpk_builder.py` | `Create3DObjectSceneLayerPackage` into a `.partial` file, then swapped in. |
| `etl/ifc_to_slpk/state_store.py` | SQLite ledger: `ifc_state`, `group_state`, `publication_log`. |
| `etl/ifc_to_slpk/pipeline.py` | Orchestrator: stages, worker scheduling, rebuild/publish decisions. |
| `etl/ifc_to_slpk/report.py` | Run summary (subject, text, HTML) from the stage metrics. |
| `utils/agol_publisher.py` | Blue/green publish, dependents and rewiring, duplicates, sharing, IFC status table. |
| `utils/agol_index.py` | Run-wide index of web maps/scenes (each JSON downloaded once). |
| `utils/agol_verifier.py` | Folder verification: missing/duplicate/extra layers, orphans, stale links. |
| `utils/telemetry.py`, `emailer.py`, `logger.py` | Stage metrics (SQLite/Postgres), SMTP, run-scoped log file. |
| `scripts/admin.py` | Operator CLI: status, retry, publish, verify, consolidate, share, fields. |
| `scripts/scheduler/` | Task Scheduler wrapper (preflight, remedies, retry, alerts) and `notify.py`. |

## Stages

### scan
Descriptors for every IFC (folder walk of `input_ifc_root`, or the selection manifest), skipping
`filters.exclude_name_patterns`; MD5 is recomputed only when the mtime (or the manifest's digest)
changed. IFCs that left the source are removed from state, their caches deleted, and their rows
scheduled for removal from their group.

### plan-jobs
An IFC is converted when it has no state, its hash changed or its last attempt failed. IFCs in the
persistent exclude list are skipped while their hash is unchanged.

### process-ifcs
`BIMFileToGeodatabase` costs ~145 s per call whatever the IFC size, and accepts several files. Changed
IFCs are therefore packed into **batches of the same group** (`processing.ifcs_per_conversion`,
`max_batch_mb`, never two files with the same stem), heaviest first, and each batch runs in its own
subprocess (`python -m etl.ifc_to_slpk.worker`; arcpy is not thread-safe). `processing.max_workers`
batches run at a time; a new one starts as soon as a worker is free.

Worker steps:
1. create `cache/<group>/<stem>_<hash>.gdb` (or `batch_<hash>.gdb`): a new path per content, so a failed
   conversion never touches the last good cache;
2. `BIMFileToGeodatabase(all IFCs of the batch)`: one feature class per IFC category (~57, most empty),
   the source of each row in `DocName`;
3. select feature classes: GDAL row counts; empty and white/blacklisted classes are listed as excluded
   in `<gdb>.layers.json` instead of deleted (deleting costs ~1.4 s each);
4. denylist: the group's conditions in one selection + `DeleteFeatures` per class (conditions on fields
   a class lacks are skipped);
5. one `AddFields` + one `CalculateFields`: `FileName` (looked up from `DocName`), run id, type, time;
   any row that matches no IFC of the batch fails the batch;
6. one `DeleteField` per class: keep identifiers, `Color`, preserved fields and coded classification fields;
7. `RepairGeometry`, then delete parts below `drop_small_parts_threshold`.

Failures: a failed batch is retried IFC by IFC; a single IFC is retried `retry_limit` times, then parked
in the exclude list with its hash. Its state keeps the previous cache and hash, so the published layer
keeps the previous version of that IFC. Caches replaced by a successful conversion are deleted.

### assemble
Per group, `version_hash = md5(sorted member hashes)`. A group is rebuilt when the hash changed, an
IFC was removed, or its staged SLPK is missing.

### build-slpk
`ProcessPoolExecutor(processing.max_build_workers)`, biggest groups first. A new group is one `Merge` of
the members' cache classes (union of columns). An update is one `DeleteFeatures` on
`FileName IN (changed, removed)`, one `AddFields` for new columns and one `Append` of the changed
IFCs' classes. Caches that also hold IFCs reconverted elsewhere are read through a `FileName IN (...)`
layer. Then `Create3DObjectSceneLayerPackage`.

### publish
`hash-changed` (default) publishes the groups built after their last publication or flagged for retry;
`always` / `never` do what they say. `AGOLPublisher.publish_slpk`:
1. resolve the target folder (REST, created if missing) and the current layer (stored id, else same title);
2. upload the package (unique file name = service name) and publish a new scene layer; wait until ready;
3. copy title, snippet, description, tags, thumbnail and sharing from the current layer (new layers get
   `publishing.agol.share_*`);
4. find dependents (`related_items` + the run-wide web index) and swap ids/URLs in each, re-reading each
   item right before writing it;
5. delete the old layer and its package, then any older layer with the same title in the folder.

Any error before step 5 restores the dependents, deletes the new items and flags the group for retry;
the old layer stays live. If the dependents cannot be determined the swap is refused.

### verify and notify
Only when publishing is enabled: one org-wide search of scene items and one web-item index give missing /
duplicate / extra titles, orphans and stale links. The IFC status table (`status_table_title`) is
refreshed; layers of groups left without IFCs are deleted unless something still uses them. The
summary e-mail and `logs/run_metrics_<run>.json` carry every stage's metrics.

## State and idempotency

| Store | Content |
|---|---|
| `state/pipeline_state.db` | `ifc_state` (hash, cache GDB, status), `group_state` (version, SLPK, AGOL item, retry flag, last built/published), `publication_log` |
| `state/hash_cache.json` | `path → {mtime, hash}` (kept by `--fresh-start`) |
| `filters.persistent_exclude_file` | `name|hash|timestamp` of IFCs that keep failing |
| `cache/`, `groups/`, `staging/` | artefacts keyed by content / group |

Every stage decides from this state, so any run mode can be repeated and a failed run resumes.

## Concurrency model

| Stage | Mechanism | arcpy |
|---|---|---|
| process-ifcs | threads launching one subprocess per batch | in subprocesses |
| build-slpk | `ProcessPoolExecutor` | in pool processes |
| publish | `ThreadPoolExecutor` (`publishing.max_publish_workers`) | none (REST) |

All processes append to the same run log; every line carries the run id and mode.

## Known limitations
- `BIMFileToGeodatabase` is still most of the conversion time; batching amortises its fixed cost,
  antivirus exclusions for the working folder and ArcGIS Pro's temp folders help with the rest.
- In selection-manifest mode the IFCs live outside `input_ifc_root`, so the `.prj` written there does
  not sit next to them; rely on georeferenced IFCs or `target_wkid`.
