"""Publish SLPKs to ArcGIS Online with a blue/green swap.

``publish_slpk`` uploads the package, publishes it as a *new* Scene Layer, copies the old
layer's title/metadata/thumbnail/sharing onto it, rewires every Web Map/Web Scene that
pointed at the old layer, and only then deletes the old layer. Consumers never see a
half-updated layer, and any failure before the delete rolls back (dependents restored,
new items removed).

Dependents are found through a run-wide :class:`WebContentIndex` (one download per web
item per run). If that index cannot be built the swap is refused: deleting the old layer
without knowing who uses it would silently break maps.
"""

from __future__ import annotations

import copy
import csv
import os
import random
import re
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from config.config import Settings, get_settings
from utils.agol_index import WebContentIndex, normalize_url
from utils.scene_layout import disable_popups, ensure_layer, misplaced_layers, sort_pipeline_layers
from utils.logger import get_logger

logger = get_logger("utils.agol_publisher")

_TRANSIENT = ("timeout", "timed out", "temporarily unavailable", "service is being prepared",
              "operation could not be completed", "gateway", "internal server error", "too many requests", "http 429")
_RUN_TAGS = ("version:", "publish-token:", "run:")  # per-publication tags, not inherited by the next layer
_DONE = {"completed", "success", "succeeded"}
_FAILED = {"failed", "failure", "error", "cancelled", "canceled"}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "scene"


def is_transient(exc: Exception) -> bool:
    """HTTP 429/5xx and timeouts are worth retrying; everything else is not."""
    if any(token in str(exc).lower() for token in _TRANSIENT):
        return True
    resp = getattr(exc, "response", None)
    status = getattr(exc, "status", None) or getattr(exc, "code", None) or getattr(resp, "status_code", None)
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code == 429 or 500 <= code < 600


def swap_references(payload: Any, *, old_id: str, old_url: str, new_id: str, new_url: str) -> bool:
    """Point every reference to the old item id / service URL at the new one (in place)."""
    old_url, new_url = normalize_url(old_url), (new_url or "").rstrip("/")
    changed = False

    def walk(node: Any) -> None:
        nonlocal changed
        items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
        for key, value in list(items):
            if isinstance(value, str):
                new_value = value.replace(old_id, new_id) if old_id else value  # ids are 32 hex chars: unique
                if old_url and normalize_url(value).startswith(old_url):
                    new_value = new_url + normalize_url(value)[len(old_url):]
                if new_value != value:
                    node[key] = new_value
                    changed = True
            else:
                walk(value)

    walk(payload)
    return changed


def resolve_result(candidate: Any) -> Any:
    """Unwrap the futures/jobs some arcgis calls return until an Item comes out."""
    for _ in range(5):
        if candidate is None or hasattr(candidate, "publish") or hasattr(candidate, "layers"):
            return candidate
        nxt = getattr(candidate, "item", None)
        if nxt is None and callable(getattr(candidate, "result", None)):
            nxt = candidate.result()
        if nxt is None:
            return candidate
        candidate = nxt
    return candidate


class AGOLPublisher:
    """One instance per run; thread-safe for concurrent ``publish_slpk`` calls."""

    RETRIES = 4
    PUBLISH_TIMEOUT_S = 45 * 60
    POLL_S = 5
    QUARANTINE_S = 2 * 3600  # duplicates younger than this may belong to a concurrent run

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.cfg = self.settings.publishing.agol
        self._gis = None
        self._lock = threading.RLock()
        # Web scenes are read, modified and written back; two publish threads re-pointing the same scene
        # used to overwrite each other's change (a lost update left 3 scene layers pointing at deleted items).
        self._scene_lock = threading.RLock()
        self._folders: Dict[str, str] = {}
        self._web_index: Optional[WebContentIndex] = None
        self.deleted_ids: set = set()  # AGOL search keeps listing deleted items for a while

    # ----- connection -----------------------------------------------------------------
    @property
    def gis(self):
        with self._lock:
            if self._gis is None:
                from arcgis.gis import GIS

                if not (self.cfg.org_url and self.cfg.username and self.cfg.password):
                    raise RuntimeError(f"AGOL credentials missing: set {self.cfg.username_env} and {self.cfg.password_env}")
                self._gis = GIS(self.cfg.org_url, self.cfg.username, self.cfg.password)
            return self._gis

    @property
    def con(self):
        return self.gis._con

    @property
    def username(self) -> str:
        return self.gis.users.me.username

    def retry(self, fn: Callable, *args, **kwargs):
        for attempt in range(1, self.RETRIES + 2):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if attempt > self.RETRIES or not is_transient(exc):
                    raise
                delay = min(60.0, 2.5 * 2 ** (attempt - 1)) + random.uniform(0, 1)
                logger.warning("Transient AGOL error (%s); retry %s/%s in %.0fs", exc, attempt, self.RETRIES, delay)
                time.sleep(delay)

    # ----- folders ----------------------------------------------------------------------
    def folder_id(self, title: str) -> Optional[str]:
        """Id of the owner's folder ``title``, created if missing (None = root folder)."""
        title = (title or "").strip()
        if not title:
            return None
        with self._lock:  # publish threads must not race to create the same folder
            if title not in self._folders:
                base = f"/content/users/{self.username}"
                folders = self.retry(self.con.get, base, params={"f": "json"}).get("folders") or []
                same = sorted((f for f in folders if f.get("title") == title), key=lambda f: f.get("created") or 0)
                if len(same) > 1:  # AGOL allows duplicate folder titles; always use the oldest
                    logger.warning("%s folders are titled %r; using the oldest (%s)", len(same), title, same[0]["id"])
                found = same[0]["id"] if same else None
                if not found:
                    created = self.retry(self.con.post, f"{base}/createFolder", {"title": title, "f": "json"})
                    found = (created.get("folder") or {}).get("id")
                    if not found:
                        raise RuntimeError(f"Could not create AGOL folder {title!r}: {created}")
                    logger.info("Created AGOL folder %s (%s)", title, found)
                self._folders[title] = found
            return self._folders[title]

    def scenes_titled(self, title: str, folder_id: Optional[str]) -> List[Any]:
        """The owner's Scene Layers with exactly this title in this folder, newest first."""
        hits = self.retry(self.gis.content.search, query=f'title:"{title}" AND owner:"{self.username}"',
                          item_type="Scene Layer", max_items=100) or []
        same = [h for h in hits if (h.title or "").strip().lower() == title.strip().lower()
                and getattr(h, "ownerFolder", None) == folder_id]
        return sorted(same, key=lambda h: getattr(h, "created", 0) or 0, reverse=True)

    # ----- dependents -------------------------------------------------------------------
    def web_index(self) -> WebContentIndex:
        """Owner's Web Maps/Scenes and their JSON, downloaded once per run."""
        with self._lock:
            if self._web_index is None:
                self._web_index = WebContentIndex.build(
                    self.con, f'owner:"{self.username}" AND type:("Web Map" OR "Web Scene")')
            return self._web_index

    def dependents(self, scene: Any) -> List[Any]:
        found: Dict[str, Any] = {}
        for rel in ("Scene2Layer", "Scene2Service", "Service2Layer", "Service2Service"):
            try:
                found.update({i.id: i for i in scene.related_items(rel, "reverse") or []})
            except Exception:
                pass
        for web_id in self.web_index().referencing(scene.id, getattr(scene, "url", "")):
            if web_id not in found:
                item = self.retry(self.gis.content.get, web_id)
                if item is not None:
                    found[web_id] = item
        return list(found.values())

    def rewire(self, dependents: Sequence[Any], old: Any, new: Any) -> List[Tuple[Any, Any]]:
        with self._scene_lock:
            return self._rewire_unlocked(dependents, old, new)

    def _rewire_unlocked(self, dependents: Sequence[Any], old: Any, new: Any) -> List[Tuple[Any, Any]]:
        """Point dependents from ``old`` to ``new``; returns (item, original JSON) for rollback."""
        done: List[Tuple[Any, Any]] = []
        try:
            for dep in dependents:
                data = self.retry(dep.get_data)  # fresh read right before writing
                original = copy.deepcopy(data)
                if swap_references(data, old_id=old.id, old_url=old.url or "", new_id=new.id, new_url=new.url or ""):
                    self.retry(dep.update, data=data)
                    done.append((dep, original))
                    if self._web_index is not None:
                        self._web_index.update(dep.id, data)
        except Exception:
            self.restore(done)
            raise
        return done

    def restore(self, rewired: Sequence[Tuple[Any, Any]]) -> None:
        with self._scene_lock:
            return self._restore_unlocked(rewired)

    def _restore_unlocked(self, rewired: Sequence[Tuple[Any, Any]]) -> None:
        for item, data in reversed(rewired):
            try:
                self.retry(item.update, data=data)
                if self._web_index is not None:
                    self._web_index.update(item.id, data)
            except Exception as exc:
                logger.error("Could not restore %s (%s) after a failed swap: %s", item.title, item.id, exc)

    def delete_scene(self, scene: Any) -> List[str]:
        """Delete a scene layer and the Scene Package it was published from."""
        try:
            sources = scene.related_items("Service2Data", "reverse") or []
        except Exception:
            sources = []
        self.retry(scene.delete)
        self.deleted_ids.add(scene.id)
        logger.info("Deleted scene layer %s (%s)", scene.title, scene.id)
        warnings = []
        for src in sources:
            try:
                self.retry(src.delete)
            except Exception as exc:
                warnings.append(f"source package {src.id}: {exc}")
        return warnings

    def consolidate(self, title: str, folder_id: Optional[str], keep: Any) -> List[str]:
        """Remove other layers with ``keep``'s title in the folder, rewiring their dependents first."""
        warnings: List[str] = []
        now_ms = time.time() * 1000
        for dup in self.scenes_titled(title, folder_id):
            if dup.id == keep.id or dup.id in self.deleted_ids or now_ms - (getattr(dup, "created", 0) or 0) < self.QUARANTINE_S * 1000:
                continue
            try:
                self.rewire(self.dependents(dup), dup, keep)
                warnings += self.delete_scene(dup)
                logger.info("Removed duplicate %s (%s) of %s", title, dup.id, keep.id)
            except Exception as exc:
                warnings.append(f"duplicate {dup.id}: {exc}")
        return warnings

    # ----- sharing ----------------------------------------------------------------------
    @staticmethod
    def sharing_of(item: Any) -> Dict[str, Any]:
        sharing = item.sharing
        level = str(getattr(sharing.sharing_level, "value", sharing.sharing_level)).upper()
        return {"everyone": level == "EVERYONE", "org": level in ("EVERYONE", "ORGANIZATION"),
                "groups": [getattr(g, "id", g) for g in sharing.groups.list()]}

    def share(self, item: Any, *, everyone: bool, org: bool, groups: Iterable[str] = ()) -> None:
        from arcgis.gis._impl._content_manager.sharing import SharingLevel

        level = SharingLevel.EVERYONE if everyone else SharingLevel.ORG if org else SharingLevel.PRIVATE
        self.retry(setattr, item.sharing, "sharing_level", level)
        for group in groups or ():
            self.retry(item.sharing.groups.add, group=group)

    # ----- publish ----------------------------------------------------------------------
    def _wait_until_ready(self, scene: Any) -> Any:
        deadline = time.time() + self.PUBLISH_TIMEOUT_S
        last: Any = None
        while time.time() < deadline:
            try:
                last = scene.status() or {}
            except Exception as exc:  # items without a publish job have no status
                last = {"error": str(exc)}
            status = str(last.get("status") or "").lower()
            if status in _FAILED:
                raise RuntimeError(f"Scene layer publication failed: {last}")
            if status in _DONE or status not in ("processing", "partial", "pending"):
                try:
                    fresh = self.gis.content.get(scene.id)
                    if fresh is not None and fresh.layers:
                        return fresh
                except Exception as exc:
                    last = {"error": str(exc)}
            time.sleep(self.POLL_S)
        raise TimeoutError(f"Scene layer {scene.id} not ready after {self.PUBLISH_TIMEOUT_S}s ({last})")

    def move_to_folder(self, item: Any, folder_id: Optional[str]) -> None:
        """Move by folder id over REST: arcgis' own folder= arguments resolve titles against a cache that
        does not know folders created during the run, and then try (and fail) to create them again."""
        if folder_id and getattr(item, "ownerFolder", None) != folder_id:
            result = self.retry(self.con.post, f"/content/users/{self.username}/items/{item.id}/move",
                                {"folder": folder_id, "f": "json"})
            if not (result or {}).get("success"):
                raise RuntimeError(f"Could not move {item.id} to folder {folder_id}: {result}")

    def _stage(self, slpk: Path, title: str, folder_id: Optional[str], tags: List[str]) -> Tuple[Any, Any]:
        """Upload + publish a private scene layer; returns (scene, package)."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        name = f"{_safe_name(title).upper()}_{stamp}_{uuid.uuid4().hex[:4]}"
        # Not a TemporaryDirectory: arcgis can keep the uploaded file open after content.add returns, and a
        # failing cleanup must not turn a successful upload into an error (and an orphaned package).
        tmp = Path(tempfile.mkdtemp(prefix="slpk_upload_"))
        upload = tmp / f"{name}.slpk"  # the file name becomes the service name: must be unique
        try:
            try:
                os.link(slpk, upload)
            except OSError:
                shutil.copy2(slpk, upload)
            package = resolve_result(self.retry(
                self.gis.content.add, item_properties={"title": name, "type": "Scene Package", "tags": tags},
                data=str(upload)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if package is None or not hasattr(package, "publish"):
            raise RuntimeError(f"Upload of {slpk.name} did not return an item")
        try:
            self.move_to_folder(package, folder_id)
            scene = resolve_result(package.publish(future=True))  # not retried: a retry could publish twice
            if scene is None:
                raise RuntimeError("publish returned no item")
            return self._wait_until_ready(scene), package
        except Exception:
            self._try_delete(package)
            raise

    def _try_delete(self, item: Any) -> None:
        try:
            if item is not None:
                self.retry(item.delete)
        except Exception as exc:
            logger.warning("Could not delete %s: %s", getattr(item, "id", item), exc)

    def publish_slpk(self, slpk: Path, *, title: str, version_hash: str, publish_token: Optional[str] = None,
                     target_item_id: Optional[str] = None, tags: Sequence[str] = ()) -> Dict[str, Any]:
        """Publish ``slpk`` as the layer ``title`` (replacing ``target_item_id`` or a same-titled layer)."""
        started = time.perf_counter()
        slpk = Path(slpk)
        if not slpk.exists():
            raise FileNotFoundError(slpk)
        cfg = self.cfg
        token = publish_token or version_hash
        folder_title = cfg.apply_folder_prefix(cfg.target_folder) if cfg.target_folder else None
        folder_id = self.folder_id(folder_title) if folder_title else None
        old = self.retry(self.gis.content.get, target_item_id) if target_item_id else None
        if old is not None and (old.title or "").strip().lower() != title.strip().lower():
            # Never overwrite a layer that is now another group's: in 2026-09 a fuzzy title match made one
            # group replace another's layer and the second group vanished from every web scene.
            logger.warning("Stored layer %s of %s is titled %r; not replacing it", old.id, title, old.title)
            old = None
        if old is None:
            same = self.scenes_titled(title, folder_id)
            old = same[0] if same else None
        all_tags = sorted({*cfg.default_tags, *tags, f"version:{version_hash}", f"publish-token:{token}"})

        new, package, rewired, warnings = None, None, [], []
        try:
            new, package = self._stage(slpk, title, folder_id, all_tags)
            self.move_to_folder(new, folder_id)
            history = list((getattr(old, "properties", None) or {}).get("pipelineHistory") or [])[-11:]
            history.append({"ts": _utc_iso(), "status": "swapped" if old else "created", "version": version_hash,
                            "publishToken": token})
            props = {
                "title": title,
                "snippet": getattr(old, "snippet", None) or cfg.default_snippet,
                "description": getattr(old, "description", None) or cfg.default_description,
                "tags": sorted({*(t for t in getattr(old, "tags", None) or [] if not t.startswith(_RUN_TAGS)), *all_tags}),
                "properties": {"pipelineVersionHash": version_hash, "pipelinePublishToken": token,
                               "pipelineHistory": history},
            }
            self.retry(new.update, item_properties={k: v for k, v in props.items() if v is not None})
            if old is not None:
                self._copy_thumbnail(old, new)
                self.share(new, **self.sharing_of(old))
                rewired = self.rewire(self.dependents(old), old, new)
                warnings += self.delete_scene(old)
            else:
                self.share(new, everyone=cfg.share_everyone, org=cfg.share_org, groups=cfg.share_groups)
        except Exception as exc:
            self.restore(rewired)
            self._try_delete(new)
            self._try_delete(package)
            raise RuntimeError(f"Publishing {title} failed (old layer left in place): {exc}") from exc

        if cfg.delete_slpk_after_publish:
            self._try_delete(package)
        warnings += self.consolidate(title, folder_id, new)
        linked: List[str] = []
        if old is None and cfg.link_new_layers_to:
            linked, link_warnings = self.link_to_scenes(new, cfg.link_new_layers_to)
            warnings += link_warnings
        result = {"status": "swapped" if old else "created", "target_item_id": new.id, "linked_to": linked,
                  "old_item_id": getattr(old, "id", None), "dependent_updates": len(rewired),
                  "warnings": warnings, "seconds": round(time.perf_counter() - started, 1)}
        logger.info("Published %s -> %s (%s, %s dependent(s) rewired, %.0fs)", title, new.id, result["status"],
                    len(rewired), result["seconds"])
        return result

    def _scenes(self, refs: Sequence[str]) -> Tuple[List[Any], List[str]]:
        """Owner's web scenes/maps by id or exact title."""
        entries = {e.id: e for e in self.web_index().entries()}
        by_title = {e.title: e.id for e in entries.values()}
        found, notes = [], []
        for ref in refs:
            web_id = ref if ref in entries else by_title.get(ref)
            if web_id:
                found.append(self.retry(self.gis.content.get, web_id))
            else:
                notes.append(f"web scene {ref!r} not found among the owner's items")
        return found, notes

    def _min_common(self) -> int:
        return len([t for t in (self.cfg.item_title_prefix or "").split("_") if t]) + 1

    def _discipline_of(self, title: str) -> str:
        prefix = self.cfg.item_title_prefix or ""
        return (title[len(prefix):] if prefix and title.startswith(prefix) else title).split("_")[0]

    def link_to_scenes(self, layer: Any, scenes: Sequence[str], apply: bool = True) -> Tuple[List[str], List[str]]:
        with self._scene_lock:
            return self._link_to_scenes_unlocked(layer, scenes, apply)

    def _link_to_scenes_unlocked(self, layer: Any, scenes: Sequence[str], apply: bool = True) -> Tuple[List[str], List[str]]:
        """Add ``layer`` to each web scene next to its closest sibling, or into a new group named after its
        discipline when the scene has none. Returns (scenes changed, notes)."""
        linked, (items, notes) = [], self._scenes(scenes)
        for item in items:
            data = self.retry(item.get_data)
            where = ensure_layer(data.setdefault("operationalLayers", []), layer.title, layer.id, layer.url or "",
                                 self._min_common(), new_group_title=self._discipline_of(layer.title))
            if where is None:
                continue
            if apply:
                self.retry(item.update, data=data)
                self.web_index().update(item.id, data)
            linked.append(item.title)
            logger.info("%s %s to %s (next to %s)", "Added" if apply else "Would add", layer.title, item.title, where)
        return linked, notes

    def tidy_scenes(self, scenes: Sequence[str], layers: Sequence[Any], apply: bool = True) -> List[str]:
        with self._scene_lock:
            return self._tidy_scenes_unlocked(scenes, layers, apply)

    def _tidy_scenes_unlocked(self, scenes: Sequence[str], layers: Sequence[Any], apply: bool = True) -> List[str]:
        """Keep the scenes' pipeline layers complete and ordered: add a layer a scene lacks when the scene
        already has a group for its discipline, sort pipeline layers alphabetically inside each group, report
        layers outside the group of their siblings, and switch popups off in ``scenes_without_popups``."""
        prefix = self.cfg.item_title_prefix or ""
        known = {getattr(layer, "title", "") for layer in layers}

        def is_pipeline(title: str) -> bool:
            return title in known or bool(prefix) and title.startswith(prefix)

        linked_items, notes = self._scenes(scenes)
        no_popup_items, more = self._scenes(self.cfg.scenes_without_popups)
        notes += more
        no_popup_ids, linked_ids = {i.id for i in no_popup_items}, {i.id for i in linked_items}
        for item in {i.id: i for i in [*linked_items, *no_popup_items]}.values():
            data = self.retry(item.get_data)
            ops = data.setdefault("operationalLayers", [])
            added = []
            if item.id in linked_ids:
                added = [layer.title for layer in layers
                         if ensure_layer(ops, layer.title, layer.id, layer.url or "", self._min_common()) is not None]
            reordered = sort_pipeline_layers(ops, is_pipeline)
            silenced = disable_popups(ops, is_pipeline) if item.id in no_popup_ids else []
            notes += [f"{item.title}: {n}" for n in misplaced_layers(ops, is_pipeline, self._min_common())]
            if added:
                notes.append(f"{item.title}: added {', '.join(sorted(added))}")
            if reordered:
                notes.append(f"{item.title}: pipeline layers sorted alphabetically within their groups")
            if silenced:
                notes.append(f"{item.title}: popups switched off for {', '.join(sorted(silenced))}")
            if (added or reordered or silenced) and apply:
                self.retry(item.update, data=data)
                self.web_index().update(item.id, data)
        return notes

    def _copy_thumbnail(self, source: Any, target: Any) -> None:
        if not getattr(source, "thumbnail", None):
            return
        with tempfile.TemporaryDirectory(prefix="agol_thumb_") as tmp:
            try:
                path = source.download_thumbnail(save_folder=tmp)
                if path:
                    self.retry(target.update, thumbnail=str(path))
            except Exception as exc:
                logger.warning("Thumbnail not copied to %s: %s", target.id, exc)

    # ----- status table -----------------------------------------------------------------
    def sync_status_table(self, records: List[Dict[str, Any]]) -> Optional[str]:
        """Replace the rows of the hosted 'IFC updates' table (created on first use)."""
        if not records or not (self.cfg.status_table_title or "").strip():
            return None
        title = self.cfg.apply_item_prefix(self.cfg.status_table_title.strip())
        hits = [h for h in self.retry(self.gis.content.search, query=f'title:"{title}" AND owner:"{self.username}"',
                                      item_type="Feature Layer", max_items=10) or [] if h.title == title]
        if not hits:
            folder_title = self.cfg.apply_folder_prefix(self.cfg.target_folder) if self.cfg.target_folder else None
            with tempfile.TemporaryDirectory(prefix="ifc_status_") as tmp:
                path = Path(tmp) / "ifc_status.csv"
                with path.open("w", newline="", encoding="utf-8") as fh:
                    writer = csv.DictWriter(fh, fieldnames=list(records[0]))
                    writer.writeheader()
                    writer.writerows(records)
                csv_item = self.retry(self.gis.content.add, item_properties={"title": title, "type": "CSV",
                                      "tags": ["ifc-status", "pipeline"]}, data=str(path))
                self.move_to_folder(csv_item, self.folder_id(folder_title) if folder_title else None)
                table_item = csv_item.publish()
            logger.info("Created status table %s (%s)", title, table_item.id)
            return table_item.id
        from arcgis.features import FeatureLayerCollection

        flc = FeatureLayerCollection.fromitem(hits[0])
        table = (list(flc.tables or []) + list(flc.layers or []))[0]
        self.retry(table.manager.truncate)
        for i in range(0, len(records), 1000):
            result = self.retry(table.edit_features, adds=[{"attributes": r} for r in records[i:i + 1000]])
            failed = [r for r in (result or {}).get("addResults", []) if not r.get("success")]
            if failed:
                raise RuntimeError(f"{len(failed)} status row(s) rejected, e.g. {failed[0]}")
        logger.info("Status table %s updated with %s row(s)", title, len(records))
        return hits[0].id
