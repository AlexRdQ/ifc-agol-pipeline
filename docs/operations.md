# Operations guide

## Running by hand

Run from the repository root with ArcGIS Pro's interpreter. `python-dotenv` and `pyyaml` are not part
of that environment: install them once into a folder and put it on `PYTHONPATH`
(`pip install -r requirements.txt --target D:\pipeline\pylibs`; the scheduler wrapper takes it as
`-ExtraPythonPath`).

| Run mode | Stages | Typical use |
|---|---|---|
| `full` | scan → process → assemble → build → publish → verify | scheduled run |
| `process-only` | scan → process → assemble | refresh IFC caches without touching AGOL |
| `build-only` | scan → assemble → build | rebuild packages from existing caches |
| `build-and-publish` | scan → assemble → build → publish → verify | republish after a config change |
| `publish-only` | scan → assemble → publish → verify | retry failed publications |

```powershell
python main_ifc_to_slpk.py --run-mode full [--log-level DEBUG] [--fresh-start]
```

`--fresh-start` deletes caches, group GDBs, staged packages, the state DB, the exclude list and the
SQLite metrics (not the hash cache), so every IFC is converted again. Use it only when the processing
logic changed for every IFC.

## Scheduling (unattended runs)

Point Windows Task Scheduler at `scripts\scheduler\run_pipeline.ps1`, "run whether the user is logged on
or not" (an interactive-only task silently stops running after the next reboot):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File D:\pipeline\repo\scripts\scheduler\run_pipeline.ps1 `
    -SettingsFile D:\pipeline\settings.yaml -ExtraPythonPath D:\pipeline\pylibs
```

The wrapper never fails silently. Before starting the pipeline it checks, and fixes when it can:

| Check | Automatic remedy | If it cannot be fixed |
|---|---|---|
| maintenance lock `<working_root>\maintenance.lock` | exit 0 (planned maintenance) | |
| another run still active | skip | alert if it has run longer than `-StuckRunHours` (30 h) |
| ArcGIS Pro Python | located from the ArcGIS Pro install (registry) | alert |
| free disk space (`-MinFreeGB`, 20) | purge temp files older than 3 days | alert below 5 GB |
| Python packages + settings (real loader) | | alert with the exact error (e.g. a typo in a key) |
| input folder / manifest reachable | retry 10 × 30 s (network after a reboot) | alert with the `cmdkey` command to re-store the credential |
| ArcGIS licence (`arcpy.ProductInfo()`) | retry 3 × 2 min | alert: re-authorise / sign in to ArcGIS Pro |
| ArcGIS Online reachable | retry 5 × 1 min | alert |

Then it runs the pipeline. A failure is retried once after 5 minutes unless it is clearly permanent
(licence, missing package, rejected credentials, disk full). If it still fails, operators receive an
e-mail with the probable cause, what to do and the logs attached. A run that succeeded only after a
remedy or a retry, or whose previous success is older than `-StaleSuccessDays` (3), also sends a
short "OK with notes" e-mail, which surfaces outages that would otherwise go unnoticed.

Alerts are sent by `scripts\scheduler\notify.py` (no arcpy import, so it works when ArcGIS is the
problem). If even that fails, a .NET SMTP fallback is tried, and as a last resort the message is left
as `ALERT_UNSENT_<timestamp>.txt` next to the wrapper logs.

Useful switches: `-PreflightOnly` (checks and remedies, no run: use it after fixing a reported
problem), `-NoEmail` (log alerts instead of sending them), `-FreshStart`, `-RunMode`.

Do not switch branches or edit files in the checkout the scheduler uses while a run is active:
worker subprocesses import the code from disk every time they start. Use `git worktree`.

## What a run produces

| Artefact | Location |
|---|---|
| Wrapper transcript, Python output, alerts | `<working_root>\logs\scheduler\<mode>_<timestamp>.log`, `.python.log`, `alert_*.txt` (90 days) |
| Last successful run | `<working_root>\state\last_success.txt` |
| Run log | `logs_root\ifc_to_slpk_<run_id>.log` (30 most recent kept; attached to the summary e-mail) |
| Run metrics | `logs_root\run_metrics_<run_id>.json` (every stage's metrics and duration) |
| Stage metrics, per-IFC step averages (`avg_convert_s`, ...) | `telemetry.metrics_store` (SQLite) or Postgres `gis_telemetry.*` |
| State | `working_root\state\pipeline_state.db`, `hash_cache.json` |
| IFC caches | `cache_root\<group>\<stem>_<hash>.gdb`, or `batch_<hash>.gdb` for several IFCs, + `.layers.json` (classes to merge, IFCs inside) |
| Merged groups | `group_workspace\<group>.gdb` |
| Scene layer packages | `staging_root\<prefix><group>.slpk` |
| Summary e-mail | KPIs, stage durations, published layers with links, failures |

Operator commands (same settings and `.env` as the pipeline):

```powershell
python scripts\admin.py status                 # groups, members, last build/publish, failed IFCs
python scripts\admin.py retry GROUP            # publish a group again on the next run
python scripts\admin.py retry --failed-ifcs    # convert parked IFCs again on the next run
python scripts\admin.py publish GROUP          # publish a staged package now
python scripts\admin.py verify                 # missing / duplicated / unused layers, stale links
python scripts\admin.py consolidate --apply    # remove duplicate layers (web maps re-pointed first)
python scripts\admin.py share --apply          # apply publishing.agol.share_* to every layer
python scripts\admin.py fields                 # attribute columns present in the caches
python scripts\admin.py link --apply           # add layers no web scene uses next to their discipline
python scripts\perf\analyze_run_logs.py --logs-dir D:\ifc_pipeline\logs --last 3
```

## Troubleshooting

| Symptom | Cause / action |
|---|---|
| Alert "input not reachable" | the stored credential for the share expired or changed: run `cmdkey /add:<server> /user:<DOMAIN\user> /pass` **as the task user**, then `run_pipeline.ps1 -PreflightOnly`. |
| Alert "ArcGIS Pro licence not available" | open ArcGIS Pro as the task user. Named User: sign in and tick *Sign me in automatically*. Single Use: re-authorise; check the expiry date (term licences expire silently). |
| Alert "Python dependencies or settings broken" | the alert contains the exact error: a missing package (`pip install --target`) or an invalid settings key. |
| `ConfigError: Unknown option(s) in 'processing': ...` | typo or an option from a newer/older version; the message lists the valid keys. |
| `FileNotFoundError: filters.denylist_rules_file ...` | the configured rules file is missing. Create it or set the option to `null`. Running without it would publish unfiltered models. |
| IFC keeps failing | a failed batch is retried IFC by IFC; an IFC failing `retry_limit + 1` times is parked in the exclude file with its hash and retried when the file changes (`admin.py retry --failed-ifcs` retries now). Meanwhile the layer keeps the previous version of that IFC. |
| E-mail lists "IFCs with elements outside the project area" | the IFC's georeference is wrong (local coordinates or another CRS); its elements outside `processing.expected_extent` are not published. Ask the author to fix the model; the next version is converted automatically. |
| Publish failed for a group | the previous layer stays live and dependents are rolled back; the next run publishes it again (`admin.py publish <group>` does it now). |
| Duplicate layers / orphans in the verification | `admin.py verify`, then `admin.py consolidate --apply` (every publish also removes older same-titled layers). An orphan is a layer no web map/scene uses. |
| No summary e-mail | `notifications.sender_password_env` must name a variable present in `.env`; test with `python scripts\scheduler\notify.py --subject test --body test --dry-run`. |
| Machine found frozen, runs missing | not a pipeline problem: check the System log for Kernel-Power 41. The "OK with notes" e-mail of the next run reports how long ago the previous success was. |

## Secrets

Credentials are read from `.env` at the repository root: `AGOL_USERNAME`, `AGOL_PASSWORD`,
`SMTP_PASSWORD`, optional `PIPELINE_TELEMETRY_DSN`. Never put them in the settings file.
