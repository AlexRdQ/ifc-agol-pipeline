import time
from datetime import datetime

from utils.telemetry import TelemetryRecorder


def test_ifc_state_upsert_get_iterate_delete(state_store):
    assert state_store.get_ifc("a.ifc") is None
    state_store.upsert_ifc(name="a.ifc", group_id="STR_CN", file_hash="h1", gdb_path="C:/cache/a.gdb", status="success")
    state_store.upsert_ifc(name="b.ifc", group_id="STR_CN", file_hash="h2", gdb_path=None, status="error", error_message="boom")
    state_store.upsert_ifc(name="c.ifc", group_id="ROA_AC", file_hash="h3", gdb_path=None, status="success")
    a = state_store.get_ifc("a.ifc")
    assert (a.group_id, a.file_hash, a.status, a.gdb_path) == ("STR_CN", "h1", "success", "C:/cache/a.gdb")
    assert sorted(s.name for s in state_store.iter_ifcs("STR_CN")) == ["a.ifc", "b.ifc"]
    assert len(list(state_store.iter_ifcs())) == 3
    state_store.delete_ifc("b.ifc")
    assert state_store.get_ifc("b.ifc") is None


def test_failure_keeps_last_good_cache(state_store):
    state_store.upsert_ifc(name="a.ifc", group_id="G", file_hash="h1", gdb_path="C:/good.gdb", status="success")
    state_store.mark_ifc_failed(name="a.ifc", group_id="G", file_hash="h2", error_message="boom")
    a = state_store.get_ifc("a.ifc")
    assert (a.status, a.gdb_path, a.file_hash, a.error_message) == ("error", "C:/good.gdb", "h1", "boom")
    state_store.mark_ifc_failed(name="new.ifc", group_id="G", file_hash="h9", error_message="x")
    assert state_store.get_ifc("new.ifc").gdb_path is None


def test_build_keeps_publication_columns_and_needs_publish(state_store):
    state_store.record_build("G", "v1", "C:/staging/IFC_G.slpk")
    g = state_store.get_group("G")
    assert g.needs_publish and g.publish_retry == 0
    state_store.update_group("G", scene_layer_item_id="scene1", last_published=time.time() + 1)
    assert not state_store.get_group("G").needs_publish
    state_store.update_group("G", last_published=time.time() - 3600)  # built after the last publication
    assert state_store.get_group("G").needs_publish
    state_store.update_group("G", last_published=time.time() + 1, publish_retry=1)
    assert state_store.get_group("G").needs_publish  # a failed publication is retried
    state_store.record_build("G", "v2", None)  # emptied group: nothing to publish
    g = state_store.get_group("G")
    assert g.scene_layer_item_id == "scene1" and not g.needs_publish
    assert [x.group_id for x in state_store.iter_groups()] == ["G"]


def test_publication_log(state_store):
    state_store.log_publication("G", "x.slpk", {"tags": ["a"]})
    time.sleep(0.05)  # published_at must differ (Windows clock resolution)
    state_store.log_publication("H", "y.slpk", {"status": "created"})
    assert [row["group_id"] for row in state_store.latest_publications(limit=5)] == ["H", "G"]


def test_sqlite_telemetry_round_trip(tmp_path):
    recorder = TelemetryRecorder(tmp_path / "metrics" / "run_metrics.db", None)
    recorder.begin_run("r1", "Full", {"x": 1}, datetime.now())  # no-op without Postgres
    recorder.record("r1", "scan", 1.5, {"ifcs_found": 3})
    recorder.record("r1", "publish", 2.0, {"published": 1})
    recorder.finish_run("r1", {}, "ok")
    assert [(m.stage, m.duration_seconds, m.payload) for m in recorder.dump_run("r1")] == [
        ("scan", 1.5, {"ifcs_found": 3}), ("publish", 2.0, {"published": 1})]
