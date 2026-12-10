## What and why

<!-- One or two sentences: the problem and how this change solves it. -->

## Checklist

- [ ] `python -m pytest` and `ruff check .` pass
- [ ] New behaviour has a test (the suite runs without ArcGIS: see `tests/conftest.py`)
- [ ] New options have a default and an entry in `src/config/settings.example.yaml`; no project-specific values in code
- [ ] `CHANGELOG.md` (and `docs/operations.md` if an operator must know) updated
- [ ] For performance changes: before/after numbers from `scripts/perf/bench_worker.py`
