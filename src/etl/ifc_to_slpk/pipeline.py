"""One pipeline run: scan -> plan -> process -> assemble -> build -> publish -> verify -> report.

* **process**: changed IFCs are converted in batches of the same group, each batch in its
  own subprocess (``worker.py``), largest first, as many in parallel as configured. A
  failed batch is retried IFC by IFC; an IFC that keeps failing is excluded until its
  file changes. A failure never deletes the IFC's last good cache.
* **build**: every group whose members changed gets its merged multipatch updated and
  packaged as an SLPK (process pool, largest groups first).
* **publish**: groups built since their last publication are swapped in on ArcGIS Online.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from config.config import Settings, get_settings
from utils.emailer import Emailer
from utils.hashing import combine_hashes
from utils.logger import get_logger
from utils.telemetry import TelemetryRecorder
from .inventory import IFCDescriptor, IFCInventory
from .models import GroupWorkItem, IFCJob
from .report import RunSummary, format_duration
from .state_store import IFCStateStore

logger = get_logger("etl.ifc_to_slpk.pipeline")

SRC_DIR = Path(__file__).resolve().parents[2]


def plan_batches(jobs: Sequence[IFCJob], per_batch: int, max_bytes: int, solo_bytes: int = 0) -> List[List[IFCJob]]:
    """Group jobs into conversion batches: same group, bounded count and size, unique file stems.

    Only small IFCs are batched: the ~145 s fixed cost per call dominates them, while large IFCs
    (``solo_bytes`` and up) convert single-threaded for many minutes, so batching them only turns
    parallel work into sequential work (3 bridge IFCs of 255-383 MB in one batch took > 2 h).
    Largest first inside each group, heaviest batches first overall. Pure, unit-tested.
    """
    by_group: Dict[str, List[IFCJob]] = defaultdict(list)
    for job in sorted(jobs, key=lambda j: j.size or 0, reverse=True):
        by_group[job.group_id].append(job)
    batches: List[List[IFCJob]] = []
    for group_jobs in by_group.values():
        current: List[IFCJob] = []
        size, stems = 0, set()
        for job in group_jobs:
            stem = Path(job.src_path).stem.lower()  # DocName = stem tells the rows of a batch apart
            solo = bool(solo_bytes) and (job.size or 0) >= solo_bytes
            if solo:
                batches.append([job])
                continue
            if current and (len(current) >= per_batch or size + (job.size or 0) > max_bytes or stem in stems):
                batches.append(current)
                current, size, stems = [], 0, set()
            current.append(job)
            size += job.size or 0
            stems.add(stem)
        if current:
            batches.append(current)
    return sorted(batches, key=lambda b: sum(j.size or 0 for j in b), reverse=True)


def cache_gdb_for(settings: Settings, batch: Sequence[IFCJob]) -> Path:
    """A new path per content, so a failed conversion never overwrites the last good cache."""
    digest = combine_hashes(*sorted(f"{j.name}:{j.file_hash}" for j in batch))[:10]
    stem = Path(batch[0].src_path).stem if len(batch) == 1 else "batch"
    return settings.paths.cache_root / batch[0].group_id / f"{stem}_{digest}.gdb"


def _delete_cache(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
    Path(path + ".layers.json").unlink(missing_ok=True)


def _build_group_task(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Runs in a build process: update the group's merged multipatch and package it."""
    import arcpy

    from .group_builder import build_group_multipatch
    from .slpk_builder import build_slpk

    from utils.logger import setup_logging

    setup_logging()  # build processes are spawned: without this their messages never reach the run log
    settings = get_settings()
    if settings.processing.arcpy_parallel_factor:
        arcpy.env.parallelProcessingFactor = settings.processing.arcpy_parallel_factor
    slpk = Path(payload["slpk_path"])
    merged = build_group_multipatch(payload["group_id"], payload["states"], settings,
                                    changed_ifcs=payload["changed"], removed_ifcs=payload["removed"],
                                    group_gdb_override=Path(payload["gdb_path"]), attributes=payload.get("attributes"))
    if not merged:
        slpk.unlink(missing_ok=True)
        return {"status": "empty"}
    build_slpk(merged, slpk, settings)
    return {"status": "rebuilt"}


class IFCPipeline:
    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.inventory = IFCInventory()
        self.state = IFCStateStore(self.settings.paths.working_root / "state" / "pipeline_state.db")
        self.telemetry = TelemetryRecorder(self.settings.telemetry.metrics_store, self.settings.telemetry.postgres_dsn)
        self._publisher = None
        self.stage_seconds: Dict[str, float] = {}
        self.stage_metrics: Dict[str, Dict[str, Any]] = {}
        self.run_id = ""
        self._attributes: Dict[str, Dict[str, Any]] = {}  # IFC name -> manifest attributes, from the scan
        self._misplaced: Dict[str, int] = {}  # IFC name -> rows dropped for lying outside the project extent

    @property
    def publisher(self):
        if self._publisher is None:
            from utils.agol_publisher import AGOLPublisher

            self._publisher = AGOLPublisher(self.settings)
        return self._publisher

    # ----- housekeeping -----------------------------------------------------------------
    @staticmethod
    def reset_state(settings: Optional[Settings] = None) -> None:
        """Delete caches, group GDBs, staged SLPKs, state, exclusions and metrics (not the hash cache)."""
        settings = settings or get_settings()
        paths = settings.paths
        state_dir = paths.working_root / "state"
        targets = [paths.cache_root, paths.group_workspace, paths.staging_root]
        logger.warning("Fresh start: clearing %s and the pipeline state", ", ".join(map(str, targets)))
        for path in targets:
            for attempt in range(3):
                shutil.rmtree(path, ignore_errors=attempt < 2)
                if not path.exists():
                    break
                time.sleep(2)
            path.mkdir(parents=True, exist_ok=True)
        (state_dir / "pipeline_state.db").unlink(missing_ok=True)  # hash_cache.json is kept: 12 min of MD5s
        for extra in (settings.filters.persistent_exclude_file, settings.telemetry.metrics_store):
            if extra:
                Path(extra).unlink(missing_ok=True)

    @contextmanager
    def _stage(self, name: str) -> Iterator[Dict[str, Any]]:
        metrics: Dict[str, Any] = {}
        started = time.perf_counter()
        try:
            yield metrics
        finally:
            seconds = time.perf_counter() - started
            self.stage_seconds[name], self.stage_metrics[name] = seconds, metrics
            logger.info("Stage %s finished in %s (%s)", name, format_duration(seconds),
                        ", ".join(f"{k}={v}" for k, v in sorted(metrics.items())) or "no metrics")
            self.telemetry.record(self.run_id, name, seconds, metrics)

    # ----- scan / plan ------------------------------------------------------------------
    def _forget_removed(self, descriptors: Sequence[IFCDescriptor]) -> Dict[str, List[str]]:
        """Drop state of IFCs no longer in the source; returns {group: [names]} to remove from layers."""
        current = {d.name for d in descriptors}
        known = list(self.state.iter_ifcs())
        leaving = [s for s in known if s.name not in current]
        limit = self.settings.selection.max_removed_fraction
        if known and len(leaving) > max(1, limit * len(known)):
            raise RuntimeError(f"{len(leaving)} of {len(known)} IFCs would be removed from ArcGIS Online in one run "
                               f"(limit {limit:.0%} = selection.max_removed_fraction): check the source/manifest; "
                               f"nothing was removed")
        removed: Dict[str, List[str]] = defaultdict(list)
        for state in self.state.iter_ifcs():
            if state.name not in current:
                logger.info("IFC %s left the source; removing it from group %s", state.name, state.group_id)
                removed[state.group_id].append(state.name)
                self.state.delete_ifc(state.name)
                if state.gdb_path:
                    self._release_cache(state.gdb_path)
        return dict(removed)

    def _release_cache(self, gdb_path: str) -> None:
        """Delete a cache GDB once no IFC state points at it any more."""
        if not any(s.gdb_path == gdb_path for s in self.state.iter_ifcs()):
            _delete_cache(gdb_path)

    def _plan_jobs(self, descriptors: Sequence[IFCDescriptor], metrics: Dict[str, Any]) -> List[IFCJob]:
        excludes = self.inventory.load_persistent_excludes()
        excludes_before = dict(excludes)
        jobs: List[IFCJob] = []
        counts = Counter(total_descriptors=len(descriptors))
        for d in descriptors:
            if d.name in excludes:
                if excludes[d.name] == d.file_hash:
                    counts["persistent_excluded"] += 1
                    continue
                del excludes[d.name]  # the file changed: give it another chance
            state = self.state.get_ifc(d.name)
            if state and state.status == "success" and state.file_hash == d.file_hash:
                counts["unchanged"] += 1
                continue
            jobs.append(IFCJob(d.path, d.name, d.group_id, d.file_hash, d.size, d.mtime, d.designer, d.discipline))
        if excludes != excludes_before:
            self.inventory.save_persistent_excludes(excludes)
        counts["pending_jobs"] = len(jobs)
        metrics.update(counts)
        return jobs

    # ----- process ----------------------------------------------------------------------
    def _call_worker(self, batch: Sequence[IFCJob], started_iso: str, run_type: str) -> Dict[str, Any]:
        gdb = cache_gdb_for(self.settings, batch)
        payload = {
            "jobs": [{"src_path": str(j.src_path), "name": j.name, "designer": j.designer, "discipline": j.discipline}
                     for j in batch],
            "cache_gdb_path": str(gdb), "run_id": self.run_id, "run_type": run_type, "run_started_at": started_iso,
        }
        timeout = self.settings.processing.worker_timeout_minutes * 60
        with tempfile.TemporaryDirectory(prefix="ifc_job_") as tmp:
            payload_path, output_path = Path(tmp) / "payload.json", Path(tmp) / "result.json"
            payload_path.write_text(json.dumps(payload), encoding="utf-8")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(SRC_DIR), os.environ.get("PYTHONPATH")])))
            try:
                done = subprocess.run([sys.executable, "-m", "etl.ifc_to_slpk.worker", "--payload", str(payload_path),
                                       "--output", str(output_path)], capture_output=True, text=True, cwd=SRC_DIR.parent,
                                      env=env, timeout=timeout)
            except subprocess.TimeoutExpired:
                return {"status": "error", "error_step": "timeout", "error": f"worker killed after {timeout // 60} min",
                        "cache_gdb_path": str(gdb)}
            if output_path.exists():
                return json.loads(output_path.read_text(encoding="utf-8"))
            tail = (done.stderr or done.stdout or "").strip()[-2000:]
            return {"status": "error", "error_step": f"worker exit {done.returncode}", "error": tail, "cache_gdb_path": str(gdb)}

    def _process(self, jobs: List[IFCJob], metrics: Dict[str, Any], run_type: str, started_iso: str) -> Tuple[Set[str], List[str]]:
        """Convert the jobs; returns (names converted, names that failed for good)."""
        cfg = self.settings.processing
        batches = plan_batches(jobs, max(1, cfg.ifcs_per_conversion), cfg.max_batch_mb * 1024 * 1024,
                               cfg.solo_above_mb * 1024 * 1024)
        counts = Counter(submitted=len(jobs), batches=len(batches), succeeded=0, failed=0, retried=0, split=0)
        steps: Counter = Counter()
        succeeded: Set[str] = set()
        failed: List[str] = []
        if not batches:
            metrics.update(counts)
            return succeeded, failed
        logger.info("Converting %s IFC(s) in %s batch(es) with %s worker(s)", len(jobs), len(batches), cfg.max_workers)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, cfg.max_workers)) as pool:
            running = {pool.submit(self._call_worker, b, started_iso, run_type): (b, 0) for b in batches}
            while running:
                done, _ = concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                    batch, attempt = running.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:  # pragma: no cover - _call_worker reports errors itself
                        result = {"status": "error", "error_step": "orchestrator", "error": repr(exc)}
                    if result.get("status") == "success":
                        for job in batch:
                            previous = self.state.get_ifc(job.name)
                            self.state.upsert_ifc(name=job.name, group_id=job.group_id, file_hash=job.file_hash,
                                                  gdb_path=result["cache_gdb_path"], status="success")
                            if previous and previous.gdb_path and previous.gdb_path != result["cache_gdb_path"]:
                                self._release_cache(previous.gdb_path)
                            succeeded.add(job.name)
                        self._misplaced.update(result.get("misplaced") or {})
                        steps.update({k: float(v) for k, v in (result.get("timings") or {}).items()})
                        steps["ifcs"] += len(batch)
                        continue
                    message = f"[{result.get('error_step')}] {(result.get('error') or '').strip()[-1500:]}"
                    if result.get("cache_gdb_path"):
                        _delete_cache(result["cache_gdb_path"])
                    if len(batch) > 1:
                        counts["split"] += 1
                        logger.warning("Batch of %s IFC(s) failed (%s); converting them one by one", len(batch), result.get("error_step"))
                        retry = [([job], attempt) for job in batch]
                    elif attempt < cfg.retry_limit:
                        counts["retried"] += 1
                        logger.warning("Retrying %s (attempt %s of %s): %s", batch[0].name, attempt + 2, cfg.retry_limit + 1,
                                       result.get("error_step"))
                        retry = [(batch, attempt + 1)]
                    else:
                        job = batch[0]
                        logger.error("IFC %s failed after %s attempt(s): %s", job.name, attempt + 1, message[:500])
                        self.state.mark_ifc_failed(name=job.name, group_id=job.group_id, file_hash=job.file_hash, error_message=message)
                        self.inventory.append_persistent_exclude(job.name, job.file_hash)
                        failed.append(job.name)
                        retry = []
                    for b, a in retry:
                        running[pool.submit(self._call_worker, b, started_iso, run_type)] = (b, a)

        counts["succeeded"], counts["failed"] = len(succeeded), len(failed)
        n = steps.pop("ifcs", 0)
        if n:  # average wall time per IFC of every worker step (batched steps are shared by the batch)
            counts.update({f"avg_{k}_s": round(v / n, 1) for k, v in steps.items()})
        metrics.update(counts)
        return succeeded, sorted(failed)

    # ----- assemble / build -------------------------------------------------------------
    def _assemble(self, descriptors: Sequence[IFCDescriptor], changed: Set[str],
                  removed: Dict[str, List[str]]) -> List[GroupWorkItem]:
        agol = self.settings.publishing.agol
        groups = {d.group_id for d in descriptors} | set(removed)
        items: List[GroupWorkItem] = []
        for group_id in sorted(groups):
            states = list(self.state.iter_ifcs(group_id))
            if not states and not removed.get(group_id):
                continue
            version = combine_hashes(*sorted(s.file_hash for s in states))
            if self.settings.selection.attribute_fields:  # manifest attributes are part of the published content
                version = combine_hashes(version, json.dumps({s.name: self._attributes.get(s.name) for s in states},
                                                             sort_keys=True))
            title = agol.apply_item_prefix(group_id)
            slpk = self.settings.paths.staging_root / f"{title}.slpk"
            gstate = self.state.get_group(group_id)
            converted = sorted(s.name for s in states if s.name in changed)
            # A reconverted IFC changes the group even when its file did not (failed before, new .prj, ...).
            needs = (gstate is None or gstate.version_hash != version or bool(removed.get(group_id)) or bool(converted)
                     or (gstate.slpk_path or "") != (str(slpk) if gstate.slpk_path else "")
                     or (bool(gstate.slpk_path) and not slpk.exists()))
            items.append(GroupWorkItem(
                group_id=group_id, title=title, slpk_path=slpk,
                gdb_path=self.settings.paths.group_workspace / f"{group_id}.gdb", version_hash=version,
                needs_rebuild=needs, changed_ifcs=converted,
                removed_ifcs=sorted(removed.get(group_id, [])),
                target_item_id=gstate.scene_layer_item_id if gstate else None))
        return items

    def _build(self, items: List[GroupWorkItem], metrics: Dict[str, Any]) -> None:
        todo = [i for i in items if i.needs_rebuild]
        metrics.update(total_groups=len(items), rebuilt=0, emptied=0, errors=0, skipped=len(items) - len(todo))
        if not todo:
            return
        payloads = {}
        for item in todo:
            states = [{"name": s.name, "gdb_path": s.gdb_path} for s in self.state.iter_ifcs(item.group_id) if s.gdb_path]
            payloads[item.group_id] = {"group_id": item.group_id, "states": states, "changed": item.changed_ifcs,
                                       "removed": item.removed_ifcs, "slpk_path": str(item.slpk_path),
                                       "gdb_path": str(item.gdb_path),
                                       "attributes": {s["name"]: self._attributes.get(s["name"]) or {} for s in states}
                                       if self.settings.selection.attribute_fields else None}
        order = sorted(todo, key=lambda i: len(payloads[i.group_id]["states"]), reverse=True)  # biggest first
        workers = max(1, min(self.settings.processing.max_build_workers, len(order)))
        logger.info("Building %s group(s) with %s worker(s)", len(order), workers)
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_build_group_task, payloads[i.group_id]): i for i in order}
            for future in concurrent.futures.as_completed(futures):
                item = futures[future]
                try:
                    status = future.result()["status"]
                except Exception as exc:
                    metrics["errors"] += 1
                    logger.error("Building group %s failed: %s", item.group_id, exc)
                    continue
                self.state.record_build(item.group_id, item.version_hash, str(item.slpk_path) if status == "rebuilt" else None)
                metrics["rebuilt" if status == "rebuilt" else "emptied"] += 1
                logger.info("Group %s %s", item.group_id, "rebuilt" if status == "rebuilt" else "is empty")

    # ----- publish ----------------------------------------------------------------------
    def _publish(self, items: List[GroupWorkItem], metrics: Dict[str, Any], summary: RunSummary) -> None:
        policy = self.settings.publishing.policy.publish_when.lower()
        targets = []
        for item in items:
            gstate = self.state.get_group(item.group_id)
            due = policy == "always" or (policy == "hash-changed" and gstate is not None and gstate.needs_publish)
            if due and item.slpk_path.exists():
                targets.append((item, gstate))
        metrics.update(total=len(items), published=0, errors=0, skipped=len(items) - len(targets))
        if not targets:
            return

        def publish(item: GroupWorkItem, gstate) -> Dict[str, Any]:
            return self.publisher.publish_slpk(
                item.slpk_path, title=item.title, version_hash=item.version_hash,
                publish_token=f"{self.run_id}:{item.version_hash}",
                target_item_id=gstate.scene_layer_item_id if gstate else None,
                tags=[item.group_id, f"group:{item.group_id}", f"run:{self.run_id}"])

        workers = max(1, min(self.settings.publishing.max_publish_workers, len(targets)))
        logger.info("Publishing %s group(s) with %s worker(s)", len(targets), workers)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(publish, item, gstate): item for item, gstate in targets}
            for future in concurrent.futures.as_completed(futures):
                item = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    metrics["errors"] += 1
                    summary.publish_errors.append(f"{item.title}: {exc}")
                    logger.error("Publishing %s failed: %s", item.title, exc)
                    self.state.update_group(item.group_id, publish_retry=1)
                    continue
                self.state.update_group(item.group_id, scene_layer_item_id=result["target_item_id"], last_published=time.time(),
                                        publish_retry=0, last_publish_token=f"{self.run_id}:{item.version_hash}")
                self.state.log_publication(item.group_id, str(item.slpk_path), result)
                metrics["published"] += 1
                summary.published.append((item.title, result["target_item_id"], result["status"], result["seconds"]))
                for warning in result.get("warnings") or []:
                    logger.warning("%s: %s", item.title, warning)

    def _retire_empty_groups(self) -> int:
        """Delete the AGOL layer of groups left without IFCs (unless a web map still uses it)."""
        retired = 0
        for g in self.state.iter_groups():
            if not g.scene_layer_item_id or g.slpk_path or any(True for _ in self.state.iter_ifcs(g.group_id)):
                continue
            try:
                scene = self.publisher.gis.content.get(g.scene_layer_item_id)
                if scene is not None:
                    if self.publisher.dependents(scene):
                        logger.warning("Group %s is empty but its layer %s is still used; not deleted", g.group_id, scene.id)
                        continue
                    self.publisher.delete_scene(scene)
                self.state.update_group(g.group_id, scene_layer_item_id="")
                retired += 1
            except Exception as exc:
                logger.warning("Could not retire the layer of empty group %s: %s", g.group_id, exc)
        return retired

    def _tidy_scenes(self) -> List[str]:
        """Keep the configured web scenes complete and ordered (see AGOLPublisher.tidy_scenes)."""
        agol = self.settings.publishing.agol
        scenes = agol.link_new_layers_to
        if not scenes and not agol.scenes_without_popups:
            return []
        try:
            layers = [layer for g in self.state.iter_groups() if g.scene_layer_item_id and g.slpk_path
                      for layer in [self.publisher.gis.content.get(g.scene_layer_item_id)] if layer is not None]
            notes = self.publisher.tidy_scenes(scenes, layers)
        except Exception as exc:
            logger.warning("Web scene check failed: %s", exc)
            return [f"web scene check failed: {exc}"]
        for note in notes:
            logger.info("Web scenes: %s", note)
        return notes

    def _sync_status_table(self, descriptors: Sequence[IFCDescriptor]) -> None:
        mtimes = {d.name: d.mtime for d in descriptors}
        groups = {g.group_id: g for g in self.state.iter_groups()}

        def iso(ts: Optional[float]) -> Optional[str]:
            return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None

        records = []
        for s in self.state.iter_ifcs():
            g = groups.get(s.group_id)
            records.append({"ifc_name": s.name, "group_id": s.group_id, "status": s.status,
                            "last_updated": iso(max(filter(None, [mtimes.get(s.name), s.last_processed]), default=None)),
                            "group_last_published": iso(g.last_published if g else None),
                            "scene_item_id": g.scene_layer_item_id if g else None})
        try:
            self.publisher.sync_status_table(records)
        except Exception as exc:
            logger.warning("Status table not updated: %s", exc)

    def _verify(self, items: List[GroupWorkItem], metrics: Dict[str, Any]) -> None:
        from utils.agol_verifier import verify_publication

        built = {g.group_id for g in self.state.iter_groups() if g.slpk_path}
        agol = self.settings.publishing.agol
        result = verify_publication(expected_titles=[i.title for i in items if i.group_id in built],
                                    folder_title=agol.apply_folder_prefix(agol.target_folder), publisher=self.publisher)
        metrics.update(expected=result["expected_count"], present=result["present_count"], missing=len(result["missing"]),
                       duplicates=len(result["duplicates"]), extras=len(result["extras"]),
                       orphans_count=len(result.get("orphans") or []),
                       mismatched=int((result.get("link_mismatches") or {}).get("mismatched", 0)))
        for key in ("missing", "duplicates"):
            if result[key]:
                logger.warning("AGOL folder check: %s = %s", key, ", ".join(result[key]))

    # ----- run --------------------------------------------------------------------------
    def run(self, *, process_ifcs: bool = True, build_slpk: bool = True, publish: bool = True,
            run_type: str = "Full", run_id: Optional[str] = None) -> RunSummary:
        started_at = datetime.now(timezone.utc)
        self.run_id = run_id or f"{started_at:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        started_iso = started_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        t0 = time.perf_counter()
        cfg = self.settings
        summary = RunSummary(self.run_id, run_type, started_at, 0.0, publish, self.stage_metrics, self.stage_seconds,
                             portal_url=(cfg.publishing.agol.org_url or "https://www.arcgis.com").rstrip("/"),
                             max_list_items=cfg.notifications.max_list_items)
        logger.info("Starting run %s [%s]", self.run_id, run_type)
        self.telemetry.begin_run(self.run_id, run_type, {"process": process_ifcs, "build": build_slpk, "publish": publish},
                                 started_at.replace(tzinfo=None))
        status = "failed"
        try:
            with self._stage("scan") as m:
                descriptors = self.inventory.scan()
                self._attributes = {d.name: d.attributes for d in descriptors}
                removed = self._forget_removed(descriptors)
                summary.naming_problems = list(self.inventory.naming_problems)
                if summary.naming_problems:
                    logger.warning("%s IFC(s) break the naming convention%s: %s", len(summary.naming_problems),
                                   " and were skipped" if cfg.naming.skip_invalid else "",
                                   "; ".join(f"{n} ({why})" for n, why in summary.naming_problems))
                m.update(ifcs_found=len(descriptors), ifcs_total=self.inventory.last_source_total or len(descriptors),
                         naming_invalid=len(summary.naming_problems),
                         group_candidates=len({d.group_id for d in descriptors}),
                         ifcs_removed=sum(map(len, removed.values())))
            with self._stage("plan-jobs") as m:
                jobs = self._plan_jobs(descriptors, m)
            changed: Set[str] = set()
            with self._stage("process-ifcs") as m:
                if process_ifcs:
                    changed, summary.failed_ifcs = self._process(jobs, m, run_type, started_iso)
                    summary.misplaced = sorted(self._misplaced.items())
                else:
                    m["skipped"] = len(jobs)
            with self._stage("assemble") as m:
                items = self._assemble(descriptors, changed, removed)
                m.update(groups_ready=len(items), groups_needing_rebuild=sum(i.needs_rebuild for i in items))
            with self._stage("build-slpk") as m:
                if build_slpk:
                    self._build(items, m)
                else:
                    m["skipped"] = len(items)
            with self._stage("publish") as m:
                if publish:
                    self._publish(items, m, summary)
                    m["retired"] = self._retire_empty_groups()
                    summary.scene_notes = self._tidy_scenes()
                    self._sync_status_table(descriptors)
            if publish:
                with self._stage("verify") as m:
                    try:
                        self._verify(items, m)
                    except Exception as exc:
                        m["errors"] = 1
                        logger.warning("AGOL verification failed: %s", exc)
            status = "ok" if summary.ok else "errors"
        finally:
            summary.seconds = time.perf_counter() - t0
            self.telemetry.finish_run(self.run_id, self.stage_metrics, status)
        logger.info("Run %s [%s] finished in %s: %s", self.run_id, run_type, format_duration(summary.seconds), status)
        self._notify(summary)
        return summary

    def _notify(self, summary: RunSummary) -> None:
        cfg = self.settings.notifications
        logs = self.settings.paths.logs_root
        metrics_path = logs / f"run_metrics_{summary.run_id}.json"
        try:
            metrics_path.write_text(json.dumps({"run_id": summary.run_id, "run_type": summary.run_type,
                                                "seconds": summary.seconds, "stage_seconds": summary.stage_seconds,
                                                "stage_metrics": summary.stage_metrics}, indent=2, default=str), encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not write %s: %s", metrics_path, exc)
        if not cfg.enabled:
            return
        attachments = [p for p in (logs / f"ifc_to_slpk_{summary.run_id}.log",
                                   metrics_path if cfg.attach_metrics_json else None) if p and p.exists()]
        try:
            Emailer(cfg).send(subject=summary.subject(), body_plain=summary.plain(), body_html=summary.html(),
                              attachments=attachments)
        except Exception as exc:
            logger.error("Run summary e-mail not sent: %s", exc)
