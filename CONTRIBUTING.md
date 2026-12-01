# Contributing

Issues and pull requests are welcome, especially:

- naming conventions or grouping rules your project needs that `naming` cannot express;
- ArcGIS Enterprise (on-premises portal) experiences: the code targets ArcGIS Online but uses the
  same REST API;
- measurements from other hardware / antivirus setups (`scripts/perf/bench_worker.py` prints JSON
  you can paste into an issue).

## Development setup

The test suite does not need ArcGIS: `arcpy` and `arcgis` are replaced by stubs in `tests/conftest.py`.

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
ruff check .
```

To run against real ArcGIS, use the ArcGIS Pro interpreter and set `PIPELINE_TESTS_REAL_ARCPY=1`.

## Guidelines

- Keep project-specific values out of the code: add a setting with a default, document it in
  `src/config/settings.example.yaml`, and cover it with a test in `tests/test_config.py`.
- Put logic that does not need arcpy in pure functions and unit-test them (see `plan_field_pruning`,
  `select_feature_classes`, `in_clauses`, `summarize_folder`).
- Performance changes come with numbers: run `bench_worker.py` on the same IFCs before and after.
- Update `CHANGELOG.md` and, for operator-visible behaviour, `docs/operations.md`.
