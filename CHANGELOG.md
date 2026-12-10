# Changelog

## 4.1.2 (2026-12)

### Fixed
- Rows from a shared batch cache (an IFC of the batch was reconverted elsewhere) lost their `FileName` in
  full group rebuilds: `Merge` does not apply field mappings to filtered layer inputs. Those layers are now
  copied to temporary feature classes first, and every build fails if a row has no `FileName` (5,740
  rows in 3 production groups had no IFC, hence no manifest attributes and no incremental updates).
- Temporary layer names could collide when a reused build process built a second group.
- A badly georeferenced IFC converted together with good ones passed the extent check (the batch
  overlapped the project area) and was published far away. Rows outside `processing.expected_extent`
  are now dropped per IFC and listed in the run e-mail; only a batch lying entirely outside still fails.
- Incremental group updates now recalculate the stored extent: deleted rows kept enlarging it, so
  "zoom to layer" could land far from the project.

## 4.1.1 (2026-12)

### Fixed
- With `selection.attribute_fields` set, every group build failed (`ERROR 000539: NameError: name 'null'
  is not defined`): the CalculateFields code block was written as JSON instead of a Python literal.

## 4.1.0 (2026-12) — data integrity and web scenes

Found while checking a production bridge model that looked incomplete; each fix has a regression test.

### Added
- `selection.attribute_fields`: manifest values (e.g. design / as-built lifecycle, approval references)
  become layer attributes; a change in them republishes the group. `selection.max_removed_fraction` refuses
  a run that would remove too many IFCs at once; an unreadable or empty manifest stops the run instead of
  retiring every layer. The manifest path honours `selection.host_map`.
- Web scene layout: a new layer goes into its discipline's group (created if missing); pipeline layers
  are kept in alphabetical order; layers outside their siblings' group are reported in the run e-mail
  (`admin.py tidy [--apply]`).
- `naming.allowed` / `naming.skip_invalid`: IFCs whose names break the convention are listed in the run
  e-mail and, optionally, left out (their stray groups empty out and their layers are retired).
- `publishing.agol.scenes_without_popups`: pipeline layers in the listed scenes (e.g. a public app)
  never open a popup; linked layers copy their sibling's popup settings.
- `processing.solo_above_mb` (50): large IFCs are converted on their own, in parallel; batching only
  helps small files (three 255-383 MB IFCs in one batch ran single-threaded for 2 h).
- Issue templates, `SECURITY.md`, Dependabot; GitHub Actions on v7.

### Fixed
- Two publish threads re-pointing the same web scene overwrote each other's change (lost update);
  scene read-modify-writes are now serialised.
- Merge silently dropped rows whose attribute did not fit the first source's field type (a whole
  bridge girder); mixed-type fields become text and row counts are verified.
- IFCs read from folders without `esri_CAD.prj` (every manifest folder) were converted unprojected and
  published thousands of km away (283 of 1,570 in production). Each batch is now converted from a local
  copy with the .prj beside it; `processing.expected_extent` fails conversions that land elsewhere.
- A group was not rebuilt when one of its IFCs was reconverted without a file change.

## 4.0.0 (2026-12) — reusable, faster, self-monitoring

### Breaking / migration
- `src/config/settings.yaml` and `denylist_rules.yaml` are no longer in the repository: copy the
  `*.example.yaml` files, or keep the real file elsewhere and set `PIPELINE_SETTINGS` (the wrapper's
  `-SettingsFile`). Secrets only in `.env` (`SMTP_PASSWORD` instead of `sender_password`).
- The settings loader is strict: unknown sections/keys raise `ConfigError`. Options that were never
  used are ignored with a `DeprecationWarning` (`max_queue_size`, `allow_overrides`, `group_by_tokens`,
  `chunking_strategy`, `chunk_size_mb`, `enable_multipatch_simplification`, `multipatch_tolerance`,
  `truncate_z_precision`, `backup_folder`, `create_backups`, `max_backups_per_item`, `popup_hidden_fields`,
  `compare_by`, `keep_local_staging`, `allow_new_item_on_replace_failure`, `store_*_stats`, `inline_charts`).
- A configured but missing denylist file is an error (it used to be logged and skipped).
- `notifications.recipients` has no default; enabling notifications without recipients is an error.
- Denylist rules apply to exactly the discipline/designers they list. The old loader also applied any
  condition listed for two or more designers to every designer of that discipline; list it explicitly
  where you relied on that.
- `scripts/agol/*`, `scripts/state/*`, `scripts/diagnostics/*` are replaced by `scripts/admin.py`; the
  2D-plan tool (`gdb2plan_agol.py`, `src/etl/gdb_to_plan`) left the repository.
- Wrapper: `-Schedule` removed (the weekly re-upload checklist is gone).

### Added
- `publishing.agol.link_new_layers_to`: new layers are added to the listed web scenes next to their
  discipline; `admin.py link` does the same for layers no web scene uses. A stored layer whose title
  differs from the group's is never overwritten (a fuzzy match once replaced another group's layer).
- **Batched conversion**: IFCs of one group go through `BIMFileToGeodatabase` together
  (`processing.ifcs_per_conversion`, `max_batch_mb`) and are post-processed once; rows are stamped with
  `FileName` from `DocName`. 7 IFCs: 423 s in one worker instead of 7 x 199 s.
- `processing.worker_timeout_minutes`; a failed batch is retried IFC by IFC.
- `scripts/admin.py`: status, retry, publish, verify, consolidate, share, fields (GDAL).
- `logs/run_metrics_<run>.json` after every run; `report.py` builds text and HTML from the same data.
- `naming` section: file-naming convention as data (regex with named groups or token positions,
  compound disciplines, `group_template` with any token, `{stem}`, `{parent}`).
- `processing.coded_field_pattern`, `notifications.contact_email` / `signature`,
  `publishing.agol.status_table_title`, `filters.physically_delete_excluded`.
- Scheduler wrapper: preflight with automatic remedies (interpreter discovery, temp purge, retries for
  share/licence/portal), one retry of a failed run, failure and "OK with notes" e-mails
  (`scripts/scheduler/notify.py`, SMTP fallback, `ALERT_UNSENT_*.txt`), stale-success detection,
  stuck-run detection, `-PreflightOnly`, `-NoEmail`, `-SettingsFile`.
- Worker returns per-step timings; the orchestrator logs per-IFC averages and stores `avg_<step>_s` metrics.
- `utils/agol_index.py`: run-wide index of web maps/scenes.
- `scripts/perf/bench_worker.py`: compare the worker of two checkouts on the same IFCs.
- CI (GitHub Actions: ruff + pytest on Linux without ArcGIS), MIT licence, CONTRIBUTING, lessons learned.

### Changed (performance)
- Worker post-processing batched: row counts from FileGDB headers via GDAL, empty/filtered feature
  classes listed in `<cache>.gdb.layers.json` instead of deleted, one combined denylist selection per
  class, one `DeleteField`, one `AddFields` + one `CalculateFields`.
- Group build: one `Merge` for new groups; one `DeleteFeatures` + one `Append` keyed on `FileName` for
  updates (was five calls per source); largest IFCs and groups are scheduled first.
- Publishing finds dependent web maps/scenes from the run-wide index (was: download every web item for
  every group; silently capped at 200 items).
- Verification uses one raw org search and the index (no per-item `content.get`), and is skipped when
  the run mode does not publish.
- The publish worker cap of 3 is now just the default of `publishing.max_publish_workers`.

### Fixed
- A failed conversion deleted the IFC's previous cache, so the IFC vanished from its layer; caches are
  now written to a new path per content and the old one is kept until the new one succeeds.
- Replaced and removed caches are deleted (they used to accumulate).
- `build-only` followed by `publish-only` never published (publication now follows the state:
  built after last published, or retry flag); a missing staged SLPK triggers a rebuild.
- Thumbnails were never copied to the new layer (`download_thumbnail(save_path=)` raised and was
  swallowed); sharing used `sharing.update`, which arcgis 2.x does not have.
- The publisher could delete the old layer without having found its dependents when the web index
  failed; it now refuses the swap.
- The wrapper turned a successful run into exit code 1 when `last_success.txt` was briefly locked.
- `--fresh-start` deleted `hash_cache.json` (12 min of MD5 over the share for nothing).
- `publishing.agol.share_everyone`, `share_org`, `share_groups` and `delete_slpk_after_publish` were never
  read from the settings file.
- `DocName` survived attribute pruning (failed rename to `FileName`, ~1,600 warnings per run).
- Group merges kept only the columns of the first IFC of each group; columns are now the union.
- Denylist conditions on fields missing from a feature class no longer fail (`ERROR 160144`).
- The last file-name token kept the `.ifc` extension (`STR.ifc`).

### Removed
- ~8,900 lines: one-off AGOL repair scripts, the 2D-plan tool, `worker_entry.py`, `filesystem.py`,
  duplicate SMTP code, dead publisher paths (bulk publish, job managers, adapters).
- `scripts/legacy`, `scripts/experiments`, AGOL probe scripts with hard-coded titles, `bench_one_ifc.py`.

## 3.3.0 (2026-09) — repository reorganisation

- Scripts grouped under `scripts/`; one scheduler wrapper; docs consolidated; secrets moved to `.env`;
  pytest suite that runs without ArcGIS; fixed the default denylist path (filtering was silently off).
