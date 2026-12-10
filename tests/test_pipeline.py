"""Orchestrator logic without ArcGIS: planning, batching, failure handling, group decisions, report."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from etl.ifc_to_slpk.inventory import IFCDescriptor
from etl.ifc_to_slpk.models import IFCJob
from etl.ifc_to_slpk.pipeline import IFCPipeline, cache_gdb_for, plan_batches
from etl.ifc_to_slpk.report import RunSummary, format_duration
from utils.hashing import combine_hashes

A = "PRJ_CN_08_3DM_STR_SDR_151303_ConcretePortal.ifc"
B = "PRJ_CN_08_3DM_STR_SBG_200801_SteelBoxGirder.ifc"
C = "PRJ_AC_03_3DM_ROA_MAI_000001_MainRoad.ifc"


@pytest.mark.parametrize("seconds, expected", [(-5, "0.00s"), (0.5, "0.50s"), (12, "12s"), (65, "1m 05s"),
                                               (3661.2, "1h 01m 01s")])
def test_format_duration(seconds, expected):
    assert format_duration(seconds) == expected


@pytest.fixture
def pipeline(settings, tmp_path, monkeypatch):
    for attr, sub in (("working_root", ""), ("cache_root", "cache"), ("staging_root", "staging"), ("group_workspace", "groups")):
        monkeypatch.setattr(settings.paths, attr, tmp_path / "work" / sub)
    monkeypatch.setattr(settings.filters, "persistent_exclude_file", tmp_path / "work" / "exclude.txt")
    return IFCPipeline(settings)


def _descriptor(name: str, file_hash: str, root: Path, size: int = 10) -> IFCDescriptor:
    from etl.ifc_to_slpk.naming import group_identifier, parse_ifc_name

    tokens = parse_ifc_name(name)
    return IFCDescriptor(root / name, name, size, 1.0, file_hash, group_identifier(name, tokens), tokens.designer, tokens.discipline)


def _job(name: str, group: str, size: int, h: str = "h") -> IFCJob:
    return IFCJob(Path("C:/in") / name, name, group, h, size, 1.0, "CN", "STR")


def test_plan_batches_groups_bounds_and_orders():
    jobs = [_job(f"g1_{i}.ifc", "G1", size) for i, size in enumerate([5, 50, 7, 1, 30])] + [_job("g2_a.ifc", "G2", 200)]
    batches = plan_batches(jobs, per_batch=2, max_bytes=60)
    assert all(len({j.group_id for j in b}) == 1 for b in batches)  # never mixes groups
    assert all(len(b) <= 2 and (sum(j.size for j in b) <= 60 or len(b) == 1) for b in batches)
    assert sorted(j.name for b in batches for j in b) == sorted(j.name for j in jobs)
    totals = [sum(j.size for j in b) for b in batches]
    assert totals == sorted(totals, reverse=True)  # heaviest first
    assert [j.name for j in batches[0]] == ["g2_a.ifc"]


def test_plan_batches_never_puts_two_files_with_the_same_stem_together():
    same = [_job("x.ifc", "G", 1), IFCJob(Path("C:/other/X.IFC"), "X2.ifc", "G", "h", 1, 1.0, "CN", "STR")]
    assert len(plan_batches(same, per_batch=8, max_bytes=10**9)) == 2


def test_cache_path_depends_on_content(settings):
    a1, a2 = _job(A, "STR_CN", 1, "h1"), _job(A, "STR_CN", 1, "h2")
    assert cache_gdb_for(settings, [a1]).parent == settings.paths.cache_root / "STR_CN"
    assert cache_gdb_for(settings, [a1]).name.startswith(Path(A).stem)
    assert cache_gdb_for(settings, [a1]) != cache_gdb_for(settings, [a2])  # a retry never overwrites the last good cache
    assert cache_gdb_for(settings, [a1, _job(B, "STR_CN", 1)]).name.startswith("batch_")


def test_plan_jobs_skips_unchanged_and_honours_excludes(pipeline, tmp_path):
    pipeline.state.upsert_ifc(name=C, group_id="ROA_AC", file_hash="h3", gdb_path="x", status="success")
    pipeline.inventory.save_persistent_excludes({A: "h1", B: "old"})
    metrics = {}
    jobs = pipeline._plan_jobs([_descriptor(A, "h1", tmp_path), _descriptor(B, "new", tmp_path), _descriptor(C, "h3", tmp_path)], metrics)
    assert [j.name for j in jobs] == [B]  # A excluded (same hash), B changed since exclusion, C unchanged
    assert metrics == {"total_descriptors": 3, "persistent_excluded": 1, "unchanged": 1, "pending_jobs": 1}
    assert pipeline.inventory.load_persistent_excludes() == {A: "h1"}


def test_failed_batch_is_split_and_failures_keep_the_last_good_cache(pipeline, tmp_path, monkeypatch):
    pipeline.state.upsert_ifc(name=B, group_id="STR_CN", file_hash="old", gdb_path="C:/cache/good.gdb", status="success")
    calls = []

    def fake_worker(batch, started, run_type):
        calls.append(tuple(j.name for j in batch))
        if len(batch) > 1 or batch[0].name == B:
            return {"status": "error", "error_step": "convert", "error": "boom"}
        return {"status": "success", "cache_gdb_path": str(tmp_path / f"{batch[0].name}.gdb"), "timings": {"convert": 100}}

    monkeypatch.setattr(pipeline, "_call_worker", fake_worker)
    monkeypatch.setattr(pipeline.settings.processing, "retry_limit", 1)
    metrics = {}
    done, failed = pipeline._process([_job(A, "STR_CN", 2, "a"), _job(B, "STR_CN", 1, "b")], metrics, "Full", "t")
    assert done == {A} and failed == [B]
    assert sorted(calls) == sorted([(A, B), (A,), (B,), (B,)])  # batch, then each alone, B retried once
    assert metrics["split"] == 1 and metrics["retried"] == 1 and metrics["failed"] == 1
    b = pipeline.state.get_ifc(B)
    assert (b.status, b.gdb_path, b.file_hash) == ("error", "C:/cache/good.gdb", "old")  # old version stays in the layer
    assert pipeline.inventory.load_persistent_excludes() == {B: "b"}


def test_forget_removed(pipeline, tmp_path):
    pipeline.state.upsert_ifc(name=A, group_id="STR_CN", file_hash="h1", gdb_path=None, status="success")
    pipeline.state.upsert_ifc(name=B, group_id="STR_CN", file_hash="h2", gdb_path=None, status="success")
    assert pipeline._forget_removed([_descriptor(A, "h1", tmp_path)]) == {"STR_CN": [B]}
    assert pipeline.state.get_ifc(B) is None and pipeline.state.get_ifc(A) is not None


def test_assemble_decides_rebuilds(pipeline, tmp_path):
    descriptors = [_descriptor(A, "h1", tmp_path), _descriptor(B, "h2", tmp_path)]
    for d in descriptors:
        pipeline.state.upsert_ifc(name=d.name, group_id=d.group_id, file_hash=d.file_hash, gdb_path="x", status="success")
    [item] = pipeline._assemble(descriptors, set(), {})
    assert (item.group_id, item.title, item.needs_rebuild) == ("STR_CN", "IFC_STR_CN", True)
    assert item.version_hash == combine_hashes("h1", "h2")
    assert item.slpk_path == pipeline.settings.paths.staging_root / "IFC_STR_CN.slpk"

    item.slpk_path.parent.mkdir(parents=True)
    item.slpk_path.write_bytes(b"x")
    pipeline.state.record_build("STR_CN", item.version_hash, str(item.slpk_path))
    assert pipeline._assemble(descriptors, set(), {})[0].needs_rebuild is False
    # same file, reconverted in this run (e.g. a fixed conversion): the group must be rebuilt
    reconverted = pipeline._assemble(descriptors, {A}, {})[0]
    assert reconverted.needs_rebuild is True and reconverted.changed_ifcs == [A]
    assert pipeline._assemble(descriptors, {A}, {"STR_CN": [C]})[0].removed_ifcs == [C]
    item.slpk_path.unlink()  # staged package lost -> rebuild
    assert pipeline._assemble(descriptors, set(), {})[0].needs_rebuild is True


def test_nothing_to_publish_when_nothing_was_built(pipeline, tmp_path):
    pipeline.state.upsert_ifc(name=A, group_id="STR_CN", file_hash="h1", gdb_path="x", status="success")
    items = pipeline._assemble([_descriptor(A, "h1", tmp_path)], set(), {})
    metrics = {}
    pipeline._publish(items, metrics, None)
    assert metrics == {"total": 1, "published": 0, "errors": 0, "skipped": 1}


def test_run_summary_report():
    summary = RunSummary("r1", "Full", datetime(2026, 12, 1, tzinfo=timezone.utc), 125.0, True,
                         {"scan": {"ifcs_found": 3, "ifcs_total": 4, "group_candidates": 2},
                          "process-ifcs": {"succeeded": 2, "failed": 1}, "publish": {"published": 1, "total": 2}},
                         {"scan": 1.0, "process-ifcs": 100.0}, failed_ifcs=["bad.ifc"],
                         published=[("IFC_X", "abc", "swapped", 30.0)])
    assert summary.subject() == "[FAIL] Full - 2m 05s - IFC ok:2 - Pub:1 - 2026-12-01"
    plain, html = summary.plain(), summary.html()
    assert "IFCs: 3/4 in 2 groups" in plain and "bad.ifc" in plain and "item.html?id=abc" in plain
    assert "<b>3/4 in 2 groups</b>" in html


def test_large_ifcs_are_never_batched():
    jobs = [_job(f"big{i}.ifc", "G", 300) for i in range(3)] + [_job(f"s{i}.ifc", "G", 5) for i in range(4)]
    batches = plan_batches(jobs, per_batch=8, max_bytes=10**6, solo_bytes=50)
    assert sorted(len(b) for b in batches) == [1, 1, 1, 4]  # the three big ones run in parallel


def test_mass_removal_is_refused(pipeline, tmp_path):
    for i in range(20):
        pipeline.state.upsert_ifc(name=f"x{i}.ifc", group_id="G", file_hash="h", gdb_path=None, status="success")
    with pytest.raises(RuntimeError, match="would be removed"):
        pipeline._forget_removed([_descriptor(A, "h1", tmp_path)])
    assert len(list(pipeline.state.iter_ifcs())) == 20  # nothing removed
