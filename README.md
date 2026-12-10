<p align="center"><img src="docs/images/banner.svg" alt="ifc-agol-pipeline: IFC models to live 3D scene layers on ArcGIS Online" width="100%"></p>

# IFC → ArcGIS Online 3D pipeline

Turns a folder of IFC models (hundreds or thousands of them, updated every day by different design
teams) into **3D Object Scene Layers on ArcGIS Online**, and keeps them current without anybody
touching ArcGIS Pro:

- only the IFCs that changed are reconverted; only the groups that changed are rebuilt and republished;
- geometry and attributes are reduced before packaging (empty categories, unwanted elements via SQL
  rules, tiny parts, hundreds of IFC property columns);
- publishing is **blue/green**: the new layer goes live and every Web Map / Web Scene that used the old
  one is re-pointed in the same step; on any error the old layer stays and the links are rolled back;
- unattended runs check their own prerequisites, retry what is transient and e-mail a diagnosis when
  they cannot fix something.

It runs nightly in production on a large infrastructure project (~1,900 IFCs, 81 GB, ~40 published
scene layers). Everything project-specific (paths, file-naming convention, grouping,
attribute rules, AGOL folder and titles, recipients) is configuration.

![IFC to SLPK pipeline overview](docs/diagrams/ifc_to_slpk_pipeline_overview.svg)

## Requirements

- Windows with **ArcGIS Pro 3.x** (Standard or Advanced licence; uses `arcpy` and the `arcgis` API that ship with it)
- an ArcGIS Online (or Enterprise) account that can publish hosted scene layers
- the IFC files on a local or network folder

## Quick start

```powershell
git clone <this repository>; cd <repository>
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# 1. two small packages that ArcGIS Pro does not bundle
& $py -m pip install -r requirements.txt --target C:\pipeline\pylibs
$env:PYTHONPATH = "C:\pipeline\pylibs"

# 2. secrets (AGOL_USERNAME, AGOL_PASSWORD, optional SMTP_PASSWORD)
copy .env.example .env; notepad .env

# 3. settings: two paths are enough to start; adapt naming/grouping later
copy src\config\settings.example.yaml src\config\settings.yaml; notepad src\config\settings.yaml

# 4. try it without touching ArcGIS Online, then for real
& $py main_ifc_to_slpk.py --run-mode process-only
& $py main_ifc_to_slpk.py --run-mode full
```

| Run mode | What it does |
|---|---|
| `full` | scan → convert changed IFCs → build scene layer packages → publish → verify |
| `process-only` | convert/refresh the IFC caches only |
| `build-only` | rebuild the `.slpk` packages from the caches |
| `build-and-publish` | rebuild and publish |
| `publish-only` | publish the staged packages (honours the publish policy) |

For unattended runs use the wrapper from Windows Task Scheduler; it adds preflight checks, automatic
remedies, one retry and failure e-mails ([docs/operations.md](docs/operations.md)):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\scheduler\run_pipeline.ps1 -SettingsFile D:\pipeline\settings.yaml
```

## Adapting it to your project

| You need to... | Setting |
|---|---|
| your naming convention, your grouping (per discipline, per building, per folder, per file) | `naming` (regex with named groups or token positions) + `naming.group_template` |
| remove elements you never want to publish | denylist SQL rules per discipline/designer |
| keep your classification attributes | `processing.coded_field_pattern`, `simplification.preserve_fields` |
| your coordinate system | `processing.target_wkid`, `processing.prj_content` |
| your portal, folder, titles, sharing | `publishing.agol` |
| reject or report badly named files | `naming.allowed`, `naming.skip_invalid` |
| add new layers to your web scenes (inside their discipline group), keep a public scene non-queryable | `publishing.agol.link_new_layers_to`, `scenes_without_popups` |
| read a curated selection (JSON manifest) and carry its fields (e.g. design / as-built) onto the layers | `selection`, `selection.attribute_fields` |

See [docs/configuration.md](docs/configuration.md); every option is in
[`settings.example.yaml`](src/config/settings.example.yaml). The loader rejects unknown keys, so typos
fail at start-up instead of being silently ignored.

## How it works

1. **scan**: list the IFCs (folder walk or a JSON manifest), hash them (MD5 cached by mtime), derive each one's group from its file name.
2. **process**: changed IFCs of the same group are converted together, one subprocess per batch (`arcpy` is not thread-safe): one `BIMFileToGeodatabase` call, then one post-processing pass (denylist, `FileName` stamp from `DocName`, attribute pruning, geometry repair, small parts). A failed batch is retried IFC by IFC; a failure never removes the previous version of an IFC.
3. **assemble**: a group's version is the hash of its members' hashes; rebuild only what changed.
4. **build**: merge the group incrementally (rows keyed on `FileName`) and create the `.slpk`.
5. **publish**: upload, publish a staging layer, clone metadata/sharing, swap references in dependent web maps/scenes, retire the old layer; new layers go into their discipline group in your web scenes.
6. **verify + notify**: folder contents, orphan layers, stale links, scene layout; status table; summary e-mail. Merges verify their row counts and conversions their extent, so a run never publishes an incomplete or misplaced layer silently.

State lives in a SQLite ledger, so every run mode is idempotent and a failed run resumes where it
stopped. Details: [docs/architecture.md](docs/architecture.md).

## Performance

Measured on the production data (details and method in [docs/performance_plan.md](docs/performance_plan.md)):

| | before | after |
|---|---|---|
| worker time per IFC (7 real IFCs, 0.5–173 MB) | 331 s, ~140 geoprocessing calls | **60 s**, 22 calls for all 7 |
| of which post-processing | 160 s | 9 s |
| `BIMFileToGeodatabase`, 7 IFCs | 1,174 s (7 calls) | **334 s** (1 call) |
| AGOL verification after publishing (40 layers) | 733–821 s | **19 s** |
| verification when nothing was published | ~13 min | skipped |

Same output: identical rows per IFC and no lost column; the only difference is the redundant
`DocName` column, removed on purpose.

Two fixed costs dominated, neither of them geometry: every create/delete of a FileGDB object
(≈ 1.5–3 s under antivirus scanning) and ~145 s of overhead per `BIMFileToGeodatabase` call, whatever
the file size. Batching the calls, reading row counts from the FileGDB headers with GDAL, not deleting
the ~55 empty IFC categories of every model, and converting several IFCs per call are where the time
came back. [docs/lessons_learned.md](docs/lessons_learned.md) tells the whole story.

## Repository layout

```
main_ifc_to_slpk.py      CLI entry point
src/config/              settings loader, settings.example.yaml, denylist_rules.example.yaml
src/etl/ifc_to_slpk/     stages: inventory, naming, worker, optimizer, denylist, group/slpk builders, state store, orchestrator
src/utils/               AGOL publisher, web-item index, verifier, telemetry, e-mail, logging
scripts/                 admin.py (operator CLI), scheduler wrapper + alerts, perf tooling
tests/                   pytest suite that runs without ArcGIS (arcpy/arcgis are stubbed)
docs/                    architecture, configuration, operations, performance, lessons learned
```

## Development

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest           # ~1 s, no ArcGIS needed
ruff check .
```

CI runs the same on every push. Contributor notes (human or AI) are in [CLAUDE.md](CLAUDE.md) and
[CONTRIBUTING.md](CONTRIBUTING.md); please follow the [code of conduct](CODE_OF_CONDUCT.md).

## Sponsor

**[BIMfrost](https://bimfrost.no)**: the live digital twin of your construction site. Models, drone
surveys, laser scans, documents and site records in one browser, turned into progress, quantities and
checks anyone on the project can open. If you would rather not run a pipeline like this one yourself,
[have a look](https://bimfrost.no).

## Licence

[MIT](LICENSE).
