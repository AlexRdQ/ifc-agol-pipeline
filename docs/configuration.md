# Configuration

Everything project-specific lives in one YAML file plus a `.env` with secrets. The code has no
paths, names, e-mail addresses or naming conventions of its own.

## Where the settings file comes from

1. `PIPELINE_SETTINGS=<path>`, if set;
2. otherwise `src/config/settings.yaml` (git-ignored).

Start from [`src/config/settings.example.yaml`](../src/config/settings.example.yaml): every option is
there with its default or a worked example. Keeping the real file **outside** the repository (and
pointing `PIPELINE_SETTINGS` at it) lets you `git pull` without conflicts; the scheduler wrapper does
this with `-SettingsFile`.

The loader is strict on purpose:

- unknown sections or keys raise `ConfigError` listing the valid keys (a typo such as `max_wrokers`
  used to be ignored silently);
- options that earlier versions accepted but never used are dropped with a `DeprecationWarning`;
- `notifications.enabled: true` without recipients, an invalid `publish_when`, a malformed naming
  regex or a configured-but-missing denylist file fail at start-up, not hours into a run.

Only `paths.input_ifc_root` and `paths.working_root` are required.

## Environment variables (`.env` at the repository root)

| Variable | Used by |
|---|---|
| `AGOL_USERNAME`, `AGOL_PASSWORD` | publisher, verifier, `scripts/admin.py` (names configurable: `publishing.agol.username_env/password_env`) |
| `SMTP_PASSWORD` | e-mails (`notifications.sender_password_env`) |
| `PIPELINE_TELEMETRY_DSN` | optional Postgres telemetry (`telemetry.postgres_dsn_env`); otherwise the SQLite `metrics_store` |
| `PIPELINE_SETTINGS` | settings file location |

`PIPELINE_RUN_ID` and `PIPELINE_RUN_TYPE` are set by `main_ifc_to_slpk.py`
and inherited by the worker subprocesses; do not set them yourself.

## Adapting the pipeline to another project

| You need to... | Change |
|---|---|
| point at your IFCs and a working folder | `paths.input_ifc_root`, `paths.working_root` |
| use your file-naming convention | `naming` (regex with named groups, or separator + positions) |
| group models differently (per building, per folder, one layer per file) | `naming.group_template`, e.g. `"{project}_{discipline}"`, `"{parent}"`, `"{stem}"` |
| keep your classification attributes | `processing.coded_field_pattern` (+ `keep_coded_fields`) and `simplification.preserve_fields` |
| remove elements you never want in the scene | a denylist file (`filters.denylist_rules_file`, see `denylist_rules.example.yaml`) |
| drop whole IFC categories | `filters.feature_class_whitelist` / `feature_class_blacklist` |
| set the coordinate system | `processing.target_wkid` and, for the IFC's native CRS, `processing.prj_content` |
| publish somewhere else | `publishing.agol` (portal URL, folder, title prefix, sharing, tags) |
| use your own mail server | `notifications` |
| read a curated list instead of walking a folder | `selection.enabled` + `paths.selection_manifest` |
| tune throughput | `processing.max_workers` (parallel conversions), `ifcs_per_conversion` / `max_batch_mb` (IFCs per `BIMFileToGeodatabase` call), `max_build_workers`, `publishing.max_publish_workers` |

### Naming examples

```yaml
# PRJ_AC_03_3DM_STR_BRG_010202_PTBridge.ifc -> group STR_BRG_AC (the default convention)
naming:
  separator: "_"
  fields: {designer: 1, discipline: 4, sub_discipline: 5}
  sub_discipline_values: [EXC, TUN, BRG]
  compound_disciplines: {GEO: [EXC], STR: [TUN, BRG]}
  group_template: "{discipline}_{designer}"

# P100-ARC-ACME-L01.ifc -> group P100_ARC
naming:
  pattern: '^(?P<project>[A-Z0-9]+)-(?P<discipline>[A-Z]{3})-(?P<designer>[A-Z]+)'
  compound_disciplines: {}
  group_template: "{project}_{discipline}"

# one scene layer per sub-folder of input_ifc_root
naming:
  fields: {}
  group_template: "{parent}"
```

Missing tokens become `naming.unknown` (`UNK`); characters that are unsafe in file names and AGOL
titles are replaced by `_`.

### Denylist rules

```yaml
rules:
  - discipline: ROA          # omitted = every discipline
    designers: [PI, SY]      # empty = every designer
    conditions:              # SQL where-clauses; a row matching any of them is removed
      - "layerDesignation LIKE '%Sub-base%'"
      - "tColor = '255,102,255'"
```

A rule applies to exactly the discipline and designers it lists (YAML reads `NO`/`YES` as booleans; they are
turned back into designer codes). All conditions that apply to a feature class are combined into one selection. Conditions on fields a
feature class does not have are skipped for that class (they used to fail with `ERROR 160144`).
Unknown keys in a rule (`designer:` instead of `designers:`) are an error.
